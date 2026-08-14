from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass
class ModelCallResult:
    ok: bool
    status_code: int | None
    message: str
    content: str = ""
    latency_ms: int | None = None


class OpenAICompatibleClient:
    def __init__(self, *, base_url: str, model_name: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.api_key = api_key
        if not self.base_url:
            raise ValueError("未配置 API Base URL")
        if not self.model_name:
            raise ValueError("未配置模型名称")
        if not self.api_key:
            raise ValueError("未配置 API Key")

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _request(self, messages: list[dict[str, Any]], max_tokens: int) -> ModelCallResult:
        payload = {
            "model": self.model_name,
            "messages": messages,
            "temperature": 0,
            "max_tokens": max_tokens,
        }
        # 推理模型默认开启深度思考，对结构化识别任务耗时高且无收益，默认关闭。
        model_key = str(self.model_name).lower()
        if model_key.startswith("mimo"):
            payload["thinking"] = {"type": "disabled"}
        elif model_key.startswith("qwen"):
            payload["enable_thinking"] = False
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        started = __import__("time").perf_counter()
        try:
            response = httpx.post(self.endpoint, headers=headers, json=payload, timeout=90)
            latency_ms = round((__import__("time").perf_counter() - started) * 1000)
        except httpx.HTTPError as error:
            return ModelCallResult(False, None, f"网络请求失败：{error}")
        if response.status_code >= 400:
            return ModelCallResult(
                False,
                response.status_code,
                f"服务返回 HTTP {response.status_code}：{_safe_error(response.text)}",
                latency_ms=latency_ms,
            )
        try:
            data = response.json()
            content = _message_content(data)
        except (ValueError, TypeError, KeyError) as error:
            return ModelCallResult(False, response.status_code, f"响应格式无法解析：{error}", latency_ms=latency_ms)
        if not content:
            return ModelCallResult(False, response.status_code, "模型返回了空内容", latency_ms=latency_ms)
        return ModelCallResult(True, response.status_code, "连接成功", content, latency_ms)

    def test_connection(self) -> ModelCallResult:
        # 推理模型会先输出 reasoning_content 再输出正文；预留足够 token，
        # 否则小 max_tokens 会全部耗在思考上导致 content 为空。
        return self._request(
            [{"role": "user", "content": "请只回复 OK，不要添加其他文字。"}],
            max_tokens=512,
        )

    def analyze_image(self, image_bytes: bytes, mime_type: str, prompt: str, max_tokens: int = 4096) -> ModelCallResult:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        return self._request(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{encoded}"}},
                    ],
                }
            ],
            max_tokens=max_tokens,
        )


def _message_content(data: dict[str, Any]) -> str:
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content = message.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict)).strip()
    return str(content).strip()


def _safe_error(value: str) -> str:
    return " ".join(value.replace("\n", " ").split())[:500]
