import time

import pytest

from incident_mcp.clean import clean


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abc123xyz", "password=hunter2", "postgres://u:hunter2@db/x", "api_key: abc123xyz",
    '{"password": "hunter2"}', "'token': 'abc123xyz more'", "GET /x?token=abc123xyz&page=2",
    "X-N8N-API-KEY: abc123xyz", "authorization: Basic abc123xyz", "sent Bearer abc123xyz",
    "Cookie: session=abc123xyz", "redis://:hunter2@cache:6379", "MAILER_TOKEN=abc123xyz",
    "-----BEGIN RSA PRIVATE KEY-----\nabc123xyz\n-----END RSA PRIVATE KEY-----",
])
def test_clean_hides_secrets(text):
    assert "hunter2" not in clean(text) and "abc123xyz" not in clean(text)


@pytest.mark.parametrize("secret", [
    "12|" + "a1B2" * 12, "eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl", "ghp_" + "a1B2" * 9, "sk-" + "a1B2" * 9,
])
def test_clean_hides_bare_keys(secret):
    assert secret not in clean(f"using {secret} now")


@pytest.mark.parametrize("text", [
    "KeyError: 'ORDERS_KEY'", "timeout of 10000ms exceeded", "field 'to' is required",
    '{"error": "token expired"}', "GET http://orders-api.lab.test/orders?status=new 500",
])
def test_clean_keeps_ordinary_errors(text):
    assert clean(text) == text


def test_clean_keeps_what_surrounds_a_secret():
    assert clean("GET /x?token=abc&page=2 to postgres://u:p@db/x") == (
        "GET /x?token=[hidden]&page=2 to postgres://[hidden]@db/x")


def test_clean_limits_length():
    assert len(clean("x" * 5000)) == 2000
    assert len(clean("x" * 50, limit=10)) == 10


def test_clean_hides_a_secret_that_the_limit_would_cut():
    assert "abc" not in clean("Bearer abc123xyz", limit=10)


@pytest.mark.parametrize("text", ["password=hunter2 Bearer abc postgres://u:p@db", "token=abc" * 900])
def test_clean_twice_changes_nothing_more(text):
    assert clean(clean(text)) == clean(text)


@pytest.mark.parametrize("piece", ["token", "-eyJ", "://", "a", "-----BEGIN PRIVATE KEY-----"])
def test_clean_is_quick_on_hostile_lines(piece):
    started = time.perf_counter()
    clean(piece * (30_000 // len(piece)))
    assert time.perf_counter() - started < 1
