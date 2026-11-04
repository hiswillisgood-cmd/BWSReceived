"""ERP 통합 API(dpst 3종) 모의 서버 — 테스트/로컬 데모용.

명세(BWSDev/BWSAPIs/docs/dpst)의 요청/응답 형식을 그대로 흉내 낸다.
  POST /api/dpst/bankdeposit   입금내역 조회
  POST /api/dpst/bankdorder    미입금 주문내역 조회 (amt_logs 포함)
  POST /api/dpst/deposit-match 매핑 등록(C)/취소(D) 배치

단독 실행:  python -m tests.mock_erp --port 8799 --key test-key
"""
from __future__ import annotations

import argparse
import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

API_KEY = "test-key"

SEED_DEPOSITS: list[dict[str, Any]] = [
    {"dps_ymd": "20260525", "dps_num": 1, "dpst_nm": "홍길동", "dps_amt": 104280, "prc_yn": "N",
     "note": "", "bank_cd": "BANK_02", "bank_nm": "기업은행", "acc_num": "513-027986-01-015"},
    {"dps_ymd": "20260525", "dps_num": 2, "dpst_nm": "김철수", "dps_amt": 52000, "prc_yn": "N",
     "note": "", "bank_cd": "BANK_02", "bank_nm": "기업은행", "acc_num": "513-027986-01-015"},
    {"dps_ymd": "20260526", "dps_num": 1, "dpst_nm": "주식회사마플코퍼", "dps_amt": 999000, "prc_yn": "N",
     "note": "", "bank_cd": "BANK_02", "bank_nm": "기업은행", "acc_num": "513-027986-01-015"},
    {"dps_ymd": "20260526", "dps_num": 2, "dpst_nm": "박영희", "dps_amt": 30000, "prc_yn": "Y",
     "note": "기처리", "bank_cd": "BANK_02", "bank_nm": "기업은행", "acc_num": "513-027986-01-015"},
]

SEED_ORDERS: list[dict[str, Any]] = [
    {"prc_ymd": "", "prc_num": 0, "isu_amt": 0.0, "ord_ymd": "20260525", "ord_num": "1804265481",
     "cust_num": "C001234", "cust_nm": "홍길동", "cash_dpst_nm": "홍길동",
     "acpt_amt_tot": 100000.0, "dlvr_amt_tot": 4280.0, "amt_pay": 104280.0,
     "ord_nm": "명함 500매", "rfd_acc_nm": "", "trdname": "홍길동인쇄", "ceo_nm": "홍길동",
     "amt_logs": [
         {"ord_ymd": "20260525", "ord_num": "1804265481", "acpt_amt_tot": 95000.0, "dlvr_amt_tot": 3000.0, "log_wrk_dt": "2026-05-25T14:32:10"},
         {"ord_ymd": "20260525", "ord_num": "1804265481", "acpt_amt_tot": 100000.0, "dlvr_amt_tot": 4280.0, "log_wrk_dt": "2026-05-25T15:10:22"},
     ]},
    {"prc_ymd": "", "prc_num": 0, "isu_amt": 0.0, "ord_ymd": "20260524", "ord_num": "1804265390",
     "cust_num": "C005678", "cust_nm": "김철수", "cash_dpst_nm": "김철수",
     "acpt_amt_tot": 50000.0, "dlvr_amt_tot": 3000.0, "amt_pay": 53000.0,
     "ord_nm": "스티커", "rfd_acc_nm": "", "trdname": "", "ceo_nm": "", "amt_logs": []},
    {"prc_ymd": "", "prc_num": 0, "isu_amt": 0.0, "ord_ymd": "20260520", "ord_num": "1804265111",
     "cust_num": "C009999", "cust_nm": "(주)없어질주문", "cash_dpst_nm": "없어질주문",
     "acpt_amt_tot": 77000.0, "dlvr_amt_tot": 0.0, "amt_pay": 77000.0,
     "ord_nm": "리플렛", "rfd_acc_nm": "", "trdname": "", "ceo_nm": "", "amt_logs": []},
]


class MockErpState:
    def __init__(self) -> None:
        self.deposits = copy.deepcopy(SEED_DEPOSITS)
        self.orders = copy.deepcopy(SEED_ORDERS)
        self.mappings: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def _dep(self, ymd: str, num: int) -> dict[str, Any] | None:
        for d in self.deposits:
            if d["dps_ymd"] == ymd and int(d["dps_num"]) == int(num):
                return d
        return None

    def bankdeposit(self, body: dict[str, Any]) -> dict[str, Any]:
        fr, to = body.get("date_fr"), body.get("date_to")
        if not fr:
            return {"success": False, "message": "시작일자(DATE_FR)는 필수 값입니다.", "data": None}
        if not to:
            return {"success": False, "message": "종료일자(DATE_TO)는 필수 값입니다.", "data": None}
        if fr > to:
            return {"success": False, "message": "시작일자가 종료일자보다 큽니다.", "data": None}
        rows = [d for d in self.deposits if fr <= d["dps_ymd"] <= to]
        if body.get("prc_yn") in ("Y", "N"):
            rows = [d for d in rows if d["prc_yn"] == body["prc_yn"]]
        if body.get("acc_num"):
            rows = [d for d in rows if d["acc_num"] == body["acc_num"]]
        return {"success": True, "message": "무통장 입금내역 조회 성공", "data": copy.deepcopy(rows)}

    def bankdorder(self, body: dict[str, Any]) -> dict[str, Any]:
        fr, to = body.get("date_fr"), body.get("date_to")
        if not fr:
            return {"success": False, "message": "시작일자(DATE_FR)는 필수 값입니다.", "data": None}
        if fr > to:
            return {"success": False, "message": "시작일자가 종료일자보다 큽니다.", "data": None}
        # 미입금 주문만 (매핑된 주문은 제외)
        mapped = {o["ord_num"] for lst in self.mappings.values() for o in lst}
        rows = [o for o in self.orders if fr <= o["ord_ymd"] <= to and o["ord_num"] not in mapped]
        return {"success": True, "message": "무통장 주문내역 조회 성공", "data": copy.deepcopy(rows)}

    def deposit_match(self, body: dict[str, Any]) -> dict[str, Any]:
        rs = body.get("row_state")
        if rs not in ("C", "D"):
            return {"success": False, "message": "처리구분(ROW_STATE)은 필수이며 C(등록) 또는 D(등록취소)만 가능합니다.", "data": None}
        deps = body.get("deposits")
        if not isinstance(deps, list) or not deps:
            return {"success": False, "message": "입금 항목(DEPOSITS)은 1건 이상 필수입니다.", "data": None}
        results = []
        for item in deps:
            ymd, num = str(item.get("dps_ymd")), item.get("dps_num")
            dep = self._dep(ymd, num)
            if dep is None:
                results.append({"dps_ymd": ymd, "dps_num": num, "success": False, "message": "존재하지 않는 입금 건 입니다."})
                continue
            key = (ymd, int(num))
            if rs == "C":
                orders = item.get("orders") or []
                if not orders:
                    results.append({"dps_ymd": ymd, "dps_num": num, "success": False, "message": "주문내역(ORDERS)은 등록 시 필수입니다."})
                    continue
                if dep["prc_yn"] == "Y":
                    results.append({"dps_ymd": ymd, "dps_num": num, "success": False, "message": "이미 처리된 입금 건 입니다."})
                    continue
                known = {o["ord_num"] for o in self.orders}
                bad = [o["ord_num"] for o in orders if o.get("ord_num") not in known]
                if bad:
                    results.append({"dps_ymd": ymd, "dps_num": num, "success": False, "message": f"존재하지 않는 주문: {','.join(bad)}"})
                    continue
                dep["prc_yn"] = "Y"
                self.mappings[key] = copy.deepcopy(orders)
                results.append({"dps_ymd": ymd, "dps_num": num, "success": True, "message": "입금 주문 매핑 등록 완료"})
            else:
                if key not in self.mappings:
                    results.append({"dps_ymd": ymd, "dps_num": num, "success": False, "message": "등록된 매핑이 없습니다."})
                    continue
                dep["prc_yn"] = "N"
                del self.mappings[key]
                results.append({"dps_ymd": ymd, "dps_num": num, "success": True, "message": "입금 주문 매핑 취소 완료"})
        n_ok = sum(1 for r in results if r["success"])
        return {"success": n_ok == len(results), "message": f"{len(results)}건 중 {n_ok}건 처리 완료", "data": results}


def make_handler(state: MockErpState, api_key: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:  # 조용히
            pass

        def _send(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            if self.headers.get("X-Api-Key") != api_key:
                self._send(401, {"success": False, "message": "Unauthorized", "data": None})
                return
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._send(400, {"success": False, "message": "JSON 파싱 실패", "data": None})
                return
            with state.lock:
                state.calls.append({"path": self.path, "body": body, "app": self.headers.get("X-App-Name")})
                if self.path == "/api/dpst/bankdeposit":
                    out = state.bankdeposit(body)
                elif self.path == "/api/dpst/bankdorder":
                    out = state.bankdorder(body)
                elif self.path == "/api/dpst/deposit-match":
                    out = state.deposit_match(body)
                else:
                    self._send(404, {"success": False, "message": "not found", "data": None})
                    return
            self._send(200, out)

    return Handler


class MockErpServer:
    def __init__(self, port: int = 0, api_key: str = API_KEY):
        self.state = MockErpState()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(self.state, api_key))
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> "MockErpServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8799)
    p.add_argument("--key", default=API_KEY)
    a = p.parse_args()
    srv = MockErpServer(a.port, a.key).start()
    print(f"mock ERP listening on {srv.base_url}  (X-Api-Key: {a.key})")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.stop()
