import importlib.util
import sys
import types
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest


@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setitem(sys.modules, "dotenv", types.SimpleNamespace(load_dotenv=lambda **kwargs: None))
    spec = importlib.util.spec_from_file_location("intervals_webhook_test", Path(__file__).with_name("intervals_webhook.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("redirect", [None, "https://example.test:8443/oauth/callback"])
def test_oauth_uses_same_redirect_for_authorization_and_exchange(webhook, monkeypatch, redirect):
    monkeypatch.setenv("INTERVALS_OAUTH_CLIENT_ID", "client")
    monkeypatch.setenv("INTERVALS_OAUTH_CLIENT_SECRET", "test-secret")
    if redirect is None:
        monkeypatch.delenv("INTERVALS_OAUTH_REDIRECT_URI", raising=False)
    else:
        monkeypatch.setenv("INTERVALS_OAUTH_REDIRECT_URI", redirect)
    expected = redirect or webhook._OAUTH_REDIRECT_URI
    sent = {}

    def post(url, **kwargs):
        sent.update(kwargs["data"])
        return types.SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})

    monkeypatch.setattr(webhook.requests, "post", post)
    location = webhook.start_oauth_authorization().headers["location"]
    webhook._exchange_oauth_code("code")

    assert parse_qs(urlparse(location).query)["redirect_uri"] == [expected]
    assert sent["redirect_uri"] == expected


@pytest.mark.parametrize(("scope", "status"), [
    ("ACTIVITY:READ", 200), ("ACTIVITY:WRITE", 200), ("PROFILE:READ", 403),
])
def test_oauth_requires_activity_scope(webhook, monkeypatch, scope, status):
    monkeypatch.setattr(webhook, "_consume_oauth_state", lambda state: True)
    monkeypatch.setattr(webhook, "_exchange_oauth_code", lambda code: {
        "scope": scope, "athlete": {"id": "athlete"},
    })
    assert webhook.finish_oauth_authorization(code="code", state="state", error=None).status_code == status
