import json
from datetime import datetime, timezone

import httpx
import pytest

from fakes import fixture, live_source
from incident_mcp.models import App, LogLine, Step
from incident_mcp.sources import ReplaySource, SourceError, host_of, parse_run, save_snapshot

SINCE = datetime(2026, 12, 25, 9, tzinfo=timezone.utc)
UNTIL = datetime(2026, 12, 25, 11, tzinfo=timezone.utc)


# Reading one n8n run

def test_failed_run_names_step_host_and_status(failed_run_json):
    run = parse_run(failed_run_json)
    assert run.failed_step == Step("Send email", "POST", "mailer")
    assert [s.name for s in run.completed_steps] == ["Every minute", "Get new orders"]
    assert run.http_status == 422
    assert run.workflow_name == "Confirm orders"
    assert "field 'to' is required" in run.error


def test_step_without_method_is_get_only_for_http_nodes(failed_run_json):
    trigger, fetch = parse_run(failed_run_json).completed_steps
    assert fetch == Step("Get new orders", "GET", "orders-api.lab.test")
    assert trigger == Step("Every minute", "", None)


def test_run_without_saved_details_still_parses(failed_run_json):
    del failed_run_json["data"]
    run = parse_run(failed_run_json)
    assert run.failed_step is None
    assert run.error == "no details saved"


def test_run_too_large_to_show_has_no_details(failed_run_json):
    failed_run_json |= {"data": {}, "dataTooLargeToDisplay": True}
    del failed_run_json["workflowData"]
    run = parse_run(failed_run_json)
    assert (run.failed_step, run.error, run.workflow_name) == (None, "no details saved", "workflow wf1")


def test_timeout_keeps_the_original_message(failed_run_json):
    failed_run_json["data"]["resultData"]["error"] = {
        "message": "The connection was aborted, perhaps the server is offline",
        "httpCode": "ECONNABORTED", "messages": ["timeout of 10000ms exceeded"],
    }
    run = parse_run(failed_run_json)
    assert "timeout of 10000ms exceeded" in run.error
    assert run.http_status is None


def test_passing_run_has_no_error_or_failed_step(failed_run_json):
    del failed_run_json["data"]["resultData"]["error"]
    failed_run_json["status"] = "success"
    run = parse_run(failed_run_json)
    assert (run.failed_step, run.error, run.http_status) == (None, "", None)
    assert len(run.completed_steps) == 3


def test_run_error_hides_secrets(failed_run_json):
    failed_run_json["data"]["resultData"]["error"]["description"] = "password=hunter2"
    assert "hunter2" not in parse_run(failed_run_json).error


@pytest.mark.parametrize("url, host", [
    ("=http://Orders-API.lab.test:80/orders/{{ $json.id }}", "orders-api.lab.test"),
    ("https://user:pw@shop.test/x", "shop.test"),
    ("mailer:8090/send", "mailer"),
    ("={{ $env.BASE_URL }}/orders", None),
    ("=http://{{ $json.host }}:80/x", None),
    ("", None),
    (None, None),
])
def test_host_is_read_from_n8n_expression(url, host):
    assert host_of(url) == host


# Talking to n8n

async def test_runs_follow_every_page(failed_run_json):
    def page(request):
        second = request.url.params.get("cursor") == "next"
        run = failed_run_json | {"id": "100" if second else "101"}
        return httpx.Response(200, json={"data": [run], "nextCursor": None if second else "next"})

    seen = []
    runs = await live_source(routes={"GET /api/v1/executions": page}, seen=seen).runs(SINCE)
    assert [r.id for r in runs] == ["101", "100"]
    assert all(r.url.params["startedAfter"] == "2026-12-25T09:00:00Z" for r in seen)
    assert seen[0].headers["X-N8N-API-KEY"] == "n8n-key"


async def test_runs_that_have_not_started_are_left_out(failed_run_json):
    queued = failed_run_json | {"status": "new", "startedAt": None}
    routes = {"GET /api/v1/executions": {"data": [queued], "nextCursor": None}}
    assert await live_source(routes=routes).runs(SINCE) == []


async def test_one_run_can_be_read(source):
    assert (await source.run("101")).id == "101"


async def test_retry_uses_saved_workflow_and_repeat_guard():
    seen = []
    routes = {"POST /api/v1/executions/101/retry": {"id": "102", "status": "success"}}
    assert await live_source(routes=routes, seen=seen).retry("101", "once") == ("102", "success")
    assert json.loads(seen[0].content) == {"loadWorkflow": False}
    assert seen[0].headers["Idempotency-Key"] == "once"


async def test_newest_retry_includes_one_that_still_runs():
    def listed(request):
        assert request.url.params["workflowId"] == "wf1"
        running = request.url.params.get("status") == "running"
        rows = [("104", "101", "10:08", "running")] if running else [
            ("102", "101", "10:06", "error"), ("105", None, "10:09", "success"), ("101", None, "10:05", "error")]
        return httpx.Response(200, json={"nextCursor": None, "data": [
            {"id": i, "retryOf": of, "startedAt": f"2026-12-25T{at}:00.000Z", "status": status, "workflowId": "wf1"}
            for i, of, at, status in rows]})
    source = live_source(routes={"GET /api/v1/executions": listed})
    assert (await source.newest_retry(await source.run("101"))).id == "104"


async def test_run_without_a_retry_has_no_newest_retry(source, replay):
    for each in (source, replay):
        assert await each.newest_retry(await each.run("101")) is None


# Talking to Coolify

async def test_apps_list_every_domain(source):
    assert await source.apps() == [
        App("app1", "orders-api", ("orders-api.lab.test", "shop.test")), App("app2", "worker", ())]


async def test_deployments_show_times_and_changed_settings(source):
    newest, failed, first = await source.deployments("app1")
    assert (newest.uuid, newest.commit, newest.message) == ("d3", "f314d8e", "tidy order fields")
    assert newest.finished_at == datetime(2026, 12, 25, 10, 4, tzinfo=timezone.utc)
    assert newest.settings_changed and not failed.settings_changed and not first.settings_changed
    assert failed.finished_at == datetime(2026, 12, 25, 9, 31, tzinfo=timezone.utc)
    assert failed.started_at == datetime(2026, 12, 25, 9, 30, tzinfo=timezone.utc)
    assert failed.message == ""


async def test_preview_deployments_are_left_out():
    listed = fixture("deploys.json")
    listed["deployments"][0]["pull_request_id"] = 7
    routes = {"GET /api/v1/deployments/applications/app1": listed}
    assert [d.uuid for d in await live_source(routes=routes).deployments("app1")] == ["d2", "d1"]


async def test_logs_have_times_and_hide_secrets():
    seen = []
    lines = await live_source(seen=seen).logs("app1", SINCE, UNTIL)
    assert lines[0] == LogLine(datetime(2026, 12, 25, 10, 4, 30, 123456, timezone.utc), "started")
    assert lines[1].text == "password=[hidden]"
    assert seen[0].url.params["since"] == "2026-12-25T09:00:00Z"
    assert seen[0].url.params["until"] == "2026-12-25T11:00:00Z"
    assert seen[0].headers["Authorization"] == "Bearer coolify-token"


async def test_stopped_app_has_no_logs(source):
    assert await source.logs("app2", SINCE, UNTIL) == []


async def test_rollback_commits_leave_out_the_current_one(source):
    assert await source.rollback_commits("app1") == ["25c308a"]


async def test_roll_back_sends_commit_and_returns_deployment():
    seen = []
    routes = {"POST /api/v1/applications/app1/rollback": {"message": "queued", "deployment_uuid": "d4"}}
    assert await live_source(routes=routes, seen=seen).roll_back("app1", "25c308a") == "d4"
    assert json.loads(seen[0].content) == {"commit": "25c308a"}


async def test_skipped_rollback_is_an_error_not_a_success():
    routes = {"POST /api/v1/applications/app1/rollback": {"message": "Already queued."}}
    with pytest.raises(SourceError, match="did not start"):
        await live_source(routes=routes).roll_back("app1", "25c308a")


# When a service fails

@pytest.mark.parametrize("status", [401, 403, 500])
async def test_service_error_names_service_and_hides_key(status):
    with pytest.raises(SourceError) as e:
        await live_source(n8n_status=status, n8n_key="SECRET123").runs(SINCE)
    assert "n8n" in str(e.value) and "SECRET123" not in str(e.value)


@pytest.mark.parametrize("status, hint", [(401, "COOLIFY_TOKEN"), (403, "permission"), (500, "500")])
async def test_coolify_error_says_what_to_check(status, hint):
    with pytest.raises(SourceError) as e:
        await live_source(coolify_status=status, coolify_token="SECRET123").apps()
    assert "Coolify" in str(e.value) and hint in str(e.value) and "SECRET123" not in str(e.value)


async def test_service_that_is_down_is_named():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(SourceError, match="n8n did not answer"):
        await live_source(routes={"GET /api/v1/executions": refuse}).runs(SINCE)


@pytest.mark.parametrize("answer", [
    httpx.Response(200, text="<html>login</html>"), httpx.Response(200, json={"unexpected": 1}),
    httpx.Response(200, json={"data": [{"id": "1", "startedAt": "2026-12-25T10:00:00Z"}], "nextCursor": None}),
])
async def test_unexpected_answer_is_a_clear_error(answer):
    with pytest.raises(SourceError, match="n8n sent an answer"):
        await live_source(routes={"GET /api/v1/executions": lambda _: answer}).runs(SINCE)


# Recorded snapshots

async def test_snapshot_round_trip(tmp_path, source):
    await save_snapshot(source, tmp_path / "a.json", SINCE, {"cause": "release"})
    replay = ReplaySource(tmp_path / "a.json")
    assert await replay.runs(SINCE) == await source.runs(SINCE)
    assert await replay.run("101") == await source.run("101")
    assert await replay.apps() == await source.apps()
    assert await replay.deployments("app1") == await source.deployments("app1")
    assert await replay.logs("app1", SINCE, UNTIL) == await source.logs("app1", SINCE, UNTIL)
    assert await replay.rollback_commits("app1") == ["25c308a"]
    assert replay.expected == {"cause": "release"}


async def test_snapshot_holds_no_secret(tmp_path, source):
    await save_snapshot(source, tmp_path / "a.json", SINCE, {})
    saved = (tmp_path / "a.json").read_text(encoding="utf-8")
    assert "password=[hidden]" in saved
    assert not any(s in saved for s in ("hunter2", "n8n-key", "coolify-token"))


@pytest.fixture
async def replay(tmp_path, source):
    await save_snapshot(source, tmp_path / "a.json", SINCE, {})
    return ReplaySource(tmp_path / "a.json")


async def test_replay_respects_the_time_window(replay):
    assert await replay.runs(UNTIL) == []
    assert await replay.logs("app1", UNTIL, UNTIL) == []


async def test_replay_actions_are_simulated(replay):
    assert await replay.retry("101", "once") == ("simulated-101", "simulated")
    assert (await replay.roll_back("app1", "25c308a")).startswith("simulated-")


async def test_replay_unknown_run_is_a_clear_error(replay):
    with pytest.raises(SourceError, match="999"):
        await replay.run("999")
