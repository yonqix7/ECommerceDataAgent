"""JSON model completions for query planning and report drafting."""

import json
from dataclasses import dataclass
from http.client import HTTPException
from typing import Annotated, Literal, Protocol
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field, StrictStr, ValidationError

from olist_agent.config import RuntimeConfig


ModelFailureStatus = Literal["invalid_model_response", "model_unavailable", "model_request_failed"]


class ModelAdapterError(RuntimeError):
    def __init__(
        self,
        status: ModelFailureStatus,
        code: str,
        message: str,
        *,
        field: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field
        self.retryable = retryable


class ModelAdapter(Protocol):
    def complete_json(self, *, instructions: str, prompt: str) -> str:
        """Return the model's JSON text or raise ModelAdapterError."""


@dataclass(frozen=True)
class FixedResponseModel:
    """Return the same raw completion on every call without contacting a provider."""

    response: str

    def complete_json(self, *, instructions: str, prompt: str) -> str:
        return self.response


class _Message(BaseModel):
    content: StrictStr | None = None
    refusal: StrictStr | None = None


class _Choice(BaseModel):
    finish_reason: StrictStr
    message: _Message


class _Completion(BaseModel):
    choices: Annotated[list[_Choice], Field(min_length=1)]


class OpenAICompatibleModel:
    def __init__(self, config: RuntimeConfig, *, timeout_seconds: float = 60.0) -> None:
        self._config = config
        endpoint = urlsplit(config.model_endpoint)
        path = endpoint.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path += "/chat/completions"
        self._url = endpoint._replace(path=path, fragment="").geturl()
        self._timeout_seconds = timeout_seconds

    def complete_json(self, *, instructions: str, prompt: str) -> str:
        payload = {
            "model": self._config.model_name,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 4096,
        }
        request = Request(
            self._url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        request.add_unredirected_header("Authorization", f"Bearer {self._config.model_api_key}")

        try:
            with urlopen(request, timeout=self._timeout_seconds) as response:
                body = response.read()
        except HTTPError as error:
            error.close()
            retryable = error.code in (408, 429) or error.code >= 500
            raise ModelAdapterError(
                "model_unavailable" if retryable else "model_request_failed",
                "model_http_error",
                f"模型端点返回 HTTP {error.code}。",
                retryable=retryable,
            ) from None
        except (OSError, HTTPException):
            raise ModelAdapterError(
                "model_unavailable", "model_connection_failed", "暂时无法访问模型端点，请重试。", retryable=True
            ) from None

        try:
            choice = _Completion.model_validate_json(body).choices[0]
        except ValidationError:
            raise ModelAdapterError(
                "invalid_model_response", "invalid_completion", "模型端点返回了无效的 Chat Completions 响应。"
            ) from None

        if choice.finish_reason == "length":
            raise ModelAdapterError(
                "invalid_model_response", "truncated_response", "模型输出已达到长度上限。"
            )
        if choice.finish_reason != "stop" or choice.message.refusal:
            raise ModelAdapterError(
                "invalid_model_response", "incomplete_response", "模型未完成结构化输出。"
            )
        return choice.message.content or ""


def generate_structured_output[OutputT: BaseModel](
    model: ModelAdapter,
    response_type: type[OutputT],
    *,
    instructions: str,
    prompt: str,
    example: dict[str, object],
) -> OutputT:
    """Request a JSON object and validate it locally using the caller's schema."""
    schema = json.dumps(response_type.model_json_schema(), ensure_ascii=False)
    sample = json.dumps(example, ensure_ascii=False)
    raw = model.complete_json(
        instructions=f"{instructions}\n仅返回一个 JSON 对象。\nJSON Schema:\n{schema}\nJSON 示例:\n{sample}",
        prompt=prompt,
    )
    if not raw.strip():
        raise ModelAdapterError("invalid_model_response", "empty_response", "模型返回了空内容。")

    try:
        return response_type.model_validate_json(raw)
    except ValidationError as error:
        issue = error.errors(include_url=False, include_context=False, include_input=False)[0]
        if issue["type"] == "json_invalid":
            raise ModelAdapterError("invalid_model_response", "invalid_json", "模型内容无法解析为 JSON。") from None
        field = ".".join(map(str, issue["loc"])) or "response"
        raise ModelAdapterError(
            "invalid_model_response",
            "invalid_response_fields",
            f"模型响应不符合结构要求（{issue['type']}）。",
            field=field,
        ) from None
