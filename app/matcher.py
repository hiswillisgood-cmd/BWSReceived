"""입금 ↔ 주문 매칭 엔진.

분류 우선순위:
  AUTO            완전일치(이름·금액) + 단일 후보 → 자동확정
  PARTIAL_AUTO    부분 이름 일치 + 동일 금액 후보 중 단일 → 자동확정 (요구사항 1)
  AMT_ONLY        이름 불일치/금액 일치, 단일 → 자동확정 + 사유 (요구사항 2-단일)
  AMT_ONLY_PENDING  이름 불일치/금액 일치, 복수 → 보류 (요구사항 2-복수)
  NAME_ONLY       이름 일치/금액 다름, 단일 → 매칭(금액차 표시, 요구사항 3)
  SAME_CUSTOMER_MULTI   이름·금액 완전일치 + 같은 고객(주문번호 앞6자리) → 개별/합산 입금 확인
  OTHER_CUSTOMER_SAME_AMT 이름·금액 완전일치 + 다른 고객 → 다른 사람 확인 필요
  UNMATCHED       후보 전무 → 유사 주문 Top-K 추천 (요구사항 4)
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from typing import Any

from .config import (
    CANDIDATE_STORE_LIMIT,
    DATE_WINDOW_DAYS,
    DUP_AUTO_FIFO,
    NAME_ONLY_AMT_RATIO_GUARD,
    PARTIAL_MATCH_THRESHOLD,
    SETTLE_MONTHLY_CUSTOMERS,
    SIMILARITY_RECOMMEND_THRESHOLD,
    SIMILARITY_TOP_K,
    UNMATCHED_SUGGEST_AMT_DIFF_MAX,
)
from .db import (
    STATUS_AMT_ONLY,
    STATUS_AMT_ONLY_PENDING,
    STATUS_AUTO,
    STATUS_BUNDLE_AUTO,
    STATUS_BUNDLE_PENDING,
    STATUS_NAME_ONLY,
    STATUS_OTHER_CUSTOMER_SAME_AMT,
    STATUS_PARTIAL_AUTO,
    STATUS_SAME_CUSTOMER_MULTI,
    STATUS_UNMATCHED,
    AUTO_CONFIRM_STATUSES,
    transaction,
)
from .similarity import best_score, best_score_with_field, normalize_name

# entry["match_field"] 값 — 매칭에 기여한 이름 필드
MATCH_FIELDS = ("cash_dpst_nm", "cust_nm", "rfd_acc_nm")

# 주문번호 앞 N자리는 고객 고유번호 (사용자 명시. 7자리면 93.4% 단일거래처 매핑).
CUSTOMER_ID_PREFIX = 6
# 합산 매칭에서 시도할 부분집합 최대 크기 (실무상 6건 이내가 일반적).
BUNDLE_MAX_SIZE = 6
# 그룹(같은 고객의 미처리 주문 묶음) 크기가 이 값 초과면 합산 매칭 시도 안 함.
# C(N,6) 폭발 방지 — 비즈하우스(1331건) 같은 대형 거래처는 합산보다 정기 단가 매칭이 정상 경로.
BUNDLE_GROUP_MAX = 20


def _date_window(dps_ymd: str, days: int = DATE_WINDOW_DAYS) -> tuple[str, str]:
    """입금일 기준 ±days 윈도우. 주문이 입금보다 먼저 일어나므로 과거쪽은 넓게."""
    try:
        d = dt.datetime.strptime(dps_ymd, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ("0000-01-01", "9999-12-31")
    start = (d - dt.timedelta(days=days * 3)).strftime("%Y-%m-%d")
    end = (d + dt.timedelta(days=days)).strftime("%Y-%m-%d")
    return (start, end)


def _is_monthly_settle_order(order: sqlite3.Row) -> bool:
    """주문의 거래처/입금자/환불계좌가 매칭 풀에서 제외할 월말정산 거래처와 매칭되는가.

    exclude=False 거래처(두성종이/더스윙처럼 개별·월 결제 혼재)는 풀에 그대로 두고
    audit 화면에서 라벨만 보여줌.
    """
    norms = [order["cust_nm_norm"] or "", order["cash_dpst_norm"] or "", order["rfd_acc_norm"] or ""]
    norms = [n for n in norms if n]
    if not norms:
        return False
    for entry in SETTLE_MONTHLY_CUSTOMERS:
        if not entry.get("exclude", True):
            continue
        for alias in entry["aliases"]:
            alias_norm = normalize_name(alias)
            if not alias_norm:
                continue
            for n in norms:
                if alias_norm in n:
                    return True
    return False


def _fetch_unmatched_orders(
    conn: sqlite3.Connection, ymd_from: str, ymd_to: str
) -> list[sqlite3.Row]:
    """매칭 대상 주문군: 미처리 + 입금처리가능 + 다른 입금에 매칭되지 않음.

    월말정산 거래처(비즈하우스/마플/컨티뉴 등 [[consolidated-payment]])의 주문은 제외 —
    일반 입금 매칭 대상이 아니므로 잘못된 자동매칭(예: 휘하우스 → 비즈하우스) 방지.
    """
    sql = """
        SELECT o.* FROM orders o
        LEFT JOIN match_results m ON m.order_id = o.id AND m.confirmed = 1
        WHERE o.prc_yn = 'N'
          AND o.enable_dsp_yn = 'Y'
          AND o.ord_ymd BETWEEN ? AND ?
          AND m.id IS NULL
    """
    rows = conn.execute(sql, (ymd_from, ymd_to)).fetchall()
    return [r for r in rows if not _is_monthly_settle_order(r)]


def _fetch_target_deposits(
    conn: sqlite3.Connection, ymd_from: str, ymd_to: str, only_unprocessed: bool = True
) -> list[sqlite3.Row]:
    sql = """
        SELECT d.* FROM deposits d
        LEFT JOIN match_results m ON m.deposit_id = d.id AND m.confirmed = 1
        WHERE d.dps_ymd BETWEEN ? AND ?
    """
    if only_unprocessed:
        sql += " AND d.prc_yn = 'N' AND m.id IS NULL"
    return list(conn.execute(sql, (ymd_from, ymd_to)).fetchall())


def _build_orders_index(orders: list[sqlite3.Row]) -> tuple[dict[int, list[sqlite3.Row]], dict[str, list[sqlite3.Row]]]:
    """orders 풀의 인덱스 구축 — 입금-주문 매칭의 brute force 80% 절감용.

    - by_amt: 결제금액 → 주문 리스트 (AMT_ONLY/AUTO 단번에 후보 찾기)
    - by_name_char: 정규화 이름의 첫 글자 → 주문 리스트 (NAME 후보군 좁히기)
    """
    from collections import defaultdict
    by_amt: dict[int, list[sqlite3.Row]] = defaultdict(list)
    by_name_char: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for o in orders:
        by_amt[o["amt_pay"]].append(o)
        seen_chars: set[str] = set()
        for fld in ("cash_dpst_norm", "cust_nm_norm", "rfd_acc_norm"):
            nm = o[fld]
            if nm and nm[0] not in seen_chars:
                by_name_char[nm[0]].append(o)
                seen_chars.add(nm[0])
    return by_amt, by_name_char


def _amount_ratio_ok(a: int, b: int) -> bool:
    """입금/주문 금액 비율이 NAME_ONLY 가드를 통과하는지. 0원 입금은 제외."""
    lo, hi = (a, b) if a <= b else (b, a)
    if lo <= 0:
        return False
    return hi / lo <= NAME_ONLY_AMT_RATIO_GUARD


def _date_proximity_score(d_ymd: str, o_ymd: str) -> float:
    """입금일↔주문일 거리 기반 0~100 점수. 가까울수록 ↑."""
    try:
        d = dt.datetime.strptime(d_ymd, "%Y-%m-%d").date()
        o = dt.datetime.strptime(o_ymd, "%Y-%m-%d").date()
        days = abs((d - o).days)
    except (TypeError, ValueError):
        return 0.0
    if days <= 7:
        return 100.0
    if days <= 30:
        return 70.0
    if days <= 90:
        return 40.0
    return 10.0


def _composite_score(name_score: float, d_ymd: str, o_ymd: str) -> float:
    """이름 점수(0.7) + 날짜 근접도(0.3) 종합. PENDING 후보 정렬 기준."""
    return name_score * 0.7 + _date_proximity_score(d_ymd, o_ymd) * 0.3


def _candidates_for_deposit(
    deposit: sqlite3.Row,
    orders_pool: list[sqlite3.Row],
    *,
    by_amt: dict[int, list[sqlite3.Row]] | None = None,
    by_name_char: dict[str, list[sqlite3.Row]] | None = None,
    excluded_ids: set[int] | None = None,
) -> tuple[list[dict], list[dict], list[dict]]:
    """주문 풀에서 후보 3종(완전이름·부분이름·금액일치)을 추려서 분류 시 사용.

    인덱스(by_amt, by_name_char)가 주어지면 brute force 대신 인덱스 union 만 순회.
    """
    d_norm = deposit["dpst_nm_norm"]
    d_amt = deposit["dps_amt"]
    d_ymd = deposit["dps_ymd"]

    ymd_lo, ymd_hi = _date_window(d_ymd)
    name_amt: list[dict] = []
    name_only: list[dict] = []
    amt_only: list[dict] = []

    # 후보 풀 선정 — 인덱스 있으면 amt + name_char union, 없으면 전체
    if by_amt is not None and by_name_char is not None:
        seen_ids: set[int] = set()
        candidates_iter: list[sqlite3.Row] = []
        for o in by_amt.get(d_amt, ()):
            if o["id"] not in seen_ids:
                candidates_iter.append(o)
                seen_ids.add(o["id"])
        if d_norm:
            for o in by_name_char.get(d_norm[0], ()):
                if o["id"] not in seen_ids:
                    candidates_iter.append(o)
                    seen_ids.add(o["id"])
    else:
        candidates_iter = orders_pool

    excluded = excluded_ids or set()
    for o in candidates_iter:
        if o["id"] in excluded:
            continue
        if not (ymd_lo <= o["ord_ymd"] <= ymd_hi):
            continue
        score, field_idx = best_score_with_field(
            d_norm, [o["cash_dpst_norm"], o["cust_nm_norm"], o["rfd_acc_norm"]]
        )
        amt_match = o["amt_pay"] == d_amt
        entry = {
            "order_id": o["id"],
            "ord_num": o["ord_num"],
            "ord_ymd": o["ord_ymd"],
            "cust_nm": o["cust_nm"],
            "cash_dpst_nm": o["cash_dpst_nm"],
            "rfd_acc_nm": o["rfd_acc_nm"],
            "amt_pay": o["amt_pay"],
            "amount_diff": d_amt - o["amt_pay"],
            "score": round(score, 1),
            "match_field": MATCH_FIELDS[field_idx] if field_idx >= 0 else None,
            "total_score": round(_composite_score(score, d_ymd, o["ord_ymd"]), 1),
        }
        if score >= PARTIAL_MATCH_THRESHOLD and amt_match:
            name_amt.append(entry)
        elif score >= PARTIAL_MATCH_THRESHOLD:
            # 금액 자릿수 차이가 크면 NAME_ONLY 후보에서 제외 → UNMATCHED 로 빠뜨려서
            # 자동 매칭을 막고 담당자 확인을 강제한다.
            if _amount_ratio_ok(d_amt, o["amt_pay"]):
                name_only.append(entry)
        elif amt_match:
            amt_only.append(entry)

    return name_amt, name_only, amt_only


def _bundle_match(
    deposit: sqlite3.Row,
    orders_pool: list[sqlite3.Row],
    *,
    excluded_ids: set[int] | None = None,
) -> list[dict]:
    """한 고객(ord_num 앞 6자리 + 거래처) 미처리 주문의 부분합 = 입금액 후보 탐색.

    실무 패턴: 같은 고객이 여러 주문을 한 번에 합쳐서 송금. 단일 매칭이 실패한 경우
    자릿수가 다른 NAME_ONLY/UNMATCHED 케이스의 상당 부분이 사실 합산 매칭임.
    """
    from collections import defaultdict
    from itertools import combinations

    d_norm = deposit["dpst_nm_norm"]
    d_amt = deposit["dps_amt"]
    d_ymd = deposit["dps_ymd"]
    if d_amt <= 0:
        return []

    ymd_lo, ymd_hi = _date_window(d_ymd)

    excluded = excluded_ids or set()
    # (고객 ID prefix, 거래처 정규화) 로 그룹화. 100000 같은 공용 prefix는 거래처가
    # 섞이므로 prefix 단독 키는 위험 — 거래처를 함께 키에 포함.
    groups: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for o in orders_pool:
        if o["id"] in excluded:
            continue
        if not (ymd_lo <= o["ord_ymd"] <= ymd_hi):
            continue
        amt = o["amt_pay"]
        if amt <= 0 or amt >= d_amt:
            # 단일 주문이 입금액 이상이면 합산 의미 없음 (단일 매칭에서 처리됨)
            continue
        prefix = (o["ord_num"] or "")[:CUSTOMER_ID_PREFIX]
        if not prefix:
            continue
        cust_key = (o["cust_nm_norm"] or "") or (o["cash_dpst_norm"] or "")
        groups[(prefix, cust_key)].append(o)

    candidates: list[dict] = []
    for (prefix, cust_key), grp in groups.items():
        if len(grp) < 2:
            continue
        # 큰 그룹(정기 거래처)은 부분합 폭발 위험 — skip. C(N,6) 한도.
        if len(grp) > BUNDLE_GROUP_MAX:
            continue
        # 그룹 내 부분합 = 입금액 첫 매칭 1개만 (동일 그룹 안 여러 해는 같은 고객의
        # 가능한 묶음이므로 reviewer에게 모두 보여줄 필요 없음).
        # 작은 사이즈부터 탐색 — 가장 적게 묶이는 해를 우선.
        found = None
        for r in range(2, min(len(grp), BUNDLE_MAX_SIZE) + 1):
            for subset in combinations(grp, r):
                if sum(o["amt_pay"] for o in subset) == d_amt:
                    found = subset
                    break
            if found:
                break
        if not found:
            continue
        names: list[str] = []
        for o in found:
            for k in ("cash_dpst_norm", "cust_nm_norm", "rfd_acc_norm"):
                if o[k]:
                    names.append(o[k])
        name_score = best_score(d_norm, names)
        # 그룹 내 가장 가까운 주문일(입금일 기준)을 대표 일자로
        rep_ymd = max(o["ord_ymd"] for o in found)
        candidates.append({
            "type": "bundle",
            "order_ids": [o["id"] for o in found],
            "order_nums": [o["ord_num"] for o in found],
            "ord_ymds": [o["ord_ymd"] for o in found],
            "cust_nm": found[0]["cust_nm"],
            "cash_dpst_nm": found[0]["cash_dpst_nm"],
            "count": len(found),
            "total": sum(o["amt_pay"] for o in found),
            "amount_diff": 0,
            "score": round(name_score, 1),
            "total_score": round(_composite_score(name_score, d_ymd, rep_ymd), 1),
            "rep_order_id": found[0]["id"],
            "amts": [o["amt_pay"] for o in found],
        })
    candidates.sort(key=lambda c: (-c["total_score"], c["count"]))
    return candidates


def _classify(
    deposit: sqlite3.Row,
    orders_pool: list[sqlite3.Row],
    *,
    by_amt: dict[int, list[sqlite3.Row]] | None = None,
    by_name_char: dict[str, list[sqlite3.Row]] | None = None,
    excluded_ids: set[int] | None = None,
) -> dict[str, Any]:
    name_amt, name_only, amt_only = _candidates_for_deposit(
        deposit, orders_pool,
        by_amt=by_amt, by_name_char=by_name_char, excluded_ids=excluded_ids,
    )

    # 1) 이름·금액 모두 일치
    if name_amt:
        full = [c for c in name_amt if c["score"] >= 99.9]
        partial = [c for c in name_amt if c["score"] < 99.9]
        if len(full) == 1 and not partial:
            return _make_result(STATUS_AUTO, full[0], "이름·금액 완전일치", name_amt, score=full[0]["score"])
        if len(full) >= 2:
            return _classify_multi_same_amount(full, "이름·금액 완전일치")
        # 부분 이름 일치 (전체 일치 없음). 동일 금액 후보가 단일이면 PARTIAL_AUTO
        if len(name_amt) == 1:
            top = name_amt[0]
            return _make_result(
                STATUS_PARTIAL_AUTO, top,
                f"부분 이름 일치 + 동일 금액 단일 ({top['score']}%)",
                name_amt, score=top["score"],
            )
        # 부분 일치 + 같은 금액 복수 → prefix 기반 재분류
        return _classify_multi_same_amount(name_amt, f"부분 이름 일치 다수")

    # 2) 금액만 일치 (이름 불일치)
    if amt_only:
        if len(amt_only) == 1:
            top = amt_only[0]
            # 이름 0점 단일 amt 일치는 자동확정 금지 (담당자 매칭 47.9% 정확도).
            # 입금자명이 명백히 다른 거래처 주문에 우연 매칭되는 케이스가 빈번.
            return _make_result(
                STATUS_AMT_ONLY, top,
                "금액일치 단일후보 — 이름 불일치, 담당자 확인 필수",
                amt_only, score=top["score"],
            )
        amt_only.sort(key=lambda c: (-c["score"], -c["total_score"], c["ord_ymd"]))
        top = amt_only[0]
        second = amt_only[1]
        # 두드러진 부분매칭(이름 점수 ≥ 50, 2위와 20점 이상 차이) 단일 후보면 자동확정.
        # 사용자 요청: 부분 이름매칭 + 금액일치 + 단일성 → 확정 그룹으로 봐도 무방.
        if top["score"] >= 50.0 and (top["score"] - second["score"]) >= 20.0:
            return _make_result(
                STATUS_PARTIAL_AUTO, top,
                f"부분 이름매칭({top['score']}%) + 금액일치 + 단일 두드러짐 — 자동확정 (후보 {len(amt_only)}건 중)",
                amt_only[:CANDIDATE_STORE_LIMIT], score=top["score"],
            )
        return _make_result(
            STATUS_AMT_ONLY_PENDING, None,
            f"이름 불일치, 동일 금액 후보 {len(amt_only)}건 — 담당자 확정 필요 (상위 {min(len(amt_only), CANDIDATE_STORE_LIMIT)}건 표시)",
            amt_only[:CANDIDATE_STORE_LIMIT], score=top["total_score"],
        )

    # 3) 이름만 일치 (금액 불일치)
    if name_only:
        name_only.sort(key=lambda c: (-c["score"], abs(c["amount_diff"])))
        top = name_only[0]
        return _make_result(
            STATUS_NAME_ONLY, top,
            f"이름 일치, 금액 차이 {top['amount_diff']:+,}원 — 담당자 재확인",
            name_only[:SIMILARITY_TOP_K], score=top["score"],
        )

    # 4) 단일 매칭 불가 → 합산 매칭(같은 고객의 부분합) 시도
    bundles = _bundle_match(deposit, orders_pool, excluded_ids=excluded_ids)
    if bundles:
        top = bundles[0]
        if len(bundles) == 1 and top["score"] >= PARTIAL_MATCH_THRESHOLD:
            return _make_bundle_result(
                STATUS_BUNDLE_AUTO, top, bundles,
                f"합산 매칭 자동확정 — 같은 고객 {top['count']}건 합 (이름 점수 {top['score']}%)",
            )
        reason = (
            f"합산 매칭 후보 — 같은 고객 {top['count']}건 합 (이름 점수 {top['score']}%)"
            if len(bundles) == 1
            else f"합산 매칭 후보 {len(bundles)}건 — 담당자 선택"
        )
        return _make_bundle_result(STATUS_BUNDLE_PENDING, top, bundles[:CANDIDATE_STORE_LIMIT], reason)

    # 5) 후보 없음 → 추천(있으면 Top-K, 없으면 주문 외 입금 가능)
    suggestions = _suggest(deposit, orders_pool)
    if suggestions:
        reason = "매칭 후보 없음 — 유사 주문 추천 (금액차 10만원 이내)"
    else:
        reason = "주문 외 입금 가능 (장비/월정산/별도견적 등) — 근접 주문 없음"
    return _make_result(STATUS_UNMATCHED, None, reason, suggestions, score=0)


def _make_bundle_result(status: str, chosen: dict, candidates: list[dict], reason: str) -> dict[str, Any]:
    """합산 매칭 결과를 _make_result 형태로 변환. order_id 는 대표 주문 id."""
    return {
        "status": status,
        "order_id": chosen["rep_order_id"],
        "reason": reason,
        "amount_diff": 0,
        "match_score": float(chosen["score"]),
        "candidates": candidates,
    }


def _result_order_ids(result: dict[str, Any]) -> list[int]:
    """매칭 결과에서 처리할 주문 ID 목록 — BUNDLE_AUTO 는 묶음 전체, 그 외엔 단일."""
    if result["status"] == STATUS_BUNDLE_AUTO:
        cands = result.get("candidates") or []
        if cands and "order_ids" in cands[0]:
            return list(cands[0]["order_ids"])
    return [result["order_id"]] if result.get("order_id") else []


def _dup_fifo_pick(candidates: list[dict]) -> dict | None:
    """동일 거래처의 중복 후보면 가장 오래된 주문 반환. 거래처가 섞이면 None."""
    if not candidates:
        return None
    cust_norms = {(c.get("cust_nm") or "").strip() for c in candidates}
    if len(cust_norms) != 1 or "" in cust_norms:
        return None
    return min(candidates, key=lambda c: c["ord_ymd"])


def _customer_id(cand: dict) -> str:
    """후보의 고객 고유번호 (주문번호 앞 6자리)."""
    return (cand.get("ord_num") or "")[:CUSTOMER_ID_PREFIX]


def _classify_multi_same_amount(candidates: list[dict], base_reason: str) -> dict[str, Any]:
    """같은 금액 후보 복수일 때 prefix(고객 ID) 기반 분기.

    같은 고객 → SAME_CUSTOMER_MULTI (개별 입금 또는 합산 가능. 정보 명확).
    다른 고객 → OTHER_CUSTOMER_SAME_AMT (진짜 다른 고객들. 담당자 확인 필요).
    혼합 → OTHER_CUSTOMER_SAME_AMT (보수적으로 확인 필요).
    """
    candidates.sort(key=lambda c: (-c["total_score"], c["ord_ymd"]))
    prefixes = {_customer_id(c) for c in candidates if _customer_id(c)}
    stored = candidates[:CANDIDATE_STORE_LIMIT]
    top_score = candidates[0]["score"]
    # prefix 추출 실패(주문번호 너무 짧음) 시 보수적으로 OTHER 로 분류
    if not prefixes:
        return _make_result(
            STATUS_OTHER_CUSTOMER_SAME_AMT, None,
            f"{base_reason} — 주문번호 prefix 없음, 후보 {len(candidates)}건 (확인 필요)",
            stored, score=top_score,
        )
    if len(prefixes) == 1:
        # 같은 고객의 반복 주문. FIFO 옵션이 켜져있으면 자동확정.
        if DUP_AUTO_FIFO:
            pick = min(candidates, key=lambda c: c["ord_ymd"])
            return _make_result(
                STATUS_AUTO, pick,
                f"같은 고객 반복 주문 — FIFO 자동확정 (후보 {len(candidates)}건)",
                stored, score=pick["score"],
            )
        return _make_result(
            STATUS_SAME_CUSTOMER_MULTI, None,
            f"같은 고객(주문번호 앞 6자리 동일) {len(candidates)}건 — 개별 또는 합산 입금 확인",
            stored, score=top_score,
        )
    return _make_result(
        STATUS_OTHER_CUSTOMER_SAME_AMT, None,
        f"{base_reason} — 다른 고객 {len(prefixes)}명, 후보 {len(candidates)}건 (확인 필요)",
        stored, score=top_score,
    )


def _suggest(deposit: sqlite3.Row, orders_pool: list[sqlite3.Row]) -> list[dict]:
    """미매칭 입금에 대해 유사도 + 금액차 기반 Top-K 후보.

    금액차가 UNMATCHED_SUGGEST_AMT_DIFF_MAX(기본 10만원)를 초과하면 추천 제외.
    장비/정산/별도견적 같이 주문과 무관한 입금에 엉뚱한 후보가 강제 노출되는 것을 방지.
    """
    d_norm = deposit["dpst_nm_norm"]
    d_amt = deposit["dps_amt"]
    d_ymd = deposit["dps_ymd"]
    ymd_lo, ymd_hi = _date_window(d_ymd)

    scored: list[tuple[float, dict]] = []
    for o in orders_pool:
        if not (ymd_lo <= o["ord_ymd"] <= ymd_hi):
            continue
        amt_diff = d_amt - o["amt_pay"]
        if abs(amt_diff) > UNMATCHED_SUGGEST_AMT_DIFF_MAX:
            continue
        score = best_score(d_norm, [o["cash_dpst_norm"], o["cust_nm_norm"], o["rfd_acc_norm"]])
        amt_pen = min(50.0, abs(amt_diff) / max(d_amt, 1) * 100.0)
        total = score - amt_pen * 0.5
        if total < SIMILARITY_RECOMMEND_THRESHOLD - 20:
            continue
        scored.append((total, {
            "order_id": o["id"],
            "ord_num": o["ord_num"],
            "ord_ymd": o["ord_ymd"],
            "cust_nm": o["cust_nm"],
            "cash_dpst_nm": o["cash_dpst_nm"],
            "rfd_acc_nm": o["rfd_acc_nm"],
            "amt_pay": o["amt_pay"],
            "amount_diff": amt_diff,
            "score": round(score, 1),
            "total_score": round(total, 1),
        }))
    scored.sort(key=lambda x: -x[0])
    return [e for _, e in scored[:SIMILARITY_TOP_K]]


def _make_result(
    status: str,
    chosen: dict | None,
    reason: str,
    candidates: list[dict],
    score: float,
) -> dict[str, Any]:
    return {
        "status": status,
        "order_id": chosen["order_id"] if chosen else None,
        "reason": reason,
        "amount_diff": chosen["amount_diff"] if chosen else 0,
        "match_score": float(score),
        "candidates": candidates,
    }


def run_match(ymd_from: str, ymd_to: str, reset: bool = False) -> dict[str, int]:
    """기간 내 미처리 입금에 대해 분류 수행. 자동 분류는 confirmed=1로 즉시 확정."""
    counts: dict[str, int] = {
        STATUS_AUTO: 0, STATUS_PARTIAL_AUTO: 0,
        STATUS_AMT_ONLY: 0, STATUS_AMT_ONLY_PENDING: 0,
        STATUS_NAME_ONLY: 0,
        STATUS_SAME_CUSTOMER_MULTI: 0, STATUS_OTHER_CUSTOMER_SAME_AMT: 0,
        STATUS_BUNDLE_AUTO: 0, STATUS_BUNDLE_PENDING: 0,
        STATUS_UNMATCHED: 0,
    }
    with transaction() as conn:
        if reset:
            conn.execute(
                """DELETE FROM match_results
                   WHERE confirmed = 0
                     AND deposit_id IN (SELECT id FROM deposits WHERE dps_ymd BETWEEN ? AND ?)""",
                (ymd_from, ymd_to),
            )
        deposits = _fetch_target_deposits(conn, ymd_from, ymd_to, only_unprocessed=True)
        orders_pool = _fetch_unmatched_orders(conn, "0000-01-01", "9999-12-31")

        # 인덱스 한 번만 빌드. used 후보 제외는 set 차집합으로 처리(인덱스 재빌드 없이).
        by_amt, by_name_char = _build_orders_index(orders_pool)

        # 자동 확정에 진입한 주문은 이후 분류에서 재사용 방지를 위해 풀에서 즉시 제거
        used_order_ids: set[int] = set()

        for dep in deposits:
            result = _classify(
                dep, orders_pool,
                by_amt=by_amt, by_name_char=by_name_char,
                excluded_ids=used_order_ids,
            )
            counts[result["status"]] = counts.get(result["status"], 0) + 1
            confirmed = 1 if result["status"] in AUTO_CONFIRM_STATUSES and result["order_id"] else 0

            conn.execute(
                """
                INSERT INTO match_results
                  (deposit_id, order_id, status, reason, amount_diff, match_score,
                   confirmed, confirmed_by, confirmed_at, candidates_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now','localtime'))
                ON CONFLICT(deposit_id) DO UPDATE SET
                  order_id = excluded.order_id,
                  status = excluded.status,
                  reason = excluded.reason,
                  amount_diff = excluded.amount_diff,
                  match_score = excluded.match_score,
                  confirmed = CASE WHEN match_results.confirmed = 1 THEN 1 ELSE excluded.confirmed END,
                  candidates_json = excluded.candidates_json,
                  updated_at = datetime('now','localtime')
                """,
                (
                    dep["id"], result["order_id"], result["status"], result["reason"],
                    result["amount_diff"], result["match_score"],
                    confirmed, "system" if confirmed else None,
                    dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S") if confirmed else None,
                    json.dumps(result["candidates"], ensure_ascii=False),
                ),
            )

            if confirmed and result["order_id"]:
                # BUNDLE_AUTO 면 묶음 전체 주문 ID, 그 외엔 단일 order_id
                order_ids = _result_order_ids(result)
                used_order_ids.update(order_ids)
                conn.execute(
                    "UPDATE deposits SET prc_yn = 'Y', mnu_prc_yn = 'N' WHERE id = ?",
                    (dep["id"],),
                )
                placeholders = ",".join(["?"] * len(order_ids))
                conn.execute(
                    f"UPDATE orders SET prc_yn = 'Y' WHERE id IN ({placeholders})",
                    list(order_ids),
                )
    return counts


def confirm_match(
    deposit_id: int, order_id: int | None,
    bundle_order_ids: list[int] | None = None, user: str = "user",
) -> dict[str, Any]:
    """검토 화면에서 담당자가 매칭을 확정/변경.

    bundle_order_ids 가 주어지면 합산 매칭으로 간주 — 모든 주문 prc_yn='Y',
    match_results.order_id 는 대표(=order_id)로 저장, status=BUNDLE_AUTO.

    재확정(이미 확정된 입금을 다른 매칭으로 변경)도 안전하게 처리 —
    기존 매칭의 묶음 주문들을 먼저 prc_yn='N'으로 풀고 새 매칭 적용.
    """
    new_bundle_ids = list(bundle_order_ids) if bundle_order_ids else []
    if new_bundle_ids and order_id and order_id not in new_bundle_ids:
        # 대표는 묶음에 포함되어야 함 — 호출자 실수 방지
        new_bundle_ids.insert(0, order_id)
    all_ids = new_bundle_ids if new_bundle_ids else ([order_id] if order_id else [])

    with transaction() as conn:
        row = conn.execute(
            "SELECT * FROM match_results WHERE deposit_id = ?", (deposit_id,)
        ).fetchone()
        if not row:
            raise ValueError(f"deposit_id={deposit_id} 매칭 레코드 없음")
        dep = conn.execute("SELECT * FROM deposits WHERE id = ?", (deposit_id,)).fetchone()
        if not dep:
            raise ValueError(f"deposit_id={deposit_id} 입금 없음")
        if not all_ids:
            raise ValueError("확정할 주문이 없음 (order_id 또는 bundle_order_ids 필요)")

        # 기존 매칭의 묶음 풀기 — BUNDLE_AUTO 인 경우 candidates_json 의 모든 order_ids,
        # 그 외엔 단일 row["order_id"] 의 잠금 해제. 재확정 시 잔여 잠금 방지.
        prev_order_ids: list[int] = []
        if row["status"] == STATUS_BUNDLE_AUTO and row["candidates_json"]:
            try:
                cands = json.loads(row["candidates_json"])
                if cands and "order_ids" in cands[0]:
                    prev_order_ids = list(cands[0]["order_ids"])
            except (json.JSONDecodeError, KeyError):
                pass
        if not prev_order_ids and row["order_id"]:
            prev_order_ids = [row["order_id"]]
        # 새 매칭에 포함되지 않은 이전 주문만 잠금 해제
        to_release = [i for i in prev_order_ids if i not in set(all_ids)]
        if to_release:
            placeholders = ",".join(["?"] * len(to_release))
            conn.execute(
                f"UPDATE orders SET prc_yn = 'N' WHERE id IN ({placeholders}) AND prc_yn = 'Y'",
                to_release,
            )

        # 새 매칭 적용
        placeholders = ",".join(["?"] * len(all_ids))
        orders = conn.execute(
            f"SELECT id, amt_pay FROM orders WHERE id IN ({placeholders})",
            all_ids,
        ).fetchall()
        if len(orders) != len(all_ids):
            raise ValueError("매칭할 주문 중 일부가 존재하지 않음")
        total = sum(o["amt_pay"] for o in orders)
        amount_diff = dep["dps_amt"] - total
        conn.execute(
            f"UPDATE orders SET prc_yn = 'Y' WHERE id IN ({placeholders})",
            all_ids,
        )

        # 합산 확정 시 status=BUNDLE_AUTO + candidates_json에 묶음 정보 기록
        # (이후 reject_match 가 묶음을 정확히 풀 수 있도록)
        if len(all_ids) > 1:
            new_status = STATUS_BUNDLE_AUTO
            new_candidates = json.dumps(
                [{"type": "bundle", "order_ids": all_ids,
                  "order_nums": [], "total": total, "score": 100.0}],
                ensure_ascii=False,
            )
            suffix = f" / 담당자 합산확정 ({len(all_ids)}건)"
        else:
            # 단일 매칭 — status는 기존 유지 (검토 분류는 그대로, confirmed=1만 변경)
            new_status = row["status"]
            new_candidates = row["candidates_json"]
            suffix = " / 담당자 확정"

        conn.execute(
            """UPDATE match_results SET
                 order_id = ?, amount_diff = ?, status = ?, confirmed = 1,
                 confirmed_by = ?, confirmed_at = datetime('now','localtime'),
                 updated_at = datetime('now','localtime'),
                 candidates_json = ?,
                 reason = COALESCE(reason, '') || ?
               WHERE deposit_id = ?""",
            (order_id or all_ids[0], amount_diff, new_status, user,
             new_candidates, suffix, deposit_id),
        )
        conn.execute(
            "UPDATE deposits SET prc_yn = 'Y', mnu_prc_yn = 'Y' WHERE id = ?",
            (deposit_id,),
        )
    return {
        "deposit_id": deposit_id, "order_id": order_id or all_ids[0],
        "bundle_order_ids": new_bundle_ids, "confirmed": True,
    }


def reject_match(deposit_id: int, user: str = "user") -> dict[str, Any]:
    """매칭 거부 — 입금건은 미매칭으로 되돌리고 주문(합산 포함)을 해제."""
    with transaction() as conn:
        row = conn.execute(
            "SELECT order_id, status, candidates_json FROM match_results WHERE deposit_id = ?",
            (deposit_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"deposit_id={deposit_id} 매칭 레코드 없음")
        # BUNDLE_AUTO 였다면 묶음 전체 주문을 풀어야 함
        order_ids: list[int] = []
        if row["status"] == STATUS_BUNDLE_AUTO and row["candidates_json"]:
            try:
                cands = json.loads(row["candidates_json"])
                if cands and "order_ids" in cands[0]:
                    order_ids = list(cands[0]["order_ids"])
            except (json.JSONDecodeError, KeyError):
                pass
        if not order_ids and row["order_id"]:
            order_ids = [row["order_id"]]
        if order_ids:
            placeholders = ",".join(["?"] * len(order_ids))
            conn.execute(
                f"UPDATE orders SET prc_yn = 'N' WHERE id IN ({placeholders}) AND prc_yn = 'Y'",
                order_ids,
            )
        conn.execute(
            """UPDATE match_results SET
                 order_id = NULL, status = ?, confirmed = 0, amount_diff = 0,
                 reason = '담당자 거부', updated_at = datetime('now','localtime'),
                 confirmed_by = ?, confirmed_at = NULL
               WHERE deposit_id = ?""",
            (STATUS_UNMATCHED, user, deposit_id),
        )
        conn.execute(
            "UPDATE deposits SET prc_yn = 'N', mnu_prc_yn = 'N' WHERE id = ?",
            (deposit_id,),
        )
    return {"deposit_id": deposit_id, "confirmed": False}


def stats(ymd_from: str, ymd_to: str) -> dict[str, Any]:
    with transaction() as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM deposits WHERE dps_ymd BETWEEN ? AND ?",
            (ymd_from, ymd_to),
        ).fetchone()["c"]
        by_status_rows = conn.execute(
            """SELECT m.status, m.confirmed, COUNT(*) AS c
               FROM match_results m JOIN deposits d ON d.id = m.deposit_id
               WHERE d.dps_ymd BETWEEN ? AND ?
               GROUP BY m.status, m.confirmed""",
            (ymd_from, ymd_to),
        ).fetchall()
        by_status = [dict(r) for r in by_status_rows]
        unprocessed = conn.execute(
            """SELECT COUNT(*) AS c FROM deposits d
               LEFT JOIN match_results m ON m.deposit_id = d.id
               WHERE d.dps_ymd BETWEEN ? AND ? AND (m.id IS NULL OR m.confirmed = 0)""",
            (ymd_from, ymd_to),
        ).fetchone()["c"]
    return {
        "total": total,
        "unprocessed": unprocessed,
        "by_status": by_status,
    }
