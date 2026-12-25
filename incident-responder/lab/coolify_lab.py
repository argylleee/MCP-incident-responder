"""Small helpers for lab scripts. They only talk to the Coolify on this PC."""

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = "http://localhost:8000/api/v1"
APP_HOST = "orders-api.lab.test"


def _lab_key():
    text = (Path(__file__).parent / ".env").read_text(encoding="utf-8-sig")
    return re.search(r"^COOLIFY_LAB_TOKEN=(\S+)", text, re.M)[1]


def api(method, path, body=None):
    request = urllib.request.Request(
        URL + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {_lab_key()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise SystemExit(f"{method} {path}: {error.code} {error.read().decode()[:500]}") from None


def wait_for(deployment_uuid, seconds=75):
    """Return the deployment's status, or its last status if time runs out."""
    end = time.time() + seconds
    while True:
        status = api("GET", f"/deployments/{deployment_uuid}")["status"]
        if status not in ("queued", "in_progress") or time.time() > end:
            return status
        time.sleep(3)


def live_version():
    """Ask the running app, through Coolify's proxy, which version it is."""
    request = urllib.request.Request("http://localhost/health", headers={"Host": APP_HOST})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)["version"]
    except (OSError, ValueError, KeyError) as error:
        return f"no answer ({error})"
