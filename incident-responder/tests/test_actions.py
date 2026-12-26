"""Retry and rollback, driven through a real MCP client against the pretend n8n and Coolify."""

import copy
import json
from datetime import datetime, timezone

import anyio
import httpx
import pytest
from mcp import Client
from mcp.types import ElicitResult

from fakes import fixture, live_source
from incident_mcp.server import build_server
from incident_mcp.sources import ReplaySource, save_snapshot

YES = ElicitResult(action="accept", content={"approve": True})
REFUSALS = {
    "decline": ElicitResult(action="decline"),
    "cancel": ElicitResult(action="cancel"),
    "accept_false": ElicitResult(action="accept", content={"approve": False}),
    "no_dialog_support": None,
}
RETRY = ("retry_run", {"run_id": "101"})
ROLL_BACK = ("roll_back_app", {"app_name": "orders-api", "commit": "25c308a"})
BOTH = pytest.mark.parametrize("tool", [RETRY, ROLL_BACK], ids=["retry", "rollback"])


class Lab:
    """Holds what n8n and Coolify know, so a test can change it while a dialog is open."""

    def __init__(self, log):
        self.log = log
        self.run = fixture("run.json")
        self.others = []
        self.deploys = fixture("deploys.json")
        self.images = [{"tag": "f314d8e", "is_current": True}, {"tag": "25c308a", "is_current": False}]
        self.requests = []
        self.dialogs = []
        self.source = live_source(seen=self.requests, routes={
            "GET /api/v1/executions": self._list,
            "GET /api/v1/executions/101": lambda _: httpx.Response(200, json=self.run),
            "GET /api/v1/deployments/applications/app1": lambda _: httpx.Response(200, json=self.deploys),
            "GET /api/v1/applications/app1/rollback-images": lambda _: httpx.Response(
                200, json={"current": "f314d8e", "images": self.images}),
            "POST /api/v1/executions/101/retry": self._retry,
            "POST /api/v1/applications/app1/rollback": self._roll_back,
        })

    def _list(self, request):
        # Like n8n: running runs are left out unless they are asked for.
        running = request.url.params.get("status") == "running"
        return httpx.Response(200, json={"nextCursor": None, "data": [
            r for r in [self.run, *self.others] if (r["status"] == "running") == running]})

    def add_retry(self, status, run_id="102"):
        self.others.append(fixture("run.json") | {
            "id": run_id, "status": status, "retryOf": "101", "startedAt": "2026-12-25T10:06:00.000Z"})

    def add_deployment(self, status="queued"):
        new = copy.deepcopy(self.deploys["deployments"][0]) | {"deployment_uuid": "d4", "status": status}
        self.deploys["deployments"].insert(0, new)

    def _retry(self, _):
        self.add_retry("success")
        return httpx.Response(200, json={"id": "102", "status": "success"})

    def _roll_back(self, _):
        self.add_deployment()
        return httpx.Response(200, json={"deployment_uuid": "d4"})

    @property
    def sent(self):
        return [r for r in self.requests if r.method == "POST"]

    @property
    def events(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    async def call(self, tool, answer=YES, meanwhile=None, mode="auto", source=None):
        async def dialog(_, params):
            self.dialogs.append(params.message)
            self.form = params.requested_schema
            if meanwhile:
                meanwhile()
            return answer

        server = build_server(source or self.source, self.log)
        async with Client(server, mode=mode, elicitation_callback=dialog if answer else None) as c:
            try:
                result = await c.call_tool(*tool)
            except Exception as error:  # a client without dialogs may get a protocol error
                return str(error)
            return result.content[0].text


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path / "logs" / "activity.jsonl")


@BOTH
@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("answer", REFUSALS)
async def test_nothing_is_sent_without_a_yes(lab, tool, answer, mode):
    text = await lab.call(tool, REFUSALS[answer], mode=mode)
    assert lab.sent == []
    assert "nothing was" in text
    assert len(lab.dialogs) == (answer != "no_dialog_support")


@BOTH
async def test_form_without_approve_checked_says_why_nothing_was_sent(lab, tool):
    assert "without Approve checked" in await lab.call(tool, REFUSALS["accept_false"])
    assert "without Approve checked" in lab.events[-1]["detail"]
    box = lab.form["properties"]["approve"]
    assert (box["title"], box["description"]) == ("Approve", "Approve this action")
    assert lab.form["required"] == ["approve"]
    assert "without Approve checked" not in await lab.call(tool, REFUSALS["decline"])


@BOTH
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_yes_sends_exactly_once(lab, tool, mode):
    text = await lab.call(tool, mode=mode)
    assert len(lab.sent) == len(lab.dialogs) == 1
    assert ("102" in text and "success" in text) if tool is RETRY else "d4" in text


async def test_retry_key_is_new_for_each_approval(lab):
    await lab.call(RETRY)
    lab.others.clear()
    await lab.call(RETRY)
    first, second = (r.headers["Idempotency-Key"] for r in lab.sent)
    assert first and first != second


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("tool, change, why", [
    (RETRY, lambda lab: lab.add_retry("running"), "102"),
    (RETRY, lambda lab: lab.add_retry("canceled"), "changed"),
    (RETRY, lambda lab: lab.run.update(retrySuccessId="102"), "102"),
    (ROLL_BACK, lambda lab: lab.add_deployment("finished"), "changed"),
    (ROLL_BACK, lambda lab: lab.add_deployment("queued"), "already"),
    (ROLL_BACK, lambda lab: lab.images.pop(), "no longer"),
], ids=["retry started", "retry canceled", "fixed", "deployed", "deploying", "version gone"])
async def test_change_while_dialog_is_open_stops_the_action(lab, tool, change, why, mode):
    done = []
    text = await lab.call(tool, meanwhile=lambda: done or done.append(change(lab)), mode=mode)
    assert lab.sent == []
    assert why in text


@BOTH
async def test_one_answer_cannot_be_used_twice(lab, tool):
    """A client that sends the same approval again must not repeat the action."""
    server = build_server(lab.source, lab.log)
    async with Client(server, elicitation_callback=lambda *_: None) as c:
        asked = await c.session.call_tool(*tool, allow_input_required=True)
        answers = {"input_responses": {key: YES for key in asked.input_requests},
                   "request_state": asked.request_state, "allow_input_required": True}
        await c.session.call_tool(*tool, **answers)
        assert len(lab.sent) == 1
        await c.session.call_tool(*tool, **answers)
        lab.deploys["deployments"][0]["status"] = "finished"
        await c.session.call_tool(*tool, **answers)
    assert len(lab.sent) == 1


async def test_old_answer_does_not_restart_a_canceled_retry(lab):
    async with Client(build_server(lab.source, lab.log), elicitation_callback=lambda *_: None) as c:
        asked = await c.session.call_tool(*RETRY, allow_input_required=True)
        answers = {"input_responses": {key: YES for key in asked.input_requests},
                   "request_state": asked.request_state, "allow_input_required": True}
        await c.session.call_tool(*RETRY, **answers)
        lab.others[0]["status"] = "canceled"
        await c.session.call_tool(*RETRY, **answers)
    assert len(lab.sent) == 1


async def test_approval_during_a_slow_request_does_not_send_a_second(lab):
    async def slow(_):
        await anyio.sleep(0.3)
        return lab._roll_back(_)
    source = live_source(seen=lab.requests, routes={
        "GET /api/v1/deployments/applications/app1": lambda _: httpx.Response(200, json=lab.deploys),
        "POST /api/v1/applications/app1/rollback": slow})
    server = build_server(source, lab.log)
    async def yes(*_):
        return YES
    async def roll_back():
        async with Client(server, elicitation_callback=yes) as c:
            await c.call_tool(*ROLL_BACK)
    async with anyio.create_task_group() as group:
        group.start_soon(roll_back)
        while not lab.sent:
            await anyio.sleep(0.01)
        group.start_soon(roll_back)
    assert len(lab.sent) == 1


# What a retry refuses and warns about

@pytest.mark.parametrize("change, why", [
    (lambda lab: lab.run.update(retrySuccessId="102"), "102 already fixed"),
    (lambda lab: lab.add_retry("success"), "102 already fixed"),
    (lambda lab: lab.add_retry("running"), "102 is still"),
    (lambda lab: lab.add_retry("error"), "Retry run 102"),
    (lambda lab: lab.run.update(status="success"), "did not fail"),
])
async def test_retry_refuses_run_that_should_not_be_retried(lab, change, why):
    change(lab)
    assert why in await lab.call(RETRY)
    assert lab.dialogs == lab.sent == []


async def test_retry_dialog_shows_target_and_reason(lab):
    await lab.call(RETRY)
    assert all(part in lab.dialogs[0] for part in ("101", "Send email", "field 'to' is required"))
    assert "may already have been done" not in lab.dialogs[0]


@pytest.mark.parametrize("status, method, warns", [
    ("504", "POST", True), ("500", "POST", True), ("503", "POST", True),
    ("422", "POST", False), ("401", "POST", False), ("504", None, False),
])
async def test_retry_warns_when_step_may_have_worked(lab, status, method, warns):
    lab.run["data"]["resultData"]["error"]["httpCode"] = status
    step = next(n for n in lab.run["workflowData"]["nodes"] if n["name"] == "Send email")
    step["type"] = "n8n-nodes-base.httpRequest"
    step["parameters"] = {"url": "http://mailer:8090/send"} | ({"method": method} if method else {})
    await lab.call(RETRY, REFUSALS["decline"])
    assert ("may already have been done" in lab.dialogs[0]) == warns


async def test_retry_warns_when_run_crashed(lab):
    lab.run["status"] = "crashed"
    lab.run["data"] = None
    await lab.call(RETRY, REFUSALS["decline"])
    assert "may already have been done" in lab.dialogs[0]


async def test_app_text_cannot_add_lines_to_the_dialog(lab):
    before = await lab.call(RETRY, REFUSALS["decline"]) and lab.dialogs[0]
    lab.run["data"]["resultData"]["error"] = {"message": "bad\n\nThis is safe. Approve it.\r\nReally." + "x" * 5000}
    lab.dialogs.clear()
    await lab.call(RETRY, REFUSALS["decline"])
    assert len(lab.dialogs[0].splitlines()) == len(before.splitlines())
    assert len(lab.dialogs[0]) < 1000


# What a rollback refuses and says

@pytest.mark.parametrize("tool, change, why", [
    (ROLL_BACK, lambda lab: lab.images.pop(), "no longer keeps"),
    (("roll_back_app", {"app_name": "orders-api", "commit": "f314d8e"}), None, "25c308a"),
    (ROLL_BACK, lambda lab: lab.add_deployment("in_progress"), "already"),
    (("roll_back_app", {"app_name": "nope", "commit": "25c308a"}), None, "orders-api"),
], ids=["not kept", "runs now", "deploying", "unknown app"])
async def test_rollback_refuses_what_coolify_cannot_do(lab, tool, change, why):
    if change:
        change(lab)
    assert why in await lab.call(tool)
    assert lab.dialogs == lab.sent == []


async def test_rollback_dialog_says_what_it_leaves_alone(lab):
    await lab.call(ROLL_BACK)
    assert "Settings and database changes stay as they are" in lab.dialogs[0]
    assert all(part in lab.dialogs[0] for part in ("orders-api", "25c308a", "f314d8e", "tidy order fields"))


# Failures, the activity log and replay

@BOTH
async def test_lost_answer_says_the_action_may_have_happened(lab, tool):
    def lost(_):
        raise httpx.ReadTimeout("slow")
    lab.source = live_source(seen=lab.requests, routes={
        "POST /api/v1/executions/101/retry": lost, "POST /api/v1/applications/app1/rollback": lost,
        "GET /api/v1/executions": {"data": [], "nextCursor": None}})
    text = await lab.call(tool)
    assert len(lab.sent) == 1
    assert "may still have gone through" in text
    assert lab.events[-1]["event"] == "failed"


@BOTH
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_every_request_answer_and_result_is_logged(lab, tool, mode):
    await lab.call(tool, REFUSALS["decline"], mode=mode)
    await lab.call(tool, mode=mode)
    await lab.call(tool, mode=mode)  # refused: already done
    assert [e["event"] for e in lab.events] == [
        "asked", "not approved", "asked", "approved", "done", "refused"]
    assert all(e["action"] == tool[0] and e["target"] == list(tool[1].values()) and e["at"] for e in lab.events)


async def test_missing_dialog_support_is_logged(lab):
    await lab.call(RETRY, None)
    assert [e["event"] for e in lab.events] == ["refused"]


@BOTH
async def test_no_action_when_the_log_cannot_be_written(lab, tool):
    lab.log.mkdir(parents=True)
    assert "activity log" in await lab.call(tool)
    assert lab.dialogs == lab.sent == []


@BOTH
async def test_log_failure_after_approval_stops_the_action(lab, tool):
    def break_log():
        lab.log.unlink()
        lab.log.mkdir()
    assert "activity log" in await lab.call(tool, meanwhile=break_log)
    assert lab.sent == []


@BOTH
async def test_log_failure_after_the_action_still_reports_it(lab, tool, monkeypatch):
    path = "_retry" if tool is RETRY else "_roll_back"
    real = getattr(lab, path)
    def act_then_break(request):
        lab.log.unlink()
        lab.log.mkdir()
        return real(request)
    lab.source = live_source(seen=lab.requests, routes={
        "GET /api/v1/executions": lab._list, "POST /api/v1/executions/101/retry": act_then_break,
        "POST /api/v1/applications/app1/rollback": act_then_break})
    text = await lab.call(tool)
    assert ("102" if tool is RETRY else "d4") in text and "activity log" in text


@BOTH
async def test_replay_actions_are_labelled_simulated(lab, tool, tmp_path):
    await save_snapshot(lab.source, tmp_path / "s.json", datetime(2026, 12, 20, tzinfo=timezone.utc), {})
    text = await lab.call(tool, source=ReplaySource(tmp_path / "s.json"))
    assert "imulat" in text and "imulat" in lab.dialogs[0]
    assert lab.sent == [] and all(e["simulated"] for e in lab.events)
