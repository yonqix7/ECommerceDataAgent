"""Shared runtime settings for the Olist agent."""

import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


class ConfigurationError(ValueError):
    """A required runtime setting is missing or invalid."""


@dataclass(frozen=True)
class RuntimeConfig:
    model_endpoint: str
    model_name: str
    model_api_key: str = field(repr=False)
    snapshot_dir: Path
    checkpoint_db_path: Path
    jobs_db_path: Path
    report_output_dir: Path


def load_runtime_config(env_file: str | Path = ".env") -> RuntimeConfig:
    """Read runtime settings from a dotenv file."""
    config_path = Path(env_file).expanduser().absolute()
    values = _read_settings(config_path)

    missing: list[str] = []

    def required(name: str) -> str:
        value = (values.get(name) or "").strip()
        if not value:
            missing.append(name)
        return value

    model_endpoint = required("OLIST_MODEL_ENDPOINT")
    model_name = required("OLIST_MODEL_NAME")
    model_api_key = required("OLIST_MODEL_API_KEY")
    snapshot_dir = required("OLIST_SNAPSHOT_DIR")
    checkpoint_db_path = required("OLIST_CHECKPOINT_DB_PATH")
    jobs_db_path = required("OLIST_JOBS_DB_PATH")
    report_output_dir = required("OLIST_REPORT_OUTPUT_DIR")
    if missing:
        raise ConfigurationError(
            f"Missing required settings in {config_path}: {', '.join(missing)}"
        )

    try:
        endpoint = urlsplit(model_endpoint)
        valid_endpoint = (
            endpoint.scheme in {"http", "https"}
            and endpoint.hostname is not None
            and (endpoint.port is None or endpoint.port > 0)
            and not any(character.isspace() for character in model_endpoint)
        )
    except ValueError:
        valid_endpoint = False
    if not valid_endpoint:
        raise ConfigurationError("OLIST_MODEL_ENDPOINT must be an absolute HTTP or HTTPS URL")

    return RuntimeConfig(
        model_endpoint=model_endpoint,
        model_name=model_name,
        model_api_key=model_api_key,
        snapshot_dir=_resolve_path(config_path.parent, "OLIST_SNAPSHOT_DIR", snapshot_dir),
        checkpoint_db_path=_resolve_path(
            config_path.parent, "OLIST_CHECKPOINT_DB_PATH", checkpoint_db_path
        ),
        jobs_db_path=_resolve_path(config_path.parent, "OLIST_JOBS_DB_PATH", jobs_db_path),
        report_output_dir=_resolve_path(config_path.parent, "OLIST_REPORT_OUTPUT_DIR", report_output_dir),
    )


def load_snapshot_dir(env_file: str | Path = ".env") -> Path:
    """Resolve the publication directory without requiring model credentials."""
    config_path = Path(env_file).expanduser().absolute()
    values = _read_settings(config_path, allow_missing=True)
    value = (values.get("OLIST_SNAPSHOT_DIR") or "").strip() or ".olist/snapshots"
    return _resolve_path(config_path.parent, "OLIST_SNAPSHOT_DIR", value)


def _read_settings(config_path: Path, *, allow_missing: bool = False) -> dict[str, str | None]:
    try:
        with config_path.open(encoding="utf-8-sig") as stream:
            return dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        if allow_missing:
            return {}
        raise ConfigurationError(f"Configuration file not found: {config_path}") from None
    except UnicodeError:
        raise ConfigurationError(f"Configuration file must be UTF-8: {config_path}") from None
    except OSError:
        raise ConfigurationError(f"Cannot read configuration file: {config_path}") from None


def _resolve_path(base_dir: Path, name: str, value: str) -> Path:
    try:
        return (base_dir / Path(value).expanduser()).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError(f"{name} must be a valid local path") from None


def main() -> int:
    try:
        load_runtime_config()
    except ConfigurationError as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 1

    print("Runtime configuration is valid.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
