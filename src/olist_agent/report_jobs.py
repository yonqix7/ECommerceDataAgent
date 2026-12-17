"""Persist report requests and task status in the configured SQLite jobs database."""

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from time import time
from typing import Literal
from uuid import uuid4

from olist_agent.report_spec import ReportSpec, ReportStage, ReportVersions, get_report_template
from olist_agent.snapshots import load_current_snapshot


ActiveOrFinalStatus = Literal["running", "succeeded", "failed"]
ReportJobStatus = Literal["queued", ActiveOrFinalStatus]


class IdempotencyConflict(ValueError):
    """The key is already bound to different report parameters."""

    code = "idempotency_conflict"

    def __init__(self) -> None:
        super().__init__("此幂等键已用于不同的报告请求。请为新请求使用新的幂等键。")


@dataclass(frozen=True)
class ReportJob:
    report_id: str
    request: ReportSpec
    versions: ReportVersions
    status: ReportJobStatus
    stage: ReportStage | None
    error_code: str | None
    error_message: str | None
    artifact_path: Path | None
    attempt_count: int = 0


@dataclass(frozen=True)
class ReportLease:
    job: ReportJob
    token: str
    checkpoint: bytes | None


class ReportLeaseLost(RuntimeError):
    """The attempt no longer holds the report's active lease."""


_CREATE_JOBS = """
CREATE TABLE IF NOT EXISTS report_jobs (
    report_id TEXT PRIMARY KEY NOT NULL,
    idempotency_key TEXT UNIQUE NOT NULL,
    request_json TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    data_version TEXT NOT NULL,
    semantic_version TEXT NOT NULL,
    template_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    stage TEXT,
    error_code TEXT,
    error_message TEXT,
    artifact_path TEXT,
    CHECK ((status = 'queued') = (stage IS NULL)),
    CHECK ((status = 'failed') = (error_code IS NOT NULL)),
    CHECK ((status = 'failed') = (error_message IS NOT NULL)),
    CHECK ((status = 'succeeded') = (artifact_path IS NOT NULL))
)
"""

_STATUS_TRANSITIONS = {
    "queued": ("running",),
    "running": ("running", "succeeded", "failed"),
    "succeeded": (),
    "failed": (),
}

_LEASE_COLUMNS = {
    "lease_token": "TEXT",
    "lease_expires_at": "REAL",
    "attempt_count": "INTEGER NOT NULL DEFAULT 0",
    "checkpoint": "BLOB",
}


class ReportJobStore:
    """Register and read jobs across independent requests or processes."""

    def __init__(
        self, db_path: str | Path, snapshot_dir: str | Path, *, clock: Callable[[], float] = time,
    ) -> None:
        self._db_path = Path(db_path).expanduser().resolve()
        self._snapshot_dir = Path(snapshot_dir).expanduser().resolve()
        self._clock = clock
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._write() as connection:
            connection.execute(_CREATE_JOBS)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(report_jobs)")} # 获取当前数据库表的字段信息
            # 判断租约相关字段是否存在，不存在就添加
            for name, definition in _LEASE_COLUMNS.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE report_jobs ADD COLUMN {name} {definition}")

    def submit(self, request: ReportSpec | Mapping[str, object], *, idempotency_key: str) -> ReportJob:
        """Queue a validated request or return the existing job with its original versions."""
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("幂等键不能为空。")
        spec = ReportSpec.model_validate(request)
        request_json = json.dumps(spec.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(request_json.encode("utf-8")).hexdigest()

        with self._write() as connection:
            existing = connection.execute(
                "SELECT * FROM report_jobs WHERE idempotency_key = ?", (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["request_fingerprint"] != fingerprint or existing["request_json"] != request_json:
                    raise IdempotencyConflict()
                return _read_job(existing)

            snapshot = load_current_snapshot(self._snapshot_dir)
            template = get_report_template(spec.template_id)
            row = connection.execute(
                """
                INSERT INTO report_jobs (
                    report_id, idempotency_key, request_json, request_fingerprint,
                    data_version, semantic_version, template_version, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued')
                RETURNING *
                """,
                (uuid4().hex, idempotency_key, request_json, fingerprint,
                 snapshot.data_version, snapshot.semantic_version, template.template_version),
            ).fetchone()
            return _read_job(row)

    def get(self, report_id: str) -> ReportJob | None:
        """Return the saved parameters and status for a report ID, if present."""
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM report_jobs WHERE report_id = ?", (report_id,)).fetchone()
        return _read_job(row) if row is not None else None

    def get_artifact(self, report_id: str) -> Path | None:
        """Resolve the single registered DOCX path for a completed job."""
        job = self.get(report_id)
        path = job.artifact_path if job is not None and job.status == "succeeded" else None
        return path if path is not None and path.is_file() else None

    def claim(self, *, lease_seconds: float) -> ReportLease | None:
        """Claim the oldest queued job or recover a running job whose lease expired."""
        _validate_lease_seconds(lease_seconds)
        with self._write() as connection:
            now = self._clock()
            token = uuid4().hex
            row = connection.execute(
                """
                UPDATE report_jobs
                SET status = 'running', stage = COALESCE(stage, 'plan'), lease_token = ?,
                    lease_expires_at = ?, attempt_count = attempt_count + 1
                WHERE rowid = (
                    SELECT rowid FROM report_jobs
                    WHERE status = 'queued' OR (status = 'running' AND COALESCE(lease_expires_at, 0) <= ?)
                    ORDER BY rowid LIMIT 1
                )
                RETURNING *
                """,
                (token, now + lease_seconds, now),
            ).fetchone()
            return ReportLease(_read_job(row), token, row["checkpoint"]) if row is not None else None

    def renew(self, lease: ReportLease, *, lease_seconds: float) -> None:
        """Extend an active lease without reviving an expired attempt."""
        _validate_lease_seconds(lease_seconds)
        with self._write() as connection:
            now = self._require_lease(connection, lease)
            connection.execute(
                "UPDATE report_jobs SET lease_expires_at = MAX(lease_expires_at, ?) WHERE report_id = ?",
                (now + lease_seconds, lease.job.report_id),
            )

    def record_stage(self, lease: ReportLease, stage: ReportStage, *, checkpoint: bytes | None = None) -> None:
        """Save progress and any verified checkpoint in the same transaction."""
        with self._write() as connection:
            self._require_lease(connection, lease)
            connection.execute(
                "UPDATE report_jobs SET stage = ?, checkpoint = COALESCE(?, checkpoint) WHERE report_id = ?",
                (stage, checkpoint, lease.job.report_id),
            )

    def finish_failure(
        self, lease: ReportLease, stage: ReportStage, *, code: str, message: str, retry: bool = False,
    ) -> ReportJob:
        """Release the attempt, preserving its checkpoint when it is queued for retry."""
        with self._write() as connection:
            self._require_lease(connection, lease)
            row = connection.execute(
                """
                UPDATE report_jobs
                SET status = ?, stage = ?, error_code = ?, error_message = ?,
                    lease_token = NULL, lease_expires_at = NULL
                WHERE report_id = ?
                RETURNING *
                """,
                ("queued" if retry else "failed", None if retry else stage, None if retry else code,
                 None if retry else message, lease.job.report_id),
            ).fetchone()
            return _read_job(row)

    def publish(
        self, lease: ReportLease, artifact_path: Path, *, install: Callable[[], None] | None = None,
    ) -> ReportJob:
        """Install an already-verified bundle and register its DOCX while holding the write lock."""
        with self._write() as connection:
            self._require_lease(connection, lease)
            if install is not None:
                install()
            if not artifact_path.is_file():
                raise FileNotFoundError(artifact_path)
            row = connection.execute(
                """
                UPDATE report_jobs
                SET status = 'succeeded', stage = 'publish', artifact_path = ?,
                    lease_token = NULL, lease_expires_at = NULL, checkpoint = NULL
                WHERE report_id = ?
                RETURNING *
                """,
                (str(artifact_path), lease.job.report_id),
            ).fetchone()
            return _read_job(row)

    def update_status(
        self, report_id: str, status: ActiveOrFinalStatus, *, stage: ReportStage,
        error_code: str | None = None, error_message: str | None = None, artifact_path: Path | None = None,
    ) -> ReportJob:
        """Record a status for a job that has never been claimed by a worker."""
        if status == "failed":
            if not error_code or not error_code.strip() or not error_message or not error_message.strip():
                raise ValueError("失败状态需要错误代码和原因。")
        elif error_code is not None or error_message is not None:
            raise ValueError("错误代码和原因仅用于失败状态。")
        if (status == "succeeded") != (artifact_path is not None):
            raise ValueError("仅成功状态需要登记报告产物路径。")

        with self._write() as connection:
            current = connection.execute(
                "SELECT status, attempt_count FROM report_jobs WHERE report_id = ?", (report_id,),
            ).fetchone()
            if current is None:
                raise KeyError(report_id)
            if status not in _STATUS_TRANSITIONS[current["status"]]:
                raise ValueError(f"报告任务无法从 {current['status']} 更新为 {status}。")
            if current["attempt_count"]:
                raise ReportLeaseLost("工作进程领取过的任务必须通过有效租约更新。")
            row = connection.execute(
                """
                UPDATE report_jobs
                SET status = ?, stage = ?, error_code = ?, error_message = ?, artifact_path = ?
                WHERE report_id = ?
                RETURNING *
                """,
                (status, stage, error_code, error_message,
                 str(artifact_path) if artifact_path is not None else None, report_id),
            ).fetchone()
            return _read_job(row)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _require_lease(self, connection: sqlite3.Connection, lease: ReportLease) -> float:
        now = self._clock()
        row = connection.execute(
            """
            SELECT 1 FROM report_jobs
            WHERE report_id = ? AND status = 'running' AND lease_token = ? AND lease_expires_at > ?
            """,
            (lease.job.report_id, lease.token, now),
        ).fetchone()
        if row is None:
            raise ReportLeaseLost(f"报告任务 {lease.job.report_id} 的租约已失效。")
        return now

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._db_path)
        connection.row_factory = sqlite3.Row
        return connection


def _read_job(row: sqlite3.Row) -> ReportJob:
    return ReportJob(
        report_id=row["report_id"],
        request=ReportSpec.model_validate_json(row["request_json"]),
        versions=ReportVersions(row["data_version"], row["semantic_version"], row["template_version"]),
        status=row["status"],
        stage=row["stage"],
        error_code=row["error_code"],
        error_message=row["error_message"],
        artifact_path=Path(row["artifact_path"]) if row["artifact_path"] is not None else None,
        attempt_count=row["attempt_count"],
    )


def _validate_lease_seconds(seconds: float) -> None:
    if not isfinite(seconds) or seconds <= 0:
        raise ValueError("报告任务租约必须为有限正数。")
