"""FastAPI 진입점."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import audit, erp_sync, matcher
from .config import ROOT_DIR
from .erp_api import ErpApiError, ErpClient, get_settings as erp_settings
from .db import (
    AUTO_CONFIRM_STATUSES,
    REVIEW_STATUSES,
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
    connect,
    init_schema,
)

BASE = Path(__file__).parent

app = FastAPI(title="BWS 입금 매칭")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE / "templates"))


def _fmt_won(value: int | None) -> str:
    if value is None:
        return ""
    return f"{int(value):,}"


templates.env.filters["won"] = _fmt_won


def _compute_static_version() -> str:
    """static 파일 mtime 기반 버전 — 변경 시 브라우저 캐시 자동 무효화."""
    try:
        css = (BASE / "static" / "app.css").stat().st_mtime
        js = (BASE / "static" / "app.js").stat().st_mtime
        return str(int(max(css, js)))
    except OSError:
        return "0"


# 모듈 import 시점에 값 고정 — --reload 가 코드/static 변경 감지하면 모듈 재import → 새 값.
STATIC_VERSION = _compute_static_version()
templates.env.globals["static_version"] = STATIC_VERSION


STATUS_LABEL: dict[str, str] = {
    STATUS_AUTO: "자동매칭",
    STATUS_PARTIAL_AUTO: "부분매칭(자동)",
    STATUS_AMT_ONLY: "금액일치 단일(이름 다름·확인)",
    STATUS_AMT_ONLY_PENDING: "금액일치 다수(보류)",
    STATUS_NAME_ONLY: "이름일치/금액차",
    STATUS_SAME_CUSTOMER_MULTI: "같은 고객 반복 주문",
    STATUS_OTHER_CUSTOMER_SAME_AMT: "다른 고객 동일금액",
    STATUS_BUNDLE_AUTO: "합산매칭(자동)",
    STATUS_BUNDLE_PENDING: "합산매칭(보류)",
    STATUS_UNMATCHED: "미매칭",
}

STATUS_BADGE: dict[str, str] = {
    STATUS_AUTO: "ok",
    STATUS_PARTIAL_AUTO: "ok-soft",
    STATUS_AMT_ONLY: "hold",
    STATUS_AMT_ONLY_PENDING: "hold",
    STATUS_NAME_ONLY: "warn",
    STATUS_SAME_CUSTOMER_MULTI: "hold",
    STATUS_OTHER_CUSTOMER_SAME_AMT: "hold",
    STATUS_BUNDLE_AUTO: "ok-soft",
    STATUS_BUNDLE_PENDING: "hold",
    STATUS_UNMATCHED: "muted",
}


@app.on_event("startup")
def _on_startup() -> None:
    init_schema()


def _default_dates() -> tuple[str, str]:
    conn = connect()
    try:
        row = conn.execute("SELECT MIN(dps_ymd) AS lo, MAX(dps_ymd) AS hi FROM deposits").fetchone()
        if row and row["lo"] and row["hi"]:
            return row["lo"], row["hi"]
        return "2026-04-01", "2026-05-31"
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    ymd_from: str | None = Query(None),
    ymd_to: str | None = Query(None),
):
    lo, hi = _default_dates()
    ymd_from = ymd_from or lo
    ymd_to = ymd_to or hi
    s = matcher.stats(ymd_from, ymd_to)

    summary: dict[str, dict[str, int]] = {
        k: {"total": 0, "confirmed": 0} for k in STATUS_LABEL
    }
    for row in s["by_status"]:
        st = row["status"]
        if st not in summary:
            summary[st] = {"total": 0, "confirmed": 0}
        summary[st]["total"] += row["c"]
        if row["confirmed"]:
            summary[st]["confirmed"] += row["c"]

    # 사용자 요청: 안 봐도 되는 그룹 vs 꼭 봐야 하는 그룹 명확 구분.
    confirmed_codes = [
        STATUS_AUTO, STATUS_PARTIAL_AUTO, STATUS_BUNDLE_AUTO,
    ]
    review_codes = [
        STATUS_AMT_ONLY, STATUS_AMT_ONLY_PENDING, STATUS_NAME_ONLY,
        STATUS_SAME_CUSTOMER_MULTI, STATUS_OTHER_CUSTOMER_SAME_AMT,
        STATUS_BUNDLE_PENDING, STATUS_UNMATCHED,
    ]
    confirmed_total = sum(summary[c]["total"] for c in confirmed_codes)
    review_total = sum(summary[c]["total"] for c in review_codes)

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "ymd_from": ymd_from,
            "ymd_to": ymd_to,
            "total": s["total"],
            "unprocessed": s["unprocessed"],
            "summary": summary,
            "labels": STATUS_LABEL,
            "badges": STATUS_BADGE,
            "confirmed_codes": confirmed_codes,
            "review_codes": review_codes,
            "confirmed_total": confirmed_total,
            "review_total": review_total,
            "erp": erp_settings().public_dict(),
            "erp_sync": erp_sync.pending_count(ymd_from, ymd_to),
        },
    )


@app.post("/api/run-match")
def api_run_match(ymd_from: str = Form(...), ymd_to: str = Form(...), reset: bool = Form(False)):
    counts = matcher.run_match(ymd_from, ymd_to, reset=reset)
    return JSONResponse({"ok": True, "counts": counts})


@app.post("/api/import")
def api_import():
    from .importer import import_xlsx
    try:
        counts = import_xlsx()
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(400, str(e))
    return JSONResponse({"ok": True, "counts": counts})


# ── ERP 연동 ─────────────────────────────────────────────────────────
@app.get("/api/erp/status")
def api_erp_status(ymd_from: str = Query(...), ymd_to: str = Query(...)):
    return JSONResponse({"settings": erp_settings().public_dict(),
                         "sync": erp_sync.pending_count(ymd_from, ymd_to)})


@app.post("/api/erp/ping")
def api_erp_ping():
    try:
        res = ErpClient().ping()
    except ErpApiError as e:
        raise HTTPException(502, str(e))
    return JSONResponse({"ok": True, **res})


@app.post("/api/erp/import")
def api_erp_import(ymd_from: str = Form(...), ymd_to: str = Form(...)):
    """ERP API 로 입금(기간)·주문(기간 + 과거 윈도우) 조회 후 적재."""
    from .importer import import_from_erp
    try:
        counts = import_from_erp(ymd_from, ymd_to)
    except ErpApiError as e:
        raise HTTPException(502, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return JSONResponse({"ok": True, "counts": counts})


@app.post("/api/erp/sync")
def api_erp_sync(ymd_from: str = Form(...), ymd_to: str = Form(...), include_failed: bool = Form(True)):
    """기간 내 확정 + ERP 미반영 건 일괄 등록(C)."""
    if not erp_settings().configured:
        raise HTTPException(400, "ERP API 설정 없음 — .env 의 ERP_API_KEY 확인")
    res = erp_sync.sync_pending(ymd_from, ymd_to, include_failed=include_failed)
    return JSONResponse({
        "ok": res["failed"] == 0, "sent": res["sent"], "succeeded": res["ok"],
        "failed": res["failed"], "errors": res["errors"],
    })


def _erp_after_confirm(deposit_id: int) -> dict[str, Any] | None:
    """ERP_PUSH_ENABLED 일 때만 즉시 반영. 실패해도 로컬 확정은 유지."""
    if not erp_settings().push_enabled:
        return None
    return erp_sync.push_confirm(deposit_id)


def _erp_after_reject(deposit_id: int) -> dict[str, Any] | None:
    if not erp_settings().push_enabled:
        return None
    return erp_sync.push_reject(deposit_id)


def _fetch_review_rows(
    ymd_from: str, ymd_to: str, group: str
) -> list[dict[str, Any]]:
    """group: auto | review | unmatched | all"""
    if group == "auto":
        statuses = list(AUTO_CONFIRM_STATUSES)
        where_extra = "AND m.confirmed = 1"
    elif group == "review":
        statuses = list(REVIEW_STATUSES)
        where_extra = "AND m.confirmed = 0"
    elif group == "unmatched":
        statuses = [STATUS_UNMATCHED]
        where_extra = "AND m.confirmed = 0"
    else:
        statuses = list(STATUS_LABEL.keys())
        where_extra = ""

    placeholders = ",".join(["?"] * len(statuses))
    sql = f"""
        SELECT m.*, d.dps_ymd, d.dps_num, d.dpst_nm, d.dps_amt,
               d.bank_nm, d.acc_num, d.prc_yn AS dep_prc_yn,
               o.ord_num, o.ord_ymd, o.cust_nm, o.cash_dpst_nm,
               o.rfd_acc_nm, o.amt_pay, o.enable_dsp_yn,
               o.cash_dpst_norm, o.cust_nm_norm, o.rfd_acc_norm,
               o.amt_logs_json, o.trdname,
               d.dpst_nm_norm
        FROM match_results m
        JOIN deposits d ON d.id = m.deposit_id
        LEFT JOIN orders o ON o.id = m.order_id
        WHERE d.dps_ymd BETWEEN ? AND ?
          AND m.status IN ({placeholders})
          {where_extra}
        ORDER BY d.dps_ymd DESC, d.dps_num
    """
    conn = connect()
    try:
        rows = conn.execute(sql, [ymd_from, ymd_to, *statuses]).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["candidates"] = json.loads(item.get("candidates_json") or "[]")
        try:
            item["amt_logs"] = json.loads(item.get("amt_logs_json") or "[]")
        except json.JSONDecodeError:
            item["amt_logs"] = []
        out.append(item)
    return out


@app.get("/review", response_class=HTMLResponse)
def review(
    request: Request,
    ymd_from: str | None = Query(None),
    ymd_to: str | None = Query(None),
    tab: str = Query("review"),
):
    lo, hi = _default_dates()
    ymd_from = ymd_from or lo
    ymd_to = ymd_to or hi
    rows = _fetch_review_rows(ymd_from, ymd_to, tab)
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "ymd_from": ymd_from,
            "ymd_to": ymd_to,
            "tab": tab,
            "rows": rows,
            "labels": STATUS_LABEL,
            "badges": STATUS_BADGE,
            "erp": erp_settings().public_dict(),
        },
    )


@app.post("/api/confirm")
def api_confirm(
    deposit_id: int = Form(...),
    order_id: int | None = Form(None),
    bundle_order_ids: str = Form(""),
):
    bundle: list[int] | None = None
    if bundle_order_ids:
        try:
            bundle = [int(x) for x in bundle_order_ids.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(400, "bundle_order_ids 파싱 실패")
        if order_id and order_id not in bundle:
            bundle.insert(0, order_id)
    if not order_id and not bundle:
        raise HTTPException(400, "확정할 주문이 없음 (order_id 또는 bundle_order_ids 필요)")
    try:
        res = matcher.confirm_match(deposit_id, order_id, bundle_order_ids=bundle)
    except ValueError as e:
        raise HTTPException(400, str(e))
    erp = _erp_after_confirm(deposit_id)
    return JSONResponse({"ok": True, **res, "erp": erp})


@app.post("/api/reject")
def api_reject_check(deposit_id: int = Form(...)):
    """기존 /api/reject 와 동일 — 잘못된 deposit_id 에 대해 400 반환 보장."""
    try:
        res = matcher.reject_match(deposit_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    erp = _erp_after_reject(deposit_id)
    return JSONResponse({"ok": True, **res, "erp": erp})




@app.get("/audit", response_class=HTMLResponse)
def audit_page(
    request: Request,
    ymd_from: str | None = Query(None),
    ymd_to: str | None = Query(None),
    section: str = Query("monthly"),
):
    """담당자 확인 페이지 — 우리 매칭 결과와 담당자 결과 비교 + 월말정산 거래처."""
    lo, hi = _default_dates()
    ymd_from = ymd_from or lo
    ymd_to = ymd_to or hi
    report = audit.build_audit_report()
    return templates.TemplateResponse(
        request,
        "audit.html",
        {
            "ymd_from": ymd_from,
            "ymd_to": ymd_to,
            "section": section,
            "report": report,
            "labels": STATUS_LABEL,
            "badges": STATUS_BADGE,
        },
    )


@app.get("/api/search-orders")
def api_search_orders(q: str = Query(""), limit: int = Query(20)):
    """후보 직접 선택용 — 미매칭 주문에서 이름/번호로 검색."""
    q = (q or "").strip()
    conn = connect()
    try:
        if not q:
            rows = conn.execute(
                """SELECT id, ord_num, ord_ymd, cust_nm, cash_dpst_nm, rfd_acc_nm, amt_pay
                   FROM orders
                   WHERE prc_yn = 'N' AND enable_dsp_yn = 'Y'
                   ORDER BY ord_ymd DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        else:
            like = f"%{q}%"
            rows = conn.execute(
                """SELECT id, ord_num, ord_ymd, cust_nm, cash_dpst_nm, rfd_acc_nm, amt_pay
                   FROM orders
                   WHERE prc_yn = 'N' AND enable_dsp_yn = 'Y'
                     AND (ord_num LIKE ? OR cust_nm LIKE ? OR cash_dpst_nm LIKE ? OR rfd_acc_nm LIKE ?)
                   ORDER BY ord_ymd DESC LIMIT ?""",
                (like, like, like, like, limit),
            ).fetchall()
    finally:
        conn.close()
    return JSONResponse({"items": [dict(r) for r in rows]})
