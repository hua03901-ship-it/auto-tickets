from __future__ import annotations

from pydantic import BaseModel, Field


class MatchCreate(BaseModel):
    person: str
    order_ids: list[int] = Field(min_length=1)
    invoice_ids: list[int] = Field(min_length=1)
    category: str
    reason: str = ""


class MatchUpdate(BaseModel):
    category: str
    reason: str = ""
    status: str = "suggested"


class BatchConfirm(BaseModel):
    dry_run: bool = True


class ItemReviewUpdate(BaseModel):
    category: str
    status: str = "confirmed"
    amount_cents: int | None = Field(default=None, ge=1)


class MatchItemAdd(BaseModel):
    kind: str
    item_id: int = Field(ge=1)


class ModelConfigCreate(BaseModel):
    model_type: str
    name: str = Field(min_length=1, max_length=100)
    provider: str = Field(min_length=1, max_length=100)
    base_url: str = Field(default="", max_length=500)
    model_name: str = Field(default="", max_length=200)
    app_id: str = Field(default="", max_length=200)
    region: str = Field(default="", max_length=100)
    api_key: str = Field(default="", max_length=1000)
    secret_key: str = Field(default="", max_length=1000)
    activate: bool = False


class ModelConfigUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    provider: str = Field(min_length=1, max_length=100)
    base_url: str = Field(default="", max_length=500)
    model_name: str = Field(default="", max_length=200)
    app_id: str = Field(default="", max_length=200)
    region: str = Field(default="", max_length=100)
    api_key: str | None = Field(default=None, max_length=1000)
    secret_key: str | None = Field(default=None, max_length=1000)
    activate: bool = False
