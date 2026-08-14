from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

INVOICE_MARKERS = ("发票号码", "电子发票", "价税合计", "统一社会信用代码", "纳税人识别号")

_MONEY = re.compile(r"[¥￥]?\s*([-−]?\d{1,7}(?:\.\d{1,2})?)")
_LABELS = (
    (re.compile(r"实付款|实付金额|支付金额|实付"), 165),
    (re.compile(r"合计|总计|共计|应付"), 115),
    (re.compile(r"转账|收款|已收款|支付成功|交易成功|使用.*支付|付款"), 105),
)
_NEGATIVE = ("优惠", "共减", "立减", "运费", "原价", "到手", "单价", "成长值", "小计", "金额", "待支付", "支付中", "待付款", "未付款", "付款方式")
_DATE = re.compile(r"\d{4}\s*[年/-]\s*\d{1,2}\s*[月/-]\s*\d{1,2}|[0-9]{1,2}:[0-9]{2}")


class PaddleXOrderRecognizer:
    """LAN order recognition using the PaddleX OCR endpoint plus local amount parsing.

    The remote /recognize rule engine is unreliable with OCR noise (e.g. extra
    trailing characters), so this client reads raw OCR text/boxes from /ocr and
    applies an improved coordinate-aware parser that links "实付款/合计" labels
    to the amount on the same or next text line.
    """

    def __init__(self, base_url: str, model_name: str = ""):
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        if not self.base_url:
            raise ValueError("未配置订单识别服务地址")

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
            return {"ok": False, "message": body.get("errorMsg") or "服务状态异常", "content": "", "latency_ms": latency_ms}
        return {
            "ok": True,
            "message": "服务连接成功",
            "content": f"订单识别 / {self.model_name or 'PP-OCRv6 small GPU'}",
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
        entries: list[dict[str, Any]] = []
        for page in pages:
            entries.extend(_entries_from_page(page.get("prunedResult") or {}))
        if not entries:
            raise ValueError("OCR 服务未识别到文字")

        joined = " ".join(entry["text"] for entry in entries)
        if any(marker in joined for marker in INVOICE_MARKERS):
            return {"document_type": "invoice"}

        best = _parse_best_amount(entries)
        if not best:
            raise ValueError("未能在截图中定位实付/合计/转账金额，请人工确认")
        return {
            "document_type": "order",
            "_recognition_provider": "paddle_serve",
            "_ocr_model": self.model_name or "PP-OCRv6_small",
            "_ocr_text": "\n".join(entry["text"] for entry in entries),
            "_model_latency_ms": round((time.perf_counter() - started) * 1000),
            "orders": [
                {
                    "paid_amount": float(best["amount"]),
                    "refund_amount": 0,
                    "order_date": None,
                    "category_suggestion": None,
                    "notes": f"金额来源：{best['source'][:60]}",
                    "items": [],
                }
            ],
        }


def _entries_from_page(pruned: dict[str, Any]) -> list[dict[str, Any]]:
    texts = pruned.get("rec_texts") or []
    boxes = pruned.get("rec_boxes") or pruned.get("rec_polys") or []
    entries: list[dict[str, Any]] = []
    for index, text in enumerate(texts):
        value = str(text).strip()
        if not value:
            continue
        box = boxes[index] if index < len(boxes) else []
        points = _box_points(box)
        if len(points) < 2:
            continue
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        y1, y2 = min(ys), max(ys)
        entries.append(
            {
                "text": value,
                "y": (y1 + y2) / 2,
                "h": max(1.0, y2 - y1),
            }
        )
    return entries


def _box_points(box: Any) -> list[tuple[float, float]]:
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


def _parse_best_amount(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    ordered = sorted(entries, key=lambda entry: entry["y"])
    heights = sorted(entry["h"] for entry in entries if entry["h"] > 0)
    median = heights[len(heights) // 2] if heights else 20
    tolerance = max(8.0, median * 0.6)

    lines: list[dict[str, Any]] = []
    for entry in ordered:
        if not lines or abs(entry["y"] - lines[-1]["y"]) > tolerance:
            lines.append({"y": entry["y"], "entries": [entry]})
        else:
            lines[-1]["entries"].append(entry)
            count = len(lines[-1]["entries"])
            lines[-1]["y"] = (lines[-1]["y"] * (count - 1) + entry["y"]) / count

    best: dict[str, Any] | None = None
    for line_index, line in enumerate(lines):
        joined = " ".join(entry["text"] for entry in line["entries"])
        score = 0
        for pattern, value in _LABELS:
            if pattern.search(joined):
                score = max(score, value)
        if not score:
            continue
        for offset in range(0, 4):
            target_index = line_index + offset
            if target_index >= len(lines):
                break
            target = lines[target_index]
            if abs(target["y"] - line["y"]) > median * 3:
                break
            for entry in target["entries"]:
                for match in _MONEY.finditer(entry["text"]):
                    raw = match.group(1).replace("−", "-")
                    if not raw or not raw.replace(".", "").replace("-", "").isdigit():
                        continue
                    if _DATE.search(entry["text"]):
                        continue
                    before = entry["text"][max(0, match.start() - 1):match.start()]
                    after = entry["text"][match.end():match.end() + 1]
                    if before.isdigit() or after.isdigit():
                        continue
                    if re.search(r"[（(][^）)]*$", entry["text"][:match.start()]) and re.search(
                        r"^[^（(]*[）)]", entry["text"][match.end():]
                    ):
                        continue
                    amount = f"{abs(float(raw)):.2f}"
                    context = entry["text"][max(0, match.start() - 8):match.end() + 2]
                    if any(keyword in context for keyword in _NEGATIVE):
                        continue
                    if best is None or score > best["score"] or (score == best["score"] and offset < best["offset"]):
                        best = {"amount": amount, "score": score, "source": entry["text"], "offset": offset}
                    break
            if offset == 0 and best and best["score"] == score:
                break
    return best
