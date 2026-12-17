import io
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from olist_agent.config import RuntimeConfig
from olist_agent.model_adapter import ModelAdapterError, OpenAICompatibleModel


class ModelAdapterTests(unittest.TestCase):
    def setUp(self):
        self.config = RuntimeConfig(
            model_endpoint="https://api.example.test",
            model_name="test-model",
            model_api_key="test-secret",
            snapshot_dir=Path("snapshots"),
            checkpoint_db_path=Path("checkpoints.sqlite"),
            jobs_db_path=Path("jobs.sqlite"),
            report_output_dir=Path("reports"),
        )

    @patch("olist_agent.model_adapter.urlopen")
    def test_chat_completions_request_and_response(self, urlopen):
        content = '{"query": null}'
        for endpoint, expected in (
            ("https://api.example.test", "https://api.example.test/chat/completions"),
            ("https://api.example.test/v1/", "https://api.example.test/v1/chat/completions"),
            ("https://api.example.test/v1/chat/completions?k=v", "https://api.example.test/v1/chat/completions?k=v"),
        ):
            with self.subTest(endpoint=endpoint):
                urlopen.return_value = io.BytesIO(self.completion(content))
                model = OpenAICompatibleModel(replace(self.config, model_endpoint=endpoint), timeout_seconds=7)

                self.assertEqual(model.complete_json(instructions="返回 JSON", prompt="订单量"), content)
                request = urlopen.call_args.args[0]
                self.assertEqual(request.full_url, expected)
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("Authorization"), "Bearer test-secret")
                self.assertEqual(urlopen.call_args.kwargs["timeout"], 7)
                payload = json.loads(request.data)
                self.assertEqual(payload["model"], "test-model")
                self.assertEqual(payload["response_format"], {"type": "json_object"})
                self.assertEqual(payload["messages"], [
                    {"role": "system", "content": "返回 JSON"}, {"role": "user", "content": "订单量"},
                ])

    @patch("olist_agent.model_adapter.urlopen")
    def test_transport_failures_have_a_retryable_status(self, urlopen):
        model = OpenAICompatibleModel(self.config)
        cases = (
            (URLError("test-secret"), "model_unavailable", "model_connection_failed", True),
            (TimeoutError(), "model_unavailable", "model_connection_failed", True),
            (self.http_error(429), "model_unavailable", "model_http_error", True),
            (self.http_error(503), "model_unavailable", "model_http_error", True),
            (self.http_error(401), "model_request_failed", "model_http_error", False),
        )
        for failure, status, code, retryable in cases:
            with self.subTest(status=status, failure=type(failure)):
                urlopen.side_effect = failure
                with self.assertRaises(ModelAdapterError) as raised:
                    model.complete_json(instructions="返回 JSON", prompt="订单量")
                error = raised.exception
                self.assertEqual((error.status, error.code, error.retryable), (status, code, retryable))
                self.assertNotIn("test-secret", str(error))

    @patch("olist_agent.model_adapter.urlopen")
    def test_incomplete_and_malformed_completions_are_rejected(self, urlopen):
        model = OpenAICompatibleModel(self.config)
        for body, code in (
            (b"not JSON", "invalid_completion"),
            (b'{"choices": []}', "invalid_completion"),
            (self.completion('{"query": null}', "length"), "truncated_response"),
            (self.completion(None, "content_filter"), "incomplete_response"),
            (self.completion(None, refusal="refused"), "incomplete_response"),
        ):
            with self.subTest(code=code):
                urlopen.return_value = io.BytesIO(body)
                with self.assertRaises(ModelAdapterError) as raised:
                    model.complete_json(instructions="返回 JSON", prompt="订单量")
                self.assertEqual(raised.exception.status, "invalid_model_response")
                self.assertEqual(raised.exception.code, code)

    @staticmethod
    def completion(content, finish_reason="stop", *, refusal=None):
        return json.dumps({
            "choices": [{"finish_reason": finish_reason, "message": {"content": content, "refusal": refusal}}]
        }).encode("utf-8")

    def http_error(self, code):
        return HTTPError(self.config.model_endpoint, code, "test-secret", None, io.BytesIO(b"test-secret"))
