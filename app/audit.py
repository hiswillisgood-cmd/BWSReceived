"""담당자 매칭 결과(매칭결과.xlsx 3번 시트) vs 우리 매칭 결과 비교 분석.

audit 페이지에 노출되는 모든 데이터의 단일 진입점.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .config import (
    CARD_REFUND_PATTERNS,
    KNOWN_OTHER_VENDORS,
    ROOT_DIR,
    SETTLE_MONTHLY_CUSTOMERS,
)
# 상태 집합은 db.py 가 단일 진실 — audit 에서 별도 정의하면 정책 변경 시 누락된다.
from .db import (
    AUTO_CONFIRM_STATUSES,
    REVIEW_STATUSES,
    STATUS_UNMATCHED,
    connect,
)
from .similarity import normalize_name


AUDIT_XLSX = ROOT_DIR / "docs" / "은행입금처리 기초데이터_202605210811.xlsx"
# xlsx 시트3의 처리자 컬럼이 "자동처리" 인 행을 화면에 어떤 이름으로 표시할지
# (시스템 자동 매칭의 책임자가 누구인지 근거 줄 때까지 기본값).
AUTO_WORKER_LABEL = "서형환"

# ④ "담당자만 매칭함" 탭에서 월말정산 거래처 매칭은 금액 무관 가림.
# 등록된 월말정산 거래처에 담당자가 매칭한 케이스는 모두 정기 정산이므로 안 봐도 됨.
OFF_CAND_MONTHLY_HIDE_MIN_AMT = 0

# audit 모든 비교 탭에서 이 금액 초과 입금은 숨김 (사용자 요청).
# 2000만원 이상은 장비 판매대금/대형 견적/월정산 등 별도 처리 대상.
LARGE_AMOUNT_THRESHOLD = 20_000_000


def _ymd(v) -> str:
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%Y-%m-%d")
    return str(v) if v else ""


def load_human_results() -> tuple[dict[tuple, list[dict]], dict[tuple, list[str]]]:
    """담당자 매칭 결과 시트 로드.

    Returns:
        human_orders: (dps_ymd, dps_num) → [{ord_num, ord_ymd, cust_nm, amt_pay, worker, ...}]
        human_custs : (dps_ymd, dps_num) → [cust_nm,...] (중복 포함)

    worker 는 시트의 처리자 컬럼 값. "자동처리" 는 AUTO_WORKER_LABEL ("서형환") 로 정규화.
    """
    if not AUDIT_XLSX.exists():
        return {}, {}
    wb = load_workbook(AUDIT_XLSX, data_only=True, read_only=True)
    try:
        if len(wb.worksheets) < 3:
            return {}, {}
        sheet = wb.worksheets[2]
        rows = list(sheet.iter_rows(values_only=True))[2:]
    finally:
        wb.close()
    by_dep: dict[tuple, list[dict]] = defaultdict(list)
    custs: dict[tuple, list[str]] = defaultdict(list)
    for r in rows:
        # 시트3 컬럼: 입금일자, 입금번호, 주문일자, 주문번호, 거래처코드, 거래처명,
        #            접수금액, 배송비, 결제금액, 무통장 실제 결제금액, 처리자
        rec = (list(r) + [None] * 11)[:11]
        d_ymd, d_num, o_ymd, o_num, cust_num, cust_nm = rec[:6]
        acpt_amt, dlvr_cost, amt_pay, actual_amt, worker_raw = rec[6:11]
        if d_num is None or o_num is None:
            continue
        worker = (str(worker_raw).strip() if worker_raw else "")
        if worker == "자동처리":
            worker = AUTO_WORKER_LABEL
        key = (_ymd(d_ymd), str(d_num))
        by_dep[key].append({
            "ord_num": str(o_num).strip(),
            "ord_ymd": _ymd(o_ymd),
            "cust_num": cust_num,
            "cust_nm": cust_nm or "",
            "amt_pay": amt_pay or 0,
            "worker": worker or "—",
        })
        if cust_nm:
            custs[key].append(cust_nm)
    return dict(by_dep), dict(custs)


def load_payment_completion() -> dict[str, dict]:
    """xlsx 시트4 로드 — 주문번호별 결제수단 합산. 입금완료의 근거.

    Returns:
        {ord_num: {"total": int, "methods": [(method, amt), ...]}}
    """
    if not AUDIT_XLSX.exists():
        return {}
    wb = load_workbook(AUDIT_XLSX, data_only=True, read_only=True)
    try:
        if len(wb.worksheets) < 4:
            return {}
        sheet = wb.worksheets[3]
        rows = list(sheet.iter_rows(values_only=True))[2:]
    finally:
        wb.close()
    out: dict[str, dict] = {}
    for r in rows:
        if not r or not r[7] or r[8] is None:
            continue
        ord_num = str(r[7]).strip()
        method = r[5] or ""
        amt = r[8] or 0
        d = out.setdefault(ord_num, {"total": 0, "methods": []})
        d["total"] += int(amt)
        if method:
            d["methods"].append((method, int(amt)))
    return out


def _check_payment(order_nums: list[str], expected_total: int,
                   pay_map: dict[str, dict]) -> dict:
    """매칭 주문 합과 시트4 입금 합 비교. UI 라벨용 status 반환."""
    if not order_nums:
        return {"status": "n/a", "total": 0, "methods": [], "expected": expected_total}
    total = 0
    methods: list[str] = []
    found = 0
    for n in order_nums:
        p = pay_map.get(n)
        if not p:
            continue
        found += 1
        total += p["total"]
        for m, _ in p["methods"]:
            if m and m not in methods and m != "무통장입금":
                methods.append(m)
    if found == 0:
        status = "missing"   # 시트4에 입금 기록 자체가 없음
    elif total < expected_total:
        status = "partial"   # 입금 부족
    else:
        status = "ok"
    return {"status": status, "total": total, "methods": methods,
            "expected": expected_total, "found_count": found,
            "missing_count": len(order_nums) - found}


def load_our_results() -> dict[tuple, dict]:
    """우리 DB의 입금별 매칭 결과 (단일·합산 모두 포함)."""
    conn = connect()
    try:
        result: dict[tuple, dict] = {}
        for r in conn.execute("""
            SELECT d.id AS dep_id, d.dps_ymd, d.dps_num, d.dpst_nm, d.dps_amt, d.bank_nm,
                   m.status, m.confirmed, m.candidates_json, m.reason,
                   m.order_id AS rep_order_id,
                   o.ord_num AS rep_ord_num, o.cust_nm AS rep_cust_nm, o.amt_pay AS rep_amt_pay
            FROM match_results m
            JOIN deposits d ON d.id = m.deposit_id
            LEFT JOIN orders o ON o.id = m.order_id
        """):
            key = (r["dps_ymd"], str(r["dps_num"]))
            d = dict(r)
            # 우리 매칭 주문번호 셋 (단일 또는 BUNDLE_AUTO 묶음)
            our_orders: set[str] = set()
            if d["status"] == "BUNDLE_AUTO" and d["candidates_json"]:
                try:
                    cands = json.loads(d["candidates_json"])
                    if cands and "order_nums" in cands[0]:
                        our_orders = {str(x) for x in cands[0]["order_nums"]}
                except (json.JSONDecodeError, KeyError):
                    pass
            if not our_orders and d["rep_ord_num"]:
                our_orders = {str(d["rep_ord_num"])}
            d["our_orders"] = our_orders
            result[key] = d
        return result
    finally:
        conn.close()


def _detect_monthly_customer(name: str | None) -> dict | None:
    """이름이 월말정산 거래처에 해당하는지 — 정규화 후 aliases 중 하나라도 포함되면 매칭."""
    if not name:
        return None
    norm = normalize_name(name)
    for entry in SETTLE_MONTHLY_CUSTOMERS:
        for alias in entry["aliases"]:
            if normalize_name(alias) in norm:
                return entry
    return None


def _humans_have_monthly_customer(humans: list[dict]) -> bool:
    """담당자 매칭 주문 중 하나라도 월말정산 거래처면 True."""
    for h in humans:
        if _detect_monthly_customer(h.get("cust_nm")):
            return True
    return False


def _is_card_refund(dpst_nm: str | None) -> bool:
    """입금자명이 카드사 수수료 재입금 패턴에 매칭되는가."""
    if not dpst_nm:
        return False
    for pattern, _label in CARD_REFUND_PATTERNS:
        if pattern.search(dpst_nm):
            return True
    return False


def _is_known_other_vendor(dpst_nm: str | None) -> bool:
    """입금자명이 KNOWN_OTHER_VENDORS(오레팜 등 오랜 거래처)와 매칭되는가."""
    if not dpst_nm:
        return False
    norm = normalize_name(dpst_nm)
    for entry in KNOWN_OTHER_VENDORS:
        for alias in entry["aliases"]:
            if normalize_name(alias) in norm:
                return True
    return False


def build_audit_report() -> dict[str, Any]:
    """audit 페이지에 필요한 모든 분석 데이터.

    Returns dict with keys:
      - monthly_customers: 월말정산 거래처 + 각 거래처 통계(주문수/입금건수)
      - mismatched_auto:   우리 자동확정인데 담당자 매칭이 다른 케이스
      - our_only_auto:     우리만 자동확정 (담당자 시트에 없음)
      - off_candidate:     우리 후보 밖에서 담당자가 매칭 (AI 추정 가능)
      - both_unmatched:    우리·담당자 모두 미매칭 (잘 모르겠음)
      - summary:           숫자 요약
    """
    human = load_human_results()[0]
    our = load_our_results()
    pay_map = load_payment_completion()

    # 1) 월말정산 거래처 통계 — orders + deposits 에서 카운트
    monthly_stats = _build_monthly_customer_stats()

    # 2~4) 자동확정 불일치 / 우리만 자동확정 / 후보 밖 매칭 / 둘 다 미매칭
    mismatched_auto: list[dict] = []
    our_only_auto: list[dict] = []
    off_candidate: list[dict] = []
    both_unmatched: list[dict] = []

    all_keys = set(our.keys()) | set(human.keys())
    for k in all_keys:
        ours = our.get(k)
        humans = human.get(k)
        if ours is None:
            # 담당자만 매칭 — 우리 DB에는 입금 자체가 있지만 결과 없음 (드뭄)
            continue

        h_orders = {h["ord_num"] for h in humans} if humans else set()
        o_orders = ours["our_orders"]

        # 우리 자동확정 케이스
        if ours["status"] in AUTO_CONFIRM_STATUSES and ours["confirmed"]:
            if not humans:
                our_only_auto.append(_make_case(ours, [], note="담당자가 결과 시트에 안 넣음", pay_map=pay_map))
            else:
                # 단순 교집합/포함 일치
                if o_orders == h_orders or h_orders.issubset(o_orders) or o_orders.issubset(h_orders):
                    pass  # 일치
                else:
                    mismatched_auto.append(_make_case(ours, humans, note="우리 자동확정과 담당자 매칭이 다름", pay_map=pay_map))
            continue

        # 우리 확인필요 케이스
        if ours["status"] in REVIEW_STATUSES or ours["status"] == STATUS_UNMATCHED:
            # 우리 후보 풀
            cand_nums: set[str] = set()
            if ours["candidates_json"]:
                try:
                    cands = json.loads(ours["candidates_json"])
                    for c in cands:
                        if c.get("ord_num"):
                            cand_nums.add(str(c["ord_num"]))
                        if c.get("order_nums"):
                            cand_nums.update(str(x) for x in c["order_nums"])
                except json.JSONDecodeError:
                    pass

            if not humans:
                both_unmatched.append(_make_case(ours, [], note="우리·담당자 모두 매칭 못함", pay_map=pay_map))
            elif not (h_orders & cand_nums):
                off_candidate.append(_make_case(ours, humans, note="담당자가 우리 후보 밖에서 매칭", pay_map=pay_map))

    # ④ off_candidate 필터:
    #   (a) 담당자 매칭이 월말정산 거래처 → 가림 (현재 임계 0 = 무조건)
    #   (b) 시트4 기준 입금완료(human_payment.status == 'ok') → 금액 차이가 포인트/카드 등으로
    #       채워진 케이스라 안 봐도 됨
    off_candidate_hidden = 0
    off_candidate_resolved_hidden = 0
    filtered_off = []
    for c in off_candidate:
        if c["dps_amt"] >= OFF_CAND_MONTHLY_HIDE_MIN_AMT and _humans_have_monthly_customer(c["human_orders"]):
            off_candidate_hidden += 1
            continue
        hp = c.get("human_payment") or {}
        if hp.get("status") == "ok":
            off_candidate_resolved_hidden += 1
            continue
        filtered_off.append(c)
    off_candidate = filtered_off

    # ② mismatched_auto 필터: 우리 OR 담당자 매칭 중 하나라도 시트4 입금완료면 가림
    # (어느 쪽이 맞는지 모르지만 회계상 입금완료라 안 봐도 됨).
    mismatched_resolved_hidden = 0
    filtered_mm = []
    for c in mismatched_auto:
        op = c.get("our_payment") or {}
        hp = c.get("human_payment") or {}
        if op.get("status") == "ok" or hp.get("status") == "ok":
            mismatched_resolved_hidden += 1
            continue
        filtered_mm.append(c)
    mismatched_auto = filtered_mm

    # ③ our_only_auto 필터: 우리 매칭이 시트4 입금완료면 가림 (정확한 매칭 확인)
    our_only_resolved_hidden = 0
    filtered_oo = []
    for c in our_only_auto:
        op = c.get("our_payment") or {}
        if op.get("status") == "ok":
            our_only_resolved_hidden += 1
            continue
        filtered_oo.append(c)
    our_only_auto = filtered_oo

    # ⑤ both_unmatched 필터:
    #   (a) 입금자명이 월말정산 거래처면 숨김 (정기 정산 입금)
    #   (b) 카드사 수수료 재입금 패턴('삼성+숫자', '롯데+숫자' 등)이면 숨김
    #   (c) 오랜 거래처(KNOWN_OTHER_VENDORS, 오레팜 등) 개별 영업 건은 숨김
    unknown_monthly_hidden = 0
    unknown_card_hidden = 0
    unknown_other_hidden = 0
    filtered_unknown = []
    for c in both_unmatched:
        if _detect_monthly_customer(c["dpst_nm"]):
            unknown_monthly_hidden += 1
            continue
        if _is_card_refund(c["dpst_nm"]):
            unknown_card_hidden += 1
            continue
        if _is_known_other_vendor(c["dpst_nm"]):
            unknown_other_hidden += 1
            continue
        filtered_unknown.append(c)
    both_unmatched = filtered_unknown

    # 모든 비교 탭에서 2000만원 초과 입금 숨김 (별도 처리 대상).
    def _drop_large(lst: list[dict]) -> tuple[list[dict], int]:
        kept: list[dict] = []
        hidden = 0
        for c in lst:
            if c["dps_amt"] > LARGE_AMOUNT_THRESHOLD:
                hidden += 1
            else:
                kept.append(c)
        return kept, hidden
    mismatched_auto, hidden_mm = _drop_large(mismatched_auto)
    our_only_auto, hidden_oo = _drop_large(our_only_auto)
    off_candidate, hidden_oc = _drop_large(off_candidate)
    off_candidate_hidden += hidden_oc
    both_unmatched, hidden_bu = _drop_large(both_unmatched)
    large_hidden_total = hidden_mm + hidden_oo + hidden_oc + hidden_bu

    # 정렬 — 큰 금액 먼저
    for lst in (mismatched_auto, our_only_auto, off_candidate, both_unmatched):
        lst.sort(key=lambda c: -c["dps_amt"])

    # 탭별 처리자 카운트 (④ 담당자만 매칭함이 핵심. ② 자동확정 의심도 함께)
    def _worker_counts(cases: list[dict]) -> list[tuple[str, int]]:
        from collections import Counter
        c: Counter = Counter()
        for case in cases:
            ws = case.get("workers") or ["—"]
            for w in ws:
                c[w] += 1
        return c.most_common()
    off_cand_workers = _worker_counts(off_candidate)
    mismatched_workers = _worker_counts(mismatched_auto)

    summary = {
        "mismatched_auto": len(mismatched_auto),
        "our_only_auto": len(our_only_auto),
        "off_candidate": len(off_candidate),
        "off_candidate_hidden": off_candidate_hidden,
        "off_candidate_resolved_hidden": off_candidate_resolved_hidden,
        "mismatched_resolved_hidden": mismatched_resolved_hidden,
        "our_only_resolved_hidden": our_only_resolved_hidden,
        "both_unmatched": len(both_unmatched),
        "unknown_monthly_hidden": unknown_monthly_hidden,
        "unknown_card_hidden": unknown_card_hidden,
        "unknown_other_hidden": unknown_other_hidden,
        "large_hidden_total": large_hidden_total,
        "large_hidden_mismatched": hidden_mm,
        "large_hidden_our_only": hidden_oo,
        "large_hidden_off_cand": hidden_oc,
        "large_hidden_unknown": hidden_bu,
        "large_threshold": LARGE_AMOUNT_THRESHOLD,
        "monthly_customers": len(monthly_stats),
        "monthly_customers_orders": sum(m["order_count"] for m in monthly_stats),
    }

    return {
        "monthly_customers": monthly_stats,
        "mismatched_auto": mismatched_auto,
        "our_only_auto": our_only_auto,
        "off_candidate": off_candidate,
        "both_unmatched": both_unmatched,
        "off_cand_workers": off_cand_workers,
        "mismatched_workers": mismatched_workers,
        "summary": summary,
    }


def _make_case(ours: dict, humans: list[dict], note: str,
               pay_map: dict[str, dict] | None = None,
               our_orders_amt: int | None = None) -> dict:
    """담당자 확인용 케이스 1건. UI 렌더링에 필요한 정보 모두 포함.

    pay_map 이 주어지면 우리/담당자 매칭 주문의 시트4 입금완료 근거를 함께 계산.
    our_orders_amt 는 우리 매칭 주문(들)의 결제금액 합. 없으면 입금액으로 근사
    (단일 매칭이면 입금액 = 주문 결제금액인 경우가 대부분).
    """
    workers = sorted({h.get("worker") or "—" for h in humans}) if humans else []
    pay_map = pay_map or {}
    # 우리 매칭 주문의 결제금액 합 — 단일 매칭이면 ours["rep_amt_pay"] 사용,
    # 인자로 주어졌으면 그것 우선. 둘 다 없으면 dps_amt 로 fallback.
    if our_orders_amt is not None:
        expected_our = our_orders_amt
    elif len(ours["our_orders"]) == 1 and ours.get("rep_amt_pay"):
        expected_our = ours["rep_amt_pay"]
    else:
        expected_our = ours["dps_amt"]
    our_pay = _check_payment(
        list(ours["our_orders"]),
        expected_our if ours["our_orders"] else 0,
        pay_map,
    )
    human_pay = _check_payment(
        [h["ord_num"] for h in humans],
        sum(h["amt_pay"] for h in humans),
        pay_map,
    )
    return {
        "dps_ymd": ours["dps_ymd"],
        "dps_num": ours["dps_num"],
        "dpst_nm": ours["dpst_nm"],
        "dps_amt": ours["dps_amt"],
        "bank_nm": ours["bank_nm"],
        "our_status": ours["status"],
        "our_reason": ours["reason"],
        "our_orders": sorted(ours["our_orders"]),
        "our_rep_cust_nm": ours["rep_cust_nm"],
        "our_rep_amt": ours["rep_amt_pay"],
        "human_orders": [
            {"ord_num": h["ord_num"], "ord_ymd": h["ord_ymd"],
             "cust_nm": h["cust_nm"], "amt_pay": h["amt_pay"],
             "worker": h.get("worker") or "—"}
            for h in humans
        ],
        "human_total": sum(h["amt_pay"] for h in humans),
        "workers": workers,
        "worker_label": ", ".join(workers) if workers else "—",
        "our_payment": our_pay,
        "human_payment": human_pay,
        "note": note,
    }


def _build_monthly_customer_stats() -> list[dict]:
    """월말정산 거래처별 통계 — orders/deposits 카운트."""
    conn = connect()
    try:
        out: list[dict] = []
        for entry in SETTLE_MONTHLY_CUSTOMERS:
            # 거래처명 중 하나라도 매칭되는 주문/입금 카운트
            order_count = 0
            order_amt_sum = 0
            deposit_count = 0
            deposit_amt_sum = 0
            for key in entry["aliases"]:
                like = f"%{key}%"
                r = conn.execute("""
                    SELECT COUNT(*) AS c, COALESCE(SUM(amt_pay),0) AS s FROM orders
                    WHERE cust_nm LIKE ? OR cash_dpst_nm LIKE ? OR rfd_acc_nm LIKE ?
                """, (like, like, like)).fetchone()
                order_count += r["c"]
                order_amt_sum += r["s"]
                r = conn.execute("""
                    SELECT COUNT(*) AS c, COALESCE(SUM(dps_amt),0) AS s FROM deposits
                    WHERE dpst_nm LIKE ?
                """, (like,)).fetchone()
                deposit_count += r["c"]
                deposit_amt_sum += r["s"]
            out.append({
                "label": entry["label"],
                "aliases": entry["aliases"],
                "exclude": entry.get("exclude", True),
                "note": entry["note"],
                "order_count": order_count,
                "order_amt_sum": order_amt_sum,
                "deposit_count": deposit_count,
                "deposit_amt_sum": deposit_amt_sum,
            })
        return out
    finally:
        conn.close()
