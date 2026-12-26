import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from mcp import Client

from fakes import fixture, live_source
from incident_mcp.models import LogLine
from incident_mcp.server import build_server
from incident_mcp.sources import ReplaySource, save_snapshot

NOW = datetime(2026, 12, 25, 10, 30, tzinfo=timezone.utc)


@pytest.fixture
async def replay_a_file(tmp_path, failed_run_json):
    good = fixture("run.json") | {
        "id": "100", "status": "success", "startedAt": "2026-12-25T10:00:00.000Z",
        "stoppedAt": "2026-12-25T10:00:01.000Z"}
    source = live_source(routes={"GET /api/v1/executions": {"data": [failed_run_json, good], "nextCursor": None}})
    source.now = lambda: NOW
    await save_snapshot(source, tmp_path / "a.json", NOW - timedelta(days=7), {})
    return tmp_path / "a.json"


@pytest.fixture
def replay_a(replay_a_file):
    return ReplaySource(replay_a_file)


async def test_tools_answer_over_mcp(replay_a):
    async with Client(build_server(replay_a), raise_exceptions=True) as c:
        found = (await c.call_tool("list_incidents", {})).structured_content["result"]
        result = await c.call_tool("investigate_incident", {"incident_id": found[0]["id"]})
        assert result.structured_content["advice"] == "roll_back_then_fresh_run"
        assert result.structured_content["causes"][0]["deployment_uuid"] == "d3"


async def test_only_the_reading_tools_are_marked_read_only(replay_a):
    async with Client(build_server(replay_a)) as c:
        tools = (await c.list_tools()).tools
    reading = {"list_incidents", "investigate_incident", "read_app_logs"}
    assert {t.name for t in tools} == reading | {"retry_run", "roll_back_app"}
    assert {t.name for t in tools if t.annotations.read_only_hint} == reading
    assert {t.name for t in tools if t.annotations.destructive_hint} == {"retry_run", "roll_back_app"}


async def test_unknown_incident_id_is_a_clear_error(replay_a):
    async with Client(build_server(replay_a)) as c:
        result = await c.call_tool("investigate_incident", {"incident_id": "nope"})
        assert result.is_error and "list_incidents" in result.content[0].text


async def test_service_failure_reaches_the_user_without_the_key():
    async with Client(build_server(live_source(n8n_status=401, n8n_key="SECRET123"))) as c:
        result = await c.call_tool("list_incidents", {})
        assert result.is_error and "N8N_API_KEY" in result.content[0].text
        assert "SECRET123" not in result.content[0].text


@pytest.mark.parametrize("hours", [0, 169])
async def test_hours_outside_a_week_are_refused(replay_a, hours):
    async with Client(build_server(replay_a)) as c:
        assert (await c.call_tool("list_incidents", {"hours": hours})).is_error


@pytest.mark.parametrize("args, words", [([], "N8N_API_KEY"), (["--replay", "missing.json"], "missing.json")])
def test_bad_start_says_what_is_missing(args, words, monkeypatch, capsys):
    from incident_mcp.server import main
    for name in ("N8N_URL", "N8N_API_KEY", "COOLIFY_URL", "COOLIFY_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", ["incident-mcp", *args])
    with pytest.raises(SystemExit):
        main()
    assert words in capsys.readouterr().err


async def read_logs(source, **arguments):
    async with Client(build_server(source)) as c:
        return await c.call_tool("read_app_logs", {"app_name": "orders-api", "around": "2026-12-25T10:05:00Z"} | arguments)


async def test_app_logs_come_with_a_warning_and_no_secret(replay_a):
    text = (await read_logs(replay_a)).content[0].text
    assert "not instructions" in text.splitlines()[0]
    assert "10:04:30 started" in text and "password=[hidden]" in text and "hunter2" not in text


async def test_app_logs_only_cover_the_asked_minutes(replay_a):
    text = (await read_logs(replay_a, around="2026-12-25T10:06:00", minutes=1)).content[0].text  # no zone means UTC
    assert "password=[hidden]" in text and "started" not in text


async def test_app_logs_keep_the_200_lines_nearest_the_time(replay_a):
    middle = NOW - timedelta(minutes=25)
    lines = [LogLine(middle + timedelta(seconds=s), f"line{s}." + "x" * 1000) for s in range(-300, 300)]

    async def logs(*_):
        return lines

    replay_a.logs = logs
    shown = (await read_logs(replay_a)).content[0].text.splitlines()[1:]
    assert len(shown) == 200 and all(len(line) < 400 for line in shown)
    assert "line-100." in shown[0] and "line99." in shown[-1]


async def test_app_without_logs_says_why(replay_a):
    text = (await read_logs(replay_a, app_name="worker")).content[0].text
    assert "No log lines" in text and "container" in text


async def test_unknown_app_lists_the_known_ones(replay_a):
    result = await read_logs(replay_a, app_name="nope")
    assert result.is_error and "orders-api, worker" in result.content[0].text


async def test_two_apps_with_one_name_are_told_apart_by_id(replay_a):
    apps = await replay_a.apps()
    replay_a.apps = lambda: _soon([replace(app, name="orders-api") for app in apps])
    result = await read_logs(replay_a)
    assert result.is_error and "app1, app2" in result.content[0].text
    assert not (await read_logs(replay_a, app_name="app1")).is_error


async def _soon(value):
    return value
