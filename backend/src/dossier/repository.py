"""卷册子系统仓储：所有读写均在事务内完成，崩溃后靠库内状态恢复。"""
from sqlalchemy import select

from .constants import SIDES
from .models import dossier_batches, dossier_receipts, dossier_reports, dossier_volumes
from .storage import engine


class NotFound(LookupError):
    pass


def insert_batch(connection, row: dict) -> None:
    connection.execute(dossier_batches.insert().values(**row))


def get_batch(connection, batch_id: str) -> dict | None:
    row = connection.execute(
        select(dossier_batches).where(dossier_batches.c.id == batch_id)
    ).mappings().first()
    return dict(row) if row else None


def list_batches(connection, limit: int, offset: int) -> list[dict]:
    query = (
        select(dossier_batches)
        .order_by(dossier_batches.c.created_at_ms.desc(),
                  dossier_batches.c.id.desc())
        .limit(limit).offset(offset)
    )
    return [dict(row) for row in connection.execute(query).mappings()]


def get_volume(connection, batch_id: str, side: str, volume_no: int) -> dict | None:
    row = connection.execute(
        select(dossier_volumes).where(
            dossier_volumes.c.batch_id == batch_id,
            dossier_volumes.c.side == side,
            dossier_volumes.c.volume_no == volume_no,
        )
    ).mappings().first()
    return dict(row) if row else None


def insert_volume(connection, row: dict) -> None:
    connection.execute(dossier_volumes.insert().values(**row))


def insert_receipt(connection, row: dict) -> None:
    connection.execute(dossier_receipts.insert().values(**row))


def list_receipts(connection, batch_id: str) -> list[dict]:
    query = (
        select(dossier_receipts)
        .where(dossier_receipts.c.batch_id == batch_id)
        .order_by(dossier_receipts.c.created_at_ms.asc(),
                  dossier_receipts.c.id.asc())
    )
    return [dict(row) for row in connection.execute(query).mappings()]


def volumes_by_side(connection, batch_id: str) -> dict[str, dict[int, dict]]:
    rows = connection.execute(
        select(dossier_volumes).where(
            dossier_volumes.c.batch_id == batch_id)
    ).mappings().all()
    grouped: dict[str, dict[int, dict]] = {side.value: {} for side in SIDES}
    for row in rows:
        grouped[row["side"]][row["volume_no"]] = dict(row)
    return grouped


def mark_batch_state(connection, batch_id: str, state: str,
                     reasons: list[str] | None = None,
                     finalized_at_ms: int | None = None) -> None:
    connection.execute(
        dossier_batches.update()
        .where(dossier_batches.c.id == batch_id)
        .values(state=state, rejection_reasons=reasons or [],
                finalized_at_ms=finalized_at_ms)
    )


def upsert_report(connection, row: dict) -> None:
    connection.execute(dossier_reports.insert().values(**row))


def get_report(connection, batch_id: str) -> dict | None:
    row = connection.execute(
        select(dossier_reports).where(
            dossier_reports.c.batch_id == batch_id)
    ).mappings().first()
    return dict(row) if row else None


def begin():
    return engine.begin()


def open_connection():
    return engine.connect()
