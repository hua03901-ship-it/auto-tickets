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
    parser = argparse.ArgumentParser(description="重试批次中渲染或识别失败的 PDF 发票")
    parser.add_argument("batch_id", type=int)
    args = parser.parse_args()
    database = Database(settings.database_path)
    database.initialize()
    result = BatchScanner(database, settings).retry_failed_pdfs(args.batch_id)
    print(json.dumps(result.__dict__, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
