"""HTTP endpoints for the SQLite report queue and its published DOCX files."""

import sqlite3
from functools import cache
from typing import Annotated

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from olist_agent.config import RuntimeConfig
from olist_agent.report_jobs import IdempotencyConflict, ReportJob, ReportJobStatus, ReportJobStore
from olist_agent.report_spec import ReportSpec, ReportStage, ReportVersions
from olist_agent.snapshots import SnapshotError


DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", pattern=r"\S", description="每个新报告请求使用新键，重试时复用。"),
]


class ReportStatusResponse(BaseModel):
    report_id: str
    status: ReportJobStatus
    stage: ReportStage | None
    versions: ReportVersions
    attempt_count: int
    error_code: str | None
    error_message: str | None
    status_url: str
    download_url: str | None


class ReportProblem(BaseModel):
    code: str
    message: str


_STORE_UNAVAILABLE = {"model": ReportProblem, "description": "报告任务库不可用"}
_REPORT_NOT_FOUND = {"model": ReportProblem, "description": "报告任务不存在"}


def create_report_router(config: RuntimeConfig) -> APIRouter:
    router = APIRouter(prefix="/reports", tags=["reports"])

    @cache
    def store() -> ReportJobStore:
        return ReportJobStore(config.jobs_db_path, config.snapshot_dir)

    @router.post(
        "", status_code=202, response_model=ReportStatusResponse,
        responses={
            202: {"headers": {"Location": {"description": "报告状态入口", "schema": {"type": "string"}}}},
            409: {"model": ReportProblem, "description": "幂等键已用于不同的请求"},
            503: {"model": ReportProblem, "description": "分析快照或报告任务库不可用"},
        },
    )
    def submit_report(
        body: ReportSpec, idempotency_key: IdempotencyKey, request: Request, response: Response,
    ) -> ReportStatusResponse | JSONResponse:
        """登记经营概览任务，或复用同一幂等请求的任务。"""
        try:
            job = store().submit(body, idempotency_key=idempotency_key)
        except IdempotencyConflict as error:
            return _problem(409, error.code, str(error))
        except SnapshotError:
            return _problem(503, "snapshot_unavailable", "无法加载已发布的分析快照。")
        except (OSError, sqlite3.Error):
            return _store_unavailable()
        reply = _report_status(request, job)
        response.headers["Location"] = reply.status_url
        return reply

    @router.get(
        "/{report_id}", response_model=ReportStatusResponse,
        responses={404: _REPORT_NOT_FOUND, 503: _STORE_UNAVAILABLE},
    )
    def report_status(report_id: str, request: Request) -> ReportStatusResponse | JSONResponse:
        """读取任务状态、版本、失败原因和可用的下载入口。"""
        try:
            job = store().get(report_id)
        except (OSError, sqlite3.Error):
            return _store_unavailable()
        return _report_status(request, job) if job is not None else _report_not_found()

    @router.get(
        "/{report_id}/download", response_class=FileResponse,
        responses={
            200: {"content": {DOCX_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}}}},
            404: {"model": ReportProblem, "description": "报告任务不存在或已登记的文件不可用"},
            409: {"model": ReportProblem, "description": "报告尚未生成或任务已失败"},
            503: _STORE_UNAVAILABLE,
        },
    )
    def download_report(report_id: str) -> Response:
        """下载对应成功任务登记的 Word 报告。"""
        try:
            jobs = store()
            job = jobs.get(report_id)
            if job is None:
                return _report_not_found()
            if job.status == "failed":
                return _problem(409, "report_failed", "报告任务已失败，请查询任务状态了解原因。")
            if job.status != "succeeded":
                return _problem(409, "report_not_ready", "报告尚未生成，请稍后再试。")
            artifact = jobs.get_artifact(report_id)
        except (OSError, sqlite3.Error):
            return _store_unavailable()
        if artifact is None:
            return _problem(404, "report_artifact_unavailable", "已登记的报告文件不可用。")
        return FileResponse(artifact, media_type=DOCX_MEDIA_TYPE, filename=f"olist-report-{job.report_id}.docx")

    return router


def _report_status(request: Request, job: ReportJob) -> ReportStatusResponse:
    return ReportStatusResponse(
        report_id=job.report_id, status=job.status, stage=job.stage, versions=job.versions,
        attempt_count=job.attempt_count, error_code=job.error_code, error_message=job.error_message,
        status_url=request.url_for("report_status", report_id=job.report_id).path,
        download_url=request.url_for("download_report", report_id=job.report_id).path if job.status == "succeeded" else None,
    )


def _problem(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=ReportProblem(code=code, message=message).model_dump())


def _store_unavailable() -> JSONResponse:
    return _problem(503, "report_store_unavailable", "无法读写报告任务库。")


def _report_not_found() -> JSONResponse:
    return _problem(404, "report_not_found", "报告任务不存在。")
