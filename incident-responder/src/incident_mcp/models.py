"""What the server knows about n8n runs and Coolify deployments. All times are UTC."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Step:
    name: str
    method: str  # empty when the step is not an HTTP request
    host: str | None


@dataclass(frozen=True)
class Run:
    id: str
    workflow_id: str
    workflow_name: str
    status: str
    started_at: datetime
    stopped_at: datetime | None
    retry_success_id: str | None
    failed_step: Step | None
    completed_steps: tuple[Step, ...]
    error: str
    http_status: int | None
    retry_of: str | None = None


@dataclass(frozen=True)
class App:
    uuid: str
    name: str
    hosts: tuple[str, ...]


@dataclass(frozen=True)
class Deployment:
    uuid: str
    app_uuid: str
    commit: str
    message: str
    status: str
    started_at: datetime
    finished_at: datetime
    restart_only: bool
    rollback: bool
    settings_changed: bool


@dataclass(frozen=True)
class LogLine:
    at: datetime
    text: str
