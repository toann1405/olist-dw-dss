"""SQL Warehouse connection for the Streamlit app."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parents[3]
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Within one source, the server-hostname name wins when both are set.
HOST_KEYS = ("DATABRICKS_SERVER_HOSTNAME", "DATABRICKS_HOST")
MISSING_LABELS = {
    "host": "DATABRICKS_HOST hoặc DATABRICKS_SERVER_HOSTNAME",
    "http_path": "DATABRICKS_HTTP_PATH",
    "token": "DATABRICKS_TOKEN",
}
logger = logging.getLogger("olist.db")
# databricks.sql threadsafety is 1: threads may share the module, not a connection.
_CONN_LOCK = threading.Lock()
_tls = threading.local()
_TRUTHY = {"1", "true", "yes", "on"}
# Substrings only. Timeouts and the words "warehouse" / "socket" are not session death.
_SESSION_INVALID_HINTS = (
    "invalid sessionhandle",
    "invalid session handle",
    "session is closed",
    "session closed",
    "session expired",
    "connection reset",
    "broken pipe",
)
_active_connection: dict[str, object] = {"key": None, "conn": None}


def load_dotenv(path: Path) -> dict[str, str]:
    """Read KEY=VALUE lines. Returns {} when the file is absent.

    Called only for an existing `.env`. The file is optional. This parser
    does not write `os.environ`, so a variable already in the environment
    stays ahead of the file.
    """
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, value = text.split("=", 1)
        values[key.strip()] = _clean(value)
    return values


def _clean(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip().strip('"').strip("'").strip()


def normalize_host(value: str) -> str:
    """Drop a leading https:// or http:// and any trailing slashes."""
    text = value.strip()
    lowered = text.lower()
    for prefix in ("https://", "http://"):
        if lowered.startswith(prefix):
            text = text[len(prefix) :]
            break
    return text.strip().strip("/")


def _read_secrets() -> dict[str, str]:
    """Read top-level Streamlit secrets. Missing secrets.toml is not an error."""
    try:
        raw = dict(st.secrets)
    except Exception:
        return {}
    found: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(value, Mapping):
            continue
        text = _clean(value)
        if text:
            found[str(key)] = text
    return found


def _pick(names: tuple[str, ...], *sources: Mapping[str, str]) -> str:
    """First non-empty value. Source order is the priority order."""
    for source in sources:
        for name in names:
            text = _clean(source.get(name, ""))
            if text:
                return text
    return ""


def settings() -> dict[str, str]:
    """Resolve warehouse settings.

    Priority for each variable: ``st.secrets``, then ``os.environ``, then
    `.env` when that file exists. The token stays in this dict only.
    """
    env_path = ROOT / ".env"
    file_values = load_dotenv(env_path) if env_path.is_file() else {}
    sources = (_read_secrets(), os.environ, file_values)
    host = normalize_host(_pick(HOST_KEYS, *sources))
    http_path = _pick(("DATABRICKS_HTTP_PATH",), *sources)
    token = _pick(("DATABRICKS_TOKEN",), *sources)
    catalog = _pick(("UC_CATALOG",), *sources) or "olist_catalog"
    gold = _pick(("GOLD_SCHEMA",), *sources) or "gold"
    dss = _pick(("DSS_SCHEMA",), *sources) or "dss"
    for name, value in (("UC_CATALOG", catalog), ("GOLD_SCHEMA", gold), ("DSS_SCHEMA", dss)):
        if not NAME_RE.match(value):
            raise RuntimeError(f"Invalid {name}")
    return {
        "host": host,
        "http_path": http_path,
        "token": token,
        "catalog": catalog,
        "gold": gold,
        "dss": dss,
    }


def missing_connection(cfg: Mapping[str, str]) -> list[str]:
    """Names of connection variables that are still empty. Values are not included."""
    return [MISSING_LABELS[name] for name in ("host", "http_path", "token") if not _clean(cfg.get(name, ""))]


def marker() -> str:
    """Bind values with `?`.

    The installed connector reports a pyformat paramstyle, then rejects
    unnamed `%s` markers unless inline params are enabled. `?` is the
    form that connector accepts.
    """
    try:
        import databricks.sql  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Missing package databricks-sql-connector") from exc
    return "?"


def _connect(cfg: dict[str, str]):
    missing = missing_connection(cfg)
    if missing:
        raise RuntimeError("Thiếu cấu hình kết nối: " + ", ".join(missing))
    from databricks import sql as dbsql

    return dbsql.connect(
        server_hostname=cfg["host"],
        http_path=cfg["http_path"],
        access_token=cfg["token"],
    )


def _timing_enabled() -> bool:
    """True only when DB_TIMING is a truthy flag. Off when unset."""
    env_path = ROOT / ".env"
    file_values = load_dotenv(env_path) if env_path.is_file() else {}
    raw = _pick(("DB_TIMING",), _read_secrets(), os.environ, file_values).lower()
    return raw in _TRUTHY


def _ensure_timing_logger() -> None:
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def _redact_text(text: str) -> str:
    try:
        token = settings().get("token", "")
    except Exception:
        token = ""
    if token and token in text:
        return text.replace(token, "[token]")
    return text


def _query_name(sql_text: str) -> str:
    """First `--` comment, otherwise the first SQL line. Callers do not pass a file name."""
    for line in sql_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("--"):
            name = stripped.lstrip("-").strip()
            if name:
                return _redact_text(name[:120])
    for line in sql_text.splitlines():
        stripped = line.strip()
        if stripped:
            return _redact_text(stripped[:120])
    return "sql"


def _log_timing(
    sql_text: str,
    *,
    cache: str,
    connect_ms: float | None,
    execute_ms: float | None,
    fetch_ms: float | None,
    rows: int | None,
) -> None:
    if not _timing_enabled():
        return
    _ensure_timing_logger()

    def _ms(value: float | None) -> str:
        if value is None:
            return "-"
        return str(int(round(value)))

    logger.info(
        "db timing name=%s cache=%s connect_ms=%s execute_ms=%s fetch_ms=%s rows=%s",
        _query_name(sql_text),
        cache,
        _ms(connect_ms),
        _ms(execute_ms),
        _ms(fetch_ms),
        "-" if rows is None else rows,
    )


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text


def _is_session_invalid(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in _SESSION_INVALID_HINTS)


def _can_retry(exc: BaseException, stage: str, *, allow_after_execute: bool) -> bool:
    """Retry a failure before the statement, or a dead-session message on a read.

    A timeout during execute or fetch is raised again. INSERT never retries
    after ``cursor.execute`` has started. ``RequestError`` and
    ``OperationalError`` are not retried just because of their type.
    """
    before_execute = stage in {"connect", "cursor"}
    if not before_execute and not allow_after_execute:
        return False
    if not before_execute and _is_timeout(exc):
        return False
    if before_execute:
        return True
    return _is_session_invalid(exc)


def _close_connection(conn) -> None:
    """Close one connection. Log only when DB_TIMING is on, and never log the error text."""
    try:
        conn.close()
    except Exception as exc:
        if _timing_enabled():
            _ensure_timing_logger()
            logger.warning("db close failed type=%s", type(exc).__name__)
        return
    if _timing_enabled():
        _ensure_timing_logger()
        logger.info("db closed previous connection")


def _forget_active() -> None:
    _active_connection["key"] = None
    _active_connection["conn"] = None


@st.cache_resource(show_spinner=False)
def _cached_connection(host: str, http_path: str, catalog: str):
    """Open one session. The token is read here and is not a cache argument."""
    cfg = settings()
    cfg = {**cfg, "host": host, "http_path": http_path, "catalog": catalog}
    return _connect(cfg)


def get_connection(host: str, http_path: str, catalog: str):
    """Return the shared connection for this host, HTTP path, and catalog.

    A different key closes the connection that was active before opening the
    new one. ``catalog`` is not sent to ``connect``; it only separates sessions.
    """
    key = (host, http_path, catalog)
    previous_key = _active_connection["key"]
    previous = _active_connection["conn"]
    if previous is not None and previous_key != key:
        _close_connection(previous)
        _forget_active()
        _cached_connection.clear()
    conn = _cached_connection(host, http_path, catalog)
    _active_connection["key"] = key
    _active_connection["conn"] = conn
    return conn


def _clear_connection_cache() -> None:
    _forget_active()
    _cached_connection.clear()


get_connection.clear = _clear_connection_cache  # type: ignore[attr-defined]


def _reset_connection(conn=None) -> None:
    """Drop the cached session. Used only by the reconnect path, under the lock."""
    if conn is not None:
        _close_connection(conn)
    _clear_connection_cache()


def _borrow() -> tuple[object, float]:
    cfg = settings()
    started = time.perf_counter()
    conn = get_connection(cfg["host"], cfg["http_path"], cfg["catalog"])
    elapsed_ms = (time.perf_counter() - started) * 1000
    return conn, elapsed_ms


def _run_locked(work: Callable, *, allow_after_execute: bool):
    """Run `work(conn, stage)` under the lock. One dead-session retry stays inside it."""
    with _CONN_LOCK:
        for attempt in (1, 2):
            stage = {"name": "connect"}
            conn = None
            try:
                conn, connect_ms = _borrow()
                stage["name"] = "cursor"
                return work(conn, stage), connect_ms
            except Exception as exc:
                if attempt == 1 and _can_retry(
                    exc, stage["name"], allow_after_execute=allow_after_execute
                ):
                    logger.warning(
                        "db reconnect type=%s stage=%s",
                        type(exc).__name__,
                        stage["name"],
                    )
                    _reset_connection(conn)
                    continue
                raise
    raise RuntimeError("db retry ended without a result")


def _frame(cursor) -> pd.DataFrame:
    rows = cursor.fetchall()
    columns = [str(item[0]).lower() for item in cursor.description] if cursor.description else []
    return pd.DataFrame(rows, columns=columns)


def _read(conn, stage: dict[str, str], sql_text: str, params: tuple, timing: dict[str, float]) -> pd.DataFrame:
    stage["name"] = "cursor"
    with conn.cursor() as cursor:
        stage["name"] = "execute"
        started = time.perf_counter()
        if params:
            cursor.execute(sql_text, params)
        else:
            cursor.execute(sql_text)
        timing["execute_ms"] = (time.perf_counter() - started) * 1000
        stage["name"] = "fetch"
        started = time.perf_counter()
        frame = _frame(cursor)
        timing["fetch_ms"] = (time.perf_counter() - started) * 1000
    return frame


def query_uncached(sql_text: str, params: tuple = ()) -> pd.DataFrame:
    """Run one read statement and skip the result cache. Used before an insert."""
    _tls.served = getattr(_tls, "pending", None)
    timing: dict[str, float] = {}

    def work(conn, stage):
        return _read(conn, stage, sql_text, params, timing)

    frame, connect_ms = _run_locked(work, allow_after_execute=True)
    _log_timing(
        sql_text,
        cache="miss",
        connect_ms=connect_ms,
        execute_ms=timing.get("execute_ms"),
        fetch_ms=timing.get("fetch_ms"),
        rows=len(frame),
    )
    return frame


def _cached_call(cached, sql_text: str, params: tuple) -> pd.DataFrame:
    token = object()
    _tls.pending = token
    frame = cached(sql_text, params)
    if getattr(_tls, "served", None) is not token:
        _log_timing(
            sql_text,
            cache="hit",
            connect_ms=0,
            execute_ms=0,
            fetch_ms=0,
            rows=len(frame),
        )
    return frame


@st.cache_data(ttl=60, show_spinner=False)
def _query_recent_cached(sql_text: str, params: tuple = ()) -> pd.DataFrame:
    return query_uncached(sql_text, params)


@st.cache_data(ttl=600, show_spinner=False)
def _query_cached(sql_text: str, params: tuple = ()) -> pd.DataFrame:
    return query_uncached(sql_text, params)


def query_recent(sql_text: str, params: tuple = ()) -> pd.DataFrame:
    """Short cache for the decision list. Clear this after a successful insert."""
    return _cached_call(_query_recent_cached, sql_text, params)


def query(sql_text: str, params: tuple = ()) -> pd.DataFrame:
    """Run one read statement. Results stay cached for 600 seconds."""
    return _cached_call(_query_cached, sql_text, params)


query_recent.clear = _query_recent_cached.clear  # type: ignore[attr-defined]
query.clear = _query_cached.clear  # type: ignore[attr-defined]


def _statement(sql_text: str) -> str:
    lines = []
    for line in sql_text.strip().splitlines():
        if line.strip().startswith("--"):
            continue
        lines.append(line)
    text = "\n".join(lines).strip()
    if text.endswith(";"):
        text = text[:-1].strip()
    return text


def execute(sql_text: str, params: tuple) -> None:
    """Insert one decision_log row. This function is not cached."""
    text = _statement(sql_text)
    lowered = text.lower()
    if ";" in lowered:
        raise ValueError("Only INSERT into decision_log is allowed.")
    if not lowered.startswith("insert into"):
        raise ValueError("Only INSERT into decision_log is allowed.")
    head = lowered.split("(", 1)[0].strip()
    if not head.endswith("decision_log"):
        raise ValueError("Only INSERT into decision_log is allowed.")
    timing: dict[str, float] = {}

    def work(conn, stage):
        stage["name"] = "cursor"
        with conn.cursor() as cursor:
            stage["name"] = "execute"
            started = time.perf_counter()
            cursor.execute(text, params)
            timing["execute_ms"] = (time.perf_counter() - started) * 1000
        stage["name"] = "commit"
        conn.commit()
        return None

    _unused, connect_ms = _run_locked(work, allow_after_execute=False)
    _log_timing(
        text,
        cache="miss",
        connect_ms=connect_ms,
        execute_ms=timing.get("execute_ms"),
        fetch_ms=0,
        rows=None,
    )


def redact(exc: Exception) -> str:
    text = str(exc)
    try:
        token = settings().get("token", "")
    except Exception:
        token = ""
    if token and token in text:
        text = text.replace(token, "[token]")
    return text


def show_warehouse_error(exc: Exception) -> None:
    st.error("Chưa nối được SQL Warehouse (S2).")
    st.write(redact(exc))
    st.markdown(
        """
Hai phương án:

1. Đặt `DATABRICKS_HOST` (hoặc `DATABRICKS_SERVER_HOSTNAME`), `DATABRICKS_HTTP_PATH` và `DATABRICKS_TOKEN` trong `st.secrets`, biến môi trường, hoặc file `.env` nếu có. Bật warehouse, rồi bấm **Làm mới**.
2. Dừng tại đây và ghi PROGRESS_LOG. App không đọc CSV.
        """
    )


def refresh_button(page: str) -> None:
    if st.button("Làm mới", key=f"refresh_{page}", width="stretch"):
        st.cache_data.clear()
        st.rerun()
