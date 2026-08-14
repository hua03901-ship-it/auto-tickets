from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_DET_MODEL = "PP-OCRv5_mobile_det"
DEFAULT_REC_MODEL = "PP-OCRv5_mobile_rec"


@dataclass(frozen=True)
class OCRLine:
    text: str
    score: float
    center_x: float
    center_y: float


class PaddleInvoiceRecognizer:
    """Local CPU invoice OCR adapter.

    PaddleOCR supplies text and coordinates; this class adds the small amount
    of deterministic parsing needed by the existing invoice schema.
    """

    def __init__(
        self,
        *,
        det_model: str = DEFAULT_DET_MODEL,
        rec_model: str = DEFAULT_REC_MODEL,
        device: str = "cpu",
        cpu_threads: int = 8,
    ) -> None:
        self.det_model = det_model
        self.rec_model = rec_model
        self.device = device
        self.cpu_threads = cpu_threads
        self._ocr: Any | None = None
        self._lock = threading.Lock()

    def recognize(self, path: Path) -> dict[str, Any]:
        ocr = self._ensure_ocr()
        started = time.perf_counter()
        with self._lock:
            results = ocr.predict(str(path))
        result = results[0] if isinstance(results, list) else next(iter(results))
        lines = _lines_from_result(result)
        if not lines:
            raise ValueError("PaddleOCR 未识别到文字")
        payload = _parse_invoice(lines)
        payload.update(
            {
                "document_type": "invoice",
                "_recognition_provider": "paddleocr_local",
                "_ocr_model": f"{self.det_model}+{self.rec_model}",
                "_ocr_text": "\n".join(line.text for line in lines),
                "_ocr_average_confidence": round(sum(line.score for line in lines) / len(lines), 4),
                "_model_latency_ms": round((time.perf_counter() - started) * 1000),
            }
        )
        return payload

    def test_connection(self) -> dict[str, Any]:
        self._ensure_ocr()
        return {
            "ok": True,
            "provider": "paddleocr_local",
            "model": f"{self.det_model}+{self.rec_model}",
            "device": self.device,
        }

    def _ensure_ocr(self) -> Any:
        if self._ocr is not None:
            return self._ocr
        _configure_runtime(self.cpu_threads)
        from paddleocr import PaddleOCR

        self._ocr = PaddleOCR(
            device=self.device,
            enable_mkldnn=False,
            text_detection_model_name=self.det_model,
            text_recognition_model_name=self.rec_model,
            use_doc_orientation_classify=False,
            use_doc_unwarping=False,
            use_textline_orientation=False,
        )
        return self._ocr


def _configure_runtime(cpu_threads: int) -> None:
    project_root = Path(__file__).resolve().parent.parent
    configured_cache = Path(os.getenv("PADDLE_PDX_CACHE_HOME", "runtime/paddle-models"))
    cache_root = configured_cache if configured_cache.is_absolute() else project_root / configured_cache
    configured_user = Path(os.getenv("PADDLE_USER_HOME", "runtime/paddle-home"))
    user_root = configured_user if configured_user.is_absolute() else project_root / configured_user
    cache_root.mkdir(parents=True, exist_ok=True)
    user_root.mkdir(parents=True, exist_ok=True)
    os.environ["PADDLE_PDX_CACHE_HOME"] = str(cache_root)
    os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")
    os.environ.setdefault("PADDLE_PDX_CPU_NUM_THREADS", str(cpu_threads))
    # Paddle's legacy dataset module creates ~/.cache/paddle at import time.
    # Redirect only the local OCR process to a project-owned writable location.
    if os.name == "nt":
        os.environ["USERPROFILE"] = str(user_root)


def _lines_from_result(result: Any) -> list[OCRLine]:
    data = result.json if hasattr(result, "json") else result
    if isinstance(data, str):
        import json

        data = json.loads(data)
    payload = data.get("res", data) if isinstance(data, dict) else {}
    texts = payload.get("rec_texts") or []
    scores = payload.get("rec_scores") or []
    polygons = payload.get("rec_polys") or payload.get("dt_polys") or []
    lines: list[OCRLine] = []
    for index, text in enumerate(texts):
        value = str(text).strip()
        if not value:
            continue
        score = float(scores[index]) if index < len(scores) else 0.0
        polygon = polygons[index] if index < len(polygons) else []
        points = [(float(point[0]), float(point[1])) for point in polygon if len(point) >= 2]
        center_x = sum(point[0] for point in points) / len(points) if points else float(index)
        center_y = sum(point[1] for point in points) / len(points) if points else float(index)
        lines.append(OCRLine(value, score, center_x, center_y))
    return sorted(lines, key=lambda line: (line.center_y, line.center_x))


def _parse_invoice(lines: list[OCRLine]) -> dict[str, Any]:
    joined = "\n".join(line.text for line in lines)
    page_mid = max((line.center_x for line in lines), default=1.0) / 2
    names = _side_values(lines, r"名称\s*[:：]\s*(.+)", page_mid)
    tax_ids = _side_values(lines, r"(?:统一社会信用代码|纳税人识别号)\s*[:：]\s*([0-9A-Z]{8,30})", page_mid)

    invoice_number = _first_match(joined, r"发票号码\s*[:：]?\s*([0-9A-Z]{8,30})")
    date_match = re.search(r"开票日期\s*[:：]?\s*(20\d{2})年(\d{1,2})月(\d{1,2})日", joined)
    issue_date = None
    if date_match:
        year, month, day = date_match.groups()
        issue_date = f"{year}-{int(month):02d}-{int(day):02d}"

    amounts = _amounts(lines)
    items = []
    for line in lines:
        if line.text.startswith("*") and len(line.text) > 2:
            items.append({"name": line.text, "category": None, "amount_without_tax": None, "tax_amount": None})

    invoice_type = "电子发票" if "电子发" in joined else "发票"
    if "专用发票" in joined:
        invoice_type = "增值税专用发票"
    elif "普通发票" in joined or "普发票" in joined:
        invoice_type = "增值税普通发票"

    return {
        "invoice_type": invoice_type,
        "invoice_number": invoice_number,
        "issue_date": issue_date,
        "buyer_name": names[0],
        "buyer_tax_id": tax_ids[0],
        "seller_name": names[1],
        "seller_tax_id": tax_ids[1],
        "amount_without_tax": amounts[0],
        "tax_amount": amounts[1],
        "total_amount": amounts[2],
        "category_suggestion": None,
        "items": items,
    }


def _side_values(lines: list[OCRLine], pattern: str, page_mid: float) -> tuple[str | None, str | None]:
    values: dict[str, str] = {}
    for line in lines:
        matched = re.search(pattern, line.text, flags=re.IGNORECASE)
        if not matched:
            continue
        value = matched.group(1).strip()
        side = "buyer" if line.center_x < page_mid else "seller"
        values.setdefault(side, value)
    return values.get("buyer"), values.get("seller")


def _amounts(lines: list[OCRLine]) -> tuple[float | None, float | None, float | None]:
    total: float | None = None
    for line in lines:
        if "小写" in line.text:
            values = _money_values(line.text)
            if values:
                total = values[-1]
                break

    total_labels = [line for line in lines if line.text in {"合", "计", "合计"}]
    subtotal_tax: list[float] = []
    if total_labels:
        total_y = sum(line.center_y for line in total_labels) / len(total_labels)
        page_mid = max((line.center_x for line in lines), default=1.0) / 2
        amount_lines = [
            line
            for line in lines
            if line.center_x > page_mid and abs(line.center_y - total_y) <= 25 and _money_values(line.text)
        ]
        for line in sorted(amount_lines, key=lambda value: value.center_x):
            subtotal_tax.extend(_money_values(line.text))
    if total is None and subtotal_tax:
        total = round(sum(subtotal_tax[:2]), 2)
    subtotal = subtotal_tax[0] if subtotal_tax else None
    tax = subtotal_tax[1] if len(subtotal_tax) > 1 else None
    return subtotal, tax, total


def _money_values(text: str) -> list[float]:
    values: list[float] = []
    for matched in re.finditer(r"(?<![\d.])(?:[¥￥]\s*)?([\d,]+\.\d{1,2})(?!\d)", text):
        try:
            values.append(float(matched.group(1).replace(",", "")))
        except ValueError:
            continue
    return values


def _first_match(text: str, pattern: str) -> str | None:
    matched = re.search(pattern, text, flags=re.IGNORECASE)
    return matched.group(1) if matched else None
