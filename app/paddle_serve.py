from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from app.paddle_invoice import OCRLine, _parse_invoice


class PaddleXHttpRecognizer:
    """Client for a LAN PaddleX OCR HTTP service (PP-OCRv6 small GPU, port 8083)."""

    def __init__(self, base_url: str, model_name: str = ""):
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        if not self.base_url:
            raise ValueError("未配置 OCR 服务地址")

    @property
    def endpoint(self) -> str:
        return f"{self.base_url}/ocr"

    def test_connection(self) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            with urllib.request.urlopen(f"{self.base_url}/health", timeout=10) as response:
                body = json.loads(response.read().decode("utf-8"))
            latency_ms = round((time.perf_counter() - started) * 1000)
        except Exception as error:
            return {"ok": False, "message": f"服务连接失败：{error}", "content": "", "latency_ms": None}
        if body.get("errorCode") not in (None, 0):
            return {
                "ok": False,
                "message": body.get("errorMsg") or "服务状态异常",
                "content": "",
                "latency_ms": latency_ms,
            }
        return {
            "ok": True,
            "message": "服务连接成功",
            "content": f"PaddleX OCR / {self.model_name or 'PP-OCRv6 small GPU'}",
            "latency_ms": latency_ms,
        }

    def recognize(self, path: Path) -> dict[str, Any]:
        file_type = 0 if path.suffix.lower() == ".pdf" else 1
        payload = {
            "file": base64.b64encode(path.read_bytes()).decode("ascii"),
            "fileType": file_type,
            "visualize": False,
            "useDocOrientationClassify": True,
        }
        started = time.perf_counter()
        request = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=180) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"OCR 服务返回 HTTP {error.code}：{detail}") from error
        except Exception as error:
            raise RuntimeError(f"OCR 服务请求失败：{error}") from error
        if data.get("errorCode") not in (None, 0):
            raise RuntimeError(data.get("errorMsg") or f"OCR 服务返回 errorCode={data.get('errorCode')}")

        pages = (data.get("result") or {}).get("ocrResults") or []
        if not pages:
            raise ValueError("OCR 服务未返回识别结果")
        lines: list[OCRLine] = []
        for page in pages:
            lines.extend(_lines_from_http_page(page.get("prunedResult") or {}))
        if not lines:
            raise ValueError("OCR 服务未识别到文字")

        result = _parse_invoice(lines)
        result.update(
            {
                "document_type": "invoice",
                "_recognition_provider": "paddle_serve",
                "_ocr_model": self.model_name or "PP-OCRv6_small",
                "_ocr_text": "\n".join(line.text for line in lines),
                "_ocr_average_confidence": round(sum(line.score for line in lines) / len(lines), 4),
                "_model_latency_ms": round((time.perf_counter() - started) * 1000),
            }
        )
        return result


def _lines_from_http_page(pruned: dict[str, Any]) -> list[OCRLine]:
    texts = pruned.get("rec_texts") or []
    scores = pruned.get("rec_scores") or []
    boxes = pruned.get("rec_boxes") or pruned.get("rec_polys") or []
    lines: list[OCRLine] = []
    for index, text in enumerate(texts):
        value = str(text).strip()
        if not value:
            continue
        score = float(scores[index]) if index < len(scores) else 0.0
        box = boxes[index] if index < len(boxes) else []
        points = _box_points(box)
        center_x = sum(point[0] for point in points) / len(points) if points else float(index)
        center_y = sum(point[1] for point in points) / len(points) if points else float(index)
        lines.append(OCRLine(value, score, center_x, center_y))
    return sorted(lines, key=lambda line: (line.center_y, line.center_x))


def _box_points(box: Any) -> list[tuple[float, float]]:
    """Accept both flat [x1, y1, x2, y2] boxes and nested [[x, y], ...] polygons."""
    if not box:
        return []
    flat: list[float] = []
    try:
        for value in box:
            if isinstance(value, (list, tuple)):
                flat.extend(float(item) for item in value)
            else:
                flat.append(float(value))
    except (TypeError, ValueError):
        return []
    if len(flat) < 4:
        return []
    if len(flat) == 4:
        return [(flat[0], flat[1]), (flat[2], flat[3])]
    return [(flat[index], flat[index + 1]) for index in range(0, len(flat) - 1, 2)]
