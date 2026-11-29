"""卷册子系统 HTTP 端到端测试：路由、鉴权依赖覆盖、状态码与报文。"""
import os
import unittest

os.environ.setdefault("COMPOSE_PROJECT_NAME", "dossier-test")
os.environ.setdefault("JWT_SECRET", "dossier-test-signing-secret-0123456789")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("DEMO_PASSWORD", "test-password")
os.environ.setdefault("DB_DRIVER", "postgresql+psycopg")
os.environ.setdefault("DB_USER", "u")
os.environ.setdefault("DB_PASSWORD", "p")
os.environ.setdefault("DB_NAME", "d")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from src.constants import Role
from src.dossier import repository as repo
from src.dossier.constants import BatchState, Side
from src.dossier.models import dossier_metadata
from src.dossier.routes import router
from src.security.access import Actor, actor, can_write


class DossierApiTests(unittest.TestCase):
    def setUp(self):
        self.db = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        dossier_metadata.create_all(self.db)
        self._original_engine = repo.engine
        repo.engine = self.db

        self.app = FastAPI()
        self.app.include_router(router)
        self.operator = Actor(email="operator@demo.local", role=Role.OPERATOR)
        self.viewer = Actor(email="viewer@demo.local", role=Role.VIEWER)
        self.app.dependency_overrides[can_write] = lambda: self.operator
        self.app.dependency_overrides[actor] = lambda: self.viewer
        self.client = TestClient(self.app)

    def tearDown(self):
        repo.engine = self._original_engine

    def open_batch(self):
        body = {
            "label": "接口验证批",
            "declared": {
                Side.MANIFEST.value: {"volume_count": 1, "record_count": 2},
                Side.CARRIER.value: {"volume_count": 1, "record_count": 2},
            },
        }
        reply = self.client.post("/api/dossier/batches", json=body)
        self.assertEqual(reply.status_code, 201, reply.text)
        return reply.json()["id"]

    def test_full_flow_over_http(self):
        bid = self.open_batch()

        # 乱序先送账单
        reply = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "carrier", "volume_no": 1,
                  "records": [
                      {"record_no": "R1", "amount_cents": 100},
                      {"record_no": "R2", "amount_cents": 200},
                  ]})
        self.assertEqual(reply.status_code, 201)
        self.assertEqual(reply.json()["outcome"], "accepted")
        receipt_id = reply.json()["receipt_id"]

        # 同卷同内容重试：201 且 duplicate，回执不变
        retry = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "carrier", "volume_no": 1,
                  "records": [
                      {"record_no": "R1", "amount_cents": 100},
                      {"record_no": "R2", "amount_cents": 200},
                  ]})
        self.assertEqual(retry.status_code, 201)
        self.assertEqual(retry.json()["outcome"], "duplicate")
        self.assertEqual(retry.json()["receipt_id"], receipt_id)

        # 换内容拒收
        conflict = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "carrier", "volume_no": 1,
                  "records": [{"record_no": "R1", "amount_cents": 999}]})
        self.assertEqual(conflict.status_code, 201)
        self.assertEqual(conflict.json()["outcome"], "rejected")

        # 末卷送达，自动核销
        done = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "manifest", "volume_no": 1,
                  "records": [
                      {"record_no": "R1", "amount_cents": 100},
                      {"record_no": "R3", "amount_cents": 300},
                  ]})
        self.assertEqual(done.status_code, 201)
        self.assertEqual(done.json()["batch_state"], BatchState.RECONCILED.value)

        # 终结后再送卷：409
        locked = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "manifest", "volume_no": 1,
                  "records": [{"record_no": "R1", "amount_cents": 100}]})
        self.assertEqual(locked.status_code, 409)

        # 唯一差异单，可回溯原卷
        report = self.client.get(f"/api/dossier/batches/{bid}/report")
        self.assertEqual(report.status_code, 200)
        payload = report.json()
        self.assertEqual(payload["summary"]["counts"]["carrier_only"], 1)
        self.assertEqual(payload["summary"]["counts"]["manifest_only"], 1)
        self.assertEqual(payload["summary"]["net_delta_cents"], -100)
        self.assertEqual(len(payload["used_volumes"]["carrier"]), 1)
        self.assertEqual(
            payload["used_volumes"]["carrier"][0]["receipt_id"], receipt_id)

        # 回执历史：两卷各一条 accepted + 一条 rejected，重复重试不落库
        receipts = self.client.get(
            f"/api/dossier/batches/{bid}/receipts").json()["items"]
        outcomes = sorted(row["outcome"] for row in receipts)
        self.assertEqual(outcomes, ["accepted", "accepted", "rejected"])
        self.assertNotIn("duplicate", outcomes)

        # 恢复接口幂等，报告不重复
        recover = self.client.post(f"/api/dossier/batches/{bid}/recover")
        self.assertEqual(recover.status_code, 200)
        self.assertEqual(recover.json()["state"], BatchState.RECONCILED.value)

    def test_gate_failure_and_404(self):
        bid = self.open_batch()
        # 清册只送 1 条（申报 2 条），账单送齐 2 条 -> 条数不符
        self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "manifest", "volume_no": 1,
                  "records": [{"record_no": "R1", "amount_cents": 100}]})
        self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "carrier", "volume_no": 1,
                  "records": [
                      {"record_no": "R1", "amount_cents": 100},
                      {"record_no": "R2", "amount_cents": 200},
                  ]})
        state = self.client.post(
            f"/api/dossier/batches/{bid}/recover").json()
        self.assertEqual(state["state"], BatchState.REJECTED.value)
        self.assertTrue(any("记录总数不符" in r for r in state["rejection_reasons"]))
        self.assertEqual(
            self.client.get(f"/api/dossier/batches/{bid}/report").status_code, 404)

        self.assertEqual(
            self.client.get("/api/dossier/batches/missing").status_code, 404)

    def test_bad_payloads(self):
        # 申报非法
        reply = self.client.post("/api/dossier/batches", json={
            "label": "x",
            "declared": {
                "manifest": {"volume_count": 0, "record_count": 0},
                "carrier": {"volume_count": 1, "record_count": 0},
            }})
        self.assertEqual(reply.status_code, 422)

        bid = self.open_batch()
        # 卷号非法
        reply = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "manifest", "volume_no": 0, "records": []})
        self.assertEqual(reply.status_code, 422)
        # 金额为负
        reply = self.client.post(
            f"/api/dossier/batches/{bid}/volumes",
            json={"side": "manifest", "volume_no": 1,
                  "records": [{"record_no": "R1", "amount_cents": -1}]})
        self.assertEqual(reply.status_code, 422)


if __name__ == "__main__":
    unittest.main()
