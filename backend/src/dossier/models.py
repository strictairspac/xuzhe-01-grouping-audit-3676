from sqlalchemy import (
    JSON, BigInteger, Column, ForeignKey, Index, Integer, MetaData, String, Table,
)


dossier_metadata = MetaData()

dossier_batches = Table(
    "dossier_batches", dossier_metadata,
    Column("id", String(36), primary_key=True),
    Column("label", String(120), nullable=False),
    # declared: {"manifest": {"volume_count": n, "record_count": n}, "carrier": {...}}
    Column("declared", JSON, nullable=False),
    Column("state", String(16), nullable=False),
    Column("rejection_reasons", JSON, nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("finalized_at_ms", BigInteger),
)

dossier_volumes = Table(
    "dossier_volumes", dossier_metadata,
    Column("id", String(36), primary_key=True),
    Column("batch_id", String(36),
           ForeignKey("dossier_batches.id"), nullable=False),
    Column("side", String(12), nullable=False),
    Column("volume_no", Integer, nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("record_count", Integer, nullable=False),
    Column("records", JSON, nullable=False),
    Column("receipt_id", String(36), nullable=False),
    Column("received_at_ms", BigInteger, nullable=False),
    # 同一边同一卷号只允许收下一份内容
    Index("uq_volume_slot", "batch_id", "side", "volume_no", unique=True),
)

dossier_receipts = Table(
    "dossier_receipts", dossier_metadata,
    Column("id", String(36), primary_key=True),
    Column("batch_id", String(36),
           ForeignKey("dossier_batches.id"), nullable=False),
    Column("side", String(12), nullable=False),
    Column("volume_no", Integer, nullable=False),
    Column("outcome", String(12), nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("accepted_volume_id", String(36)),
    Column("created_at_ms", BigInteger, nullable=False),
    Index("receipt_lookup", "batch_id", "side", "volume_no"),
)

dossier_reports = Table(
    "dossier_reports", dossier_metadata,
    # 同一批只出一份差异单：以 batch_id 为主键
    Column("batch_id", String(36),
           ForeignKey("dossier_batches.id"), primary_key=True),
    Column("report", JSON, nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
)
