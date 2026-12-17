import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from olist_agent.config import ConfigurationError, load_runtime_config


CONFIG_VALUES = {
    "OLIST_MODEL_ENDPOINT": "https://api.deepseek.com",
    "OLIST_MODEL_NAME": "deepseek-flash",
    "OLIST_MODEL_API_KEY": "test-secret",
    "OLIST_SNAPSHOT_DIR": "test runtime/snapshots",
    "OLIST_CHECKPOINT_DB_PATH": "test runtime/state/checkpoints.sqlite",
    "OLIST_JOBS_DB_PATH": "test runtime/state/jobs.sqlite",
    "OLIST_REPORT_OUTPUT_DIR": "test runtime/reports",
}


class RuntimeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        config_dir = TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        self.env_file = Path(config_dir.name) / ".env"

    def write_settings(self, values: dict[str, str]) -> None:
        contents = "\n".join(f'{name}="{value}"' for name, value in values.items())
        self.env_file.write_text(contents, encoding="utf-8-sig")

    def test_loads_model_settings_and_paths(self):
        report_path = self.env_file.parent / "absolute reports"
        self.write_settings({**CONFIG_VALUES, "OLIST_REPORT_OUTPUT_DIR": report_path.as_posix()})
        config = load_runtime_config(self.env_file)

        self.assertEqual(config.model_endpoint, CONFIG_VALUES["OLIST_MODEL_ENDPOINT"])
        self.assertEqual(config.model_name, CONFIG_VALUES["OLIST_MODEL_NAME"])
        self.assertEqual(config.model_api_key, CONFIG_VALUES["OLIST_MODEL_API_KEY"])
        self.assertNotIn(config.model_api_key, repr(config))
        config_dir = self.env_file.parent.resolve()
        self.assertEqual(config.snapshot_dir, config_dir / "test runtime/snapshots")
        self.assertEqual(config.checkpoint_db_path, config_dir / "test runtime/state/checkpoints.sqlite")
        self.assertEqual(config.jobs_db_path, config_dir / "test runtime/state/jobs.sqlite")
        self.assertEqual(config.report_output_dir, report_path.resolve())

    def test_reports_missing_file(self):
        with self.assertRaisesRegex(ConfigurationError, r"Configuration file not found: .*\.env$"):
            load_runtime_config(self.env_file)

    def test_names_each_required_variable_when_omitted(self):
        for name in CONFIG_VALUES:
            with self.subTest(name=name):
                values = CONFIG_VALUES.copy()
                del values[name]
                self.write_settings(values)
                with self.assertRaisesRegex(ConfigurationError, rf"\.env: {name}$"):
                    load_runtime_config(self.env_file)

    def test_reports_all_missing_and_blank_variables_together(self):
        values = {**CONFIG_VALUES, "OLIST_REPORT_OUTPUT_DIR": " \t"}
        del values["OLIST_MODEL_API_KEY"]
        self.write_settings(values)

        with self.assertRaisesRegex(
            ConfigurationError, r"\.env: OLIST_MODEL_API_KEY, OLIST_REPORT_OUTPUT_DIR$"
        ):
            load_runtime_config(self.env_file)

    def test_invalid_endpoint_names_the_setting(self):
        self.write_settings({**CONFIG_VALUES, "OLIST_MODEL_ENDPOINT": "https://localhost:invalid/v1"})

        with self.assertRaisesRegex(ConfigurationError, "OLIST_MODEL_ENDPOINT"):
            load_runtime_config(self.env_file)

    def test_process_environment_does_not_override_file(self):
        self.write_settings(CONFIG_VALUES)
        with patch.dict(os.environ, {"OLIST_MODEL_NAME": "different-model"}):
            config = load_runtime_config(self.env_file)
            self.assertEqual(config.model_name, CONFIG_VALUES["OLIST_MODEL_NAME"])
            self.assertEqual(os.environ["OLIST_MODEL_NAME"], "different-model")

    def test_command_exit_status_and_diagnostics(self):
        self.write_settings(CONFIG_VALUES)
        environ = {**os.environ, **CONFIG_VALUES}
        command = [sys.executable, "-B", "-m", "olist_agent.config"]
        options = {"cwd": self.env_file.parent, "env": environ, "capture_output": True, "text": True}
        result = subprocess.run(command, **options)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(CONFIG_VALUES["OLIST_MODEL_API_KEY"], result.stdout + result.stderr)

        self.write_settings({**CONFIG_VALUES, "OLIST_CHECKPOINT_DB_PATH": ""})
        result = subprocess.run(command, **options)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("OLIST_CHECKPOINT_DB_PATH", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn(CONFIG_VALUES["OLIST_MODEL_API_KEY"], result.stdout + result.stderr)
