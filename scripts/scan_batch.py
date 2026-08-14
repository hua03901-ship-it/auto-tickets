from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings
from app.db import Database
from app.ingestion import BatchScanner


def main() -> None:
    parser = argparse.ArgumentParser(description="识别未分类目录中的一个人员批次")
    parser.add_argument("person")
    args = parser.parse_args()
    database = Database(settings.database_path)
    database.initialize()
    result = BatchScanner(database, settings).scan_person(args.person)
    print(json.dumps(result.__dict__, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
