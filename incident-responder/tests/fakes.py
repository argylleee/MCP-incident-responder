"""A pretend n8n and Coolify that answer over httpx, so tests use the real client code."""

import json
from pathlib import Path

import httpx

from incident_mcp.sources import LiveSource

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def live_source(n8n_status=200, n8n_key="n8n-key", coolify_status=200, coolify_token="coolify-token",
                routes=None, seen=None):
    """routes maps "METHOD path" to a JSON body, or to a function of the request."""
    answers = {
        "GET /api/v1/executions": {"data": [fixture("run.json")], "nextCursor": None},
        "GET /api/v1/executions/101": fixture("run.json"),
        "GET /api/v1/applications": [
            {"uuid": "app1", "name": "orders-api", "fqdn": "http://Orders-API.lab.test:80,https://shop.test/x"},
            {"uuid": "app2", "name": "worker", "fqdn": None},
        ],
        "GET /api/v1/deployments/applications/app1": fixture("deploys.json"),
        "GET /api/v1/deployments/applications/app2": {"count": 0, "deployments": []},
        "GET /api/v1/applications/app1/logs": {
            "logs": "2026-12-25T10:04:30.123456789Z started\n2026-12-25T10:05:00Z password=hunter2\n"
        },
        "GET /api/v1/applications/app2/logs": lambda _: httpx.Response(
            400, json={"message": "Application is not running."}),
        "GET /api/v1/applications/app1/rollback-images": {
            "current": "f314d8e",
            "images": [{"tag": "f314d8e", "is_current": True}, {"tag": "25c308a", "is_current": False}],
        },
        "GET /api/v1/applications/app2/rollback-images": {"current": None, "images": []},
    } | (routes or {})

    def answer(request):
        if seen is not None:
            seen.append(request)
        status = n8n_status if request.url.host == "n8n.test" else coolify_status
        if status != 200:
            return httpx.Response(status, json={"message": f"bad key {n8n_key} {coolify_token}"})
        body = answers[f"{request.method} {request.url.path}"]
        return body(request) if callable(body) else httpx.Response(200, json=body)

    return LiveSource("http://n8n.test", n8n_key, "http://coolify.test/", coolify_token,
                      transport=httpx.MockTransport(answer))
