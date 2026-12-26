"""Reads n8n and Coolify over HTTP, or a snapshot recorded earlier.

LiveSource and ReplaySource have the same methods. Error messages and log lines pass through
clean() here, so nothing further in holds a raw one.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import TypeAdapter

from .clean import clean
from .models import App, Deployment, LogLine, Run, Step

NO_DETAILS = "no details saved"


class SourceError(ToolError):
    """n8n or Coolify could not answer. The message is safe to show, so MCP passes it to the user as it is."""


def host_of(url: object) -> str | None:
    """The host in a URL or n8n expression, or None when it is only known while the workflow runs."""
    if not isinstance(url, str):
        return None
    match = re.match(r"=?\s*(?:https?://)?(?:[^/?#@]*@)?([^/?#:]+)", url, re.I)
    host = match[1].strip().lower() if match else ""
    return host if re.fullmatch(r"[\w.-]+", host) else None


def parse_run(raw: dict) -> Run:
    workflow = raw.get("workflowData") or {}
    result = (raw.get("data") or {}).get("resultData") or {}
    nodes = {node["name"]: node for node in workflow.get("nodes") or []}
    steps = result.get("runData") or {}
    failed = raw["status"] in ("error", "crashed")
    failed_name = result.get("lastNodeExecuted") if failed else None
    order = sorted(steps, key=lambda n: (steps[n][0].get("startTime", 0), steps[n][0].get("executionIndex", 0)))
    error = result.get("error") or {}
    # n8n replaces some messages with friendlier ones and keeps the original in "messages".
    # A timeout becomes "the connection was aborted", so the original matters.
    texts = [error.get("message"), error.get("description"), *(error.get("messages") or [])]
    code = str(error.get("httpCode") or "")
    return Run(
        id=str(raw["id"]),
        workflow_id=str(raw["workflowId"]),
        workflow_name=workflow.get("name") or f"workflow {raw['workflowId']}",
        status=raw["status"],
        started_at=_time(raw["startedAt"]),
        stopped_at=_time(raw["stoppedAt"]) if raw.get("stoppedAt") else None,
        retry_success_id=raw.get("retrySuccessId"),
        failed_step=_step(failed_name, nodes) if failed_name else None,
        completed_steps=tuple(_step(name, nodes) for name in order if name != failed_name),
        error=clean(" | ".join(dict.fromkeys(str(t) for t in texts if t))) or (NO_DETAILS if failed else ""),
        http_status=int(code) if code.isdigit() else None,
        retry_of=str(raw["retryOf"]) if raw.get("retryOf") else None,
    )


def _step(name: str, nodes: dict[str, dict]) -> Step:
    node = nodes.get(name) or {}
    if not node.get("type", "").endswith(".httpRequest"):
        return Step(name, "", None)
    parameters = node.get("parameters") or {}
    # n8n leaves out settings that have their default value, and the default method is GET.
    return Step(name, parameters.get("method", "GET"), host_of(parameters.get("url")))


def _parse_deployments(app_uuid: str, newest_first: list[dict]) -> list[Deployment]:
    found = []
    last_hash = None
    for raw in reversed(newest_first):
        if raw.get("pull_request_id"):
            continue  # a preview, which never replaces the live app
        settings_hash = raw.get("configuration_hash")
        found.append(Deployment(
            uuid=raw["deployment_uuid"],
            app_uuid=app_uuid,
            commit=raw["commit"],
            message=clean(raw.get("commit_message") or "", 200),
            status=raw["status"],
            started_at=_time(raw.get("deploy_started_at") or raw["created_at"]),
            finished_at=_time(raw.get("finished_at") or raw["updated_at"]),
            restart_only=bool(raw.get("restart_only")),
            rollback=bool(raw.get("rollback")),
            settings_changed=bool(settings_hash and last_hash and settings_hash != last_hash),
        ))
        last_hash = settings_hash or last_hash
    return found[::-1]


def _time(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)


def _utc_text(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class _Service:
    """One HTTP API. Every failure becomes a SourceError that names the service, never the key."""

    def __init__(self, name: str, url: str, key_name: str, headers: dict, transport: httpx.AsyncBaseTransport | None):
        self.name = name
        self.key_name = key_name
        self.http = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/api/v1", headers=headers, timeout=30, transport=transport)

    async def send(self, method: str, *path: str, **options: Any) -> httpx.Response:
        try:
            return await self.http.request(method, "/".join(quote(part, safe="") for part in path), **options)
        except httpx.RequestError as error:
            raise SourceError(
                f"{self.name} did not answer ({type(error).__name__}). Check that it is running and its address is right."
            ) from error

    async def json(self, method: str, *path: str, **options: Any) -> Any:
        response = await self.send(method, *path, **options)
        self.check(response)
        with self.reading():
            return response.json()

    def check(self, response: httpx.Response) -> None:
        if response.is_success:
            return
        hint = {
            401: f"Check {self.key_name}.",
            403: f"The key in {self.key_name} lacks a permission this needs.",
            404: "It may have been deleted.",
        }.get(response.status_code, f"Check the {self.name} logs.")
        raise SourceError(f"{self.name} answered {response.status_code}. {hint}")

    @contextmanager
    def reading(self) -> Iterator[None]:
        try:
            yield
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as error:
            raise SourceError(f"{self.name} sent an answer this server does not understand.") from error


class LiveSource:
    simulated = False

    def __init__(self, n8n_url: str, n8n_key: str, coolify_url: str, coolify_token: str,
                 transport: httpx.AsyncBaseTransport | None = None):
        self._n8n = _Service("n8n", n8n_url, "N8N_API_KEY", {"X-N8N-API-KEY": n8n_key}, transport)
        self._coolify = _Service(
            "Coolify", coolify_url, "COOLIFY_TOKEN", {"Authorization": f"Bearer {coolify_token}"}, transport)

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    async def runs(self, since: datetime) -> list[Run]:
        # shortcut: reads the details of passing runs too; fetch only failed ones if this gets slow
        return await self._list_runs(since, includeData="true")

    async def newest_retry(self, run: Run) -> Run | None:
        # n8n lists running runs only when asked. They come first, so one that ends in between is not missed.
        found = [*await self._list_runs(run.started_at, workflowId=run.workflow_id, status="running"),
                 *await self._list_runs(run.started_at, workflowId=run.workflow_id)]
        return max((r for r in found if r.retry_of == run.id), key=lambda r: r.started_at, default=None)

    async def _list_runs(self, since: datetime, **filters: str) -> list[Run]:
        found: list[Run] = []
        params = {"startedAfter": _utc_text(since), "limit": "100"} | filters
        while True:
            page = await self._n8n.json("GET", "executions", params=params)
            with self._n8n.reading():
                found += [parse_run(raw) for raw in page["data"] if raw["startedAt"]]
                cursor = page["nextCursor"]
            if not cursor:
                return found
            params["cursor"] = cursor

    async def run(self, run_id: str) -> Run:
        raw = await self._n8n.json("GET", "executions", run_id, params={"includeData": "true"})
        with self._n8n.reading():
            return parse_run(raw)

    async def retry(self, run_id: str, key: str) -> tuple[str, str]:
        """Retry a run and return the new run's ID and status. n8n ignores a repeat that has the same key."""
        # n8n answers when the new run ends, which can take much longer than other requests.
        raw = await self._n8n.json("POST", "executions", run_id, "retry",
                                   json={"loadWorkflow": False}, headers={"Idempotency-Key": key}, timeout=300)
        with self._n8n.reading():
            return str(raw["id"]), str(raw.get("status") or "unknown")

    async def apps(self) -> list[App]:
        listed = await self._coolify.json("GET", "applications")
        with self._coolify.reading():
            return [
                App(raw["uuid"], raw["name"],
                    tuple(host for url in (raw["fqdn"] or "").split(",") if (host := host_of(url))))
                for raw in listed
            ]

    async def deployments(self, app_uuid: str) -> list[Deployment]:
        """The newest deployments first."""
        # shortcut: newest 100 only; read more pages if an app deploys over 100 times a week
        listed = await self._coolify.json("GET", "deployments", "applications", app_uuid, params={"take": "100"})
        with self._coolify.reading():
            return _parse_deployments(app_uuid, listed["deployments"])

    async def logs(self, app_uuid: str, since: datetime, until: datetime) -> list[LogLine]:
        """Lines from the container that runs now. Coolify drops a container's log when it replaces it."""
        response = await self._coolify.send("GET", "applications", app_uuid, "logs", params={
            "since": _utc_text(since), "until": _utc_text(until), "lines": "2000", "show_timestamps": "true"})
        if response.status_code == 400 and "not running" in response.text:
            return []
        self._coolify.check(response)
        lines = []
        with self._coolify.reading():
            for line in response.json()["logs"].splitlines():
                stamp, _, text = line.partition(" ")
                try:
                    lines.append(LogLine(_time(stamp), clean(text)))
                except ValueError:
                    continue  # not a log line, such as a notice from Docker
        return lines

    async def rollback_commits(self, app_uuid: str) -> list[str]:
        """Versions Coolify still keeps, without the one that runs now."""
        listed = await self._coolify.json("GET", "applications", app_uuid, "rollback-images")
        with self._coolify.reading():
            return [image["tag"] for image in listed["images"] if not image["is_current"]]

    async def roll_back(self, app_uuid: str, commit: str) -> str:
        """Start a rollback and return its deployment ID."""
        raw = await self._coolify.json("POST", "applications", app_uuid, "rollback", json={"commit": commit})
        with self._coolify.reading():
            deployment = raw.get("deployment_uuid")
        if not deployment:  # Coolify answers 200 without an ID when it skips the request
            raise SourceError("Coolify did not start the rollback. A deployment may already be waiting.")
        return deployment


@dataclass(frozen=True)
class _Snapshot:
    saved_at: datetime
    expected: dict[str, str]
    runs: list[Run]
    apps: list[App]
    deployments: dict[str, list[Deployment]]
    logs: dict[str, list[LogLine]]
    rollback_commits: dict[str, list[str]]


_snapshots = TypeAdapter(_Snapshot)


async def save_snapshot(source: "LiveSource | ReplaySource", path: Path, since: datetime, expected: dict) -> None:
    now = source.now()
    apps = await source.apps()
    snapshot = _Snapshot(
        saved_at=now,
        expected=expected,
        runs=[replace(run, error=clean(run.error)) for run in await source.runs(since)],
        apps=apps,
        deployments={app.uuid: await source.deployments(app.uuid) for app in apps},
        logs={app.uuid: [replace(line, text=clean(line.text)) for line in await source.logs(app.uuid, since, now)]
              for app in apps},
        rollback_commits={app.uuid: await source.rollback_commits(app.uuid) for app in apps},
    )
    path.write_bytes(_snapshots.dump_json(snapshot, indent=2))


class ReplaySource:
    """Answers from a snapshot. Retries and rollbacks change nothing."""

    simulated = True

    def __init__(self, path: Path):
        self._saved = _snapshots.validate_json(path.read_bytes())
        self.expected = self._saved.expected

    def now(self) -> datetime:
        return self._saved.saved_at  # so "the last 24 hours" means the hours before the recording

    async def runs(self, since: datetime) -> list[Run]:
        return [run for run in self._saved.runs if run.started_at > since]

    async def run(self, run_id: str) -> Run:
        for run in self._saved.runs:
            if run.id == run_id:
                return run
        raise SourceError(f"The recording has no run {run_id}.")

    async def newest_retry(self, run: Run) -> Run | None:
        return max((r for r in self._saved.runs if r.retry_of == run.id), key=lambda r: r.started_at, default=None)

    async def apps(self) -> list[App]:
        return self._saved.apps

    async def deployments(self, app_uuid: str) -> list[Deployment]:
        return self._saved.deployments.get(app_uuid, [])

    async def logs(self, app_uuid: str, since: datetime, until: datetime) -> list[LogLine]:
        return [line for line in self._saved.logs.get(app_uuid, []) if since <= line.at <= until]

    async def rollback_commits(self, app_uuid: str) -> list[str]:
        return self._saved.rollback_commits.get(app_uuid, [])

    async def retry(self, run_id: str, key: str) -> tuple[str, str]:
        return f"simulated-{run_id}", "simulated"

    async def roll_back(self, app_uuid: str, commit: str) -> str:
        return f"simulated-{commit}"
