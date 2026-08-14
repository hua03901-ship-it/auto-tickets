from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.secret_store import SecretStore


CATEGORIES = ["福利团建", "项目成本", "差旅费", "交通费", "办公费", "装修工程", "快递费", "其他"]


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_key TEXT NOT NULL UNIQUE,
    person TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'review',
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('order', 'invoice', 'unknown')),
    original_name TEXT NOT NULL,
    source_reference TEXT NOT NULL,
    current_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    deleted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    item_index INTEGER NOT NULL DEFAULT 1,
    item_name TEXT NOT NULL,
    order_date TEXT,
    paid_cents INTEGER NOT NULL,
    refund_cents INTEGER NOT NULL DEFAULT 0,
    match_cents INTEGER NOT NULL,
    category_suggestion TEXT NOT NULL,
    confirmed_category TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'pending',
    extraction_note TEXT NOT NULL DEFAULT '',
    items_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(document_id, item_index)
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
    invoice_number TEXT NOT NULL,
    invoice_type TEXT NOT NULL,
    buyer_name TEXT NOT NULL,
    buyer_tax_id TEXT NOT NULL,
    issue_date TEXT,
    item_name TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    category_suggestion TEXT NOT NULL,
    confirmed_category TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT 'pending',
    extraction_note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS match_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    method TEXT NOT NULL CHECK(method IN ('auto', 'manual')),
    category TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'suggested',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_group_orders (
    match_group_id INTEGER NOT NULL REFERENCES match_groups(id) ON DELETE CASCADE,
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    PRIMARY KEY(match_group_id, order_id)
);

CREATE TABLE IF NOT EXISTS match_group_invoices (
    match_group_id INTEGER NOT NULL REFERENCES match_groups(id) ON DELETE CASCADE,
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    PRIMARY KEY(match_group_id, invoice_id)
);

CREATE INDEX IF NOT EXISTS idx_batches_person ON batches(person, id DESC);
CREATE INDEX IF NOT EXISTS idx_documents_batch ON documents(batch_id);
CREATE INDEX IF NOT EXISTS idx_orders_batch ON orders(batch_id);
CREATE INDEX IF NOT EXISTS idx_invoices_batch ON invoices(batch_id);
CREATE INDEX IF NOT EXISTS idx_match_groups_batch ON match_groups(batch_id);

CREATE TABLE IF NOT EXISTS model_configs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_type TEXT NOT NULL CHECK(model_type IN ('invoice', 'multimodal')),
    name TEXT NOT NULL,
    provider TEXT NOT NULL,
    base_url TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    app_id TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    api_key_ciphertext TEXT NOT NULL DEFAULT '',
    secret_key_ciphertext TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_model_configs_type ON model_configs(model_type, id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_model_configs_one_active
ON model_configs(model_type) WHERE enabled = 1;

CREATE TABLE IF NOT EXISTS review_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    person TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    report_path TEXT NOT NULL,
    backup_path TEXT NOT NULL,
    summary_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_review_history_person ON review_history(person, id DESC);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.secret_store = SecretStore(self.path.parent / "model_credentials.key")

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            self._migrate_review_columns(connection, "orders")
            self._migrate_review_columns(connection, "invoices")
            self._migrate_order_items(connection)
            self._migrate_document_deleted(connection)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def latest_batch_for_person(self, person: str) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(
                "SELECT * FROM batches WHERE person = ? ORDER BY id DESC LIMIT 1", (person,)
            ).fetchone()

    def clear_batches_for_person(self, person: str) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute("SELECT batch_key FROM batches WHERE person = ?", (person,)).fetchall()
            connection.execute("DELETE FROM batches WHERE person = ?", (person,))
        return [row["batch_key"] for row in rows]

    def people(self) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute("SELECT DISTINCT person FROM batches ORDER BY person").fetchall()
        return [row["person"] for row in rows]

    def get_document(self, document_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM documents WHERE id = ?", (document_id,)).fetchone()
        return dict(row) if row else None

    def delete_document(self, document_id: int) -> None:
        """Soft-delete a document so the refresh action can bring it back."""
        with self.connect() as connection:
            document = connection.execute(
                "SELECT id FROM documents WHERE id = ? AND deleted = 0", (document_id,)
            ).fetchone()
            if not document:
                raise ValueError("未找到文件")
            groups = connection.execute(
                """
                SELECT DISTINCT g.id FROM match_groups g
                LEFT JOIN match_group_orders ro ON ro.match_group_id = g.id
                LEFT JOIN orders o ON o.id = ro.order_id
                LEFT JOIN match_group_invoices ri ON ri.match_group_id = g.id
                LEFT JOIN invoices i ON i.id = ri.invoice_id
                WHERE o.document_id = ? OR i.document_id = ?
                """,
                (document_id, document_id),
            ).fetchall()
            if groups:
                connection.executemany("DELETE FROM match_groups WHERE id = ?", [(row["id"],) for row in groups])
            connection.execute("UPDATE documents SET deleted = 1 WHERE id = ?", (document_id,))

    def restore_deleted_documents(self, person: str) -> int:
        """Restore soft-deleted documents of the person's latest batch."""
        with self.connect() as connection:
            batch = connection.execute(
                "SELECT id FROM batches WHERE person = ? ORDER BY id DESC LIMIT 1", (person,)
            ).fetchone()
            if not batch:
                return 0
            cursor = connection.execute(
                "UPDATE documents SET deleted = 0 WHERE batch_id = ? AND deleted = 1",
                (batch["id"],),
            )
            restored = cursor.rowcount
        return restored

    def list_model_configs(self, model_type: str | None = None) -> list[dict[str, Any]]:
        if model_type is not None and model_type not in {"invoice", "multimodal"}:
            raise ValueError("无效的模型类型")
        query = "SELECT * FROM model_configs"
        values: tuple[str, ...] = ()
        if model_type:
            query += " WHERE model_type = ?"
            values = (model_type,)
        query += " ORDER BY model_type, enabled DESC, updated_at DESC, id DESC"
        with self.connect() as connection:
            rows = connection.execute(query, values).fetchall()
        return [self._model_config_payload(row) for row in rows]

    def create_model_config(self, values: dict[str, Any]) -> int:
        self._validate_model_type(values["model_type"])
        now = utc_now()
        with self.connect() as connection:
            if values["activate"]:
                connection.execute(
                    "UPDATE model_configs SET enabled = 0, updated_at = ? WHERE model_type = ?",
                    (now, values["model_type"]),
                )
            cursor = connection.execute(
                """
                INSERT INTO model_configs(
                    model_type, name, provider, base_url, model_name, app_id, region,
                    api_key_ciphertext, secret_key_ciphertext, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    values["model_type"],
                    values["name"].strip(),
                    values["provider"].strip(),
                    values["base_url"].strip(),
                    values["model_name"].strip(),
                    values["app_id"].strip(),
                    values["region"].strip(),
                    self.secret_store.encrypt(values["api_key"].strip()),
                    self.secret_store.encrypt(values["secret_key"].strip()),
                    int(values["activate"]),
                    now,
                    now,
                ),
            )
        return int(cursor.lastrowid)

    def update_model_config(self, config_id: int, values: dict[str, Any]) -> None:
        with self.connect() as connection:
            current = connection.execute(
                "SELECT * FROM model_configs WHERE id = ?", (config_id,)
            ).fetchone()
            if not current:
                raise ValueError("未找到模型配置")
            now = utc_now()
            if values["activate"]:
                connection.execute(
                    "UPDATE model_configs SET enabled = 0, updated_at = ? WHERE model_type = ?",
                    (now, current["model_type"]),
                )
            api_key = current["api_key_ciphertext"]
            secret_key = current["secret_key_ciphertext"]
            if values["api_key"] is not None:
                api_key = self.secret_store.encrypt(values["api_key"].strip())
            if values["secret_key"] is not None:
                secret_key = self.secret_store.encrypt(values["secret_key"].strip())
            connection.execute(
                """
                UPDATE model_configs
                SET name = ?, provider = ?, base_url = ?, model_name = ?, app_id = ?,
                    region = ?, api_key_ciphertext = ?, secret_key_ciphertext = ?,
                    enabled = CASE WHEN ? THEN 1 ELSE enabled END, updated_at = ?
                WHERE id = ?
                """,
                (
                    values["name"].strip(),
                    values["provider"].strip(),
                    values["base_url"].strip(),
                    values["model_name"].strip(),
                    values["app_id"].strip(),
                    values["region"].strip(),
                    api_key,
                    secret_key,
                    int(values["activate"]),
                    now,
                    config_id,
                ),
            )

    def activate_model_config(self, config_id: int) -> None:
        with self.connect() as connection:
            current = connection.execute(
                "SELECT model_type FROM model_configs WHERE id = ?", (config_id,)
            ).fetchone()
            if not current:
                raise ValueError("未找到模型配置")
            now = utc_now()
            connection.execute(
                "UPDATE model_configs SET enabled = 0, updated_at = ? WHERE model_type = ?",
                (now, current["model_type"]),
            )
            connection.execute(
                "UPDATE model_configs SET enabled = 1, updated_at = ? WHERE id = ?",
                (now, config_id),
            )

    def delete_model_config(self, config_id: int) -> None:
        with self.connect() as connection:
            cursor = connection.execute("DELETE FROM model_configs WHERE id = ?", (config_id,))
            if cursor.rowcount != 1:
                raise ValueError("未找到模型配置")

    def active_model_config(self, model_type: str) -> dict[str, Any] | None:
        self._validate_model_type(model_type)
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM model_configs WHERE model_type = ? AND enabled = 1",
                (model_type,),
            ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["api_key"] = self.secret_store.decrypt(result.pop("api_key_ciphertext"))
        result["secret_key"] = self.secret_store.decrypt(result.pop("secret_key_ciphertext"))
        return result

    def model_config_for_use(self, config_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM model_configs WHERE id = ?", (config_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["api_key"] = self.secret_store.decrypt(result.pop("api_key_ciphertext"))
        result["secret_key"] = self.secret_store.decrypt(result.pop("secret_key_ciphertext"))
        return result

    def review_payload(self, person: str) -> dict[str, Any] | None:
        batch = self.latest_batch_for_person(person)
        if not batch:
            return None
        batch_id = batch["id"]
        with self.connect() as connection:
            group_rows = connection.execute(
                "SELECT * FROM match_groups WHERE batch_id = ? AND status != 'completed' ORDER BY id", (batch_id,)
            ).fetchall()
            groups = [self._group_payload(connection, row) for row in group_rows]
            unmatched_orders = [
                self._order_payload(connection, row)
                for row in connection.execute(
                    """
                    SELECT o.* FROM orders o
                    JOIN documents d ON d.id = o.document_id
                    WHERE o.batch_id = ? AND d.deleted = 0 AND NOT EXISTS (
                        SELECT 1 FROM match_group_orders mgo
                        JOIN match_groups mg ON mg.id = mgo.match_group_id
                        WHERE mgo.order_id = o.id AND mg.status != 'cancelled'
                    ) ORDER BY o.match_cents, o.id
                    """,
                    (batch_id,),
                ).fetchall()
            ]
            unmatched_invoices = [
                self._invoice_payload(connection, row)
                for row in connection.execute(
                    """
                    SELECT i.* FROM invoices i
                    JOIN documents d ON d.id = i.document_id
                    WHERE i.batch_id = ? AND d.deleted = 0 AND NOT EXISTS (
                        SELECT 1 FROM match_group_invoices mgi
                        JOIN match_groups mg ON mg.id = mgi.match_group_id
                        WHERE mgi.invoice_id = i.id AND mg.status != 'cancelled'
                    ) ORDER BY i.total_cents, i.id
                    """,
                    (batch_id,),
                ).fetchall()
            ]
            order_count = connection.execute(
                "SELECT COUNT(*) AS count FROM orders o JOIN documents d ON d.id = o.document_id WHERE o.batch_id = ? AND d.deleted = 0",
                (batch_id,),
            ).fetchone()["count"]
            invoice_count = connection.execute(
                "SELECT COUNT(*) AS count FROM invoices i JOIN documents d ON d.id = i.document_id WHERE i.batch_id = ? AND d.deleted = 0",
                (batch_id,),
            ).fetchone()["count"]

        review_count = (
            sum(1 for group in groups if group["status"] != "confirmed")
            + sum(1 for item in unmatched_orders if item["review_status"] != "confirmed")
            + sum(1 for item in unmatched_invoices if item["review_status"] != "confirmed")
        )
        return {
            "batch": dict(batch),
            "categories": CATEGORIES,
            "matches": groups,
            "unmatched_orders": unmatched_orders,
            "unmatched_invoices": unmatched_invoices,
            "summary": {
                "orders": order_count,
                "invoices": invoice_count,
                "matched_groups": len(groups),
                "unmatched_orders": len(unmatched_orders),
                "unmatched_invoices": len(unmatched_invoices),
                "needs_review": review_count,
            },
        }

    def confirmation_payload(self, batch_id: int) -> dict[str, Any]:
        with self.connect() as connection:
            batch = connection.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise ValueError("未找到批次")
            groups = [
                self._group_payload(connection, row)
                for row in connection.execute(
                    "SELECT * FROM match_groups WHERE batch_id = ? AND status IN ('confirmed', 'completed') ORDER BY id",
                    (batch_id,),
                ).fetchall()
            ]
            for group in groups:
                for item in [*group["orders"], *group["invoices"]]:
                    document = connection.execute(
                        "SELECT current_path FROM documents WHERE id = ?", (item["document"]["id"],)
                    ).fetchone()
                    item["document"]["current_path"] = document["current_path"] if document else ""
            pending = connection.execute(
                "SELECT COUNT(*) AS count FROM match_groups WHERE batch_id = ? AND status NOT IN ('confirmed', 'completed')",
                (batch_id,),
            ).fetchone()["count"]
        if pending:
            raise ValueError(f"还有 {pending} 组匹配未确认")
        return {"batch": dict(batch), "groups": groups}

    def mark_batch_completed(
        self,
        batch_id: int,
        completed_at: str,
        report_path: str,
        backup_path: str,
        summary: dict[str, Any],
    ) -> None:
        with self.connect() as connection:
            batch = connection.execute("SELECT person FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise ValueError("未找到批次")
            connection.execute(
                "UPDATE match_groups SET status = 'completed', updated_at = ? WHERE batch_id = ? AND status = 'confirmed'",
                (completed_at, batch_id),
            )
            connection.execute(
                "UPDATE batches SET status = 'completed', confirmed_at = ? WHERE id = ?",
                (completed_at, batch_id),
            )
            connection.execute(
                "INSERT INTO review_history(batch_id, person, completed_at, report_path, backup_path, summary_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (batch_id, batch["person"], completed_at, report_path, backup_path, json.dumps(summary, ensure_ascii=False), utc_now()),
            )

    def history_payload(self, person: str) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM review_history WHERE person = ? ORDER BY id DESC", (person,)
            ).fetchall()
        result = []
        for row in rows:
            payload = dict(row)
            payload["summary"] = json.loads(payload.pop("summary_json") or "{}")
            result.append(payload)
        return result

    def get_history(self, history_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM review_history WHERE id = ?", (history_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["summary"] = json.loads(result.pop("summary_json") or "{}")
        return result

    def fully_matched_document_ids(self, batch_id: int) -> set[int]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT d.id FROM documents d
                WHERE d.batch_id = ? AND d.deleted = 0
                  AND EXISTS (
                    SELECT 1 FROM orders o
                    JOIN match_group_orders r ON r.order_id = o.id
                    JOIN match_groups g ON g.id = r.match_group_id
                    WHERE o.document_id = d.id AND g.status = 'confirmed'
                    UNION ALL
                    SELECT 1 FROM invoices i
                    JOIN match_group_invoices r ON r.invoice_id = i.id
                    JOIN match_groups g ON g.id = r.match_group_id
                    WHERE i.document_id = d.id AND g.status = 'confirmed'
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM orders o WHERE o.document_id = d.id AND NOT EXISTS (
                      SELECT 1 FROM match_group_orders r JOIN match_groups g ON g.id = r.match_group_id
                      WHERE r.order_id = o.id AND g.status = 'confirmed'
                    )
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM invoices i WHERE i.document_id = d.id AND NOT EXISTS (
                      SELECT 1 FROM match_group_invoices r JOIN match_groups g ON g.id = r.match_group_id
                      WHERE r.invoice_id = i.id AND g.status = 'confirmed'
                    )
                  )
                """,
                (batch_id,),
            ).fetchall()
        return {row["id"] for row in rows}

    def create_match(
        self,
        person: str,
        order_ids: list[int],
        invoice_ids: list[int],
        category: str,
        reason: str,
    ) -> int:
        if not order_ids or not invoice_ids:
            raise ValueError("匹配组至少需要一条订单和一张发票")
        if category not in CATEGORIES:
            raise ValueError("无效的报销类型")
        batch = self.latest_batch_for_person(person)
        if not batch:
            raise ValueError("未找到人员批次")
        batch_id = batch["id"]
        with self.connect() as connection:
            self._validate_ids(connection, "orders", order_ids, batch_id)
            self._validate_ids(connection, "invoices", invoice_ids, batch_id)
            self._ensure_items_unmatched(connection, "order", order_ids)
            self._ensure_items_unmatched(connection, "invoice", invoice_ids)
            now = utc_now()
            cursor = connection.execute(
                """
                INSERT INTO match_groups(batch_id, method, category, reason, status, created_at, updated_at)
                VALUES (?, 'manual', ?, ?, 'suggested', ?, ?)
                """,
                (batch_id, category, reason.strip(), now, now),
            )
            group_id = cursor.lastrowid
            connection.executemany(
                "INSERT INTO match_group_orders(match_group_id, order_id) VALUES (?, ?)",
                [(group_id, value) for value in order_ids],
            )
            connection.executemany(
                "INSERT INTO match_group_invoices(match_group_id, invoice_id) VALUES (?, ?)",
                [(group_id, value) for value in invoice_ids],
            )
        return int(group_id)

    def update_match(self, group_id: int, category: str, reason: str, status: str) -> None:
        if category not in CATEGORIES:
            raise ValueError("无效的报销类型")
        if status not in {"suggested", "confirmed"}:
            raise ValueError("无效的审核状态")
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE match_groups SET category = ?, reason = ?, status = ?, updated_at = ? WHERE id = ?",
                (category, reason.strip(), status, utc_now(), group_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("未找到匹配组")

    def delete_match(self, group_id: int) -> None:
        with self.connect() as connection:
            cursor = connection.execute("DELETE FROM match_groups WHERE id = ?", (group_id,))
            if cursor.rowcount != 1:
                raise ValueError("未找到匹配组")

    def update_item_review(
        self, table: str, item_id: int, category: str, status: str, amount_cents: int | None = None
    ) -> None:
        if table not in {"orders", "invoices"}:
            raise ValueError("无效的审核对象")
        if category not in CATEGORIES:
            raise ValueError("无效的报销类型")
        if status not in {"pending", "confirmed"}:
            raise ValueError("无效的审核状态")
        if amount_cents is not None and amount_cents <= 0:
            raise ValueError("核对金额必须大于 0")
        with self.connect() as connection:
            if table == "orders" and amount_cents is not None:
                cursor = connection.execute(
                    "UPDATE orders SET match_cents = ?, confirmed_category = ?, review_status = ? WHERE id = ?",
                    (amount_cents, category, status, item_id),
                )
            elif table == "invoices" and amount_cents is not None:
                cursor = connection.execute(
                    "UPDATE invoices SET total_cents = ?, confirmed_category = ?, review_status = ? WHERE id = ?",
                    (amount_cents, category, status, item_id),
                )
            else:
                cursor = connection.execute(
                    f"UPDATE {table} SET confirmed_category = ?, review_status = ? WHERE id = ?",
                    (category, status, item_id),
                )
            if cursor.rowcount != 1:
                raise ValueError("未找到审核对象")

    def add_match_item(self, group_id: int, kind: str, item_id: int) -> None:
        if kind not in {"order", "invoice"}:
            raise ValueError("无效的匹配对象")
        table = "orders" if kind == "order" else "invoices"
        relation = "match_group_orders" if kind == "order" else "match_group_invoices"
        column = "order_id" if kind == "order" else "invoice_id"
        with self.connect() as connection:
            group = connection.execute("SELECT batch_id FROM match_groups WHERE id = ?", (group_id,)).fetchone()
            if not group:
                raise ValueError("未找到匹配组")
            item = connection.execute(f"SELECT batch_id FROM {table} WHERE id = ?", (item_id,)).fetchone()
            if not item or item["batch_id"] != group["batch_id"]:
                raise ValueError("对象不属于当前批次")
            existing = connection.execute(
                f"SELECT 1 FROM {relation} r JOIN match_groups g ON g.id = r.match_group_id WHERE r.{column} = ? AND g.status != 'cancelled'",
                (item_id,),
            ).fetchone()
            if existing:
                raise ValueError("该对象已经属于有效匹配组")
            connection.execute(f"INSERT INTO {relation}(match_group_id, {column}) VALUES (?, ?)", (group_id, item_id))

    def confirm_batch(self, batch_id: int, dry_run: bool) -> None:
        with self.connect() as connection:
            batch = connection.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
            if not batch:
                raise ValueError("未找到批次")
            if not dry_run:
                raise ValueError("文件移动尚未启用；请先使用试运行确认")
            pending_groups = connection.execute(
                "SELECT COUNT(*) AS count FROM match_groups WHERE batch_id = ? AND status != 'confirmed'",
                (batch_id,),
            ).fetchone()["count"]
            pending_orders = connection.execute(
                """
                SELECT COUNT(*) AS count FROM orders o
                WHERE o.batch_id = ? AND o.review_status != 'confirmed' AND NOT EXISTS (
                    SELECT 1 FROM match_group_orders mgo
                    JOIN match_groups mg ON mg.id = mgo.match_group_id
                    WHERE mgo.order_id = o.id AND mg.status != 'cancelled'
                )
                """,
                (batch_id,),
            ).fetchone()["count"]
            pending_invoices = connection.execute(
                """
                SELECT COUNT(*) AS count FROM invoices i
                WHERE i.batch_id = ? AND i.review_status != 'confirmed' AND NOT EXISTS (
                    SELECT 1 FROM match_group_invoices mgi
                    JOIN match_groups mg ON mg.id = mgi.match_group_id
                    WHERE mgi.invoice_id = i.id AND mg.status != 'cancelled'
                )
                """,
                (batch_id,),
            ).fetchone()["count"]
            if pending_groups or pending_orders or pending_invoices:
                raise ValueError(
                    f"还有待审核内容：匹配组{pending_groups}个、订单{pending_orders}条、发票{pending_invoices}张"
                )
            connection.execute(
                "UPDATE batches SET status = 'reviewed', confirmed_at = ? WHERE id = ?",
                (utc_now(), batch_id),
            )

    def _group_payload(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        orders = [
            self._order_payload(connection, item)
            for item in connection.execute(
                "SELECT o.* FROM orders o JOIN match_group_orders mgo ON mgo.order_id = o.id WHERE mgo.match_group_id = ? ORDER BY o.id",
                (row["id"],),
            ).fetchall()
        ]
        invoices = [
            self._invoice_payload(connection, item)
            for item in connection.execute(
                "SELECT i.* FROM invoices i JOIN match_group_invoices mgi ON mgi.invoice_id = i.id WHERE mgi.match_group_id = ? ORDER BY i.id",
                (row["id"],),
            ).fetchall()
        ]
        order_total = sum(item["match_cents"] for item in orders)
        invoice_total = sum(item["total_cents"] for item in invoices)
        result = dict(row)
        result.update(
            {
                "orders": orders,
                "invoices": invoices,
                "order_total_cents": order_total,
                "invoice_total_cents": invoice_total,
                "difference_cents": invoice_total - order_total,
            }
        )
        return result

    def _order_payload(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        document = connection.execute(
            "SELECT id, original_name, mime_type FROM documents WHERE id = ?", (row["document_id"],)
        ).fetchone()
        result = dict(row)
        result["items"] = json.loads(result.pop("items_json", "[]") or "[]")
        result["document"] = {
            **dict(document),
            "preview_url": f"/api/files/{document['id']}",
        }
        return result

    def _invoice_payload(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        document = connection.execute(
            "SELECT id, original_name, mime_type FROM documents WHERE id = ?", (row["document_id"],)
        ).fetchone()
        result = dict(row)
        result["document"] = {
            **dict(document),
            "preview_url": f"/api/files/{document['id']}",
        }
        return result

    @staticmethod
    def _validate_ids(
        connection: sqlite3.Connection, table: str, values: list[int], batch_id: int
    ) -> None:
        placeholders = ",".join("?" for _ in values)
        rows = connection.execute(
            f"SELECT id FROM {table} WHERE batch_id = ? AND id IN ({placeholders})",
            [batch_id, *values],
        ).fetchall()
        if len(rows) != len(set(values)):
            raise ValueError("订单或发票不属于当前批次")

    @staticmethod
    def _validate_model_type(model_type: str) -> None:
        if model_type not in {"invoice", "multimodal"}:
            raise ValueError("无效的模型类型")

    @staticmethod
    def _model_config_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "model_type": row["model_type"],
            "name": row["name"],
            "provider": row["provider"],
            "base_url": row["base_url"],
            "model_name": row["model_name"],
            "app_id": row["app_id"],
            "region": row["region"],
            "api_key_configured": bool(row["api_key_ciphertext"]),
            "secret_key_configured": bool(row["secret_key_ciphertext"]),
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _migrate_review_columns(connection: sqlite3.Connection, table: str) -> None:
        columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
        if "confirmed_category" not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN confirmed_category TEXT NOT NULL DEFAULT ''")
        if "review_status" not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN review_status TEXT NOT NULL DEFAULT 'pending'")

    @staticmethod
    def _migrate_document_deleted(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(documents)").fetchall()}
        if "deleted" not in columns:
            connection.execute("ALTER TABLE documents ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _migrate_order_items(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(orders)").fetchall()}
        if "items_json" not in columns:
            connection.execute("ALTER TABLE orders ADD COLUMN items_json TEXT NOT NULL DEFAULT '[]'")

    @staticmethod
    def _ensure_items_unmatched(
        connection: sqlite3.Connection, kind: str, values: list[int]
    ) -> None:
        relation = "match_group_orders" if kind == "order" else "match_group_invoices"
        id_column = "order_id" if kind == "order" else "invoice_id"
        placeholders = ",".join("?" for _ in values)
        count = connection.execute(
            f"""
            SELECT COUNT(DISTINCT relation.{id_column}) AS count
            FROM {relation} relation
            JOIN match_groups mg ON mg.id = relation.match_group_id
            WHERE relation.{id_column} IN ({placeholders}) AND mg.status != 'cancelled'
            """,
            values,
        ).fetchone()["count"]
        if count:
            label = "订单" if kind == "order" else "发票"
            raise ValueError(f"所选{label}已有有效匹配，请先取消原匹配")


def json_text(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
