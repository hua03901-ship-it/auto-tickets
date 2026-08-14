from __future__ import annotations

import sqlite3
import zipfile

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.main import create_app
from app.model_client import ModelCallResult
from app.ingestion import BatchScanner
from app.paddle_invoice import OCRLine, _parse_invoice


def make_client(tmp_path):
    settings = Settings(
        data_root=Settings().data_root,
        runtime_root=tmp_path / "runtime",
        allow_file_moves=False,
    )
    database = Database(settings.database_path)
    return TestClient(create_app(settings, database))


def test_review_payload_and_file_preview(tmp_path):
    with make_client(tmp_path) as client:
        people = client.get("/api/people")
        assert people.status_code == 200
        assert "万家琦" in people.json()["people"]

        response = client.get("/api/review/万家琦")
        assert response.status_code == 200
        payload = response.json()
        assert payload["summary"] == {
            "orders": 15,
            "invoices": 11,
            "matched_groups": 6,
            "unmatched_orders": 9,
            "unmatched_invoices": 5,
            "needs_review": 20,
        }

        invoice_url = payload["matches"][0]["invoices"][0]["document"]["preview_url"]
        preview = client.get(invoice_url)
        assert preview.status_code == 200
        assert preview.headers["content-type"].startswith("application/pdf")
        assert preview.content.startswith(b"%PDF")


def test_manual_match_can_be_created_and_cancelled(tmp_path):
    with make_client(tmp_path) as client:
        before = client.get("/api/review/万家琦").json()
        order_id = before["unmatched_orders"][0]["id"]
        invoice_id = before["unmatched_invoices"][0]["id"]

        created = client.post(
            "/api/matches",
            json={
                "person": "万家琦",
                "order_ids": [order_id],
                "invoice_ids": [invoice_id],
                "category": "其他",
                "reason": "测试人工拖拽",
            },
        )
        assert created.status_code == 201
        group_id = created.json()["id"]

        duplicate = client.post(
            "/api/matches",
            json={
                "person": "万家琦",
                "order_ids": [order_id],
                "invoice_ids": [invoice_id],
                "category": "其他",
                "reason": "重复匹配应被拒绝",
            },
        )
        assert duplicate.status_code == 400
        assert "已有有效匹配" in duplicate.json()["detail"]

        after = client.get("/api/review/万家琦").json()
        assert after["summary"]["matched_groups"] == 7
        assert after["summary"]["unmatched_orders"] == 8
        assert after["summary"]["unmatched_invoices"] == 4

        deleted = client.delete(f"/api/matches/{group_id}")
        assert deleted.status_code == 200
        restored = client.get("/api/review/万家琦").json()
        assert restored["summary"]["unmatched_orders"] == 9
        assert restored["summary"]["unmatched_invoices"] == 5


def test_match_and_batch_review_confirmation(tmp_path):
    with make_client(tmp_path) as client:
        payload = client.get("/api/review/万家琦").json()
        group = payload["matches"][0]
        updated = client.patch(
            f"/api/matches/{group['id']}",
            json={"category": "装修工程", "reason": "人工已核验", "status": "confirmed"},
        )
        assert updated.status_code == 200
        refreshed = client.get("/api/review/万家琦").json()
        assert refreshed["matches"][0]["status"] == "confirmed"
        assert refreshed["summary"]["needs_review"] == 19

        order = refreshed["unmatched_orders"][0]
        reviewed_order = client.patch(
            f"/api/orders/{order['id']}", json={"category": "装修工程", "status": "confirmed"}
        )
        assert reviewed_order.status_code == 200
        reviewed_payload = client.get("/api/review/万家琦").json()
        assert reviewed_payload["summary"]["needs_review"] == 18

        confirmed = client.post(
            f"/api/batches/{payload['batch']['id']}/confirm", json={"dry_run": True}
        )
        assert confirmed.status_code == 400
        assert "组匹配未确认" in confirmed.json()["detail"]


def test_model_configs_keep_secrets_private_and_only_one_active(tmp_path):
    with make_client(tmp_path) as client:
        first = client.post(
            "/api/model-configs",
            json={
                "model_type": "invoice",
                "name": "主发票 OCR",
                "provider": "阿里云票据 OCR",
                "base_url": "https://ocr.example.test",
                "model_name": "invoice-v1",
                "app_id": "app-one",
                "region": "cn-shanghai",
                "api_key": "plain-access-id",
                "secret_key": "plain-secret-key",
                "activate": True,
            },
        )
        assert first.status_code == 201
        first_id = first.json()["id"]

        second = client.post(
            "/api/model-configs",
            json={
                "model_type": "invoice",
                "name": "备用发票 OCR",
                "provider": "腾讯云票据 OCR",
                "api_key": "second-access-id",
                "secret_key": "second-secret-key",
                "activate": True,
            },
        )
        assert second.status_code == 201
        second_id = second.json()["id"]

        configs = client.get("/api/model-configs?model_type=invoice").json()["configs"]
        assert len(configs) == 2
        assert sum(config["enabled"] for config in configs) == 1
        assert next(config for config in configs if config["id"] == second_id)["enabled"] is True
        assert next(config for config in configs if config["id"] == first_id)["enabled"] is False
        assert all("api_key" not in config and "secret_key" not in config for config in configs)
        assert all(config["api_key_configured"] for config in configs)

        activated = client.post(f"/api/model-configs/{first_id}/activate")
        assert activated.status_code == 200
        switched = client.get("/api/model-configs?model_type=invoice").json()["configs"]
        assert next(config for config in switched if config["id"] == first_id)["enabled"] is True
        assert next(config for config in switched if config["id"] == second_id)["enabled"] is False

        with sqlite3.connect(tmp_path / "runtime" / "auto_tickets.db") as connection:
            encrypted = connection.execute(
                "SELECT api_key_ciphertext, secret_key_ciphertext FROM model_configs WHERE id = ?",
                (first_id,),
            ).fetchone()
        assert "plain-access-id" not in encrypted[0]
        assert "plain-secret-key" not in encrypted[1]


def test_model_config_update_preserves_saved_credentials(tmp_path):
    database = Database(tmp_path / "runtime" / "auto_tickets.db")
    settings = Settings(data_root=Settings().data_root, runtime_root=tmp_path / "runtime")
    with TestClient(create_app(settings, database)) as client:
        created = client.post(
            "/api/model-configs",
            json={
                "model_type": "multimodal",
                "name": "视觉模型",
                "provider": "OpenAI 兼容接口",
                "api_key": "keep-this-key",
            },
        )
        config_id = created.json()["id"]
        updated = client.put(
            f"/api/model-configs/{config_id}",
            json={
                "name": "视觉模型（更新）",
                "provider": "OpenAI 兼容接口",
                "base_url": "https://vision.example.test/v1",
                "model_name": "vision-v2",
            },
        )
        assert updated.status_code == 200
        active = database.active_model_config("multimodal")
        assert active is None
        database.activate_model_config(config_id)
        active = database.active_model_config("multimodal")
        assert active["api_key"] == "keep-this-key"
        assert active["name"] == "视觉模型（更新）"


def test_model_connection_endpoint_never_returns_credentials(tmp_path, monkeypatch):
    class FakeClient:
        def __init__(self, *, base_url, model_name, api_key):
            assert base_url == "https://models.example.test/v1"
            assert model_name == "vision-test"
            assert api_key == "private-test-key"

        def test_connection(self):
            return ModelCallResult(True, 200, "连接成功", "OK", 123)

    monkeypatch.setattr("app.main.OpenAICompatibleClient", FakeClient)
    with make_client(tmp_path) as client:
        created = client.post(
            "/api/model-configs",
            json={
                "model_type": "multimodal",
                "name": "连接测试",
                "provider": "OpenAI 兼容接口",
                "base_url": "https://models.example.test/v1",
                "model_name": "vision-test",
                "api_key": "private-test-key",
            },
        )
        response = client.post(f"/api/model-configs/{created.json()['id']}/test")
        assert response.status_code == 200
        assert response.json() == {
            "ok": True,
            "status_code": 200,
            "message": "连接成功",
            "content": "OK",
            "latency_ms": 123,
        }
        assert "private-test-key" not in response.text


def test_scanner_imports_zip_keeps_logical_order_items_and_auto_matches(tmp_path, monkeypatch):
    input_dir = tmp_path / "数据存放" / "未分类" / "测试人员"
    input_dir.mkdir(parents=True)
    with zipfile.ZipFile(input_dir / "mixed.zip", "w") as archive:
        archive.writestr("orders/order.png", b"not-a-real-image")
        archive.writestr("invoices/invoice.pdf", b"not-a-real-pdf")

    class FakeRecognizer:
        def __init__(self, invoice_config, multimodal_config):
            pass

        def recognize_image(self, path):
            return {
                "document_type": "order",
                "_model_latency_ms": 10,
                "orders": [
                    {
                        "paid_amount": 100,
                        "refund_amount": 0,
                        "order_date": "2026-08-01",
                        "category_suggestion": "装修工程",
                        "notes": "测试订单",
                        "items": [
                            {"item_name": "螺丝", "quantity": 2, "line_amount": 40},
                            {"item_name": "支架", "quantity": 1, "line_amount": 60},
                        ],
                    }
                ],
            }

        def recognize_invoice(self, path):
            return {
                "document_type": "invoice",
                "_model_latency_ms": 12,
                "invoice_type": "电子发票（普通发票）",
                "invoice_number": "123456",
                "issue_date": "2026-08-01",
                "buyer_name": "测试公司",
                "buyer_tax_id": "tax-id",
                "total_amount": 100,
                "category_suggestion": "装修工程",
                "items": [{"name": "螺丝及支架", "amount_without_tax": 99, "tax_amount": 1}],
            }

    monkeypatch.setattr("app.ingestion.StructuredRecognizer", FakeRecognizer)
    rendered_pdf = tmp_path / "rendered-invoice.png"
    rendered_pdf.write_bytes(b"rendered")
    monkeypatch.setattr("app.ingestion._render_pdf", lambda *_: rendered_pdf)
    scan_settings = Settings(project_root=tmp_path, data_root=tmp_path / "数据存放", runtime_root=tmp_path / "runtime")
    database = Database(scan_settings.database_path)
    database.initialize()
    monkeypatch.setattr(database, "active_model_config", lambda _: {"base_url": "x", "model_name": "x", "api_key": "x"})

    result = BatchScanner(database, scan_settings).scan_person("测试人员")
    assert result.documents == 2
    assert result.orders == 1
    assert result.invoices == 1
    assert result.matches == 1
    payload = database.review_payload("测试人员")
    assert payload["summary"]["matched_groups"] == 1
    assert payload["matches"][0]["orders"][0]["items"] == [
        {"item_name": "螺丝", "quantity": 2, "line_amount": 40},
        {"item_name": "支架", "quantity": 1, "line_amount": 60},
    ]


def test_clear_person_review_removes_batches_but_returns_empty_review(tmp_path):
    with make_client(tmp_path) as client:
        before = client.get("/api/review/万家琦").json()
        assert before["summary"]["orders"] == 15
        cleared = client.delete("/api/review/万家琦")
        assert cleared.status_code == 200
        assert cleared.json()["removed_batches"] == 1
        after = client.get("/api/review/万家琦").json()
        assert after["batch"] is None
        assert after["summary"] == {
            "orders": 0,
            "invoices": 0,
            "matched_groups": 0,
            "unmatched_orders": 0,
            "unmatched_invoices": 0,
            "needs_review": 0,
        }


def test_deleted_document_can_be_restored_via_refresh(tmp_path):
    with make_client(tmp_path) as client:
        payload = client.get("/api/review/万家琦").json()
        order = payload["unmatched_orders"][0]
        document_id = order["document"]["id"]
        orders_before = payload["summary"]["orders"]

        deleted = client.delete(f"/api/documents/{document_id}")
        assert deleted.status_code == 200
        after_delete = client.get("/api/review/万家琦").json()
        assert after_delete["summary"]["orders"] < orders_before
        assert all(item["document"]["id"] != document_id for item in after_delete["unmatched_orders"])

        restored = client.post("/api/review/万家琦/restore")
        assert restored.status_code == 200
        assert restored.json()["restored"] == 1
        after_restore = client.get("/api/review/万家琦").json()
        assert after_restore["summary"]["orders"] == orders_before
        assert any(item["document"]["id"] == document_id for item in after_restore["unmatched_orders"])

        # 恢复后再删应再次隐藏，且重复删除被拒绝
        client.delete(f"/api/documents/{document_id}")
        second = client.delete(f"/api/documents/{document_id}")
        assert second.status_code == 404


def test_paddle_invoice_parser_extracts_standard_invoice_fields():
    lines = [
        OCRLine("电子发票（普通发票）", 0.99, 500, 20),
        OCRLine("发票号码：26957000000088043055", 0.99, 900, 50),
        OCRLine("开票日期：2026年03月24日", 0.99, 900, 80),
        OCRLine("名称：成都橘汁儿科技有限公司", 0.98, 250, 150),
        OCRLine("名称：深圳嘉立创科技集团股份有限公司", 0.98, 850, 150),
        OCRLine("统一社会信用代码/纳税人识别号：91510105MAEOFU27X2", 0.98, 250, 180),
        OCRLine("统一社会信用代码/纳税人识别号：91440300795432869Y", 0.98, 850, 180),
        OCRLine("*齿轮*导向轴", 0.99, 200, 300),
        OCRLine("合", 0.99, 100, 500),
        OCRLine("计", 0.99, 150, 500),
        OCRLine("¥521.17", 0.99, 700, 500),
        OCRLine("￥67.75", 0.99, 950, 500),
        OCRLine("价税合计(大写)", 0.99, 200, 550),
        OCRLine("（小写）¥588.92", 0.99, 900, 580),
    ]

    payload = _parse_invoice(lines)

    assert payload["invoice_number"] == "26957000000088043055"
    assert payload["issue_date"] == "2026-03-24"
    assert payload["buyer_name"] == "成都橘汁儿科技有限公司"
    assert payload["seller_name"] == "深圳嘉立创科技集团股份有限公司"
    assert payload["amount_without_tax"] == 521.17
    assert payload["tax_amount"] == 67.75
    assert payload["total_amount"] == 588.92
