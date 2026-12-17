"""Run queued reports and publish one verified Word bundle per report ID."""

import argparse
import hashlib
import json
import logging
import sqlite3
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import TypeAdapter

from olist_agent.config import ConfigurationError, load_runtime_config
from olist_agent.model_adapter import OpenAICompatibleModel
from olist_agent.report_docx import validate_report_docx
from olist_agent.report_evidence import ReportEvidenceSet
from olist_agent.report_graph import ReportCheckpoint, ReportFailure, ReportGraph, ReportSuccess
from olist_agent.report_jobs import ReportJob, ReportJobStore, ReportLease, ReportLeaseLost
from olist_agent.report_spec import ReportStage


_LOGGER = logging.getLogger(__name__)
_CHECKPOINT = TypeAdapter(ReportCheckpoint)
_EVIDENCE = TypeAdapter(ReportEvidenceSet)
_SERIALIZER = JsonPlusSerializer(allowed_msgpack_modules=())
_DOCX_NAME = "report.docx"
_EVIDENCE_NAME = "evidence.json"
_MANIFEST_NAME = "manifest.json"


class ReportWorker:
    """Process one lease at a time, with renewal independent of graph execution."""

    def __init__(
        self, store: ReportJobStore, graph: ReportGraph, output_dir: str | Path, *,
        lease_seconds: float = 30, max_attempts: int = 3,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("报告任务必须允许至少一次尝试。")
        self._store = store
        self._graph = graph
        self._output_dir = Path(output_dir).expanduser().resolve()
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts

    def run_once(self) -> ReportJob | None:
        """Claim and process the next available job, or return None when idle."""
        lease = self._store.claim(lease_seconds=self._lease_seconds)
        if lease is None:
            return None

        stop = Event()
        renewal = Thread(target=self._renew, args=(lease, stop), daemon=True)
        renewal.start()
        try:
            return self._run(lease)
        except ReportLeaseLost:
            return self._store.get(lease.job.report_id)
        finally:
            stop.set()
            renewal.join()

    def _renew(self, lease: ReportLease, stop: Event) -> None:
        while not stop.wait(self._lease_seconds / 3):
            try:
                self._store.renew(lease, lease_seconds=self._lease_seconds)
            except ReportLeaseLost:
                return
            except sqlite3.OperationalError:
                _LOGGER.exception("无法续租报告任务 %s", lease.job.report_id)

    def _run(self, lease: ReportLease) -> ReportJob:
        job = lease.job
        stage = job.stage or "plan"
        published = self._output_dir / job.report_id

        def record(next_stage: ReportStage, checkpoint: ReportCheckpoint | None = None) -> None:
            nonlocal stage
            stage = next_stage
            payload = _encode_checkpoint(job, checkpoint) if checkpoint is not None else None
            self._store.record_stage(lease, stage, checkpoint=payload)

        try:
            checkpoint = _decode_checkpoint(lease)
            if checkpoint is not None and checkpoint.draft is not None and _valid_bundle(
                published, job, checkpoint.evidence,
            ):
                return self._store.publish(lease, published / _DOCX_NAME)

            if job.attempt_count > self._max_attempts:
                return self._store.finish_failure(
                    lease, stage, code="report_attempts_exhausted", message="报告工作进程多次中断，已达到尝试次数上限。",
                )

            result = self._graph.invoke(job.request, versions=job.versions, checkpoint=checkpoint, on_stage=record)
            if isinstance(result, ReportFailure):
                return self._store.finish_failure(
                    lease, result.stage, code=result.code, message=result.message,
                    retry=result.retryable and job.attempt_count < self._max_attempts,
                )

            record("publish")
            return self._publish(lease, published, result)
        except (ReportLeaseLost, sqlite3.Error):
            raise
        except Exception:
            _LOGGER.exception("报告任务 %s 在 %s 阶段发生错误", job.report_id, stage)
            code = "artifact_publish_failed" if stage == "publish" else "report_worker_failed"
            message = "无法发布报告产物。" if stage == "publish" else "报告工作进程执行失败。"
            return self._store.finish_failure(
                lease, stage, code=code, message=message, retry=job.attempt_count < self._max_attempts,
            )

    def _publish(self, lease: ReportLease, published: Path, result: ReportSuccess) -> ReportJob:
        job = lease.job
        if result.versions != job.versions:
            raise ValueError("报告产物版本与原任务不一致。")
        staging = self._output_dir / ".staging"
        staging.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=f"{lease.token}-", dir=staging) as directory:
            attempt = Path(directory)
            bundle = attempt / "bundle"
            bundle.mkdir()
            files = {_DOCX_NAME: result.docx, _EVIDENCE_NAME: _EVIDENCE.dump_json(result.evidence)}
            files.update({f"chart-{index:02d}.png": chart.png for index, chart in enumerate(result.charts, 1)})
            for name, contents in files.items():
                (bundle / name).write_bytes(contents)
            manifest = {**_identity(job), "files": {name: _digest(data) for name, data in files.items()}}
            (bundle / _MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
            if not _valid_bundle(bundle, job, result.evidence):
                raise ValueError("暂存报告未通过产物校验。")

            def install() -> None:
                # An interrupted transaction may have left a bundle at the final path.
                if published.exists():
                    published.rename(attempt / "previous")
                bundle.rename(published)

            return self._store.publish(lease, published / _DOCX_NAME, install=install)


def _identity(job: ReportJob) -> dict[str, object]:
    return {"report_id": job.report_id, "versions": asdict(job.versions)}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _encode_checkpoint(job: ReportJob, checkpoint: ReportCheckpoint) -> bytes:
    # Python-mode serialization keeps exact decimals and dates in the evidence rows.
    _, payload = _SERIALIZER.dumps_typed({**_identity(job), "state": _CHECKPOINT.dump_python(checkpoint)})
    return hashlib.sha256(payload).digest() + payload


def _decode_checkpoint(lease: ReportLease) -> ReportCheckpoint | None:
    if lease.checkpoint is None:
        return None
    digest, payload = lease.checkpoint[:32], lease.checkpoint[32:]
    if hashlib.sha256(payload).digest() != digest:
        return None
    try:
        saved = _SERIALIZER.loads_typed(("msgpack", payload))
        if not isinstance(saved, dict) or any(saved.get(key) != value for key, value in _identity(lease.job).items()):
            return None
        checkpoint = _CHECKPOINT.validate_python(saved["state"])
    except (KeyError, TypeError, ValueError):
        return None

    evidence = checkpoint.evidence
    versions = lease.job.versions
    if (evidence.data_version, evidence.semantic_version, evidence.template.template_version) != (
        versions.data_version, versions.semantic_version, versions.template_version,
    ) or evidence.template.template_id != lease.job.request.template_id:
        return None
    return checkpoint


def _valid_bundle(directory: Path, job: ReportJob, evidence: ReportEvidenceSet) -> bool:
    try:
        manifest = json.loads((directory / _MANIFEST_NAME).read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or any(manifest.get(key) != value for key, value in _identity(job).items()):
            return False
        digests = manifest.get("files")
        if not isinstance(digests, dict) or len(digests) < 2:
            return False
        chart_count = len(digests) - 2
        names = [_DOCX_NAME, _EVIDENCE_NAME, *(f"chart-{index:02d}.png" for index in range(1, chart_count + 1))]
        if set(digests) != set(names):
            return False
        files = {name: (directory / name).read_bytes() for name in names}
        if any(_digest(contents) != digests[name] for name, contents in files.items()):
            return False
        if json.loads(files[_EVIDENCE_NAME]) != json.loads(_EVIDENCE.dump_json(evidence)):
            return False
        validate_report_docx(files[_DOCX_NAME], evidence, chart_count=chart_count)
    except (OSError, ValueError):
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 Olist 报告工作进程。")
    parser.add_argument("--once", action="store_true", help="尝试领取并处理一项任务后退出。")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        config = load_runtime_config()
    except ConfigurationError as error:
        parser.exit(1, f"{error}\n")
    store = ReportJobStore(config.jobs_db_path, config.snapshot_dir)
    graph = ReportGraph(OpenAICompatibleModel(config), config.snapshot_dir)
    worker = ReportWorker(store, graph, config.report_output_dir)
    try:
        while True:
            try:
                job = worker.run_once()
            except sqlite3.OperationalError:
                _LOGGER.exception("暂时无法读写报告任务库")
                if args.once:
                    return 1
                sleep(1)
                continue
            if args.once:
                return int(job is not None and job.status == "failed")
            if job is None or job.status == "queued":
                sleep(1)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
