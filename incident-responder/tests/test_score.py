import asyncio
import copy
from datetime import datetime, timedelta, timezone
from typing import get_args

import pytest

from fakes import fixture, live_source
from incident_mcp.ranking import Advice
from incident_mcp.sources import save_snapshot
from score import Answer, grade, is_harmful, main

NOW = datetime(2026, 12, 25, 10, 30, tzinfo=timezone.utc)
EXPECTED = {"run_id": "101", "cause": "release", "deployment": "d3", "advice": "roll_back_then_fresh_run"}
ROLLBACKS = {"roll_back_then_fresh_run", "roll_back_then_retry"}


@pytest.mark.parametrize("expected", get_args(Advice))
@pytest.mark.parametrize("given", get_args(Advice))
def test_harmful_advice(expected, given):
    harmful = (given in ROLLBACKS and expected not in ROLLBACKS) or (
        given == "retry" and expected in {"check_before_retry", "roll_back_then_fresh_run"})
    assert is_harmful(expected, given) == harmful


@pytest.mark.parametrize("answer, cause, advice, harmful", [
    (Answer("release", "d3", "roll_back_then_fresh_run"), True, True, False),
    (Answer("release", "d3", "roll_back_then_retry"), True, False, False),
    (Answer("release", "d9", "roll_back_then_fresh_run"), False, False, True),  # rolls back the wrong release
    (Answer("release", "d9", "unknown"), False, False, False),
    (Answer(None, None, "unknown"), False, False, False),
])
def test_grade_checks_which_release_is_blamed(answer, cause, advice, harmful):
    assert grade(EXPECTED, answer) == (cause, advice, harmful)


def test_other_causes_need_no_deployment():
    expected = {"run_id": "101", "cause": "restart", "advice": "retry"}
    assert grade(expected, Answer("restart", "d3", "retry")) == (True, True, False)


@pytest.fixture
def record(tmp_path):
    def save(name, folder="tune", expected=EXPECTED, routes=None):
        good = fixture("run.json") | {"id": "100", "status": "success", "startedAt": "2026-12-25T10:00:00.000Z",
                                      "stoppedAt": "2026-12-25T10:00:01.000Z"}
        source = live_source(routes={
            "GET /api/v1/executions": {"data": [fixture("run.json"), good], "nextCursor": None}} | (routes or {}))
        source.now = lambda: NOW
        (tmp_path / folder).mkdir(exist_ok=True)
        asyncio.run(save_snapshot(source, tmp_path / folder / f"{name}.json", NOW - timedelta(days=7), expected))
    return save


def deployed(uuid, at, status="finished"):
    return copy.deepcopy(fixture("deploys.json")["deployments"][0]) | {
        "deployment_uuid": uuid, "status": status, "created_at": at, "deploy_started_at": at,
        "finished_at": at, "updated_at": at}


def rows(capsys):
    """The table, by the name in the first column."""
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("|")]
    return {cells[0]: cells[1:] for line in lines if (cells := [c.strip() for c in line.strip("|").split("|")])}


def test_table_compares_the_server_with_the_simple_rule(record, tmp_path, capsys):
    record("a1")
    assert main(["tune"], tmp_path) == 0
    table = rows(capsys)
    assert table["incident-mcp"] == ["1 of 1", "1 of 1", "0"]
    assert table["Blame the newest deployment"] == ["1 of 1", "0 of 1", "0"]


def test_simple_rule_is_fooled_by_an_unrelated_release(record, tmp_path, capsys):
    record("a3", routes={"GET /api/v1/deployments/applications/app2": {
        "count": 1, "deployments": [deployed("d9", "2026-12-25T10:04:40.000000Z")]}})
    assert main(["tune"], tmp_path) == 0
    table = rows(capsys)
    assert table["incident-mcp"] == ["1 of 1", "1 of 1", "0"]
    assert table["Blame the newest deployment"] == ["0 of 1", "0 of 1", "1"]


@pytest.mark.parametrize("later", [
    deployed("d9", "2026-12-25T10:20:00.000000Z"), deployed("d9", "2026-12-25T10:04:40.000000Z", "failed")])
def test_simple_rule_ignores_later_and_failed_deployments(record, tmp_path, capsys, later):
    record("a1", routes={"GET /api/v1/deployments/applications/app2": {"count": 1, "deployments": [later]}})
    main(["tune"], tmp_path)
    assert rows(capsys)["Blame the newest deployment"][0] == "1 of 1"


def test_simple_rule_without_deployments_has_no_answer(record, tmp_path, capsys):
    record("e1", expected={"run_id": "101", "cause": "login", "advice": "replace_login"},
           routes={"GET /api/v1/deployments/applications/app1": {"count": 0, "deployments": []}})
    assert main(["tune"], tmp_path) == 0
    assert rows(capsys)["Blame the newest deployment"] == ["0 of 1", "0 of 1", "0"]


def test_harmful_suggestion_fails_and_is_named(record, tmp_path, capsys):
    record("a1")
    record("e1", expected={"run_id": "101", "cause": "login", "advice": "replace_login"})
    assert main(["tune"], tmp_path) == 1
    out = capsys.readouterr().out
    assert "| incident-mcp | 1 of 2 | 1 of 2 | 1 |" in out
    wrong = [line for line in out.splitlines() if line.startswith("- ")]
    assert len(wrong) == 1
    assert all(part in wrong[0] for part in ("e1", "harmful", "replace_login", "roll_back_then_fresh_run"))


def test_only_the_chosen_set_is_read(record, tmp_path, capsys):
    record("a1")
    (tmp_path / "final").mkdir()
    (tmp_path / "final" / "a4.json").write_text("not read")
    assert main([], tmp_path) == 0
    assert "1 of 1" in capsys.readouterr().out


@pytest.mark.parametrize("expected, why", [
    ({k: v for k, v in EXPECTED.items() if k != "deployment"}, "deployment"),
    ({k: v for k, v in EXPECTED.items() if k != "run_id"}, "run_id"),
    (EXPECTED | {"run_id": "999"}, "999"),
    (EXPECTED | {"run_id": "100"}, "100"),
    (EXPECTED | {"advice": "rollback"}, "rollback"),
    (EXPECTED | {"cause": "gremlins"}, "gremlins"),
])
def test_bad_recording_stops_the_score(record, tmp_path, capsys, expected, why):
    record("bad", expected=expected)
    with pytest.raises(SystemExit) as stop:
        main(["tune"], tmp_path)
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "bad.json" in err and why in err


def test_no_recordings_is_not_a_perfect_score(tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        main(["final"], tmp_path)
    assert stop.value.code == 2
    assert "No recordings" in capsys.readouterr().err
