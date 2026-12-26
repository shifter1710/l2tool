"""Run the local RTP analyzer and store one report per confirmed case call."""

import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from core import case_call_history, incident_store

MAX_INPUT = 1024 * 1024
MAX_REPORT = 512 * 1024
_SLOTS = threading.BoundedSemaphore(2)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS case_rtp_reports (
    case_id TEXT NOT NULL REFERENCES diagnostic_cases(id) ON DELETE CASCADE,
    import_id INTEGER NOT NULL REFERENCES case_call_imports(id) ON DELETE CASCADE,
    call_index INTEGER NOT NULL CHECK(call_index >= 0),
    recorded_at TEXT NOT NULL,
    report TEXT NOT NULL,
    PRIMARY KEY (case_id, import_id, call_index)
)
"""


class NotAvailable(ValueError):
    """The configured analyzer could not be used."""


class InvalidInput(ValueError):
    """The supplied JSON could not be analyzed."""


class CallChanged(ValueError):
    """The selected call changed after the input had been accepted."""


def analyzer_root():
    value = os.getenv("L2TOOL_RTP_ROOT")
    if not value:
        return None
    root = Path(value)
    package = root / "rtp_analyzer"
    if root.is_absolute() and all((package / name).is_file() for name in (
        "__init__.py", "analyzer.py", "parser.py", "formatter.py",
    )):
        return root
    return None


def analyze(raw):
    root = analyzer_root()
    if root is None or not _SLOTS.acquire(blocking=False):
        raise NotAvailable
    try:
        try:
            worker = Path(__file__).with_name("rtp_worker.py")
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(worker), str(root)],
                input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NotAvailable from exc
        if result.returncode == 2:
            raise InvalidInput
        if result.returncode or not 0 < len(result.stdout) <= MAX_REPORT:
            raise NotAvailable
        return result.stdout.decode("utf-8")
    finally:
        _SLOTS.release()


def read_report(path, case_id, import_id, index):
    with incident_store._connect(path) as conn:
        call = case_call_history.read_call_from(conn, case_id, import_id, index)
        if (
            not case_call_history.rtp_eligible(call)
            or "case_rtp_reports" not in incident_store._tables(conn)
        ):
            return None
        row = conn.execute(
            """SELECT report FROM case_rtp_reports
            WHERE case_id=? AND import_id=? AND call_index=?""", (case_id, import_id, index),
        ).fetchone()
        return row[0] if row else None


def save_report(path, case_id, import_id, index, expected_call, report):
    with incident_store._connect(path, write=True) as conn:
        call = case_call_history.read_call_from(conn, case_id, import_id, index)
        if not case_call_history.rtp_eligible(call) or call != expected_call:
            raise CallChanged
        conn.execute(_SCHEMA)
        conn.execute(
            """INSERT INTO case_rtp_reports(case_id,import_id,call_index,recorded_at,report)
            VALUES(?,?,?,?,?)
            ON CONFLICT(case_id,import_id,call_index) DO UPDATE
            SET recorded_at=excluded.recorded_at, report=excluded.report""",
            (case_id, import_id, index, datetime.now(timezone.utc).isoformat(), report),
        )
