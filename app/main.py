from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import shutil

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, settings
from app.db import Database
from app.demo_data import seed_demo
from app.ingestion import BatchScanner
from app.finalization import finalize_batch
from app.model_client import OpenAICompatibleClient
from app.paddle_invoice import PaddleInvoiceRecognizer
from app.paddle_serve import PaddleXHttpRecognizer
from app.scan_jobs import ScanJobManager
from app.schemas import (
    BatchConfirm,
    ItemReviewUpdate,
    MatchCreate,
    MatchItemAdd,
    MatchUpdate,
    ModelConfigCreate,
    ModelConfigUpdate,
)


STATIC_ROOT = Path(__file__).resolve().parent / "static"


def create_app(app_settings: Settings = settings, app_database: Database | None = None) -> FastAPI:
    database = app_database or Database(app_settings.database_path)
    scan_jobs = ScanJobManager(lambda: BatchScanner(database, app_settings))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        app_settings.runtime_root.mkdir(parents=True, exist_ok=True)
        database.initialize()
        seed_demo(database, app_settings)
        yield

    application = FastAPI(title="Auto Tickets", version="0.1.0", lifespan=lifespan)
    application.mount("/static", StaticFiles(directory=STATIC_ROOT), name="static")

    @application.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC_ROOT / "index.html")

    @application.get("/admin/models", include_in_schema=False)
    def model_admin() -> FileResponse:
        return FileResponse(STATIC_ROOT / "models.html")

    @application.get("/api/health")
    def health() -> dict[str, object]:
        return {
            "status": "ok",
            "recognition_provider": app_settings.recognition_provider,
            "file_moves_enabled": app_settings.allow_file_moves,
        }

    @application.get("/api/people")
    def people() -> dict[str, list[str]]:
        folder_root = app_settings.data_root / "未分类"
        folder_people = [path.name for path in folder_root.iterdir() if path.is_dir()] if folder_root.is_dir() else []
        return {"people": sorted(set(database.people()) | set(folder_people))}

    @application.post("/api/batches/scan/{person}", status_code=202)
    def scan_unclassified_person(person: str) -> dict[str, object]:
        try:
            job, started = scan_jobs.start(person)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"job": job.payload(), "started": started}

    @application.get("/api/batches/scan/{person}/status")
    def scan_status(person: str) -> dict[str, object]:
        return {"job": scan_jobs.get(person)}

    @application.post("/api/batches/scan/{person}/cancel")
    def cancel_scan(person: str) -> dict[str, object]:
        job = scan_jobs.cancel(person)
        return {"ok": bool(job), "job": job.payload() if job else None}

    @application.get("/api/model-configs")
    def list_model_configs(model_type: str | None = None) -> dict[str, list[dict]]:
        try:
            configs = database.list_model_configs(model_type)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"configs": configs}

    @application.post("/api/model-configs", status_code=201)
    def create_model_config(payload: ModelConfigCreate) -> dict[str, int]:
        try:
            config_id = database.create_model_config(payload.model_dump())
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"id": config_id}

    @application.put("/api/model-configs/{config_id}")
    def update_model_config(config_id: int, payload: ModelConfigUpdate) -> dict[str, bool]:
        try:
            database.update_model_config(config_id, payload.model_dump())
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @application.post("/api/model-configs/{config_id}/activate")
    def activate_model_config(config_id: int) -> dict[str, bool]:
        try:
            database.activate_model_config(config_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @application.delete("/api/model-configs/{config_id}")
    def delete_model_config(config_id: int) -> dict[str, bool]:
        try:
            database.delete_model_config(config_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @application.post("/api/model-configs/{config_id}/test")
    def test_model_config(config_id: int) -> dict[str, object]:
        config = database.model_config_for_use(config_id)
        if not config:
            raise HTTPException(status_code=404, detail="未找到模型配置")
        if "paddleocr" in str(config.get("provider", "")).lower():
            try:
                result = PaddleInvoiceRecognizer().test_connection()
            except Exception as error:
                raise HTTPException(status_code=502, detail=f"本地 PaddleOCR 初始化失败：{error}") from error
            return {
                "ok": True,
                "status_code": 200,
                "message": "本地 PaddleOCR 初始化成功",
                "content": f"{result['model']} / {result['device']}",
                "latency_ms": None,
            }
        if str(config.get("provider", "")).lower() in {"paddle_serve", "paddlex", "paddlex_http", "paddle_http"} and config.get("base_url"):
            try:
                client = PaddleXHttpRecognizer(
                    base_url=config["base_url"], model_name=config.get("model_name", "")
                )
                result = client.test_connection()
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
            return {
                "ok": result["ok"],
                "status_code": 200 if result["ok"] else 502,
                "message": result["message"],
                "content": result.get("content", "")[:200],
                "latency_ms": result.get("latency_ms"),
            }
        try:
            client = OpenAICompatibleClient(
                base_url=config["base_url"], model_name=config["model_name"], api_key=config["api_key"]
            )
            result = client.test_connection()
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {
            "ok": result.ok,
            "status_code": result.status_code,
            "message": result.message,
            "content": result.content[:200],
            "latency_ms": result.latency_ms,
        }

    @application.get("/api/review/{person}")
    def review(person: str) -> dict:
        payload = database.review_payload(person)
        if not payload:
            from app.db import CATEGORIES

            return {
                "batch": None,
                "categories": CATEGORIES,
                "matches": [],
                "unmatched_orders": [],
                "unmatched_invoices": [],
                "summary": {"orders": 0, "invoices": 0, "matched_groups": 0, "unmatched_orders": 0, "unmatched_invoices": 0, "needs_review": 0},
            }
        return payload

    @application.get("/api/history/{person}")
    def review_history(person: str) -> dict[str, list[dict]]:
        records = database.history_payload(person)
        for record in records:
            record["report_url"] = f"/api/history-files/{record['id']}/report"
        return {"records": records}

    @application.get("/api/history-files/{history_id}/report")
    def history_report(history_id: int) -> FileResponse:
        record = database.get_history(history_id)
        if not record:
            raise HTTPException(status_code=404, detail="未找到历史记录")
        path = Path(record["report_path"]).resolve()
        classified_root = app_settings.classified_root.resolve()
        if classified_root not in path.parents or not path.is_file():
            raise HTTPException(status_code=404, detail="核对完成表不存在")
        return FileResponse(path, filename=path.name)

    @application.post("/api/review/{person}/restore")
    def restore_review(person: str) -> dict[str, object]:
        restored = database.restore_deleted_documents(person)
        return {"ok": True, "restored": restored}

    @application.delete("/api/review/{person}")
    def clear_review(person: str) -> dict[str, object]:
        batch_keys = database.clear_batches_for_person(person)
        managed_root = app_settings.managed_files_root.resolve()
        removed_files = 0
        for batch_key in batch_keys:
            candidate = (managed_root / batch_key).resolve()
            if candidate.parent != managed_root:
                raise HTTPException(status_code=500, detail="批次托管路径校验失败")
            if candidate.is_dir():
                shutil.rmtree(candidate)
                removed_files += 1
        return {"ok": True, "removed_batches": len(batch_keys), "removed_managed_directories": removed_files}

    @application.get("/api/files/{document_id}")
    def preview_file(document_id: int) -> FileResponse:
        document = database.get_document(document_id)
        if not document:
            raise HTTPException(status_code=404, detail="未找到文件")
        path = Path(document["current_path"]).resolve()
        managed_root = app_settings.managed_files_root.resolve()
        if managed_root not in path.parents or not path.is_file():
            raise HTTPException(status_code=404, detail="文件不存在或不在托管目录")
        return FileResponse(
            path,
            media_type=document["mime_type"],
            filename=document["original_name"],
            content_disposition_type="inline",
        )

    @application.delete("/api/documents/{document_id}")
    def delete_document(document_id: int) -> dict[str, bool]:
        try:
            database.delete_document(document_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @application.post("/api/matches", status_code=201)
    def create_match(payload: MatchCreate) -> dict[str, int]:
        try:
            group_id = database.create_match(
                payload.person,
                payload.order_ids,
                payload.invoice_ids,
                payload.category,
                payload.reason,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"id": group_id}

    @application.patch("/api/matches/{group_id}")
    def update_match(group_id: int, payload: MatchUpdate) -> dict[str, bool]:
        try:
            database.update_match(group_id, payload.category, payload.reason, payload.status)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True}

    @application.delete("/api/matches/{group_id}")
    def delete_match(group_id: int) -> dict[str, bool]:
        try:
            database.delete_match(group_id)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {"ok": True}

    @application.post("/api/matches/{group_id}/items")
    def add_match_item(group_id: int, payload: MatchItemAdd) -> dict[str, bool]:
        try:
            database.add_match_item(group_id, payload.kind, payload.item_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True}

    @application.patch("/api/orders/{order_id}")
    def update_order_review(order_id: int, payload: ItemReviewUpdate) -> dict[str, bool]:
        try:
            database.update_item_review("orders", order_id, payload.category, payload.status, payload.amount_cents)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True}

    @application.patch("/api/invoices/{invoice_id}")
    def update_invoice_review(invoice_id: int, payload: ItemReviewUpdate) -> dict[str, bool]:
        try:
            database.update_item_review("invoices", invoice_id, payload.category, payload.status, payload.amount_cents)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"ok": True}

    @application.post("/api/batches/{batch_id}/confirm")
    def confirm_batch(batch_id: int, payload: BatchConfirm) -> dict[str, object]:
        try:
            result = finalize_batch(database, app_settings, batch_id)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        except RuntimeError as error:
            raise HTTPException(status_code=500, detail=str(error)) from error
        return {"ok": True, "dry_run": False, "files_moved": True, **result}

    return application


app = create_app()
