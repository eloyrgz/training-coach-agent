from datetime import date
import importlib.util
import sys
from threading import Event
from types import ModuleType, SimpleNamespace

import pytest
import requests

import note_search


MODEL = "sentence-transformers/all-MiniLM-L6-v2@" + "a" * 40


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=()):
        self.conn.calls.append((query, params))
        if "to_regclass" in query:
            self.rows = [{"name": "note_embeddings" if self.conn.installed else None}]
        elif "count(embedding)" in query:
            self.rows = [{"total": 3, "with_vector": 2}]
        elif "count(*) AS orphaned" in query:
            self.rows = [{"orphaned": 1}]
        elif "count(*) AS total" in query:
            self.rows = ([{"total": 4, "current": 1, "missing": 2, "stale": 1}]
                         if self.conn.installed else [{"total": 4}])
        elif "SELECT n.source, n.source_id, n.text" in query:
            self.rows = [
                {"source": source, "source_id": key, "text": text}
                for (source, key), text in self.conn.notes.items()
                if self.conn.index.get((source, key, params[0])) != text
            ][:params[1]]
        elif "INSERT INTO note_embeddings" in query:
            model, _vector, source, key, text = params
            index_key = (source, key, model)
            if self.conn.notes.get((source, key)) == text and self.conn.index.get(index_key) != text:
                self.conn.index[index_key] = text
                self.rowcount = 1
        else:
            self.rows = self.conn.results

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, installed=True):
        self.installed = installed
        self.calls = []
        self.results = []
        self.notes = {}
        self.index = {}
        self.commits = 0

    def cursor(self):
        return Cursor(self)

    def commit(self):
        self.commits += 1


def configure(monkeypatch):
    monkeypatch.setenv("NOTE_EMBEDDING_URL", "https://fedora.example.test/embed")
    monkeypatch.setenv("NOTE_EMBEDDING_MODEL", MODEL)


def test_text_fallback_escapes_literals_and_applies_filters(monkeypatch):
    monkeypatch.delenv("NOTE_EMBEDDING_URL", raising=False)
    conn = Connection()
    conn.results = [{"note_date": date(2026, 1, 2), "text": "test", "activity_id": "42"}]
    result = note_search.search(conn, r"  50%_x\y  ", "2026-01-01", "2026-01-31",
                                "activity_feedback", "42", 4)
    assert result["mode"] == "text"
    assert result["results"][0]["note_date"] == "2026-01-02"
    sql, params = conn.calls[-1]
    assert "ILIKE %s" in sql and "n.activity_id = %s" in sql
    assert params == (r"%50\%\_x\\y%", date(2026, 1, 1), date(2026, 1, 31),
                      "activity_feedback", "42", 4)
    assert "synonyms" in result["limitations"][-1]


@pytest.mark.parametrize("failure", [requests.Timeout("timeout"), ValueError("model mismatch")])
def test_service_failure_falls_back_without_waking(monkeypatch, failure):
    configure(monkeypatch)
    monkeypatch.setattr(note_search, "embed", lambda *_: (_ for _ in ()).throw(failure))
    result = note_search.search(Connection(), "rodilla")
    assert result["mode"] == "text"
    assert "unavailable or incompatible" in result["limitations"][0]


def test_semantic_requires_installed_index_and_matching_snapshot(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(note_search, "embed", lambda *_: [0.1] * 384)
    conn = Connection()
    result = note_search.search(conn, "dolor", activity_id="42")
    assert result["mode"] == "semantic"
    sql, params = conn.calls[-1]
    assert "e.source_text = n.text" in sql and "e.model_id = %s" in sql
    assert params[1:3] == (MODEL, "42")
    assert "pending and legacy" in result["limitations"][0]
    conn.installed = False
    assert note_search.search(conn, "dolor")["mode"] == "text"


def test_worker_idempotent_and_does_not_store_a_racing_edit(monkeypatch):
    conn = Connection()
    conn.notes = {("injury_logs", "1"): "old", ("activity_events", "a"): "feedback"}

    def encode(text, *_):
        if text == "old":
            conn.notes[("injury_logs", "1")] = "new"
        return [0.1] * 384

    monkeypatch.setattr(note_search, "embed", encode)
    assert note_search.process_pending(conn, "unused", MODEL) == {"selected": 2, "updated": 1}
    assert ("injury_logs", "1", MODEL) not in conn.index
    assert note_search.process_pending(conn, "unused", MODEL) == {"selected": 1, "updated": 1}
    assert note_search.process_pending(conn, "unused", MODEL) == {"selected": 0, "updated": 0}
    assert conn.index[("injury_logs", "1", MODEL)] == "new"


def test_service_checks_model_vector_and_timeouts(monkeypatch):
    configure(monkeypatch)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                               json=lambda: {"model": MODEL, "embedding": [0.1] * 384})

    monkeypatch.setattr(note_search.requests, "post", post)
    assert len(note_search.embed("test", *note_search._configured_service())) == 384
    assert calls[0][1]["timeout"] == (1.0, 3.0)
    assert calls[0][1]["allow_redirects"] is False
    monkeypatch.setattr(note_search.requests, "post", lambda *a, **k: SimpleNamespace(
        status_code=200, raise_for_status=lambda: None,
        json=lambda: {"model": "other", "embedding": [0.1] * 384}))
    with pytest.raises(ValueError, match="incompatible"):
        note_search.embed("test", "https://example.test", MODEL)


def test_unsafe_configuration_and_bad_filters_are_rejected(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setenv("NOTE_EMBEDDING_URL", "http://fedora.example.test/embed")
    with pytest.raises(ValueError, match="HTTPS"):
        note_search._configured_service()
    for kwargs in ({"limit": 0}, {"start_date": "2026-02-01", "end_date": "2026-01-01"}):
        with pytest.raises(ValueError):
            note_search.search(Connection(), "q", **kwargs)


def test_service_deadline_and_single_inflight_request(monkeypatch):
    entered, release = Event(), Event()

    def blocked(*_):
        entered.set()
        release.wait(5)
        return [0.1] * 384

    monkeypatch.setattr(note_search, "_request_embedding", blocked)
    monkeypatch.setattr(note_search, "_SERVICE_DEADLINE", 0.02)
    try:
        with pytest.raises(ValueError, match="deadline"):
            note_search.embed("test", "unused", MODEL)
        assert entered.is_set()
        with pytest.raises(ValueError, match="in progress"):
            note_search.embed("test", "unused", MODEL)
    finally:
        release.set()
        # Ensure the daemon has released the slot before the next test.
        assert note_search._SERVICE_SLOT.acquire(timeout=1)
        note_search._SERVICE_SLOT.release()


def test_audit_marks_legacy_vectors_unverified_and_counts_stale():
    result = note_search.audit(Connection(), MODEL)
    assert result == {
        "index_installed": True, "total": 4, "current": 1, "missing": 2, "stale": 1, "orphaned": 1,
        "legacy": {"total": 3, "with_vector": 2}, "legacy_provenance": "unknown",
    }
    result = note_search.audit(Connection(installed=False), MODEL)
    assert result["total"] == 4 and result["index_installed"] is False
    assert result["legacy_provenance"] == "unknown"


def test_mcp_search_delegates_and_closes_connection(monkeypatch):
    class FakeMCP:
        def __init__(self, _name):
            pass

        def tool(self):
            return lambda function: function

    calls = []

    class FakeMemory:
        def search_notes(self, *args):
            calls.append(args)
            return {"mode": "text", "results": [], "limitations": ["literal"]}

        def close(self):
            calls.append("closed")

    fastmcp = ModuleType("mcp.server.fastmcp")
    fastmcp.FastMCP = FakeMCP
    for name in ("mcp", "mcp.server"):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fastmcp)
    monkeypatch.setitem(sys.modules, "plan_tools", ModuleType("plan_tools"))
    monkeypatch.setitem(sys.modules, "coach_tools", SimpleNamespace(memory=object()))
    monkeypatch.setitem(sys.modules, "agent_memory", SimpleNamespace(SupabaseAgentMemory=FakeMemory))
    spec = importlib.util.spec_from_file_location("isolated_mcp", "mcp_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.search_notes("knee", activity_id="123")["mode"] == "text"
    assert calls == [("knee", None, None, None, "123", 10), "closed"]
