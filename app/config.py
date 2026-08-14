from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _path_from_env(name: str, default: str) -> Path:
    value = Path(os.getenv(name, default))
    return value if value.is_absolute() else PROJECT_ROOT / value


@dataclass(frozen=True)
class Settings:
    project_root: Path = PROJECT_ROOT
    data_root: Path = _path_from_env("DATA_ROOT", "数据存放")
    runtime_root: Path = _path_from_env("RUNTIME_ROOT", "runtime")
    pdftoppm_path: str = os.getenv("PDFTOPPM_PATH", "")
    allow_file_moves: bool = os.getenv("ALLOW_FILE_MOVES", "false").lower() == "true"
    recognition_provider: str = os.getenv("RECOGNITION_PROVIDER", "not_configured")
    vision_api_base_url: str = os.getenv("VISION_API_BASE_URL", "")
    vision_api_key: str = os.getenv("VISION_API_KEY", "")
    vision_model: str = os.getenv("VISION_MODEL", "")
    invoice_ocr_api_base_url: str = os.getenv("INVOICE_OCR_API_BASE_URL", "")
    invoice_ocr_api_key: str = os.getenv("INVOICE_OCR_API_KEY", "")

    @property
    def database_path(self) -> Path:
        return self.runtime_root / "auto_tickets.db"

    @property
    def managed_files_root(self) -> Path:
        return self.runtime_root / "files"

    @property
    def classified_root(self) -> Path:
        return self.data_root / "已分类"

    @property
    def backups_root(self) -> Path:
        return self.data_root / "备份"


settings = Settings()
