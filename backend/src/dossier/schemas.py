from pydantic import BaseModel, Field

from .constants import Side


class SideDeclaration(BaseModel):
    volume_count: int = Field(ge=1)
    record_count: int = Field(ge=0)


class BatchOpenRequest(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    declared: dict[Side, SideDeclaration]


class RecordIn(BaseModel):
    record_no: str = Field(min_length=1)
    amount_cents: int = Field(ge=0)
    detail: str | None = None


class VolumeSubmitRequest(BaseModel):
    side: Side
    volume_no: int = Field(ge=1)
    records: list[RecordIn]
