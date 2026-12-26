"""Groups failed runs and ranks what caused them. Fixed rules: the same evidence gives the same answer."""

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from .models import App, Deployment, LogLine, Run
from .sources import NO_DETAILS

ErrorKind = Literal["rejected_data", "server_error", "timeout", "no_connection", "refused_login", "other"]
Strength = Literal["strong", "possible", "weak"]
Advice = Literal["roll_back_then_fresh_run", "roll_back_then_retry", "retry",
                 "replace_login", "check_before_retry", "unknown"]


@dataclass(frozen=True)
class Incident:
    id: str
    workflow_name: str
    step: str
    kind: ErrorKind
    error: str
    run_ids: tuple[str, ...]
    first_at: datetime
    last_at: datetime


@dataclass(frozen=True)
class Cause:
    kind: Literal["release", "restart", "login", "slow_reply"]
    strength: Strength
    title: str
    deployment_uuid: str | None
    evidence_for: list[str]
    evidence_against: list[str]


@dataclass(frozen=True)
class Diagnosis:
    incident: Incident
    causes: list[Cause]
    advice: Advice
    note: str


def error_kind(run: Run) -> ErrorKind:
    status = run.http_status
    if status in (400, 422):
        return "rejected_data"
    if status in (401, 403):
        return "refused_login"
    if status == 504:
        return "timeout"
    if status in (502, 503):
        return "no_connection"
    if status is not None:
        return "server_error" if 500 <= status <= 599 else "other"
    if re.search(r"time(d )?out", run.error, re.I):
        return "timeout"
    if re.search(r"refused|reset", run.error, re.I):
        return "no_connection"
    return "other"


def group_incidents(runs: list[Run]) -> list[Incident]:
    """One incident per workflow, failed step and kind of error. The newest comes first."""
    groups: dict[tuple[str, str, ErrorKind], list[Run]] = {}
    for run in sorted(runs, key=lambda r: r.started_at):
        if run.status in ("error", "crashed"):
            step = run.failed_step.name if run.failed_step else ""
            groups.setdefault((run.workflow_id, step, error_kind(run)), []).append(run)
    incidents = [
        Incident(
            id=hashlib.sha256("\0".join(key).encode()).hexdigest()[:10],
            workflow_name=failed[-1].workflow_name,
            step=key[1],
            kind=key[2],
            error=failed[-1].error,
            run_ids=tuple(run.id for run in failed),
            first_at=failed[0].started_at,
            last_at=failed[-1].started_at,
        )
        for key, failed in groups.items()
    ]
    return sorted(incidents, key=lambda i: i.last_at, reverse=True)


def app_for_host(host: str | None, apps: list[App]) -> App | None:
    return next((app for app in apps if host in app.hosts), None)


def called_apps(run: Run, apps: list[App]) -> dict[str, App]:
    """The Coolify apps that the failed step or an earlier step called, by uuid."""
    steps = [*run.completed_steps, *([run.failed_step] if run.failed_step else [])]
    return {app.uuid: app for step in steps if (app := app_for_host(step.host, apps))}


def rank(incident: Incident, runs: list[Run], apps: list[App], deployments: list[Deployment],
         logs: dict[str, list[LogLine]]) -> Diagnosis:
    """logs holds the lines of each app, by app uuid."""
    ids = set(incident.run_ids)
    workflow_id = next(run.workflow_id for run in runs if run.id in ids)
    history = sorted((run for run in runs if run.workflow_id == workflow_id), key=lambda r: r.started_at)

    direct = _restart(incident, history, apps, deployments) or _outside_service(incident, history, apps)
    releases, release_advice, note = _releases(incident, history, apps, deployments, logs)
    causes = sorted([*([direct] if direct else []), *releases],
                    key=lambda c: ("strong", "possible", "weak").index(c.strength))
    if not causes or causes[0].strength != "strong":
        return Diagnosis(incident, causes, "unknown", note)
    if causes[0].kind == "restart":
        return Diagnosis(incident, causes, "retry", "The app was being replaced for a moment, and later runs passed.")
    if causes[0].kind == "login":
        return Diagnosis(incident, causes, "replace_login",
                         "Replace the key or token that this step uses. A rollback would not change it.")
    if causes[0].kind == "slow_reply":
        return Diagnosis(incident, causes, "check_before_retry",
                         "The step may already have done its work, so a retry could do it twice. Check the service first.")
    return Diagnosis(incident, causes, release_advice, note)


def _restart(incident: Incident, history: list[Run], apps: list[App], deployments: list[Deployment]) -> Cause | None:
    """The app the step called was being replaced, and the next run passed without any further deployment."""
    if incident.kind in ("rejected_data", "refused_login"):
        return None  # the app answered, so it was up
    ids = set(incident.run_ids)
    newest = max(i for i, run in enumerate(history) if run.id in ids)
    next_pass = next((run for run in history[newest:] if run.status == "success"), None)
    streak = []
    for run in reversed(history[: newest + 1]):
        if run.status == "success":
            break
        if run.id in ids:
            streak.append(run)
    app = app_for_host(streak[0].failed_step.host, apps) if streak[0].failed_step else None
    if not next_pass or not app:
        return None
    own = [d for d in deployments if d.app_uuid == app.uuid]
    for d in own:
        overlaps = all(d.started_at <= (run.stopped_at or run.started_at)
                       and run.started_at <= d.finished_at + timedelta(seconds=60) for run in streak)
        replaced = any(d.finished_at < other.finished_at <= next_pass.started_at for other in own)
        if overlaps and not replaced:
            return Cause("restart", "strong", f"{app.name} was being replaced at {_clock(d.finished_at)}", d.uuid, [
                f"The failure at {_clock(streak[0].started_at)} was within a minute of the deployment.",
                f"The workflow passed again at {_clock(next_pass.started_at)} with no further deployment.",
            ], [])
    return None


def _outside_service(incident: Incident, history: list[Run], apps: list[App]) -> Cause | None:
    """The step called a service that Coolify does not run, and the service refused it or answered too late."""
    ids = set(incident.run_ids)
    step = next(run for run in reversed(history) if run.id in ids).failed_step
    if not step or app_for_host(step.host, apps):
        return None
    strength: Strength = "strong" if step.host else "possible"
    against = [] if step.host else ["The address is only known while the workflow runs, so it may be a Coolify app."]
    where = step.host or "an unknown address"
    if incident.kind == "refused_login":
        return Cause("login", strength, f"{where} refused the login", None,
                     [f'"{step.name}" calls {where}, which refused its key or token.'], against)
    if incident.kind == "timeout" and step.method != "GET":
        return Cause("slow_reply", strength, f"{where} replied too late", None,
                     [f'"{step.name}" sent a request to {where} and stopped waiting for the reply.'], against)
    return None


def _releases(incident: Incident, history: list[Run], apps: list[App], deployments: list[Deployment],
              logs: dict[str, list[LogLine]]) -> tuple[list[Cause], Advice, str]:
    """Releases between a passing run and the failure, with the advice and note to use if one is to blame."""
    ids = set(incident.run_ids)

    # The same failure can come back days later, so each pass followed by this failure is its own window.
    windows: list[tuple[Run, Run]] = []
    last_pass = None
    for run in history:
        if run.status == "success":
            last_pass = run
        elif run.id in ids and last_pass and (not windows or windows[-1][0] is not last_pass):
            windows.append((last_pass, run))

    for last_pass, first_failure in reversed(windows):
        called = called_apps(first_failure, apps)
        releases = [
            d for d in deployments
            if d.app_uuid in called and d.status == "finished" and not d.restart_only
            and last_pass.started_at <= d.finished_at <= (first_failure.stopped_at or first_failure.started_at)
        ]
        if releases:
            break
    else:
        if incident.error == NO_DETAILS:
            note = "n8n saved no details for these runs, so the apps they called are unknown."
        elif not windows:
            note = "No passing run was found before the failure, so there is no window in which to look for a release."
        else:
            note = ("No release of an app this workflow is known to call finished between "
                    "the last passing run and the first failure.")
        return [], "unknown", note

    passed_since = any(r.status == "success" and r.started_at > first_failure.started_at for r in history)
    failing_app = app_for_host(first_failure.failed_step.host, apps) if first_failure.failed_step else None
    earlier_hosts = {step.host for step in first_failure.completed_steps}

    causes = []
    for release in sorted(releases, key=lambda d: d.finished_at, reverse=True):
        app = called[release.app_uuid]
        fails_here = failing_app is app
        gave_data = not earlier_hosts.isdisjoint(app.hosts)
        evidence_for = [
            f"The last pass was at {_clock(last_pass.started_at)}, the release finished at "
            f"{_clock(release.finished_at)}, and the first failure was at {_clock(first_failure.started_at)}.",
            f'Commit {release.commit} "{release.message}". '
            + ("Settings also changed." if release.settings_changed else "No settings change was found."),
            f"The failed step calls {app.name}." if fails_here else f"An earlier step got its data from {app.name}.",
        ]
        # Coolify drops the old container's log at a release, so there is nothing to show that an error is new.
        # That is why a log line is quoted here and never changes the strength.
        logged = next((line.text[:200] for line in logs.get(app.uuid, [])
                       if line.at >= release.started_at and re.search(r"(error|exception|fatal)\b", line.text, re.I)), None)
        if logged:
            evidence_for.append(f"{app.name} logged after the release: {logged}")

        evidence_against = []
        if len(releases) > 1:
            evidence_against.append(f"{len(releases)} releases finished in the same window.")
        if passed_since:
            evidence_against.append("The workflow passed again after the first failure.")
        if not fails_here:
            evidence_against.append(f"The step that failed does not call {app.name}.")

        strength: Strength = "possible"
        if failing_app is None and incident.kind in ("refused_login", "timeout"):
            strength = "weak"
        elif len(releases) == 1 and not passed_since and (fails_here or (gave_data and incident.kind == "rejected_data")):
            strength = "strong"
        causes.append(Cause("release", strength, f"Release of {app.name} at {_clock(release.finished_at)}",
                            release.uuid, evidence_for, evidence_against))

    if causes[0].strength != "strong":
        return causes, "unknown", "The evidence does not single out one cause."
    if incident.kind == "rejected_data" and gave_data:
        return causes, "roll_back_then_fresh_run", (
            "A retry reuses the data saved by the earlier steps, so it would fail again even after a rollback. "
            "Start a fresh run instead.")
    note = "A retry before the rollback would meet the same release."
    if logged:
        note += f' {app.name} logged: "{logged}"'
    return causes, "roll_back_then_retry", note


def _clock(at: datetime) -> str:
    return f"{at:%Y-%m-%d %H:%M:%S} UTC"
