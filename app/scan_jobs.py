from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Event, Lock, Thread
from typing import Callable
from uuid import uuid4

from app.ingestion import BatchScanner, ScanCancelled, ScanResult


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class ScanJob:
    id: str
    person: str
    status: str = "queued"
    phase: str = "queued"
    completed: int = 0
    total: int = 0
    errors: list[str] = field(default_factory=list)
    result: dict[str, int | str] | None = None
    message: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    cancel_requested: bool = False
    cancel_event: Event = field(default_factory=Event, repr=False, compare=False)

    def payload(self) -> dict:
        return {
            "id": self.id,
            "person": self.person,
            "status": self.status,
            "phase": self.phase,
            "completed": self.completed,
            "total": self.total,
            "errors": self.errors,
            "result": self.result,
            "message": self.message,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "cancel_requested": self.cancel_requested,
        }


class ScanJobManager:
    """Runs one scan at a time per person and exposes a small polling payload."""

    def __init__(self, scanner_factory: Callable[[], BatchScanner]):
        self._scanner_factory = scanner_factory
        self._jobs: dict[str, ScanJob] = {}
        self._lock = Lock()

    def start(self, person: str) -> tuple[ScanJob, bool]:
        person = person.strip()
        with self._lock:
            existing = self._jobs.get(person)
            if existing and existing.status in {"queued", "running"}:
                return existing, False
            job = ScanJob(id=uuid4().hex, person=person)
            self._jobs[person] = job
        Thread(target=self._run, args=(job,), name=f"scan-{person}", daemon=True).start()
        return job, True

    def get(self, person: str) -> dict | None:
        with self._lock:
            job = self._jobs.get(person.strip())
            return job.payload() if job else None

    def cancel(self, person: str) -> ScanJob | None:
        with self._lock:
            job = self._jobs.get(person.strip())
            if not job or job.status not in {"queued", "running"}:
                return job
            job.cancel_requested = True
            job.message = "正在终止，等待当前文件完成"
            job.updated_at = _now()
            job.cancel_event.set()
            return job

    def _run(self, job: ScanJob) -> None:
        self._update(job, status="running", phase="preparing", message="正在读取未分类文件")
        try:
            result = self._scanner_factory().scan_person(
                job.person,
                progress=lambda *values: self._progress(job, *values),
                cancelled=job.cancel_event.is_set,
            )
        except ScanCancelled:
            self._update(job, status="cancelled", phase="cancelled", message="识别已终止，未生成审核批次")
            return
        except Exception as error:
            self._update(job, status="failed", phase="failed", message=str(error))
            return
        self._update(
            job,
            status="completed",
            phase="completed",
            completed=result.documents,
            total=result.documents,
            errors=result.errors[:20],
            result=_result_payload(result),
            message="识别完成，已生成审核结果",
        )

    def _progress(self, job: ScanJob, phase: str, completed: int, total: int) -> None:
        messages = {
            "recognizing": "正在识别文件",
            "saving": "正在生成匹配和审核结果",
            "completed": "识别完成",
        }
        self._update(job, phase=phase, completed=completed, total=total, message=messages.get(phase, "正在处理"))

    def _update(self, job: ScanJob, **values: object) -> None:
        with self._lock:
            for key, value in values.items():
                setattr(job, key, value)
            job.updated_at = _now()


def _result_payload(result: ScanResult) -> dict[str, int | str]:
    return {
        "batch_id": result.batch_id,
        "batch_key": result.batch_key,
        "documents": result.documents,
        "orders": result.orders,
        "invoices": result.invoices,
        "matches": result.matches,
    }
