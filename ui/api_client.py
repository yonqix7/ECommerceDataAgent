"""HTTP transport shared by the Streamlit pages."""

import json
import os
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen


_LOCAL_API = build_opener(ProxyHandler({}))


class ApiError(RuntimeError):
    """An API request could not be completed or decoded."""


@dataclass(frozen=True)
class ApiResponse:
    status: int
    body: bytes
    media_type: str


def request_api(
    path: str, *, body: dict | None = None, headers: dict[str, str] | None = None,
    follow_link: bool = False, timeout: float = 15,
) -> ApiResponse:
    base = os.environ.get("OLIST_API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    if not path.startswith("/") or path.startswith("//"):
        raise ApiError("Olist 服务返回的接口地址无效。")
    try:
        url = urljoin(base, path) if follow_link else f"{base}{path}"
        request = Request(url, headers=headers or {})
        if body is not None:
            request.data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request.add_header("Content-Type", "application/json; charset=utf-8")
        host = urlsplit(url).hostname
        open_api = _LOCAL_API.open if host in {"127.0.0.1", "localhost", "::1"} else urlopen
        try:
            response = open_api(request, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            return ApiResponse(response.status, response.read(), response.headers.get("Content-Type", "").split(";")[0])
    except TimeoutError as error:
        raise ApiError("Olist 服务响应超时，请稍后重试。") from error
    except (OSError, ValueError) as error:
        raise ApiError("暂时无法连接 Olist 服务。请确认 FastAPI 已启动后重试。") from error
