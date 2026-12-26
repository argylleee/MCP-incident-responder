from datetime import datetime, timedelta, timezone

import pytest

from incident_mcp.models import App, Deployment, LogLine, Run, Step
from incident_mcp.ranking import app_for_host, error_kind, group_incidents, rank

START = datetime(2026, 12, 25, 10, tzinfo=timezone.utc)
SHOP = App("app1", "orders-api", ("orders-api.lab.test",))
OTHER = App("app2", "stock-api", ("stock.lab.test",))
FETCH = Step("Get new orders", "GET", "orders-api.lab.test")
STOCK = Step("Check stock", "GET", "stock.lab.test")
SEND = Step("Send email", "POST", "mailer")


def at(minute):
    return START + timedelta(minutes=minute)


def passed(minute, workflow="wf1"):
    return Run(f"p{minute}", workflow, "Confirm orders", "success", at(minute), at(minute), None, None,
               (FETCH, SEND), "", None)


def failed(minute, step=SEND, before=(FETCH,), status=422, error="field 'to' is required", workflow="wf1"):
    return Run(f"f{minute}", workflow, "Confirm orders", "error", at(minute), at(minute), None, step,
               before, error, status)


def release(minute, app=SHOP, **changes):
    values = dict(uuid=f"d{minute}", app_uuid=app.uuid, commit="f314d8e", message="tidy order fields",
                  status="finished", started_at=at(minute - 1), finished_at=at(minute), restart_only=False,
                  rollback=False, settings_changed=False) | changes
    return Deployment(**values)


def diagnose(runs, deployments, logs=None):
    return rank(group_incidents(runs)[0], runs, [SHOP, OTHER], deployments, logs or {})


# Kinds of error and grouping

@pytest.mark.parametrize("status, error, kind", [
    (400, "", "rejected_data"), (422, "", "rejected_data"), (401, "", "refused_login"), (403, "", "refused_login"),
    (504, "", "timeout"), (502, "", "no_connection"), (503, "", "no_connection"), (500, "", "server_error"),
    (404, "", "other"), (None, "connection was aborted | timeout of 10000ms exceeded", "timeout"),
    (None, "The service refused the connection", "no_connection"), (None, "read ECONNRESET", "no_connection"),
    (None, "no details saved", "other"), (500, "upstream timeout", "server_error"),
])
def test_error_kind(status, error, kind):
    assert error_kind(failed(5, status=status, error=error)) == kind


def test_incidents_group_by_workflow_step_and_kind():
    runs = [failed(5), failed(6, error="other words"), failed(7, step=FETCH), failed(8, workflow="wf2"), passed(9)]
    newest, fetch, send = group_incidents(runs)
    assert (send.run_ids, send.first_at, send.last_at, send.error) == (("f5", "f6"), at(5), at(6), "other words")
    assert fetch.step == "Get new orders" and newest.run_ids == ("f8",)
    assert len({newest.id, fetch.id, send.id}) == 3 and len(send.id) == 10


def test_incident_id_stays_the_same_when_it_happens_again():
    assert group_incidents([failed(5)])[0].id == group_incidents([failed(5), failed(9)])[0].id


def test_app_matches_any_of_its_domains():
    assert app_for_host("orders-api.lab.test", [App("1", "orders", ("shop.test", "orders-api.lab.test"))])
    assert app_for_host("mailer", [SHOP]) is None and app_for_host(None, [SHOP]) is None


# Blaming a release

def test_renamed_field_blames_release_and_wants_fresh_run():
    d = diagnose([passed(0), failed(5)], [release(4)])
    assert [(c.kind, c.strength, c.deployment_uuid) for c in d.causes] == [("release", "strong", "d4")]
    assert d.advice == "roll_back_then_fresh_run"
    assert "saved" in d.note  # explains why a retry would fail again
    assert any("tidy order fields" in e for e in d.causes[0].evidence_for)


def test_failing_app_itself_can_be_retried_after_rollback():
    d = diagnose([passed(0), failed(5, step=FETCH, before=(), status=500)], [release(4)])
    assert d.causes[0].strength == "strong" and d.advice == "roll_back_then_retry"


def test_two_releases_in_window_are_both_only_possible():
    d = diagnose([passed(0), failed(5)], [release(4), release(2)])
    assert [c.strength for c in d.causes] == ["possible", "possible"]
    assert [c.deployment_uuid for c in d.causes] == ["d4", "d2"]
    assert d.advice == "unknown"


def test_later_pass_makes_release_only_possible():
    d = diagnose([passed(0), failed(5), passed(6)], [release(4)])
    assert d.causes[0].strength == "possible" and d.advice == "unknown"
    assert any("passed" in e for e in d.causes[0].evidence_against)


@pytest.mark.parametrize("status, error", [(401, ""), (None, "timeout of 10000ms exceeded")])
def test_outside_service_login_or_timeout_makes_release_weak(status, error):
    d = diagnose([passed(0), failed(5, status=status, error=error)], [release(4)])
    assert d.causes[0].strength == "weak" and d.advice == "unknown"


def test_outside_service_error_after_release_is_only_possible():
    d = diagnose([passed(0), failed(5, status=500)], [release(4)])
    assert d.causes[0].strength == "possible" and d.advice == "unknown"


@pytest.mark.parametrize("deployment", [
    release(4, restart_only=True), release(4, status="failed"), release(4, app=OTHER), release(-1), release(6),
])
def test_deployments_that_cannot_explain_it_are_left_out(deployment):
    d = diagnose([passed(0), failed(5)], [deployment])
    assert (d.causes, d.advice) == ([], "unknown") and "No release" in d.note


def test_runs_of_other_workflows_do_not_move_the_window():
    runs = [passed(0), passed(4.5, workflow="wf2"), failed(5), passed(6, workflow="wf2")]
    assert diagnose(runs, [release(4)]).causes[0].strength == "strong"


def test_same_failure_again_blames_the_newer_release():
    d = diagnose([passed(0), failed(5), passed(10), failed(15), failed(16)], [release(4), release(14)])
    assert [(c.deployment_uuid, c.strength) for c in d.causes] == [("d14", "strong")]


def test_failure_that_comes_and_goes_still_shows_the_release():
    d = diagnose([passed(0), failed(5), passed(10), failed(15)], [release(4)])
    assert [(c.deployment_uuid, c.strength) for c in d.causes] == [("d4", "possible")]


def test_no_earlier_pass_means_no_release_is_blamed():
    d = diagnose([failed(5)], [release(4)])
    assert (d.causes, d.advice) == ([], "unknown") and "passing run" in d.note


def test_missing_details_are_explained():
    d = diagnose([passed(0), failed(5, step=None, before=(), status=None, error="no details saved")], [release(4)])
    assert (d.causes, d.advice) == ([], "unknown") and "details" in d.note


def test_app_log_is_evidence_but_never_changes_the_strength():
    runs, deployments = [passed(0), failed(5)], [release(4), release(2, app=OTHER)]
    runs[1] = failed(5, before=(FETCH, STOCK))
    logs = {"app1": [LogLine(at(1), "OldError: before"), LogLine(at(4), "started"),
                     LogLine(at(5), "KeyError: 'ORDERS_KEY'")]}
    quiet, loud = diagnose(runs, deployments), diagnose(runs, deployments, logs)
    assert [c.strength for c in loud.causes] == [c.strength for c in quiet.causes] == ["possible", "possible"]
    assert any("ORDERS_KEY" in e for e in loud.causes[0].evidence_for)
    assert not any("OldError" in e for e in loud.causes[0].evidence_for)


@pytest.mark.parametrize("changed, words", [(True, "Settings also changed"), (False, "No settings change")])
def test_evidence_says_whether_settings_changed(changed, words):
    d = diagnose([passed(0), failed(5)], [release(4, settings_changed=changed)])
    assert any(words in e for e in d.causes[0].evidence_for)
