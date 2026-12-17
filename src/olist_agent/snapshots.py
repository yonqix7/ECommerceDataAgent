"""Build, validate and publish a versioned Olist analysis snapshot."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from olist_agent.config import ConfigurationError, load_snapshot_dir
from olist_agent.import_csv import CsvImportError, import_csvs


DATABASE_NAME = "warehouse.duckdb"
MANIFEST_NAME = "semantic_manifest.json"
METADATA_NAME = "snapshot.json"
CURRENT_NAME = "current.json"
SHA256 = re.compile(r"[0-9a-f]{64}")


class SnapshotError(ValueError):
    """A snapshot could not be published or opened."""


@dataclass(frozen=True)
class Snapshot:
    directory: Path
    data_version: str
    semantic_version: str

    @property
    def database_path(self) -> Path:
        return self.directory / DATABASE_NAME

    @property
    def semantic_manifest_path(self) -> Path:
        return self.directory / MANIFEST_NAME


def load_current_snapshot(snapshot_dir: str | Path) -> Snapshot:
    """Pin the versions and paths for a query or report at the start of a run."""
    root = Path(snapshot_dir).expanduser().resolve()
    pointer = _read_json(root / CURRENT_NAME)
    return load_snapshot(root, pointer.get("data_version"), pointer.get("semantic_version"))


def load_snapshot(snapshot_dir: str | Path, data_version: str, semantic_version: str) -> Snapshot:
    """Reopen a previously pinned pair by its recorded versions."""
    snapshot = _snapshot_path(Path(snapshot_dir).expanduser().resolve(), data_version, semantic_version)
    metadata = _read_json(snapshot.directory / METADATA_NAME)
    if (metadata.get("data_version"), metadata.get("semantic_version")) != (data_version, semantic_version):
        raise SnapshotError(f"Snapshot metadata does not match its versions: {snapshot.directory}")
    if not snapshot.database_path.is_file() or not snapshot.semantic_manifest_path.is_file():
        raise SnapshotError(f"Snapshot files are missing: {snapshot.directory}")
    return snapshot


def publish_snapshot(
    source_dir: str | Path, project_dir: str | Path, snapshot_dir: str | Path
) -> Snapshot:
    """Import CSVs, rebuild and validate on staging paths, then switch the current pair."""
    root = Path(snapshot_dir).expanduser().resolve()
    project = Path(project_dir).expanduser().resolve()
    try:
        root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".build-", dir=root) as temporary:
            build_dir = Path(temporary)
            staged = build_dir / "snapshot"
            staged.mkdir()
            records = import_csvs(source_dir, build_dir / "raw.duckdb")
            _build_warehouse(project, build_dir, staged)

            data_version = _file_sha256(staged / DATABASE_NAME)
            semantic_version = _file_sha256(staged / MANIFEST_NAME)
            snapshot = _snapshot_path(root, data_version, semantic_version)
            versions = {"data_version": data_version, "semantic_version": semantic_version}
            _write_json(staged / METADATA_NAME, {
                **versions,
                "source_files": [record._asdict() for record in records],
            })
            snapshot.directory.parent.mkdir(exist_ok=True)
            try:
                staged.rename(snapshot.directory)
            except OSError:
                # Two builds may produce the same pair. Reuse the verified directory in that case.
                if not snapshot.directory.is_dir():
                    raise
                if (_file_sha256(snapshot.database_path), _file_sha256(snapshot.semantic_manifest_path)) != (
                    data_version, semantic_version
                ):
                    raise SnapshotError(f"Existing snapshot files do not match their versions: {snapshot.directory}")
                load_snapshot(root, data_version, semantic_version)

            pointer = build_dir / CURRENT_NAME
            _write_json(pointer, versions)
            _replace_current(pointer, root / CURRENT_NAME)
            return snapshot
    except (CsvImportError, OSError) as error:
        raise SnapshotError(str(error)) from error


def _build_warehouse(project: Path, build_dir: Path, staged: Path) -> None:
    # The MetricFlow CLI reads target/semantic_manifest.json relative to its project directory.
    validation_project = build_dir / "validation"
    validation_project.mkdir()
    for filename in ("dbt_project.yml", "profiles.yml"):
        shutil.copyfile(project / filename, validation_project / filename)
    target = validation_project / "target"
    env = {
        **os.environ,
        "OLIST_RAW_DATABASE": str(build_dir / "raw.duckdb"),
        "OLIST_WAREHOUSE_DATABASE": str(staged / DATABASE_NAME),
        "DBT_PROJECT_DIR": str(project),
        "DBT_PROFILES_DIR": str(validation_project),
        "DBT_TARGET_PATH": str(target),
        "DBT_LOG_PATH": str(build_dir / "logs"),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    _run_cli("dbt", ["build", "--no-use-colors"], env)
    manifest_path = target / MANIFEST_NAME
    manifest = _read_json(manifest_path)
    if not manifest.get("metrics") or not manifest.get("semantic_models"):
        raise SnapshotError(f"Semantic manifest contains no models or metrics: {manifest_path}")
    _run_cli("mf", ["validate-configs"], {**env, "DBT_PROJECT_DIR": str(validation_project)})
    _write_json(staged / MANIFEST_NAME, manifest)


def _run_cli(name: str, args: list[str], env: dict[str, str]) -> None:
    executable = Path(sysconfig.get_path("scripts")) / (f"{name}.exe" if os.name == "nt" else name)
    result = subprocess.run([str(executable), *args], env=env, capture_output=True, encoding="utf-8")
    if result.returncode:
        output = (result.stdout + result.stderr).strip()
        raise SnapshotError(f"{name} {' '.join(args)} failed (exit {result.returncode})\n{output}")


def _snapshot_path(root: Path, data_version: str, semantic_version: str) -> Snapshot:
    for name, version in (("data_version", data_version), ("semantic_version", semantic_version)):
        if not isinstance(version, str) or not SHA256.fullmatch(version):
            raise SnapshotError(f"Invalid {name} in snapshot metadata")
    pair = hashlib.sha256(f"{data_version}:{semantic_version}".encode("ascii")).hexdigest()
    return Snapshot(root / "versions" / pair, data_version, semantic_version)


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    try:
        contents = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SnapshotError(f"Cannot read snapshot JSON {path}: {error}") from error
    if not isinstance(contents, dict):
        raise SnapshotError(f"Expected a JSON object in {path}")
    return contents


def _write_json(path: Path, contents: dict[str, Any]) -> None:
    path.write_text(json.dumps(contents, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def _replace_current(source: Path, destination: Path) -> None:
    for attempt in range(10):
        try:
            source.replace(destination)
            return
        except PermissionError as error:
            # On Windows, a reader may still be closing the pointer's previous file handle.
            if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 9:
                raise
            time.sleep(0.05)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=Path("archive"))
    parser.add_argument("--project-dir", type=Path, default=Path("warehouse"))
    parser.add_argument("--snapshot-dir", type=Path, help="publication directory (defaults to OLIST_SNAPSHOT_DIR)")
    args = parser.parse_args()
    try:
        snapshot = publish_snapshot(args.source_dir, args.project_dir, args.snapshot_dir or load_snapshot_dir())
    except (ConfigurationError, SnapshotError) as error:
        print(f"Snapshot publication failed: {error}", file=sys.stderr)
        return 1
    print(f"Published {snapshot.directory}")
    print(f"data_version={snapshot.data_version}")
    print(f"semantic_version={snapshot.semantic_version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
