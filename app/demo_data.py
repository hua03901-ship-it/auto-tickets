from __future__ import annotations

import hashlib
import mimetypes
import shutil
import zipfile
from pathlib import Path
from typing import Any

from app.config import Settings
from app.db import Database, json_text, utc_now


BATCH_KEY = "demo-wanjiaqi-20260731"
PERSON = "万家琦"


INVOICE_DATA = [
    ("2026_03_04(1).pdf", "26957000000088043055", "2026-03-24", "导向轴、配送费、支柱/底座及支座", 58892, "项目成本", "退款后净额匹配"),
    ("2026_03_04(2).pdf", "26442000003116633116", "2026-03-23", "灯条、驱动电源", 34048, "装修工程", ""),
    ("2026_03_04(3).pdf", "26512000001276729831", "2026-03-28", "住宿费", 55800, "差旅费", "无对应订单"),
    ("2026_03_04(4).pdf", "26517000000238195204", "2026-03-19", "客运服务费", 1458, "交通费", "无对应订单"),
    ("2026_03_04.pdf", "26427000000296198664", "2026-03-19", "客运服务费", 1132, "交通费", "无对应订单"),
    ("2026_04_02(1).pdf", "26322000002934832531", "2026-04-16", "踢脚线", 9880, "装修工程", ""),
    ("2026_04_02.pdf", "26517000000499871777", "2026-07-03", "餐饮服务", 1390, "福利团建", "文件名日期与开票日期不一致"),
    ("2026_05_04(1).pdf", "26517000000495753234", "2026-06-29", "食品、蔬菜及水产", 40418, "福利团建", "无对应订单"),
    ("2026_05_04.pdf", "26952000002762014006", "2026-06-30", "仓储货架", 16000, "装修工程", ""),
    ("2026_07_15(1).pdf", "26442000008212051606", "2026-07-19", "金属置物架、木层板", 33060, "装修工程", "同一截图包含多笔订单"),
    ("2026_07_15.pdf", "26322000005860783816", "2026-07-17", "螺丝", 3860, "装修工程", "同一截图包含多笔订单"),
]


ORDER_DATA = [
    ("2026_03_04.png", 1, "螺纹胶/防松紧固胶", None, 1350, 0, 1350, "项目成本", "未发现同金额发票"),
    ("2026_03_04(1).png", 1, "LED灯条及驱动电源", None, 34048, 0, 34048, "装修工程", ""),
    ("2026_03_04(2).png", 1, "鲜奶拿铁、苹果汁", None, 2200, 0, 2200, "福利团建", "未发现同金额发票"),
    ("2026_03_04(3).png", 1, "二维码付款给赵师傅", "2026-03-22", 30000, 0, 30000, "装修工程", "付款截图缺少具体项目"),
    ("2026_03_04(4).png", 1, "置物架打孔安装服务", "2026-03-20", 13000, 0, 13000, "装修工程", ""),
    ("2026_03_04(5).png", 1, "吊顶丝杆自切螺丝", None, 1090, 0, 1090, "装修工程", ""),
    ("2026_03_04.jpg", 1, "导向轴、支柱及支座等精密零件", None, 67828, 8936, 58892, "项目成本", "实付款小数被遮挡；原金额由净额与退款反推"),
    ("2026_04_02.png", 1, "实木踢脚线", "2026-04-14", 9880, 0, 9880, "装修工程", ""),
    ("2026_04_02(1).png", 1, "珐琅板磁吸配件", None, 1320, 0, 1320, "装修工程", ""),
    ("2026_05_04.png", 1, "珐琅板全包安装", "2026-06-29", 40000, 0, 40000, "装修工程", "付款凭证"),
    ("2026_05_04(1).png", 1, "仓储货架", None, 16000, 0, 16000, "装修工程", ""),
    ("2026_07_15.png", 1, "膨胀螺丝", None, 3860, 0, 3860, "装修工程", "同一截图中的第一笔订单"),
    ("2026_07_15.png", 2, "置物架立柱、层板", None, 33060, 0, 33060, "装修工程", "同一截图中的第二笔订单"),
    ("2026_07_15(1).png", 1, "油漆桶/铁皮桶", None, 1310, 0, 1310, "装修工程", ""),
    ("2026_07_15(2).png", 1, "向万师傅付款", "2026-07-15", 12680, 0, 12680, "其他", "付款截图没有物品或服务说明"),
]


MATCHES = [
    ("2026_03_04(1).png", 1, "2026_03_04(2).pdf", "auto", "装修工程", "金额完全一致", "suggested"),
    ("2026_03_04.jpg", 1, "2026_03_04(1).pdf", "auto", "项目成本", "退款后净额匹配，需人工确认", "suggested"),
    ("2026_04_02.png", 1, "2026_04_02(1).pdf", "auto", "装修工程", "金额完全一致", "suggested"),
    ("2026_05_04(1).png", 1, "2026_05_04.pdf", "auto", "装修工程", "金额完全一致", "suggested"),
    ("2026_07_15.png", 1, "2026_07_15.pdf", "auto", "装修工程", "同一截图包含多笔订单", "suggested"),
    ("2026_07_15.png", 2, "2026_07_15(1).pdf", "auto", "装修工程", "同一截图包含多笔订单", "suggested"),
]


def seed_demo(database: Database, settings: Settings) -> None:
    marker = settings.runtime_root / ".demo_seeded"
    if marker.exists():
        return
    if database.latest_batch_for_person(PERSON):
        marker.touch()
        return
    input_dir = settings.data_root / "未分类" / PERSON
    zip_paths = sorted(input_dir.glob("*.zip"))
    if not zip_paths:
        return

    target_root = settings.managed_files_root / BATCH_KEY
    target_root.mkdir(parents=True, exist_ok=True)
    extracted = _extract_archives(zip_paths, target_root)

    with database.connect() as connection:
        batch_id = connection.execute(
            "INSERT INTO batches(batch_key, person, status, created_at) VALUES (?, ?, 'review', ?)",
            (BATCH_KEY, PERSON, utc_now()),
        ).lastrowid

        document_ids: dict[tuple[str, str], int] = {}
        for kind, name, path, source_reference in extracted:
            document_id = connection.execute(
                """
                INSERT INTO documents(batch_id, kind, original_name, source_reference, current_path, sha256, mime_type, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    kind,
                    name,
                    source_reference,
                    str(path),
                    _sha256(path),
                    mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                    json_text({"seed": "万家琦试跑样本"}),
                ),
            ).lastrowid
            document_ids[(kind, name)] = int(document_id)

        invoice_ids: dict[str, int] = {}
        for name, number, issue_date, item, total, category, note in INVOICE_DATA:
            invoice_id = connection.execute(
                """
                INSERT INTO invoices(batch_id, document_id, invoice_number, invoice_type, buyer_name, buyer_tax_id,
                                     issue_date, item_name, total_cents, category_suggestion, extraction_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    document_ids[("invoice", name)],
                    number,
                    "电子发票（普通发票）",
                    "成都橘汁儿科技有限公司",
                    "91510105MAEQFU27X2",
                    issue_date,
                    item,
                    total,
                    category,
                    note,
                ),
            ).lastrowid
            invoice_ids[name] = int(invoice_id)

        order_ids: dict[tuple[str, int], int] = {}
        for name, item_index, item, order_date, paid, refund, match_amount, category, note in ORDER_DATA:
            order_id = connection.execute(
                """
                INSERT INTO orders(batch_id, document_id, item_index, item_name, order_date, paid_cents,
                                   refund_cents, match_cents, category_suggestion, extraction_note)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch_id,
                    document_ids[("order", name)],
                    item_index,
                    item,
                    order_date,
                    paid,
                    refund,
                    match_amount,
                    category,
                    note,
                ),
            ).lastrowid
            order_ids[(name, item_index)] = int(order_id)

        for order_name, item_index, invoice_name, method, category, reason, status in MATCHES:
            now = utc_now()
            group_id = connection.execute(
                """
                INSERT INTO match_groups(batch_id, method, category, reason, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (batch_id, method, category, reason, status, now, now),
            ).lastrowid
            connection.execute(
                "INSERT INTO match_group_orders(match_group_id, order_id) VALUES (?, ?)",
                (group_id, order_ids[(order_name, item_index)]),
            )
            connection.execute(
                "INSERT INTO match_group_invoices(match_group_id, invoice_id) VALUES (?, ?)",
                (group_id, invoice_ids[invoice_name]),
            )
    marker.touch()


def _extract_archives(zip_paths: list[Path], target_root: Path) -> list[tuple[str, str, Path, str]]:
    results: list[tuple[str, str, Path, str]] = []
    for archive_index, archive_path in enumerate(zip_paths, 1):
        with zipfile.ZipFile(archive_path) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                name = Path(entry.filename).name
                extension = Path(name).suffix.lower()
                kind = "invoice" if extension == ".pdf" else "order" if extension in {".png", ".jpg", ".jpeg"} else "unknown"
                kind_dir = target_root / f"archive-{archive_index}" / kind
                kind_dir.mkdir(parents=True, exist_ok=True)
                target = (kind_dir / name).resolve()
                if kind_dir.resolve() not in target.parents:
                    raise ValueError(f"压缩包包含不安全路径：{entry.filename}")
                with archive.open(entry) as source, target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
                results.append((kind, name, target, f"{archive_path.name}::{entry.filename}"))
    return results


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
