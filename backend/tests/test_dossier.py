"""卷册接收核销子系统测试。

覆盖需求：乱序收卷、回执幂等、换内容拒收、缺卷/条数/重号闸门、
自动核销、四类差异、中断恢复不重送、差异单唯一且可回溯原卷、
卷号越界、批次隔离。
"""
import unittest

from sqlalchemy import create_engine, select
from sqlalchemy.pool import StaticPool

from src.dossier import repository as repo
from src.dossier.constants import BatchState, DiffKind, Side, SubmissionOutcome
from src.dossier.domain import reconcile, run_gate, validate_volume_records
from src.dossier.models import dossier_metadata, dossier_volumes
from src.dossier.service import (
    BatchClosed, BatchNotFound, get_receipts, get_report,
    open_batch, recover, submit_volume,
)


def make_engine():
    # StaticPool 让内存库在所有线程/连接间共享同一份数据
    storage = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    dossier_metadata.create_all(storage)
    return storage


def declaration(manifest_volumes, manifest_records,
                carrier_volumes, carrier_records):
    return {
        Side.MANIFEST.value: {"volume_count": manifest_volumes,
                              "record_count": manifest_records},
        Side.CARRIER.value: {"volume_count": carrier_volumes,
                             "record_count": carrier_records},
    }


def rec(no, amount, detail=None):
    return {"record_no": no, "amount_cents": amount, "detail": detail}


class DossierServiceTests(unittest.TestCase):
    def setUp(self):
        self.db = make_engine()

    def open(self, declared):
        return open_batch("测试批", declared, storage_engine=self.db)

    # 1. 乱序收卷、齐全后自动核销，同卷重试幂等不新增
    def test_out_of_order_delivery_auto_reconciles_and_idempotent(self):
        batch = self.open(declaration(2, 3, 2, 3))
        bid = batch["id"]

        r2 = submit_volume(bid, Side.MANIFEST, 2,
                           [rec("M3", 300)], storage_engine=self.db)
        self.assertEqual(r2["outcome"], SubmissionOutcome.ACCEPTED)
        # 还没齐，仍在收卷
        self.assertEqual(r2["batch_state"], BatchState.OPEN)

        # 同卷同内容重试：幂等，回执相同、不新增卷
        retry = submit_volume(bid, Side.MANIFEST, 2,
                              [rec("M3", 300)], storage_engine=self.db)
        self.assertEqual(retry["outcome"], SubmissionOutcome.DUPLICATE)
        self.assertEqual(retry["receipt_id"], r2["receipt_id"])
        with self.db.connect() as conn:
            rows = conn.execute(select(dossier_volumes).where(
                dossier_volumes.c.batch_id == bid)).mappings().all()
        self.assertEqual(len(rows), 1)

        # 账单卷先到、清册第 1 卷后到，乱序齐全
        submit_volume(bid, Side.CARRIER, 1,
                      [rec("M1", 100), rec("M2", 200)], storage_engine=self.db)
        submit_volume(bid, Side.CARRIER, 2,
                      [rec("M3", 350)], storage_engine=self.db)
        last = submit_volume(bid, Side.MANIFEST, 1,
                             [rec("M1", 100), rec("M2", 200)],
                             storage_engine=self.db)
        self.assertEqual(last["batch_state"], BatchState.RECONCILED)

        report = get_report(bid, storage_engine=self.db)
        kinds = {e["record_no"]: e["kind"] for e in report["entries"]}
        self.assertEqual(kinds["M1"], DiffKind.MATCHED)
        self.assertEqual(kinds["M2"], DiffKind.MATCHED)
        self.assertEqual(kinds["M3"], DiffKind.AMOUNT_MISMATCH)
        self.assertEqual(report["summary"]["counts"]["amount_mismatch"], 1)
        self.assertTrue(report["summary"]["has_discrepancy"])

        # 差异单能回溯用过的原卷（卷号、回执、内容哈希、条数）
        used = {u["volume_no"]: u for u in report["used_volumes"]["manifest"]}
        self.assertEqual(used[2]["receipt_id"], r2["receipt_id"])
        self.assertEqual(used[2]["record_count"], 1)
        self.assertEqual(len(used[2]["content_hash"]), 64)

    # 2. 同边同卷号换内容 -> 拒收，原卷不动
    def test_same_slot_changed_content_is_rejected(self):
        batch = self.open(declaration(1, 1, 1, 1))
        bid = batch["id"]
        first = submit_volume(bid, Side.CARRIER, 1,
                              [rec("X1", 100)], storage_engine=self.db)
        changed = submit_volume(bid, Side.CARRIER, 1,
                                [rec("X1", 999)], storage_engine=self.db)
        self.assertEqual(changed["outcome"], SubmissionOutcome.REJECTED)
        self.assertIsNone(changed["volume_id"])
        # 原卷哈希仍是首送内容
        with self.db.connect() as conn:
            stored = repo.get_volume(conn, bid, Side.CARRIER.value, 1)
        self.assertEqual(stored["content_hash"], first["content_hash"])
        receipts = get_receipts(bid, storage_engine=self.db)
        outcomes = [r["outcome"] for r in receipts]
        self.assertIn(SubmissionOutcome.ACCEPTED.value, outcomes)
        self.assertIn(SubmissionOutcome.REJECTED.value, outcomes)

    # 3. 缺卷 -> 闸门失败，整批 rejected，不出差异单
    def test_missing_volume_rejects_whole_batch(self):
        batch = self.open(declaration(2, 2, 1, 1))
        bid = batch["id"]
        submit_volume(bid, Side.MANIFEST, 1,
                      [rec("M1", 100), rec("M2", 200)], storage_engine=self.db)
        submit_volume(bid, Side.CARRIER, 1,
                      [rec("M1", 100)], storage_engine=self.db)
        # 清册缺第 2 卷，永远不会齐全；补一张账单无关卷也无法触发，
        # 这里直接对齐全后缺失场景：把申报改为 2 卷但只送 1 卷后调用 recover
        result = recover(bid, storage_engine=self.db)
        # 未齐全时保持 open
        self.assertEqual(result["state"], BatchState.OPEN)

        # 再开一个真的会齐全但缺卷的批：申报 2 卷，实送卷号 1 和 3（越界）
        bad = self.open(declaration(2, 2, 1, 1))
        b2 = bad["id"]
        submit_volume(b2, Side.MANIFEST, 1, [rec("A", 1)], storage_engine=self.db)
        submit_volume(b2, Side.MANIFEST, 3, [rec("B", 2)], storage_engine=self.db)
        submit_volume(b2, Side.CARRIER, 1, [rec("A", 1)], storage_engine=self.db)
        state = recover(b2, storage_engine=self.db)
        self.assertEqual(state["state"], BatchState.REJECTED)
        self.assertTrue(any("缺卷" in reason or "越界" in reason
                            for reason in state["rejection_reasons"]))
        with self.assertRaises(BatchNotFound):
            get_report(b2, storage_engine=self.db)

    # 4. 记录总数对不上 -> rejected
    def test_record_count_mismatch_rejects(self):
        batch = self.open(declaration(1, 2, 1, 1))
        bid = batch["id"]
        submit_volume(bid, Side.MANIFEST, 1,
                      [rec("M1", 100)], storage_engine=self.db)  # 申报 2 实收 1
        submit_volume(bid, Side.CARRIER, 1,
                      [rec("M1", 100)], storage_engine=self.db)
        state = recover(bid, storage_engine=self.db)
        self.assertEqual(state["state"], BatchState.REJECTED)
        self.assertTrue(any("记录总数不符" in r for r in state["rejection_reasons"]))

    # 5. 同一边记录跨卷重号 -> rejected
    def test_duplicate_record_no_across_volumes_rejects(self):
        batch = self.open(declaration(2, 3, 1, 2))
        bid = batch["id"]
        submit_volume(bid, Side.MANIFEST, 1,
                      [rec("DUP", 1), rec("M2", 2)], storage_engine=self.db)
        submit_volume(bid, Side.MANIFEST, 2,
                      [rec("DUP", 3)], storage_engine=self.db)  # 重号
        submit_volume(bid, Side.CARRIER, 1,
                      [rec("DUP", 1), rec("M2", 2)], storage_engine=self.db)
        state = recover(bid, storage_engine=self.db)
        self.assertEqual(state["state"], BatchState.REJECTED)
        self.assertTrue(any("跨卷重号" in r for r in state["rejection_reasons"]))

    # 6. 末卷收下后中断：恢复不重送，自动核销且只出一份差异单
    def test_recovery_after_last_volume_no_resend_single_report(self):
        batch = self.open(declaration(1, 2, 1, 2))
        bid = batch["id"]
        submit_volume(bid, Side.MANIFEST, 1,
                      [rec("R1", 100), rec("R2", 200)], storage_engine=self.db)
        # 末卷送达（模拟提交后、自动核销前进程崩溃：这里用独立连接只送卷不触发终结）
        # submit_volume 已在同事务终结；为模拟崩溃，直接插入卷后不跑 finalize。
        from src.dossier.encoding import content_hash, new_id, now_ms
        records = validate_volume_records([rec("R1", 100), rec("R3", 300)])
        with self.db.begin() as conn:
            vid, rid = new_id(), new_id()
            repo.insert_volume(conn, {
                "id": vid, "batch_id": bid, "side": Side.CARRIER.value,
                "volume_no": 1, "content_hash": content_hash(records),
                "record_count": 2, "records": records, "receipt_id": rid,
                "received_at_ms": now_ms()})
            repo.insert_receipt(conn, {
                "id": rid, "batch_id": bid, "side": Side.CARRIER.value,
                "volume_no": 1, "outcome": SubmissionOutcome.ACCEPTED.value,
                "content_hash": content_hash(records),
                "accepted_volume_id": vid, "created_at_ms": now_ms()})
        # 崩溃时刻：批次仍 open，尚无报告
        self.assertEqual(repo.get_batch(self.db.connect(), bid)["state"],
                         BatchState.OPEN)

        # 恢复：不重送任何卷
        recovered = recover(bid, storage_engine=self.db)
        self.assertEqual(recovered["state"], BatchState.RECONCILED)
        report1 = get_report(bid, storage_engine=self.db)
        # 再恢复一次：报告仍是同一份，不重复生成
        recover(bid, storage_engine=self.db)
        report2 = get_report(bid, storage_engine=self.db)
        self.assertEqual(report1["summary"], report2["summary"])
        with self.db.connect() as conn:
            self.assertEqual(len(repo.volumes_by_side(conn, bid)["carrier"]), 1)

        kinds = {e["record_no"]: e["kind"] for e in report1["entries"]}
        self.assertEqual(kinds["R1"], DiffKind.MATCHED)
        self.assertEqual(kinds["R2"], DiffKind.MANIFEST_ONLY)
        self.assertEqual(kinds["R3"], DiffKind.CARRIER_ONLY)

    # 7. 批次终结后拒绝再收卷
    def test_closed_batch_refuses_more_volumes(self):
        batch = self.open(declaration(1, 1, 1, 1))
        bid = batch["id"]
        submit_volume(bid, Side.MANIFEST, 1, [rec("K", 1)], storage_engine=self.db)
        submit_volume(bid, Side.CARRIER, 1, [rec("K", 1)], storage_engine=self.db)
        with self.assertRaises(BatchClosed):
            submit_volume(bid, Side.MANIFEST, 1, [rec("K", 1)],
                          storage_engine=self.db)

    # 8. 不存在的批次
    def test_unknown_batch(self):
        with self.assertRaises(BatchNotFound):
            submit_volume("nope", Side.MANIFEST, 1, [], storage_engine=self.db)

    # 9. 批次隔离：同卷号在不同批互不影响
    def test_batches_are_isolated(self):
        b1 = self.open(declaration(1, 1, 1, 1))
        b2 = self.open(declaration(1, 1, 1, 1))
        r1 = submit_volume(b1["id"], Side.MANIFEST, 1,
                           [rec("S", 1)], storage_engine=self.db)
        r2 = submit_volume(b2["id"], Side.MANIFEST, 1,
                           [rec("S", 2)], storage_engine=self.db)
        self.assertEqual(r1["outcome"], SubmissionOutcome.ACCEPTED)
        self.assertEqual(r2["outcome"], SubmissionOutcome.ACCEPTED)
        self.assertNotEqual(r1["content_hash"], r2["content_hash"])


class DomainRuleTests(unittest.TestCase):
    def test_gate_reports_all_three_problems(self):
        # 申报 3 卷：卷2 缺失、卷1 内重号（不算跨卷）、D 跨卷1与卷3 -> 跨卷重号
        volumes = {
            1: {"records": [rec("D", 1), rec("D", 2)]},
            3: {"records": [rec("D", 3)]},
        }
        problems = run_gate(Side.MANIFEST, volume_count=3,
                            expected_records=9, received_volumes=volumes)
        joined = " | ".join(problems)
        self.assertIn("缺卷", joined)
        self.assertIn("记录总数不符", joined)
        self.assertIn("跨卷重号", joined)

    def test_out_of_range_volume_is_flagged(self):
        # 卷号越界独立报错；越界卷不参与条数与重号判定
        volumes = {1: {"records": [rec("A", 1)]},
                   3: {"records": [rec("B", 2)]}}
        joined = " | ".join(run_gate(
            Side.MANIFEST, volume_count=2, expected_records=1,
            received_volumes=volumes))
        self.assertIn("缺卷", joined)
        self.assertIn("越界", joined)

    def test_within_volume_duplicate_is_not_cross_volume(self):
        # 同一卷内重号不触发“跨卷重号”；条数与申报一致即通过
        volumes = {1: {"records": [rec("D", 1), rec("D", 2)]}}
        problems = run_gate(Side.MANIFEST, volume_count=1,
                            expected_records=2, received_volumes=volumes)
        self.assertEqual(problems, [])

    def test_reconcile_full_outer_and_deltas(self):
        manifest = {1: {"records": [rec("A", 100), rec("B", 200)]}}
        carrier = {1: {"records": [rec("A", 130), rec("C", 50)]}}
        entries = reconcile(manifest, carrier)
        by_no = {e["record_no"]: e for e in entries}
        self.assertEqual(by_no["A"]["delta_cents"], 30)
        self.assertEqual(by_no["B"]["kind"], DiffKind.MANIFEST_ONLY)
        self.assertEqual(by_no["B"]["delta_cents"], -200)
        self.assertEqual(by_no["C"]["kind"], DiffKind.CARRIER_ONLY)
        self.assertEqual(by_no["C"]["delta_cents"], 50)
        # 来源卷可回溯
        self.assertEqual(by_no["C"]["carrier_volume"], 1)
        self.assertIsNone(by_no["C"]["manifest_volume"])

    def test_invalid_record_structures(self):
        with self.assertRaises(ValueError):
            validate_volume_records([{"record_no": "", "amount_cents": 1}])
        with self.assertRaises(ValueError):
            validate_volume_records([{"record_no": "x", "amount_cents": -1}])
        with self.assertRaises(ValueError):
            validate_volume_records([{"record_no": "x", "amount_cents": 1.5}])
        with self.assertRaises(ValueError):
            validate_volume_records("not-a-list")


if __name__ == "__main__":
    unittest.main()
