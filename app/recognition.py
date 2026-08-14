from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.model_client import ModelCallResult, OpenAICompatibleClient
from app.paddle_invoice import PaddleInvoiceRecognizer
from app.paddle_order import PaddleXOrderRecognizer
from app.paddle_serve import PaddleXHttpRecognizer


INVOICE_PROMPT = """你是中文发票识别器。识别图片中的发票，只输出一个 JSON 对象，不要输出 Markdown。
字段：document_type 固定为 invoice；invoice_type；invoice_number；issue_date（YYYY-MM-DD）；buyer_name；buyer_tax_id；seller_name；seller_tax_id；amount_without_tax（数字）；tax_amount（数字）；total_amount（价税合计数字）；category_suggestion（仅可取：福利团建、项目成本、差旅费、交通费、办公费、装修工程、快递费、其他）；items（数组，每项包含 name、category、amount_without_tax、tax_amount）。
invoice_number 必须从右上角“发票号码”逐字符抄录，输出前再次对照原图核对位数，禁止自行补零。看不清的字段用 null，不要猜测。"""

ORDER_PROMPT = """你是订单截图识别器。先判断图片是否为正式发票：若是，只输出 {"document_type":"invoice"}。
否则只输出一个 JSON 对象，不要输出 Markdown。格式：document_type 固定为 order；orders 为数组。一个店铺订单卡片/一个“实付款”区域算一笔逻辑订单，即使其中有多行商品。每笔订单包含 paid_amount（整笔实付数字）、refund_amount（无退款为0）、order_date（YYYY-MM-DD 或 null）、category_suggestion（仅可取：福利团建、项目成本、差旅费、交通费、办公费、装修工程、快递费、其他）、notes，以及 items 数组；items 每项包含 item_name、quantity、line_amount。商品行金额只能放入 items，禁止把同一店铺卡片内的多行商品拆成多笔 orders。看不清的字段用 null，不要猜测。"""


class RecognitionProvider(Protocol):
    def recognize(self, path: Path) -> dict[str, Any]: ...


@dataclass
class NotConfiguredRecognizer:
    def recognize(self, path: Path) -> dict[str, Any]:
        raise RuntimeError("识别服务尚未配置；请先在模型管理后台启用模型")


class StructuredRecognizer:
    def __init__(self, invoice_config: dict[str, Any], multimodal_config: dict[str, Any] | None):
        if _is_paddle_config(invoice_config):
            self.invoice_client = PaddleInvoiceRecognizer()
        elif _is_paddle_serve_config(invoice_config):
            self.invoice_client = PaddleXHttpRecognizer(
                base_url=invoice_config.get("base_url", ""),
                model_name=invoice_config.get("model_name", ""),
            )
        else:
            self.invoice_client = _client_from_config(invoice_config)
        if multimodal_config and _is_paddle_serve_config(multimodal_config):
            self.multimodal_client = PaddleXOrderRecognizer(
                base_url=multimodal_config.get("base_url", ""),
                model_name=multimodal_config.get("model_name", ""),
            )
        else:
            self.multimodal_client = _client_from_config(multimodal_config) if multimodal_config else None

    def recognize_invoice(self, image_path: Path) -> dict[str, Any]:
        if isinstance(self.invoice_client, (PaddleInvoiceRecognizer, PaddleXHttpRecognizer)):
            return self.invoice_client.recognize(image_path)
        return self._recognize(self.invoice_client, image_path, INVOICE_PROMPT)

    def recognize_image(self, image_path: Path) -> dict[str, Any]:
        if self.multimodal_client is None:
            raise RuntimeError("当前批次包含图片，但尚未配置多模态模型")
        if isinstance(self.multimodal_client, PaddleXOrderRecognizer):
            result = self.multimodal_client.recognize(image_path)
        else:
            result = self._recognize(self.multimodal_client, image_path, ORDER_PROMPT)
        if result.get("document_type") == "invoice":
            return self.recognize_invoice(image_path)
        return result

    @staticmethod
    def _recognize(client: OpenAICompatibleClient, image_path: Path, prompt: str) -> dict[str, Any]:
        mime_type = _mime_type_for(image_path)
        result: ModelCallResult = client.analyze_image(image_path.read_bytes(), mime_type, prompt)
        if not result.ok:
            raise RuntimeError(result.message)
        payload = parse_json_object(result.content)
        payload["_model_latency_ms"] = result.latency_ms
        return payload


def parse_json_object(content: str) -> dict[str, Any]:
    cleaned = content.strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        cleaned = fenced.group(1)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型未返回 JSON 对象")
    payload = json.loads(cleaned[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("模型返回的 JSON 不是对象")
    return payload


def _client_from_config(config: dict[str, Any]) -> OpenAICompatibleClient:
    return OpenAICompatibleClient(
        base_url=config["base_url"], model_name=config["model_name"], api_key=config["api_key"]
    )


def _is_paddle_config(config: dict[str, Any]) -> bool:
    provider = str(config.get("provider", "")).strip().lower()
    return "paddleocr" in provider or provider in {"paddle", "paddle_local"}


def _is_paddle_serve_config(config: dict[str, Any]) -> bool:
    provider = str(config.get("provider", "")).strip().lower()
    base_url = str(config.get("base_url", "")).strip()
    if not base_url:
        return False
    return provider in {"paddle_serve", "paddlex", "paddlex_http", "paddle_http"} or "paddlex" in provider


def _mime_type_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    return "image/png"
