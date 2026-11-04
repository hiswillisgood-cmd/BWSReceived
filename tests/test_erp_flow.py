"""ERP 연동 end-to-end 테스트 (모의 ERP 서버 + 임시 SQLite).

실행:  python -m unittest tests.test_erp_flow -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from app import db as dbmod
from app import erp_sync, matcher
from app.erp_api import ErpApiError, ErpClient, ErpSettings
from app.importer import import_from_erp
from tests.mock_erp import MockErpServer


class ErpFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = MockErpServer().start()
        cls.settings = ErpSettings(base_url=cls.srv.base_url, api_key="test-key", app_name="BWSReceived-test")
        cls.client = ErpClient(cls.settings)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.stop()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_db = dbmod.DB_PATH
        dbmod.DB_PATH = Path(self.tmp.name) / "test.db"
        dbmod.init_schema()
        self.srv.state.__init__()  # 모의 ERP 상태 초기화

    def tearDown(self) -> None:
        dbmod.DB_PATH = self._orig_db
        try:
            self.tmp.cleanup()
        except PermissionError:
            pass

    # ── helpers ──
    def _q(self, sql: str, *args):
        conn = dbmod.connect()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    def _deposit_id(self, ymd: str, num: str) -> int:
        return self._q("SELECT id FROM deposits WHERE dps_ymd=? AND dps_num=?", ymd, num)[0]["id"]

    # ── tests ──
    def test_01_auth_failure(self):
        bad = ErpClient(ErpSettings(base_url=self.srv.base_url, api_key="wrong"))
        with self.assertRaises(ErpApiError) as cm:
            bad.fetch_deposits("2026-05-25", "2026-05-27")
        self.assertEqual(cm.exception.status, 401)

    def test_02_spec_validation_error_surfaces(self):
        with self.assertRaises(ErpApiError) as cm:
            self.client.fetch_deposits("2026-05-27", "2026-05-25")
        self.assertIn("시작일자", str(cm.exception))

    def test_03_import_maps_fields(self):
        counts = import_from_erp("2026-05-25", "2026-05-27", client=self.client)
        self.assertEqual(counts["deposits"], 4)
        self.assertEqual(counts["orders"], 3)
        self.assertEqual(counts["orders_dropped"], 0)

        dep = self._q("SELECT * FROM deposits WHERE dps_ymd='2026-05-25' AND dps_num='1'")[0]
        self.assertEqual(dep["dps_amt"], 104280)
        self.assertEqual(dep["source"], "erp")
        self.assertEqual(dep["bank_nm"], "기업은행")

        o = self._q("SELECT * FROM orders WHERE ord_num='1804265481'")[0]
        self.assertEqual(o["ord_ymd"], "2026-05-25")
        self.assertEqual(o["amt_pay"], 104280)
        self.assertEqual(o["dlvr_cost_tot"], 4280)
        self.assertEqual(o["trdname"], "홍길동인쇄")
        self.assertEqual(o["prc_yn"], "N")
        self.assertEqual(o["enable_dsp_yn"], "Y")
        self.assertEqual(len(json.loads(o["amt_logs_json"])), 2)

        # X-App-Name 헤더 전달 확인
        self.assertTrue(all(c["app"] == "BWSReceived-test" for c in self.srv.state.calls))

    def test_04_match_sync_reject_roundtrip(self):
        import_from_erp("2026-05-25", "2026-05-27", client=self.client)
        counts = matcher.run_match("2026-05-25", "2026-05-27")
        self.assertGreaterEqual(counts["AUTO"], 1, counts)

        # 자동확정(AUTO) 건 → 아직 ERP 미반영
        pend = erp_sync.pending_count("2026-05-25", "2026-05-27")
        self.assertGreaterEqual(pend["pending"], 1)
        self.assertEqual(pend["synced"], 0)

        # 일괄 반영
        res = erp_sync.sync_pending("2026-05-25", "2026-05-27", client=self.client)
        self.assertEqual(res["failed"], 0, res)
        self.assertEqual(res["ok"], res["sent"])
        rows = self._q("SELECT * FROM match_results WHERE confirmed=1")
        self.assertTrue(all(r["erp_sync_status"] == "ok" for r in rows))
        # 모의 ERP 쪽에 매핑 등록 + 입금 처리여부 Y
        self.assertIn(("20260525", 1), self.srv.state.mappings)
        self.assertEqual(self.srv.state._dep("20260525", 1)["prc_yn"], "Y")

        # 재전송은 "이미 처리" → 모의 ERP 가 실패를 돌려주지만, 우리는 ok 건은 재전송 대상에서 제외
        res2 = erp_sync.sync_pending("2026-05-25", "2026-05-27", client=self.client)
        self.assertEqual(res2["sent"], 0)

        # 해제 → ERP 취소(D)
        did = self._deposit_id("2026-05-25", "1")
        matcher.reject_match(did)
        out = erp_sync.push_reject(did, client=self.client)
        self.assertTrue(out["ok"], out)
        self.assertNotIn(("20260525", 1), self.srv.state.mappings)
        self.assertEqual(self.srv.state._dep("20260525", 1)["prc_yn"], "N")
        row = self._q("SELECT erp_sync_status FROM match_results WHERE deposit_id=?", did)[0]
        self.assertIsNone(row["erp_sync_status"])

        # 담당자 확정 → push_confirm(C) 즉시
        oid = self._q("SELECT id FROM orders WHERE ord_num='1804265481'")[0]["id"]
        matcher.confirm_match(did, oid)
        out = erp_sync.push_confirm(did, client=self.client)
        self.assertTrue(out["ok"], out)
        # 같은 매핑 재전송은 skip
        out2 = erp_sync.push_confirm(did, client=self.client)
        self.assertTrue(out2.get("skipped"))

        # 다른 주문으로 재확정 → D 후 C
        oid2 = self._q("SELECT id FROM orders WHERE ord_num='1804265390'")[0]["id"]
        matcher.confirm_match(did, oid2)
        out3 = erp_sync.push_confirm(did, client=self.client)
        self.assertTrue(out3["ok"], out3)
        self.assertEqual(self.srv.state.mappings[("20260525", 1)][0]["ord_num"], "1804265390")
        paths = [c["path"] for c in self.srv.state.calls[-2:]]
        self.assertEqual(paths, ["/api/dpst/deposit-match", "/api/dpst/deposit-match"])
        self.assertEqual(self.srv.state.calls[-2]["body"]["row_state"], "D")
        self.assertEqual(self.srv.state.calls[-1]["body"]["row_state"], "C")

    def test_05_reimport_keeps_local_confirm_and_drops_vanished_orders(self):
        import_from_erp("2026-05-25", "2026-05-27", client=self.client)
        matcher.run_match("2026-05-25", "2026-05-27")
        did = self._deposit_id("2026-05-25", "2")           # 김철수 52000 vs 주문 53000 → 검토
        oid = self._q("SELECT id FROM orders WHERE ord_num='1804265390'")[0]["id"]
        matcher.confirm_match(did, oid)                      # 로컬만 확정 (ERP 미반영)

        # ERP 쪽에서 주문 하나가 사라짐(입금처리/취소)
        self.srv.state.orders = [o for o in self.srv.state.orders if o["ord_num"] != "1804265111"]
        counts = import_from_erp("2026-05-25", "2026-05-27", client=self.client)
        self.assertEqual(counts["orders_dropped"], 1)

        dep = self._q("SELECT prc_yn, mnu_prc_yn FROM deposits WHERE id=?", did)[0]
        self.assertEqual((dep["prc_yn"], dep["mnu_prc_yn"]), ("Y", "Y"))    # 로컬 확정 유지
        o = self._q("SELECT prc_yn FROM orders WHERE id=?", oid)[0]
        self.assertEqual(o["prc_yn"], "Y")                                  # 주문 잠금 유지
        gone = self._q("SELECT enable_dsp_yn FROM orders WHERE ord_num='1804265111'")[0]
        self.assertEqual(gone["enable_dsp_yn"], "N")                        # 풀 제외
        # ERP 가 'Y' 로 알려준 기처리 입금은 그대로 Y
        self.assertEqual(self._q("SELECT prc_yn FROM deposits WHERE dps_ymd='2026-05-26' AND dps_num='2'")[0]["prc_yn"], "Y")

    def test_06_sync_partial_failure_recorded(self):
        import_from_erp("2026-05-25", "2026-05-27", client=self.client)
        matcher.run_match("2026-05-25", "2026-05-27")
        # ERP 쪽에서 이미 처리된 걸로 바꿔두면 등록이 거부돼야 함
        self.srv.state._dep("20260525", 1)["prc_yn"] = "Y"
        res = erp_sync.sync_pending("2026-05-25", "2026-05-27", client=self.client)
        self.assertGreaterEqual(res["failed"], 1, res)
        did = self._deposit_id("2026-05-25", "1")
        row = self._q("SELECT erp_sync_status, erp_sync_msg FROM match_results WHERE deposit_id=?", did)[0]
        self.assertEqual(row["erp_sync_status"], "failed")
        self.assertIn("이미 처리", row["erp_sync_msg"])


if __name__ == "__main__":
    unittest.main()
