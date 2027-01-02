"""Test-only notification isolation; never imported by application entry points."""

import importlib.util
import os
import socket
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import dotenv
import httpx
import psycopg2
from psycopg2.extensions import parse_dsn

import activity_notifications
from test_activity_notification_delivery import FakeBot


def validate_test_environment(environ=None, *, postgres=False):
    """Require explicit opt-in and reject live connection settings before any I/O."""
    environ = os.environ if environ is None else environ
    if environ.get("TRAINING_COACH_NOTIFICATION_TEST_MODE") != "1":
        raise ValueError("Notification test mode must be explicitly enabled.")
    prefixes = ("SUPABASE_", "INTERVALS_", "TELEGRAM_", "RESEND_", "COACH_", "TRAINING_COACH_")
    for name, value in environ.items():
        if (
            value and name.startswith(prefixes)
            and name.endswith(("_URL", "_URI", "_DSN"))
            and name != "TRAINING_COACH_NOTIFICATION_TEST_DSN"
        ):
            host = urlsplit(value).hostname
            if not host or not host.endswith(".invalid"):
                raise ValueError(f"Live connection setting is forbidden in test mode: {name}")
    dsn = environ.get("TRAINING_COACH_NOTIFICATION_TEST_DSN")
    if not dsn:
        if postgres:
            raise ValueError("An isolated PostgreSQL test DSN is required.")
        return None
    try:
        parsed = parse_dsn(dsn)
    except psycopg2.Error:
        raise ValueError("Invalid isolated PostgreSQL test DSN.") from None
    allowed = {"host", "hostaddr", "port", "dbname", "user", "password", "sslmode", "connect_timeout"}
    if (
        environ.get("TRAINING_COACH_NOTIFICATION_TEST_CONFIRMED") != "1"
        or parsed.keys() - allowed
        or parsed.get("host") not in {"127.0.0.1", "::1", "localhost"}
        or parsed.get("hostaddr") not in {None, "127.0.0.1", "::1"}
        or parsed.get("dbname") != "training_coach_notification_test"
    ):
        raise ValueError("A confirmed disposable loopback notification database is required.")
    return dsn


class NotificationHarness:
    def __init__(self, memory, webhook):
        self.memory = memory
        self.webhook = webhook
        self.bot = FakeBot()
        self.email_requests = []
        self.fail_email = False
        self.worker = activity_notifications.ActivityNotificationWorker(
            memory, bot=self.bot, chat_id=123,
            email_config={
                "api_key": "synthetic-key",
                "sender": "coach@example.invalid",
                "recipient": "test@example.invalid",
            },
        )

    def email(self, request):
        assert str(request.url) == "https://api.resend.com/emails"
        self.email_requests.append(request)
        if self.fail_email:
            return httpx.Response(503, json={"error": "synthetic failure"})
        return httpx.Response(200, json={"id": "synthetic-provider-id"})

    def execute(self, query, params=()):
        with self.memory._cursor() as cur:
            cur.execute(query, params)
            rows = [dict(row) for row in cur.fetchall()] if cur.description else []
        self.memory.conn.commit()
        return rows

    def ingest(self, client, *activity_ids, secret="synthetic-secret"):
        return client.post("/webhooks/intervals/activity", json={
            "secret": secret,
            "events": [
                {"athlete_id": "synthetic-athlete", "type": "ACTIVITY_ANALYZED",
                 "activity": {"id": activity_id}}
                for activity_id in activity_ids
            ],
        })


@contextmanager
def isolated_notifications(monkeypatch, memory, connect):
    """Use only the supplied owned ledger, in-process ASGI and fake providers."""
    validate_test_environment()
    with monkeypatch.context() as patch:
        def deny_network(*args, **kwargs):
            raise AssertionError("Network access is forbidden in notification tests.")

        patch.setattr(socket.socket, "connect", deny_network)
        patch.setattr(socket.socket, "connect_ex", deny_network)
        patch.setattr(socket.socket, "sendto", deny_network)
        patch.setattr(socket, "getaddrinfo", deny_network)
        patch.setattr(dotenv, "load_dotenv", lambda **kwargs: None)
        for name in list(os.environ):
            if name.startswith(("SUPABASE_", "INTERVALS_", "TELEGRAM_", "RESEND_", "WEEKLY_RECAP_")):
                patch.delenv(name)
        fake_dsn = "postgresql://notification.invalid/isolated"
        patch.setenv("SUPABASE_DB_URI", fake_dsn)
        patch.setenv("INTERVALS_WEBHOOK_ATHLETE_ID", "synthetic-athlete")
        patch.setenv("INTERVALS_WEBHOOK_SECRET", "synthetic-secret")

        def owned_connect(dsn, **kwargs):
            if dsn != fake_dsn or kwargs != {"connect_timeout": 10}:
                raise AssertionError("Only the harness-owned webhook ledger is permitted.")
            return connect()

        patch.setattr(psycopg2, "connect", owned_connect)
        spec = importlib.util.spec_from_file_location(
            "isolated_notification_webhook", Path(__file__).with_name("intervals_webhook.py")
        )
        webhook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(webhook)
        harness = NotificationHarness(memory, webhook)
        original_client = httpx.AsyncClient
        patch.setattr(
            activity_notifications.httpx, "AsyncClient",
            lambda **kwargs: original_client(transport=httpx.MockTransport(harness.email), **kwargs),
        )
        yield harness
