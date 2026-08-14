from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor, FIRST_COMPLETED, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from itertools import combinations
from pathlib import Path
from typing import Any, Callable

from app.config import Settings
from app.db import CATEGORIES, Database, utc_now
from app.recognition import StructuredRecognizer


SUPPORTED_IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
MAX_ARCHIVE_FILES = 1000
MAX_ARCHIVE_BYTES = 250 * 1024 * 1024
SCAN_WORKERS = 20


class ScanCancelled(Exception):
    pass


@dataclass
class ImportedFile:
    path: Path
    source_reference: str
    initial_kind: str


@dataclass
class ScanResult:
    batch_id: int
    batch_key: str
    documents: int
    orders: int
    invoices: int
    matches: int
    errors: list[str]


class BatchScanner:
    def __init__(self, database: Database, settings: Settings):
        self.database = database
        self.settings = settings

    def scan_person(
        self, person: str, progress: Callable[[str, int, int], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> ScanResult:
        person = person.strip()
        input_dir = self.settings.data_root / "未分类" / person
        if not input_dir.is_dir():
            raise ValueError("未找到该人员的未分类目录")
        invoice_config = self.database.active_model_config("invoice")
        if not invoice_config:
            raise ValueError("请先在模型管理后台启用发票模型")

        batch_key = _batch_key(person)
        target_root = self.settings.managed_files_root / batch_key
        imported = _import_input_files(input_dir, target_root)
        if not imported:
            raise ValueError("未分类目录中没有可识别的图片、PDF 或 ZIP 文件")
        needs_multimodal = any(item.initial_kind == "order" for item in imported)
        vision_config = self.database.active_model_config("multimodal")
        if needs_multimodal and not vision_config:
            raise ValueError("当前批次包含订单图片，请先在模型管理后台启用多模态模型")

        self._report_progress(progress, "recognizing", 0, len(imported))

        recognizer = StructuredRecognizer(invoice_config, vision_config)
        recognized: list[dict[str, Any] | None] = [None] * len(imported)
        errors: list[str] = []
        completed = 0
        pending = list(enumerate(imported, 1))
        in_flight: set = set()

        def process_one(index: int, item: ImportedFile) -> dict[str, Any]:
            try:
                return self._recognize_file(recognizer, item, batch_key, index)
            except Exception as error:
                return {
                    "file": item,
                    "kind": "unknown",
                    "metadata": {"recognition_error": str(error)},
                    "orders": [],
                    "invoice": None,
                    "_error": f"{item.path.name}：{error}",
                }

        with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as executor:
            futures: dict[Any, tuple[int, ImportedFile]] = {}
            while pending or in_flight:
                while len(in_flight) < SCAN_WORKERS and pending and not (cancelled and cancelled()):
                    index, item = pending.pop(0)
                    future = executor.submit(process_one, index, item)
                    futures[future] = (index, item)
                    in_flight.add(future)
                if not in_flight:
                    break
                done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                for future in done:
                    index, item = futures.pop(future)
                    record = future.result()
                    if record.get("_error"):
                        errors.append(record.pop("_error"))
                    recognized[index - 1] = record
                    completed += 1
                    self._report_progress(progress, "recognizing", completed, len(imported))
                    if cancelled and cancelled():
                        for remaining in list(in_flight):
                            remaining.cancel()
                        in_flight.clear()
                        break

        if cancelled and cancelled():
            shutil.rmtree(target_root, ignore_errors=True)
            raise ScanCancelled()
        self._report_progress(progress, "saving", len(imported), len(imported))
        result = self._store_batch(person, batch_key, recognized, errors)
        self._report_progress(progress, "completed", len(imported), len(imported))
        return result

    @staticmethod
    def _report_progress(
        callback: Callable[[str, int, int], None] | None, phase: str, completed: int, total: int
    ) -> None:
        if callback is None:
            return
        try:
            callback(phase, completed, total)
        except Exception:
            # Progress reporting must never interrupt recognition or persistence.
            pass

    def retry_failed_pdfs(self, batch_id: int) -> ScanResult:
        invoice_config = self.database.active_model_config("invoice")
        if not invoice_config:
            raise ValueError("请先在模型管理后台启用发票模型")
        vision_config = self.database.active_model_config("multimodal")
        with self.database.connect() as connection:
            batch = connection.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise ValueError("未找到批次")
            documents = connection.execute(
                """
                SELECT d.* FROM documents d
                LEFT JOIN invoices i ON i.document_id = d.id
                WHERE d.batch_id = ? AND d.kind = 'unknown' AND lower(d.current_path) LIKE '%.pdf' AND i.id IS NULL
                ORDER BY d.id
                """,
                (batch_id,),
            ).fetchall()
        if not documents:
            raise ValueError("当前批次没有待重试的 PDF 发票")

        recognizer = StructuredRecognizer(invoice_config, vision_config)
        successful: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []
        errors: list[str] = []
        for index, document in enumerate(documents, 1):
            item = ImportedFile(Path(document["current_path"]), document["source_reference"], "invoice")
            try:
                record = self._recognize_file(recognizer, item, batch["batch_key"], index)
                if record["kind"] != "invoice" or not record["invoice"]:
                    raise ValueError("PDF 未识别为发票")
                successful.append((document, record["invoice"], record["metadata"]))
            except Exception as error:
                errors.append(f"{item.path.name}：{error}")

        with self.database.connect() as connection:
            for document, invoice, metadata in successful:
                connection.execute(
                    "UPDATE documents SET kind = 'invoice', metadata_json = ? WHERE id = ?",
                    (json.dumps(metadata, ensure_ascii=False, separators=(",", ":")), document["id"]),
                )
                connection.execute(
                    """
                    INSERT INTO invoices(batch_id, document_id, invoice_number, invoice_type, buyer_name, buyer_tax_id,
                                         issue_date, item_name, total_cents, category_suggestion, extraction_note)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        document["id"],
                        invoice["invoice_number"],
                        invoice["invoice_type"],
                        invoice["buyer_name"],
                        invoice["buyer_tax_id"],
                        invoice["issue_date"],
                        invoice["item_name"],
                        invoice["total_cents"],
                        invoice["category"],
                        invoice["note"],
                    ),
                )
            _reclassify_connection(connection, batch_id)
            order_rows, invoice_rows = _unmatched_rows(connection, batch_id)
            match_count = _create_auto_matches(connection, batch_id, order_rows, invoice_rows)
            document_count = connection.execute("SELECT COUNT(*) AS count FROM documents WHERE batch_id = ?", (batch_id,)).fetchone()["count"]
            order_count = connection.execute("SELECT COUNT(*) AS count FROM orders WHERE batch_id = ?", (batch_id,)).fetchone()["count"]
            invoice_count = connection.execute("SELECT COUNT(*) AS count FROM invoices WHERE batch_id = ?", (batch_id,)).fetchone()["count"]
        return ScanResult(batch_id, batch["batch_key"], document_count, order_count, invoice_count, match_count, errors)

    def _recognize_file(
        self, recognizer: StructuredRecognizer, item: ImportedFile, batch_key: str, index: int
    ) -> dict[str, Any]:
        if item.path.suffix.lower() == ".pdf":
            image_path = _render_pdf(item.path, self.settings, batch_key, index)
            try:
                payload = recognizer.recognize_invoice(image_path)
            finally:
                image_path.unlink(missing_ok=True)
        else:
            payload = recognizer.recognize_image(item.path)

        document_type = str(payload.get("document_type") or "unknown").lower()
        metadata = {
            "model_latency_ms": payload.get("_model_latency_ms"),
            "recognized_type": document_type,
            "recognition_provider": payload.get("_recognition_provider"),
            "ocr_model": payload.get("_ocr_model"),
            "ocr_average_confidence": payload.get("_ocr_average_confidence"),
            "ocr_text": payload.get("_ocr_text"),
        }
        if document_type == "invoice":
            return {"file": item, "kind": "invoice", "metadata": metadata, "orders": [], "invoice": _invoice_data(payload)}
        if document_type == "order":
            return {"file": item, "kind": "order", "metadata": metadata, "orders": _order_data(payload), "invoice": None}
        raise ValueError("模型未能判断文件是订单截图还是发票")

    def _store_batch(
        self, person: str, batch_key: str, recognized: list[dict[str, Any]], errors: list[str]
    ) -> ScanResult:
        with self.database.connect() as connection:
            batch_id = int(
                connection.execute(
                    "INSERT INTO batches(batch_key, person, status, created_at) VALUES (?, ?, 'review', ?)",
                    (batch_key, person, utc_now()),
                ).lastrowid
            )
            order_rows: list[dict[str, Any]] = []
            invoice_rows: list[dict[str, Any]] = []
            for record in recognized:
                item: ImportedFile = record["file"]
                document_id = int(
                    connection.execute(
                        """
                        INSERT INTO documents(batch_id, kind, original_name, source_reference, current_path, sha256, mime_type, metadata_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            batch_id,
                            record["kind"],
                            item.path.name,
                            item.source_reference,
                            str(item.path),
                            _sha256(item.path),
                            _mime_type(item.path),
                            json.dumps(record["metadata"], ensure_ascii=False, separators=(",", ":")),
                        ),
                    ).lastrowid
                )
                for item_index, order in enumerate(record["orders"], 1):
                    order_id = int(
                        connection.execute(
                            """
                            INSERT INTO orders(batch_id, document_id, item_index, item_name, order_date, paid_cents,
                                               refund_cents, match_cents, category_suggestion, extraction_note, items_json)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                batch_id,
                                document_id,
                                item_index,
                                order["item_name"],
                                order["order_date"],
                                order["paid_cents"],
                                order["refund_cents"],
                                order["match_cents"],
                                order["category"],
                                order["note"],
                                json.dumps(order["items"], ensure_ascii=False, separators=(",", ":")),
                            ),
                        ).lastrowid
                    )
                    order_rows.append({**order, "id": order_id})
                invoice = record["invoice"]
                if invoice:
                    invoice_id = int(
                        connection.execute(
                            """
                            INSERT INTO invoices(batch_id, document_id, invoice_number, invoice_type, buyer_name, buyer_tax_id,
                                                 issue_date, item_name, total_cents, category_suggestion, extraction_note)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                batch_id,
                                document_id,
                                invoice["invoice_number"],
                                invoice["invoice_type"],
                                invoice["buyer_name"],
                                invoice["buyer_tax_id"],
                                invoice["issue_date"],
                                invoice["item_name"],
                                invoice["total_cents"],
                                invoice["category"],
                                invoice["note"],
                            ),
                        ).lastrowid
                    )
                    invoice_rows.append({**invoice, "id": invoice_id})
            _reclassify_connection(connection, batch_id)
            order_rows, invoice_rows = _unmatched_rows(connection, batch_id)
            match_count = _create_auto_matches(connection, batch_id, order_rows, invoice_rows)
        return ScanResult(batch_id, batch_key, len(recognized), len(order_rows), len(invoice_rows), match_count, errors)


def _invoice_data(payload: dict[str, Any]) -> dict[str, Any]:
    total_cents = _to_cents(payload.get("total_amount"))
    if total_cents is None or total_cents <= 0:
        raise ValueError("未识别到有效的价税合计")
    items = payload.get("items") if isinstance(payload.get("items"), list) else []
    item_names = [str(item.get("name")).strip() for item in items if isinstance(item, dict) and item.get("name")]
    return {
        "invoice_number": _text(payload.get("invoice_number"), "未识别"),
        "invoice_type": _text(payload.get("invoice_type"), "发票"),
        "buyer_name": _text(payload.get("buyer_name"), "未识别"),
        "buyer_tax_id": _text(payload.get("buyer_tax_id"), "未识别"),
        "issue_date": _date_or_none(payload.get("issue_date")),
        "item_name": "、".join(item_names[:5]) or "未识别商品或服务",
        "total_cents": total_cents,
        "category": _category(payload.get("category_suggestion"), " ".join(item_names)),
        "note": _latency_note(payload),
    }


def _order_data(payload: dict[str, Any]) -> list[dict[str, Any]]:
    values = payload.get("orders")
    if not isinstance(values, list) or not values:
        raise ValueError("未识别到逻辑订单")
    result: list[dict[str, Any]] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        paid_cents = _to_cents(value.get("paid_amount"))
        refund_cents = _to_cents(value.get("refund_amount")) or 0
        if paid_cents is None or paid_cents <= 0:
            continue
        match_cents = paid_cents - refund_cents
        if match_cents <= 0:
            raise ValueError("订单退款金额不应大于等于实付金额")
        items = _normalize_items(value.get("items"))
        item_name = "、".join(item["item_name"] for item in items[:4]) or "未识别商品或服务"
        note = _text(value.get("notes"), "")
        latency = _latency_note(payload)
        if latency:
            note = "；".join(part for part in [note, latency] if part)
        result.append(
            {
                "item_name": item_name,
                "order_date": _date_or_none(value.get("order_date")),
                "paid_cents": paid_cents,
                "refund_cents": refund_cents,
                "match_cents": match_cents,
                "category": _category(value.get("category_suggestion"), item_name),
                "note": note,
                "items": items,
            }
        )
    if not result:
        raise ValueError("未识别到有效的订单金额")
    return result


def _create_auto_matches(connection: Any, batch_id: int, orders: list[dict[str, Any]], invoices: list[dict[str, Any]]) -> int:
    available_orders = {item["id"]: item for item in orders}
    available_invoices = {item["id"]: item for item in invoices}
    matches: list[tuple[list[dict[str, Any]], list[dict[str, Any]], str]] = []
    for order in list(available_orders.values()):
        candidates = [invoice for invoice in available_invoices.values() if invoice["total_cents"] == order["match_cents"]]
        if candidates:
            invoice = candidates[0]
            matches.append(([order], [invoice], "金额完全一致"))
            available_orders.pop(order["id"], None)
            available_invoices.pop(invoice["id"], None)

    for order in list(available_orders.values()):
        group = _unique_sum_group(list(available_invoices.values()), order["match_cents"], "total_cents")
        if group:
            matches.append(([order], group, "订单金额与多张发票合计一致"))
            available_orders.pop(order["id"], None)
            for invoice in group:
                available_invoices.pop(invoice["id"], None)

    for invoice in list(available_invoices.values()):
        group = _unique_sum_group(list(available_orders.values()), invoice["total_cents"], "match_cents")
        if group:
            matches.append((group, [invoice], "多笔订单与发票金额合计一致"))
            available_invoices.pop(invoice["id"], None)
            for order in group:
                available_orders.pop(order["id"], None)

    for order_group, invoice_group, reason in matches:
        category = next((item["category"] for item in order_group if item["category"] != "其他"), invoice_group[0]["category"])
        now = utc_now()
        group_id = connection.execute(
            """
            INSERT INTO match_groups(batch_id, method, category, reason, status, created_at, updated_at)
            VALUES (?, 'auto', ?, ?, 'suggested', ?, ?)
            """,
            (batch_id, category, reason, now, now),
        ).lastrowid
        connection.executemany(
            "INSERT INTO match_group_orders(match_group_id, order_id) VALUES (?, ?)",
            [(group_id, item["id"]) for item in order_group],
        )
        connection.executemany(
            "INSERT INTO match_group_invoices(match_group_id, invoice_id) VALUES (?, ?)",
            [(group_id, item["id"]) for item in invoice_group],
        )
    return len(matches)


def _unmatched_rows(connection: Any, batch_id: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    orders = [
        {"id": row["id"], "match_cents": row["match_cents"], "category": row["category_suggestion"]}
        for row in connection.execute(
            """
            SELECT o.id, o.match_cents, o.category_suggestion FROM orders o
            WHERE o.batch_id = ? AND NOT EXISTS (
                SELECT 1 FROM match_group_orders mgo JOIN match_groups mg ON mg.id = mgo.match_group_id
                WHERE mgo.order_id = o.id AND mg.status != 'cancelled'
            )
            """,
            (batch_id,),
        ).fetchall()
    ]
    invoices = [
        {"id": row["id"], "total_cents": row["total_cents"], "category": row["category_suggestion"]}
        for row in connection.execute(
            """
            SELECT i.id, i.total_cents, i.category_suggestion FROM invoices i
            WHERE i.batch_id = ? AND NOT EXISTS (
                SELECT 1 FROM match_group_invoices mgi JOIN match_groups mg ON mg.id = mgi.match_group_id
                WHERE mgi.invoice_id = i.id AND mg.status != 'cancelled'
            )
            """,
            (batch_id,),
        ).fetchall()
    ]
    return orders, invoices


def _reclassify_connection(connection: Any, batch_id: int) -> None:
    for row in connection.execute("SELECT id, item_name FROM orders WHERE batch_id = ?", (batch_id,)).fetchall():
        connection.execute(
            "UPDATE orders SET category_suggestion = ? WHERE id = ?",
            (_category("", row["item_name"]), row["id"]),
        )
    for row in connection.execute("SELECT id, item_name FROM invoices WHERE batch_id = ?", (batch_id,)).fetchall():
        connection.execute(
            "UPDATE invoices SET category_suggestion = ? WHERE id = ?",
            (_category("", row["item_name"]), row["id"]),
        )
    for row in connection.execute("SELECT id FROM match_groups WHERE batch_id = ?", (batch_id,)).fetchall():
        categories = [
            item["category_suggestion"]
            for item in connection.execute(
                """
                SELECT o.category_suggestion FROM orders o JOIN match_group_orders m ON m.order_id = o.id
                WHERE m.match_group_id = ?
                UNION ALL
                SELECT i.category_suggestion FROM invoices i JOIN match_group_invoices m ON m.invoice_id = i.id
                WHERE m.match_group_id = ?
                """,
                (row["id"], row["id"]),
            ).fetchall()
        ]
        category = next((value for value in categories if value != "其他"), "其他")
        connection.execute("UPDATE match_groups SET category = ?, updated_at = ? WHERE id = ?", (category, utc_now(), row["id"]))


def _unique_sum_group(values: list[dict[str, Any]], target: int, key: str) -> list[dict[str, Any]] | None:
    found: list[list[dict[str, Any]]] = []
    for size in (2, 3):
        for group in combinations(values, size):
            if sum(item[key] for item in group) == target:
                found.append(list(group))
    return found[0] if len(found) == 1 else None


def _import_input_files(input_dir: Path, target_root: Path) -> list[ImportedFile]:
    target_root.mkdir(parents=True, exist_ok=True)
    results: list[ImportedFile] = []
    source_files = sorted(path for path in input_dir.iterdir() if path.is_file())
    archive_number = 0
    for source in source_files:
        if source.suffix.lower() == ".zip":
            archive_number += 1
            results.extend(_extract_zip(source, target_root / f"archive-{archive_number}"))
        elif _kind_from_suffix(source.suffix) != "unknown":
            results.append(_copy_source(source, target_root / "direct", source.name))
    return results


def _extract_zip(archive_path: Path, target_root: Path) -> list[ImportedFile]:
    results: list[ImportedFile] = []
    with zipfile.ZipFile(archive_path) as archive:
        entries = [entry for entry in archive.infolist() if not entry.is_dir() and _kind_from_suffix(Path(entry.filename).suffix) != "unknown"]
        if len(entries) > MAX_ARCHIVE_FILES or sum(entry.file_size for entry in entries) > MAX_ARCHIVE_BYTES:
            raise ValueError(f"压缩包过大或文件过多：{archive_path.name}")
        for entry in entries:
            kind = _kind_from_suffix(Path(entry.filename).suffix)
            name = _safe_name(Path(entry.filename).name)
            output_dir = target_root / kind
            output_dir.mkdir(parents=True, exist_ok=True)
            target = _unique_path(output_dir / name)
            with archive.open(entry) as source, target.open("wb") as destination:
                shutil.copyfileobj(source, destination)
            results.append(ImportedFile(target, f"{archive_path.name}::{entry.filename}", kind))
    return results


def _copy_source(source: Path, target_root: Path, name: str) -> ImportedFile:
    kind = _kind_from_suffix(source.suffix)
    output_dir = target_root / kind
    output_dir.mkdir(parents=True, exist_ok=True)
    target = _unique_path(output_dir / _safe_name(name))
    shutil.copy2(source, target)
    return ImportedFile(target, source.name, kind)


def _render_pdf(source: Path, settings: Settings, batch_key: str, index: int) -> Path:
    renderer = _find_pdftoppm(settings)
    temp_dir = settings.project_root / "tmp" / "pdfs"
    temp_dir.mkdir(parents=True, exist_ok=True)
    output_prefix = temp_dir / f"{batch_key}-{index}"
    output_path = output_prefix.with_suffix(".png")
    subprocess.run(
        [str(renderer), "-f", "1", "-singlefile", "-png", "-r", "170", str(source), str(output_prefix)],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if not output_path.is_file():
        raise RuntimeError("PDF 渲染没有生成图片")
    return output_path


def _find_pdftoppm(settings: Settings) -> Path:
    candidates: list[Path] = []
    if settings.pdftoppm_path:
        candidates.append(Path(settings.pdftoppm_path))
    candidates.append(
        Path.home() / ".cache" / "codex-runtimes" / "codex-primary-runtime" / "dependencies" / "native" / "poppler" / "Library" / "bin" / "pdftoppm.exe"
    )
    located = shutil.which("pdftoppm")
    if located:
        candidates.append(Path(located))
    for candidate in candidates:
        if candidate.is_file() and candidate.suffix.lower() != ".cmd":
            return candidate
    raise RuntimeError("未找到 PDF 渲染工具 pdftoppm；请在 .env 设置 PDFTOPPM_PATH")


def _batch_key(person: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_person = re.sub(r"[^\w\-\u4e00-\u9fff]", "-", person)
    return f"scan-{safe_person}-{stamp}"


def _kind_from_suffix(suffix: str) -> str:
    suffix = suffix.lower()
    if suffix == ".pdf":
        return "invoice"
    if suffix in SUPPORTED_IMAGES:
        return "order"
    return "unknown"


def _safe_name(name: str) -> str:
    return Path(name).name.replace("\x00", "_") or "unnamed"


def _unique_path(path: Path) -> Path:
    candidate = path
    number = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
        number += 1
    return candidate


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _mime_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "application/pdf"
    if suffix in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    return "image/png"


def _to_cents(value: Any) -> int | None:
    if value is None or value == "":
        return None
    text = re.sub(r"[^0-9.\-]", "", str(value))
    if not text:
        return None
    try:
        return int((Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) * 100)
    except (InvalidOperation, ValueError):
        return None


def _normalize_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    for item in value[:30]:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("item_name"), "")
        if not name:
            continue
        items.append({"item_name": name, "quantity": item.get("quantity"), "line_amount": item.get("line_amount")})
    return items


def _category(value: Any, hint: str) -> str:
    candidate = _text(value, "")
    text = f"{candidate} {hint}".lower()
    if any(word in text for word in ("快递", "物流")):
        return "快递费"
    if any(word in text for word in ("机票", "酒店", "住宿", "差旅")):
        return "差旅费"
    if any(word in text for word in ("打车", "客运", "交通", "地铁", "出租车")):
        return "交通费"
    if any(word in text for word in ("餐饮", "食品", "团建", "咖啡", "饮料")):
        return "福利团建"
    if any(word in text for word in ("办公", "文具", "打印")):
        return "办公费"
    if any(word in text for word in ("装修", "五金", "建材", "货架", "置物架", "螺丝", "灯", "灯条", "驱动电源", "踢脚线", "安装", "珐琅板", "橱柜", "层板", "支架", "油漆桶", "铁皮桶", "衣柜")):
        return "装修工程"
    if any(word in text for word in ("项目", "零件", "导向轴")):
        return "项目成本"
    if candidate in CATEGORIES:
        return candidate
    return "其他"


def _date_or_none(value: Any) -> str | None:
    text = _text(value, "")
    matched = re.search(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})", text)
    if not matched:
        return None
    return f"{matched.group(1)}-{int(matched.group(2)):02d}-{int(matched.group(3)):02d}"


def _text(value: Any, default: str) -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text and text.lower() != "null" else default


def _latency_note(payload: dict[str, Any]) -> str:
    latency = payload.get("_model_latency_ms")
    return f"模型识别耗时 {latency}ms" if isinstance(latency, int) else ""
