from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings
from app.db import Database
from app.ingestion import _reclassify_connection


def main() -> None:
    parser = argparse.ArgumentParser(description="按商品关键词刷新批次的 AI 建议分类")
    parser.add_argument("batch_id", type=int)
    args = parser.parse_args()
    database = Database(settings.database_path)
    database.initialize()
    with database.connect() as connection:
        _reclassify_connection(connection, args.batch_id)
    print(f"批次 {args.batch_id} 的 AI 分类建议已刷新")


if __name__ == "__main__":
    main()
