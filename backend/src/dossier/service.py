"""卷册接收核销服务：开批、收卷出回执、闸门校验、自动核销与恢复。

关键不变量：
- 每次收卷在单事务内完成（卷落库 + 回执落库）；
- 同卷同内容重试返回同一回执、不新增任何数据；
- 同边同卷号内容不一致直接拒收，原卷不动；
- 两边齐全才跑闸门，闸门失败整批改 rejected 且永不核销；
- 闸门通过则在同事务内出唯一差异单并置 reconciled；
- 末卷事务提交后任何中断，重启只需重新触发 finalize_if_complete，
  已落库的卷无需重送，且报告主键保证只出一份。
"""
from sqlalchemy.exc import IntegrityError

from . import repository as repo
from .constants import BatchState, SIDES, Side, SubmissionOutcome
from .domain import (
    RecordError, build_report, reconcile, run_gate, validate_volume_records,
)
from .encoding import content_hash, new_id, now_ms


class BatchNotFound(LookupError):
    pass


class BatchClosed(PermissionError):
    pass


class VolumeConflict(PermissionError):
    pass


def open_batch(label: str, declared: dict, storage_engine=None) -> dict:
    """登记一批核销任务及两边应到卷数/记录总数。"""
    normalized = {}
    for side in SIDES:
        spec = declared.get(side.value)
        if not isinstance(spec, dict):
            raise RecordError(f"缺少 {side.value} 的申报")
        volume_count = spec.get("volume_count")
        record_count = spec.get("record_count")
        if not isinstance(volume_count, int) or isinstance(volume_count, bool) or volume_count < 1:
            raise RecordError(f"{side.value}.volume_count 必须是 >=1 的整数")
        if not isinstance(record_count, int) or isinstance(record_count, bool) or record_count < 0:
            raise RecordError(f"{side.value}.record_count 必须是非负整数")
        normalized[side.value] = {
            "volume_count": volume_count, "record_count": record_count}

    row = {
        "id": new_id(),
        "label": label,
        "declared": normalized,
        "state": BatchState.OPEN.value,
        "rejection_reasons": [],
        "created_at_ms": now_ms(),
        "finalized_at_ms": None,
    }
    context = storage_engine.begin() if storage_engine is not None else repo.begin()
    with context as connection:
        repo.insert_batch(connection, row)
    return row


def submit_volume(batch_id: str, side: Side, volume_no: int,
                  raw_records: list, storage_engine=None) -> dict:
    """收下一卷并出回执；返回回执信息（含 outcome）。"""
    if not isinstance(volume_no, int) or isinstance(volume_no, bool) or volume_no < 1:
        raise RecordError("volume_no 必须是 >=1 的整数")
    records = validate_volume_records(raw_records)
    digest = content_hash(records)

    context = storage_engine.begin() if storage_engine is not None else repo.begin()
    with context as connection:
        batch = repo.get_batch(connection, batch_id)
        if batch is None:
            raise BatchNotFound(batch_id)
        if batch["state"] != BatchState.OPEN.value:
            raise BatchClosed(f"批次 {batch_id} 已 {batch['state']}，不再收卷")

        existing = repo.get_volume(connection, batch_id, side.value, volume_no)
        if existing is not None:
            if existing["content_hash"] == digest:
                # 同卷同内容重试：幂等，返回原回执，不新增任何行。
                return {
                    "outcome": SubmissionOutcome.DUPLICATE.value,
                    "receipt_id": existing["receipt_id"],
                    "volume_id": existing["id"],
                    "side": side.value, "volume_no": volume_no,
                    "content_hash": digest, "record_count": len(records),
                }
            # 同边同卷号换了内容：拒收，不动原卷。
            receipt = {
                "id": new_id(), "batch_id": batch_id, "side": side.value,
                "volume_no": volume_no, "outcome": SubmissionOutcome.REJECTED.value,
                "content_hash": digest, "accepted_volume_id": None,
                "created_at_ms": now_ms(),
            }
            repo.insert_receipt(connection, receipt)
            return {
                "outcome": SubmissionOutcome.REJECTED.value,
                "receipt_id": receipt["id"], "volume_id": None,
                "side": side.value, "volume_no": volume_no,
                "content_hash": digest, "record_count": len(records),
            }

        volume_id = new_id()
        receipt_id = new_id()
        volume_row = {
            "id": volume_id, "batch_id": batch_id, "side": side.value,
            "volume_no": volume_no, "content_hash": digest,
            "record_count": len(records), "records": records,
            "receipt_id": receipt_id, "received_at_ms": now_ms(),
        }
        receipt_row = {
            "id": receipt_id, "batch_id": batch_id, "side": side.value,
            "volume_no": volume_no, "outcome": SubmissionOutcome.ACCEPTED.value,
            "content_hash": digest, "accepted_volume_id": volume_id,
            "created_at_ms": now_ms(),
        }
        try:
            repo.insert_volume(connection, volume_row)
        except IntegrityError as exc:  # 并发同槽位，唯一索引兜底
            raise VolumeConflict(str(exc)) from exc
        repo.insert_receipt(connection, receipt_row)

        # 末卷若在本事务落库，齐全判定与核销也在同事务完成；
        # 即使之后进程中断，重放 finalize_if_complete 即可续上。
        finalized = _finalize_if_ready(connection, batch)
        return {
            "outcome": SubmissionOutcome.ACCEPTED.value,
            "receipt_id": receipt_id, "volume_id": volume_id,
            "side": side.value, "volume_no": volume_no,
            "content_hash": digest, "record_count": len(records),
            "batch_state": finalized["state"] if finalized else batch["state"],
        }


def _finalize_if_ready(connection, batch: dict) -> dict | None:
    """两边卷数齐全则跑闸门并核销；未齐全返回 None。可安全重放。"""
    batch_id = batch["id"]
    if batch["state"] != BatchState.OPEN.value:
        return batch

    grouped = repo.volumes_by_side(connection, batch_id)
    declared = batch["declared"]
    complete = all(
        len(grouped[side.value]) == declared[side.value]["volume_count"]
        for side in SIDES
    )
    if not complete:
        return None

    problems: list[str] = []
    for side in SIDES:
        problems.extend(run_gate(
            side,
            volume_count=declared[side.value]["volume_count"],
            expected_records=declared[side.value]["record_count"],
            received_volumes=grouped[side.value],
        ))

    if problems:
        repo.mark_batch_state(
            connection, batch_id, BatchState.REJECTED.value,
            reasons=problems, finalized_at_ms=now_ms())
        return repo.get_batch(connection, batch_id)

    entries = reconcile(grouped[Side.MANIFEST.value], grouped[Side.CARRIER.value])
    updated = repo.get_batch(connection, batch_id)
    report = build_report(updated, grouped, entries)
    # 报告以 batch_id 为主键：重放时若已存在则不重复出单。
    if repo.get_report(connection, batch_id) is None:
        repo.upsert_report(connection, {
            "batch_id": batch_id, "report": report,
            "content_hash": content_hash(report),
            "created_at_ms": now_ms(),
        })
    repo.mark_batch_state(
        connection, batch_id, BatchState.RECONCILED.value,
        reasons=[], finalized_at_ms=now_ms())
    return repo.get_batch(connection, batch_id)


def recover(batch_id: str, storage_engine=None) -> dict:
    """中断恢复：不重送任何卷，只重放齐全判定/核销，返回最新批次状态。"""
    context = storage_engine.begin() if storage_engine is not None else repo.begin()
    with context as connection:
        batch = repo.get_batch(connection, batch_id)
        if batch is None:
            raise BatchNotFound(batch_id)
        finalized = _finalize_if_ready(connection, batch)
        return finalized or batch


def get_batch(batch_id: str, storage_engine=None) -> dict:
    context = storage_engine.connect() if storage_engine is not None else repo.open_connection()
    with context as connection:
        batch = repo.get_batch(connection, batch_id)
        if batch is None:
            raise BatchNotFound(batch_id)
        return batch


def get_report(batch_id: str, storage_engine=None) -> dict:
    context = storage_engine.connect() if storage_engine is not None else repo.open_connection()
    with context as connection:
        row = repo.get_report(connection, batch_id)
        if row is None:
            raise BatchNotFound(f"批次 {batch_id} 暂无差异单")
        return row["report"]


def get_receipts(batch_id: str, storage_engine=None) -> list[dict]:
    context = storage_engine.connect() if storage_engine is not None else repo.open_connection()
    with context as connection:
        if repo.get_batch(connection, batch_id) is None:
            raise BatchNotFound(batch_id)
        return repo.list_receipts(connection, batch_id)
