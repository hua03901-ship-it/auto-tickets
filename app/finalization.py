from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.config import Settings
from app.db import Database, utc_now


NODE_FALLBACK = Path(
    r"C:\Users\19832\.cache\codex-runtimes\codex-primary-runtime\dependencies\node\bin\node.exe"
)
REPORT_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_completed_report.mjs"


def finalize_batch(database: Database, settings: Settings, batch_id: int) -> dict[str, Any]:
    payload = database.confirmation_payload(batch_id)
    batch = payload["batch"]
    if batch["status"] == "completed":
        raise ValueError("该批次已完成归档，请在历史记录中查看")
    if not payload["groups"]:
        raise ValueError("没有已确认的匹配组可归档")

    person = batch["person"]
    batch_key = batch["batch_key"]
    completed_at = utc_now()
    backup_root = settings.backups_root / person / batch_key
    _create_backup(settings, person, batch_key, backup_root)

    moved = _move_completed_documents(settings, payload, database.fully_matched_document_ids(batch_id))
    report_rows = _report_rows(payload["groups"], moved, completed_at)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = settings.classified_root / person / f"核对完成_{timestamp}.xlsx"
    _build_report(settings, person, completed_at, report_rows, report_path)

    summary = {
        "matched_groups": len(payload["groups"]),
        "moved_files": len(moved),
        "unmatched_files_kept": _unmatched_document_count(database, batch_id),
    }
    database.mark_batch_completed(batch_id, completed_at, str(report_path), str(backup_root), summary)
    return {"completed_at": completed_at, "report_path": str(report_path), "backup_path": str(backup_root), **summary}


def _create_backup(settings: Settings, person: str, batch_key: str, backup_root: Path) -> None:
    input_dir = settings.data_root / "未分类" / person
    managed_dir = settings.managed_files_root / batch_key
    if backup_root.exists():
        raise ValueError("该批次备份目录已存在，请勿重复确认")
    backup_root.mkdir(parents=True, exist_ok=False)
    if input_dir.is_dir():
        shutil.copytree(input_dir, backup_root / "原始输入", dirs_exist_ok=True)
    if managed_dir.is_dir():
        shutil.copytree(managed_dir, backup_root / "识别副本", dirs_exist_ok=True)


def _move_completed_documents(settings: Settings, payload: dict[str, Any], movable_ids: set[int]) -> dict[int, str]:
    by_document: dict[int, dict[str, Any]] = {}
    for group in payload["groups"]:
        category = group["category"]
        for kind in ("orders", "invoices"):
            for item in group[kind]:
                document = item["document"]
                entry = by_document.setdefault(
                    document["id"],
                    {"path": Path(document["current_path"]), "categories": set(), "item": item},
                )
                entry["categories"].add(category)

    moved: dict[int, str] = {}
    for document_id, entry in by_document.items():
        if document_id not in movable_ids:
            continue
        source = entry["path"]
        if not source.is_file():
            continue
        category = next(iter(entry["categories"])) if len(entry["categories"]) == 1 else "其他"
        item = entry["item"]
        amount_cents = item.get("match_cents", item.get("total_cents", 0))
        name = _safe_name(f"{payload['batch']['person']}-{item.get('item_name', '文件')}-{amount_cents / 100:.2f}")
        destination_dir = settings.classified_root / payload["batch"]["person"] / category
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = _unique_path(destination_dir / f"{name}{source.suffix.lower()}")
        shutil.move(str(source), str(destination))
        moved[document_id] = str(destination)
    return moved


def _report_rows(groups: list[dict[str, Any]], moved: dict[int, str], completed_at: str) -> list[dict[str, Any]]:
    rows = []
    for group in sorted(groups, key=lambda value: (value["category"], value["id"])):
        orders = group["orders"]
        invoices = group["invoices"]
        rows.append(
            {
                "category": group["category"],
                "orders": "；".join(item["item_name"] for item in orders),
                "invoices": "；".join(item["item_name"] for item in invoices),
                "order_amount": group["order_total_cents"] / 100,
                "invoice_amount": group["invoice_total_cents"] / 100,
                "difference": group["difference_cents"] / 100,
                "checked_at": completed_at,
                "order_files": "；".join(moved.get(item["document"]["id"], "原始目录保留") for item in orders),
                "invoice_files": "；".join(moved.get(item["document"]["id"], "原始目录保留") for item in invoices),
                "reason": group["reason"],
            }
        )
    return rows


def _build_report(settings: Settings, person: str, completed_at: str, rows: list[dict[str, Any]], output_path: Path) -> None:
    node = Path(os.getenv("SPREADSHEET_NODE_PATH", str(NODE_FALLBACK)))
    if not node.is_file():
        raise RuntimeError("未找到 Excel 生成运行环境，请配置 SPREADSHEET_NODE_PATH")
    if not REPORT_SCRIPT.is_file():
        raise RuntimeError("未找到 Excel 报表生成脚本")
    payload_path = settings.runtime_root / "reports" / f"{uuid4().hex}.json"
    payload_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload_path.write_text(json.dumps({"person": person, "completed_at": completed_at, "rows": rows}, ensure_ascii=False), encoding="utf-8")
    try:
        result = subprocess.run(
            [str(node), str(REPORT_SCRIPT), str(payload_path), str(output_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    finally:
        payload_path.unlink(missing_ok=True)
    if result.returncode != 0 or not output_path.is_file():
        raise RuntimeError(f"Excel 核对表生成失败：{result.stderr.strip() or result.stdout.strip()}")


def _unmatched_document_count(database: Database, batch_id: int) -> int:
    with database.connect() as connection:
        return connection.execute(
            """
            SELECT COUNT(DISTINCT d.id) AS count FROM documents d
            LEFT JOIN orders o ON o.document_id = d.id
            LEFT JOIN invoices i ON i.document_id = d.id
            WHERE d.batch_id = ? AND d.deleted = 0 AND (
                (o.id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM match_group_orders r JOIN match_groups g ON g.id = r.match_group_id
                    WHERE r.order_id = o.id AND g.status = 'confirmed'
                )) OR
                (i.id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM match_group_invoices r JOIN match_groups g ON g.id = r.match_group_id
                    WHERE r.invoice_id = i.id AND g.status = 'confirmed'
                ))
            )
            """,
            (batch_id,),
        ).fetchone()["count"]


def _safe_name(value: str) -> str:
    cleaned = "".join("_" if char in '<>:"/\\|?*' else char for char in value).strip(" .")
    return cleaned[:100] or "文件"


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(2, 10000):
        candidate = path.with_name(f"{path.stem}-{index:02d}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError("无法生成不重复的归档文件名")
