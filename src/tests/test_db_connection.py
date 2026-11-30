"""Shared warehouse connection. databricks.sql.connect is mocked."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

FRONT = Path(__file__).resolve().parents[1] / "frontend"
sys.path.insert(0, str(FRONT))

from lib import db  # noqa: E402

TOKEN = "dapi-test-only"


class _Cursor:
    def __init__(self, rows, fail_execute=None):
        self._rows = rows
        self._fail_execute = fail_execute
        self.description = [("n",)]

    def execute(self, sql_text, params=None):
        if self._fail_execute is not None:
            raise self._fail_execute

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _Conn:
    def __init__(self, rows=((1,),), fail_cursor=None, fail_execute=None):
        self.rows = rows
        self.fail_cursor = fail_cursor
        self.fail_execute = fail_execute
        self.committed = False
        self.closed = False

    def cursor(self):
        if self.fail_cursor is not None:
            raise self.fail_cursor
        return _Cursor(self.rows, self.fail_execute)

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True
        self.closed_while_locked = db._CONN_LOCK.locked()


@pytest.fixture
def warehouse(monkeypatch, tmp_path):
    from streamlit import config as st_config

    previous = list(st_config.get_option("secrets.files"))
    missing = tmp_path / "missing-secrets.toml"
    st_config.set_option("secrets.files", [str(missing)])
    db.st.secrets._reset()
    monkeypatch.setattr(db, "ROOT", tmp_path)
    for key in (
        "DATABRICKS_HOST",
        "DATABRICKS_SERVER_HOSTNAME",
        "DATABRICKS_HTTP_PATH",
        "DATABRICKS_TOKEN",
        "UC_CATALOG",
        "DB_TIMING",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABRICKS_HOST", "warehouse.example")
    monkeypatch.setenv("DATABRICKS_HTTP_PATH", "/sql/1.0/warehouses/abc")
    monkeypatch.setenv("DATABRICKS_TOKEN", TOKEN)
    made: list[_Conn] = []
    factories: list = []

    def install(factory):
        factories.clear()
        factories.append(factory)

        def _connect(**kwargs):
            conn = factories[0]()
            made.append(conn)
            assert kwargs["server_hostname"]
            assert kwargs["http_path"]
            assert kwargs["access_token"]
            return conn

        monkeypatch.setattr("databricks.sql.connect", _connect)

    db.get_connection.clear()
    db.query.clear()
    db.query_recent.clear()
    install(lambda: _Conn())
    try:
        yield made, install
    finally:
        db.get_connection.clear()
        db.query.clear()
        db.query_recent.clear()
        reset = getattr(db.st.secrets, "_reset", None)
        if reset is not None:
            reset()
        st_config.set_option("secrets.files", previous)


def _log_text(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records if record.name == "olist.db")


def test_repeated_reads_open_one_connection(warehouse):
    made, _install = warehouse
    first = db.query_uncached("-- operator: kpi\nSELECT 1", ())
    second = db.query_uncached("-- operator: kpi\nSELECT 2", ())
    assert len(made) == 1
    assert list(first["n"]) == [1]
    assert list(second["n"]) == [1]
    assert made[0].closed is False


def test_token_is_not_part_of_the_connection_key(warehouse, monkeypatch):
    made, _install = warehouse
    db.query_uncached("SELECT 1", ())
    monkeypatch.setenv("DATABRICKS_TOKEN", "dapi-rotated")
    db.query_uncached("SELECT 2", ())
    assert len(made) == 1
    monkeypatch.setenv("DATABRICKS_HOST", "other.example")
    db.query_uncached("SELECT 3", ())
    assert len(made) == 2
    assert made[0].closed is True
    assert made[1].closed is False


def test_dead_connection_reconnects_once(warehouse):
    from databricks.sql.exc import RequestError

    made, install = warehouse
    state = {"n": 0}

    def factory():
        state["n"] += 1
        if state["n"] == 1:
            return _Conn(fail_cursor=RequestError("session is closed"))
        return _Conn(rows=((7,),))

    install(factory)
    frame = db.query_uncached("SELECT 1", ())
    assert list(frame["n"]) == [7]
    assert len(made) == 2
    assert made[0].closed is True


class _LockProbe:
    def __init__(self, inner):
        self._inner = inner
        self.acquires = 0
        self.releases = 0

    def __enter__(self):
        self._inner.acquire()
        self.acquires += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.releases += 1
        self._inner.release()
        return False

    def locked(self):
        return self._inner.locked()


def test_execute_stage_timeout_is_not_retried(warehouse):
    from databricks.sql.exc import RequestError

    made, install = warehouse
    install(lambda: _Conn(fail_execute=TimeoutError("timed out")))
    with pytest.raises(TimeoutError):
        db.query_uncached("SELECT 1", ())
    assert len(made) == 1

    db.get_connection.clear()
    made.clear()
    install(lambda: _Conn(fail_execute=RequestError("operation timed out")))
    with pytest.raises(RequestError):
        db.query_uncached("SELECT 1", ())
    assert len(made) == 1

    db.get_connection.clear()
    made.clear()
    install(lambda: _Conn(fail_execute=RequestError("http 500 from gateway")))
    with pytest.raises(RequestError):
        db.query_uncached("SELECT 1", ())
    assert len(made) == 1


def test_session_invalid_retries_once_while_lock_is_held(warehouse, monkeypatch):
    from databricks.sql.exc import RequestError

    made, install = warehouse
    state = {"n": 0}

    def factory():
        state["n"] += 1
        if state["n"] == 1:
            return _Conn(fail_execute=RequestError("invalid session handle"))
        return _Conn(rows=((4,),))

    install(factory)
    probe = _LockProbe(db._CONN_LOCK)
    monkeypatch.setattr(db, "_CONN_LOCK", probe)
    frame = db.query_uncached("SELECT 1", ())
    assert list(frame["n"]) == [4]
    assert len(made) == 2
    assert made[0].closed is True
    assert made[0].closed_while_locked is True
    assert probe.acquires == 1
    assert probe.releases == 1


def test_key_change_closes_old_connection(warehouse, monkeypatch, caplog):
    made, _install = warehouse
    monkeypatch.setenv("DB_TIMING", "1")
    db.query_uncached("SELECT 1", ())
    monkeypatch.setenv("UC_CATALOG", "other_catalog")
    with caplog.at_level(logging.INFO, logger="olist.db"):
        db.query_uncached("SELECT 2", ())
    assert len(made) == 2
    assert made[0].closed is True
    assert made[1].closed is False
    text = _log_text(caplog)
    assert "db closed previous connection" in text
    assert TOKEN not in text


def test_sql_error_is_not_retried(warehouse):
    from databricks.sql.exc import ServerOperationError

    made, install = warehouse
    install(lambda: _Conn(fail_execute=ServerOperationError("PARSE_SYNTAX_ERROR near SELECT")))
    with pytest.raises(ServerOperationError):
        db.query_uncached("SELECT broken", ())
    assert len(made) == 1


def test_execute_rejects_non_insert_and_commits(warehouse):
    made, _install = warehouse
    with pytest.raises(ValueError):
        db.execute("SELECT 1", ())
    with pytest.raises(ValueError):
        db.execute("INSERT INTO olist_catalog.gold.fact_order (order_id) VALUES (?)", ("a",))
    assert made == []
    db.execute(
        "INSERT INTO olist_catalog.dss.decision_log (decision_id) VALUES (?)",
        ("d1",),
    )
    assert len(made) == 1
    assert made[0].committed is True


def test_execute_retries_only_before_the_statement(warehouse):
    from databricks.sql.exc import RequestError

    made, install = warehouse
    state = {"n": 0}

    def factory():
        state["n"] += 1
        if state["n"] == 1:
            return _Conn(fail_cursor=RequestError("session is closed"))
        return _Conn()

    install(factory)
    db.execute("INSERT INTO dss.decision_log (decision_id) VALUES (?)", ("d1",))
    assert len(made) == 2
    assert made[1].committed is True

    db.get_connection.clear()
    made.clear()
    install(lambda: _Conn(fail_execute=RequestError("timed out")))
    with pytest.raises(RequestError):
        db.execute("INSERT INTO dss.decision_log (decision_id) VALUES (?)", ("d2",))
    assert len(made) == 1
    assert made[0].committed is False


def test_timing_log_redacts_token_and_records_cache_hit(warehouse, monkeypatch, caplog):
    monkeypatch.setenv("DB_TIMING", "1")
    with caplog.at_level(logging.INFO, logger="olist.db"):
        db.query(f"-- note {TOKEN}\nSELECT 1", ())
        db.query(f"-- note {TOKEN}\nSELECT 1", ())
    text = _log_text(caplog)
    assert TOKEN not in text
    assert "[token]" in text
    assert "cache=miss" in text
    assert "cache=hit" in text
    assert "connect_ms=" in text


def test_sql_error_log_does_not_include_token(warehouse, monkeypatch, caplog):
    from databricks.sql.exc import ServerOperationError

    _made, install = warehouse
    monkeypatch.setenv("DB_TIMING", "1")
    install(lambda: _Conn(fail_execute=ServerOperationError(f"permission denied {TOKEN}")))
    with caplog.at_level(logging.INFO, logger="olist.db"):
        with pytest.raises(ServerOperationError):
            db.query_uncached("SELECT 1", ())
    assert TOKEN not in _log_text(caplog)


def test_refresh_button_does_not_reset_the_connection():
    import inspect

    source = inspect.getsource(db.refresh_button)
    assert "cache_data.clear" in source
    assert "_reset_connection" not in source
    assert callable(db.query_recent.clear)
