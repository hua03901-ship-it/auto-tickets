from __future__ import annotations

import io
import json
import urllib.request

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import create_app
from app.paddle_order import PaddleXOrderRecognizer
from app.paddle_serve import PaddleXHttpRecognizer, _lines_from_http_page
from app.paddle_invoice import _parse_invoice
from app.recognition import StructuredRecognizer


def make_client(tmp_path):
    settings = Settings(
        data_root=Settings().data_root,
        runtime_root=tmp_path / "runtime",
        allow_file_moves=False,
    )
    database = Database(settings.database_path)
    return TestClient(create_app(settings, database))


def _sample_pruned():
    rows = [
        ("电子发票（普通发票）", 0.99, 500, 20),
        ("发票号码：26957000000088043055", 0.99, 900, 50),
        ("开票日期：2026年03月24日", 0.99, 900, 80),
        ("名称：成都橘汁儿科技有限公司", 0.98, 250, 150),
        ("名称：深圳嘉立创科技集团股份有限公司", 0.98, 850, 150),
        ("统一社会信用代码/纳税人识别号：91510105MAEOFU27X2", 0.98, 250, 180),
        ("统一社会信用代码/纳税人识别号：91440300795432869Y", 0.98, 850, 180),
        ("*齿轮*导向轴", 0.99, 200, 300),
        ("合", 0.99, 100, 500),
        ("计", 0.99, 150, 500),
        ("¥521.17", 0.99, 700, 500),
        ("￥67.75", 0.99, 950, 500),
        ("价税合计(大写)", 0.99, 200, 550),
        ("（小写）¥588.92", 0.99, 900, 580),
    ]
    texts, scores, boxes = [], [], []
    for text, score, cx, cy in rows:
        texts.append(text)
        scores.append(score)
        boxes.append([cx - 60, cy - 10, cx + 60, cy + 10])
    return {"rec_texts": texts, "rec_scores": scores, "rec_boxes": boxes}


def test_http_page_lines_parse_invoice_fields():
    lines = _lines_from_http_page(_sample_pruned())
    assert len(lines) == len(_sample_pruned()["rec_texts"])
    payload = _parse_invoice(lines)
    assert payload["invoice_number"] == "26957000000088043055"
    assert payload["issue_date"] == "2026-03-24"
    assert payload["buyer_name"] == "成都橘汁儿科技有限公司"
    assert payload["seller_name"] == "深圳嘉立创科技集团股份有限公司"
    assert payload["total_amount"] == 588.92


def test_paddle_serve_recognizer_builds_invoice_payload(tmp_path, monkeypatch):
    invoice_pdf = tmp_path / "invoice.pdf"
    invoice_pdf.write_bytes(b"%PDF-1.4 fake")

    def fake_urlopen(request, timeout=180):
        assert "/ocr" in str(request.full_url)
        body = json.loads(request.data.decode("utf-8"))
        assert body["fileType"] == 0
        assert body["file"]
        response_payload = {"logId": "x", "errorCode": 0, "result": {"ocrResults": [{"prunedResult": _sample_pruned()}]}}
        return io.BytesIO(json.dumps(response_payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    recognizer = PaddleXHttpRecognizer(base_url="http://192.168.50.129:8083", model_name="PP-OCRv6_small")
    result = recognizer.recognize(invoice_pdf)
    assert result["document_type"] == "invoice"
    assert result["_recognition_provider"] == "paddle_serve"
    assert result["invoice_number"] == "26957000000088043055"
    assert result["_model_latency_ms"] is not None


def _order_pruned():
    rows = [
        ("淘宝订单", 0.99, 300, 100),
        ("商品：螺丝 支架", 0.99, 300, 200),
        ("实付款", 0.99, 100, 300),
        ("¥303.86^", 0.99, 300, 300),
        ("已发货", 0.99, 300, 360),
    ]
    texts, scores, boxes = [], [], []
    for text, score, cx, cy in rows:
        texts.append(text)
        scores.append(score)
        boxes.append([cx - 80, cy - 12, cx + 80, cy + 12])
    return {"rec_texts": texts, "rec_scores": scores, "rec_boxes": boxes}


def test_paddle_serve_order_recognizer_parses_amount_locally(tmp_path, monkeypatch):
    order_png = tmp_path / "order.png"
    order_png.write_bytes(b"fake-image")

    def fake_urlopen(request, timeout=180):
        assert "/ocr" in str(request.full_url)
        body = json.loads(request.data.decode("utf-8"))
        assert body["fileType"] == 1
        response_payload = {"logId": "x", "errorCode": 0, "result": {"ocrResults": [{"prunedResult": _order_pruned()}]}}
        return io.BytesIO(json.dumps(response_payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    recognizer = PaddleXOrderRecognizer(base_url="http://192.168.50.129:8083")
    result = recognizer.recognize(order_png)
    assert result["document_type"] == "order"
    # OCR noise (^) must not break the 实付款 label association
    assert result["orders"][0]["paid_amount"] == 303.86
    assert result["_recognition_provider"] == "paddle_serve"


def test_paddle_serve_order_recognizer_detects_invoice(tmp_path, monkeypatch):
    invoice_png = tmp_path / "invoice.png"
    invoice_png.write_bytes(b"fake-image")

    def fake_urlopen(request, timeout=180):
        texts = ["电子发票（普通发票）", "发票号码：26957000000088043055"]
        pruned = {
            "rec_texts": texts,
            "rec_scores": [0.99, 0.99],
            "rec_boxes": [[100, 50, 300, 70], [400, 50, 700, 70]],
        }
        response_payload = {"logId": "x", "errorCode": 0, "result": {"ocrResults": [{"prunedResult": pruned}]}}
        return io.BytesIO(json.dumps(response_payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    result = PaddleXOrderRecognizer(base_url="http://192.168.50.129:8083").recognize(invoice_png)
    assert result["document_type"] == "invoice"


def test_structured_recognizer_selects_paddle_serve_clients():
    recognizer = StructuredRecognizer(
        invoice_config={
            "provider": "paddle_serve",
            "base_url": "http://192.168.50.129:8083",
            "model_name": "PP-OCRv6 small",
            "api_key": "",
        },
        multimodal_config={
            "provider": "paddle_serve",
            "base_url": "http://192.168.50.129:8083",
            "model_name": "PP-OCRv6 small",
            "api_key": "",
        },
    )
    assert isinstance(recognizer.invoice_client, PaddleXHttpRecognizer)
    assert isinstance(recognizer.multimodal_client, PaddleXOrderRecognizer)


def test_model_config_test_connection_uses_paddle_serve(tmp_path, monkeypatch):
    class FakeClient:
        def __init__(self, *, base_url, model_name=""):
            assert base_url == "http://192.168.50.129:8083"
            assert model_name == "PP-OCRv6 small"

        def test_connection(self):
            return {"ok": True, "message": "服务连接成功", "content": "PaddleX OCR / PP-OCRv6 small", "latency_ms": 5}

    monkeypatch.setattr("app.main.PaddleXHttpRecognizer", FakeClient)
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/model-configs",
            json={
                "model_type": "invoice",
                "name": "局域网 GPU OCR",
                "provider": "paddle_serve",
                "base_url": "http://192.168.50.129:8083",
                "model_name": "PP-OCRv6 small",
            },
        )
        assert created.status_code == 201
        response = client.post(f"/api/model-configs/{created.json()['id']}/test")
        assert response.status_code == 200
        assert response.json()["ok"] is True
