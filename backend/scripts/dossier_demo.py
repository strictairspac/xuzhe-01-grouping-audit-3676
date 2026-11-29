"""卷册核销端到端演示（可直接 `python -m scripts.dossier_demo`）。

用文件型 SQLite 分两个进程阶段演示：
  阶段 A：开批、乱序送卷、模拟末卷落库后进程崩溃（不触发核销）；
  阶段 B：新进程仅调用 recover，不重送任何卷，自动核销并只出一份差异单。
另含：同卷幂等重试、换内容拒收、缺卷/条数/重号拒收批次。
"""
import os
import sys
import tempfile

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from src.dossier import repository as repo
from src.dossier.constants import BatchState, Side, SubmissionOutcome
from src.dossier.encoding import content_hash, new_id, now_ms
from src.dossier.models import dossier_metadata
from src.dossier.service import (
    get_receipts, get_report, open_batch, recover, submit_volume,
)
from src.dossier.domain import validate_volume_records


def fresh_engine(path: str):
    if path == ":memory:":
        return create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    return create_engine(f"sqlite:///{path}")


def rec(no, amount):
    return {"record_no": no, "amount_cents": amount}


def declare(mv, mr, cv, cr):
    return {
        Side.MANIFEST.value: {"volume_count": mv, "record_count": mr},
        Side.CARRIER.value: {"volume_count": cv, "record_count": cr},
    }


def stage_a(path: str) -> str:
    engine = fresh_engine(path)
    repo.engine = engine
    dossier_metadata.create_all(engine)

    batch = open_batch("中断恢复演示", declare(2, 3, 1, 3), storage_engine=engine)
    bid = batch["id"]

    # 乱序：清册第 2 卷先到
    print("[A] 送清册第2卷 ->",
          submit_volume(bid, Side.MANIFEST, 2, [rec("M3", 300)],
                        storage_engine=engine)["outcome"])
    # 同卷同内容重试
    print("[A] 重送清册第2卷 ->",
          submit_volume(bid, Side.MANIFEST, 2, [rec("M3", 300)],
                        storage_engine=engine)["outcome"])
    # 清册第 1 卷
    submit_volume(bid, Side.MANIFEST, 1,
                  [rec("M1", 100), rec("M2", 200)], storage_engine=engine)

    # 模拟“末卷已落库、核销尚未执行进程就崩溃”：直接插卷不走 finalize
    records = validate_volume_records([rec("M1", 100), rec("M2", 210), rec("M4", 50)])
    vid, rid = new_id(), new_id()
    with engine.begin() as conn:
        repo.insert_volume(conn, {
            "id": vid, "batch_id": bid, "side": Side.CARRIER.value,
            "volume_no": 1, "content_hash": content_hash(records),
            "record_count": 3, "records": records, "receipt_id": rid,
            "received_at_ms": now_ms()})
        repo.insert_receipt(conn, {
            "id": rid, "batch_id": bid, "side": Side.CARRIER.value,
            "volume_no": 1, "outcome": SubmissionOutcome.ACCEPTED.value,
            "content_hash": content_hash(records),
            "accepted_volume_id": vid, "created_at_ms": now_ms()})
    state = repo.get_batch(engine.connect(), bid)["state"]
    print(f"[A] 末卷已落库，模拟崩溃前批次状态: {state}")
    assert state == BatchState.OPEN.value
    return bid


def stage_b(path: str, bid: str):
    # 全新进程：重新建引擎，不重送任何卷
    engine = fresh_engine(path)
    repo.engine = engine

    state = recover(bid, storage_engine=engine)
    print(f"[B] 恢复后批次状态: {state['state']}")
    assert state["state"] == BatchState.RECONCILED.value

    report = get_report(bid, storage_engine=engine)
    print("[B] 差异汇总:", report["summary"])
    print("[B] 差异条目:")
    for entry in report["entries"]:
        print("    ", entry)
    print("[B] 差异单回溯的原卷:")
    for side, used in report["used_volumes"].items():
        for volume in used:
            print(f"     {side} 卷{volume['volume_no']} "
                  f"回执={volume['receipt_id']} 条数={volume['record_count']}")

    # 再恢复一次，确认不会出第二份
    before = report["summary"]
    recover(bid, storage_engine=engine)
    assert get_report(bid, storage_engine=engine)["summary"] == before
    print("[B] 二次恢复后差异单仍为同一份")


def rejection_demo():
    engine = fresh_engine(":memory:")
    dossier_metadata.create_all(engine)

    # 换内容拒收
    b1 = open_batch("换内容拒收", declare(1, 1, 1, 1), storage_engine=engine)
    submit_volume(b1["id"], Side.CARRIER, 1, [rec("X", 100)], storage_engine=engine)
    changed = submit_volume(b1["id"], Side.CARRIER, 1, [rec("X", 999)],
                            storage_engine=engine)
    print("[C] 同卷号换内容 ->", changed["outcome"])
    assert changed["outcome"] == SubmissionOutcome.REJECTED.value

    # 缺卷 + 条数不符 + 跨卷重号，整批不核销
    b2 = open_batch("闸门拒收", declare(2, 5, 1, 1), storage_engine=engine)
    submit_volume(b2["id"], Side.MANIFEST, 1,
                  [rec("D", 1), rec("D", 2)], storage_engine=engine)
    submit_volume(b2["id"], Side.MANIFEST, 3, [rec("D", 3)], storage_engine=engine)
    submit_volume(b2["id"], Side.CARRIER, 1, [rec("D", 1)], storage_engine=engine)
    final = recover(b2["id"], storage_engine=engine)
    print("[C] 闸门问题:")
    for reason in final["rejection_reasons"]:
        print("     -", reason)
    assert final["state"] == BatchState.REJECTED.value
    try:
        get_report(b2["id"], storage_engine=engine)
    except Exception as exc:  # noqa: BLE001
        print("[C] 拒收批无差异单:", exc)
    print("[C] 回执历史条数:", len(get_receipts(b2["id"], storage_engine=engine)))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "dossier_demo.sqlite3")
        bid = stage_a(path)
        stage_b(path, bid)
    rejection_demo()
    print("\n全部演示场景通过。")


if __name__ == "__main__":
    sys.exit(main())
