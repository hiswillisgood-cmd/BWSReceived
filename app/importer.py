"""데이터 적재 — 엑셀(xlsx) 또는 ERP API → SQLite.

두 경로 모두 같은 upsert 함수(_upsert_deposit / _upsert_order)를 거친다.

ERP 적재 정책
  - 입금(deposits): ERP 가 정본. 단, 로컬에서 담당자가 수동 확정한 건(mnu_prc_yn='Y')의
    prc_yn 은 덮어쓰지 않는다 (ERP 반영 전 재적재 시 확정이 풀리는 것 방지).
  - 주문(orders): ERP 주문내역 조회는 "무통장 미입금 주문" 목록이다. 조회 기간 안의 로컬
    주문이 이번 응답에 없고 로컬에서도 미처리(prc_yn='N')라면 ERP 쪽에서 입금 처리/취소된
    것이므로 enable_dsp_yn='N' 으로 매칭 풀에서 뺀다. 다시 나타나면 'Y' 로 복귀.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

from .config import DEPOSIT_SHEET, ORDER_SHEET, XLSX_PATH
from .db import init_schema, transaction
from .similarity import normalize_name

SOURCE_XLSX = "xlsx"
SOURCE_ERP = "erp"


def default_range(days: int | None = None, today: dt.date | None = None) -> tuple[str, str]:
    """오늘 기준 최근 N일 범위 (ISO, 오늘 포함). 화면 기본 기간·ERP 가져오기 기본값."""
    from .config import DEFAULT_RANGE_DAYS
    n = DEFAULT_RANGE_DAYS if days is None else days
    hi = today or dt.date.today()
    lo = hi - dt.timedelta(days=n)
    return lo.isoformat(), hi.isoformat()


def _to_date(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    if not s:
        return ""
    s = s.split(" ")[0].split("T")[0]
    digits = s.replace("-", "").replace("/", "").replace(".", "")
    if len(digits) == 8 and digits.isdigit():
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return s


def _to_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return 0


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _yn(value: Any, default: str = "N") -> str:
    s = _to_str(value).upper()
    return s if s in ("Y", "N") else default


# ── 공용 upsert ────────────────────────────────────────────────────────
def _upsert_deposit(conn: sqlite3.Connection, row: dict[str, Any], *, keep_manual: bool) -> None:
    """keep_manual=True 면 로컬 수동확정(mnu_prc_yn='Y') 건의 prc_yn/mnu_prc_yn 유지."""
    if keep_manual:
        prc_expr = "CASE WHEN deposits.mnu_prc_yn = 'Y' THEN deposits.prc_yn ELSE excluded.prc_yn END"
        mnu_expr = "deposits.mnu_prc_yn"
    else:
        prc_expr = "excluded.prc_yn"
        mnu_expr = "excluded.mnu_prc_yn"
    conn.execute(
        f"""
        INSERT INTO deposits
          (dps_ymd, dps_num, dpst_nm, dpst_nm_norm, dps_amt,
           prc_yn, mnu_prc_yn, note, bank_cd, bank_nm, acc_num, source)
        VALUES
          (:dps_ymd, :dps_num, :dpst_nm, :dpst_nm_norm, :dps_amt,
           :prc_yn, :mnu_prc_yn, :note, :bank_cd, :bank_nm, :acc_num, :source)
        ON CONFLICT(dps_ymd, dps_num, acc_num) DO UPDATE SET
            dpst_nm = excluded.dpst_nm,
            dpst_nm_norm = excluded.dpst_nm_norm,
            dps_amt = excluded.dps_amt,
            prc_yn = {prc_expr},
            mnu_prc_yn = {mnu_expr},
            note = excluded.note,
            bank_cd = excluded.bank_cd,
            bank_nm = excluded.bank_nm,
            source = excluded.source
        """,
        row,
    )


def _upsert_order(conn: sqlite3.Connection, row: dict[str, Any], *, keep_local_prc: bool) -> None:
    """keep_local_prc=True 면 로컬 prc_yn(확정 잠금) 유지 — ERP 응답엔 prc_yn 이 없다."""
    prc_expr = "orders.prc_yn" if keep_local_prc else "excluded.prc_yn"
    conn.execute(
        f"""
        INSERT INTO orders
          (ord_ymd, ord_num, cust_num, cust_nm, cust_nm_norm,
           cash_dpst_nm, cash_dpst_norm, acpt_amt_tot, dlvr_cost_tot,
           amt_pay, prc_yn, enable_dsp_yn, ord_nm, isu_yn,
           rfd_acc_nm, rfd_acc_norm, non_mem_ord_num,
           source, trdname, ceo_nm, amt_logs_json, erp_seen_at)
        VALUES
          (:ord_ymd, :ord_num, :cust_num, :cust_nm, :cust_nm_norm,
           :cash_dpst_nm, :cash_dpst_norm, :acpt_amt_tot, :dlvr_cost_tot,
           :amt_pay, :prc_yn, :enable_dsp_yn, :ord_nm, :isu_yn,
           :rfd_acc_nm, :rfd_acc_norm, :non_mem_ord_num,
           :source, :trdname, :ceo_nm, :amt_logs_json, :erp_seen_at)
        ON CONFLICT(ord_num) DO UPDATE SET
            ord_ymd = excluded.ord_ymd,
            cust_num = excluded.cust_num,
            cust_nm = excluded.cust_nm,
            cust_nm_norm = excluded.cust_nm_norm,
            cash_dpst_nm = excluded.cash_dpst_nm,
            cash_dpst_norm = excluded.cash_dpst_norm,
            acpt_amt_tot = excluded.acpt_amt_tot,
            dlvr_cost_tot = excluded.dlvr_cost_tot,
            amt_pay = excluded.amt_pay,
            prc_yn = {prc_expr},
            enable_dsp_yn = excluded.enable_dsp_yn,
            ord_nm = excluded.ord_nm,
            isu_yn = excluded.isu_yn,
            rfd_acc_nm = excluded.rfd_acc_nm,
            rfd_acc_norm = excluded.rfd_acc_norm,
            non_mem_ord_num = excluded.non_mem_ord_num,
            source = excluded.source,
            trdname = COALESCE(excluded.trdname, orders.trdname),
            ceo_nm = COALESCE(excluded.ceo_nm, orders.ceo_nm),
            amt_logs_json = COALESCE(excluded.amt_logs_json, orders.amt_logs_json),
            erp_seen_at = COALESCE(excluded.erp_seen_at, orders.erp_seen_at)
        """,
        row,
    )


# ── 엑셀 경로 ──────────────────────────────────────────────────────────
def import_deposits(ws) -> int:
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 3:
        return 0
    data_rows = rows[2:]  # 1행 한글헤더, 2행 영문헤더
    inserted = 0
    with transaction() as conn:
        for r in data_rows:
            if not r or all(c is None or str(c).strip() == "" for c in r):
                continue
            dps_ymd, dps_num, dpst_nm, dps_amt, prc_yn, mnu_prc_yn, note, bank_cd, bank_nm, acc_num = (r + (None,) * 10)[:10]
            row = {
                "dps_ymd": _to_date(dps_ymd),
                "dps_num": _to_str(dps_num),
                "dpst_nm": _to_str(dpst_nm),
                "dpst_nm_norm": normalize_name(dpst_nm),
                "dps_amt": _to_int(dps_amt),
                "prc_yn": _yn(prc_yn),
                "mnu_prc_yn": _yn(mnu_prc_yn),
                "note": _to_str(note),
                "bank_cd": _to_str(bank_cd),
                "bank_nm": _to_str(bank_nm),
                "acc_num": _to_str(acc_num),
                "source": SOURCE_XLSX,
            }
            if not row["dps_ymd"] or not row["dps_num"]:
                continue
            _upsert_deposit(conn, row, keep_manual=False)
            inserted += 1
    return inserted


def import_orders(ws) -> int:
    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 3:
        return 0
    data_rows = rows[2:]
    inserted = 0
    with transaction() as conn:
        for r in data_rows:
            if not r or all(c is None or str(c).strip() == "" for c in r):
                continue
            (ord_ymd, ord_num, cust_num, cust_nm, cash_dpst_nm,
             acpt_amt_tot, dlvr_cost_tot, amt_pay, prc_yn,
             enable_dsp_yn, ord_nm, isu_yn, rfd_acc_nm, non_mem_ord_num) = (r + (None,) * 14)[:14]
            row = {
                "ord_ymd": _to_date(ord_ymd),
                "ord_num": _to_str(ord_num),
                "cust_num": _to_str(cust_num),
                "cust_nm": _to_str(cust_nm),
                "cust_nm_norm": normalize_name(cust_nm),
                "cash_dpst_nm": _to_str(cash_dpst_nm),
                "cash_dpst_norm": normalize_name(cash_dpst_nm),
                "acpt_amt_tot": _to_int(acpt_amt_tot),
                "dlvr_cost_tot": _to_int(dlvr_cost_tot),
                "amt_pay": _to_int(amt_pay),
                "prc_yn": _yn(prc_yn),
                "enable_dsp_yn": _yn(enable_dsp_yn, default="Y"),
                "ord_nm": _to_str(ord_nm),
                "isu_yn": _yn(isu_yn),
                "rfd_acc_nm": _to_str(rfd_acc_nm),
                "rfd_acc_norm": normalize_name(rfd_acc_nm),
                "non_mem_ord_num": _to_str(non_mem_ord_num),
                "source": SOURCE_XLSX,
                "trdname": None,
                "ceo_nm": None,
                "amt_logs_json": None,
                "erp_seen_at": None,
            }
            if not row["ord_num"]:
                continue
            _upsert_order(conn, row, keep_local_prc=False)
            inserted += 1
    return inserted


def import_xlsx(path: Path | str | None = None) -> dict[str, int]:
    from openpyxl import load_workbook

    init_schema()
    src = Path(path) if path else XLSX_PATH
    if not src.exists():
        raise FileNotFoundError(f"엑셀 파일을 찾을 수 없습니다: {src}")
    wb = load_workbook(src, data_only=True, read_only=True)
    try:
        if DEPOSIT_SHEET not in wb.sheetnames:
            raise ValueError(f"시트 '{DEPOSIT_SHEET}' 가 없습니다")
        if ORDER_SHEET not in wb.sheetnames:
            raise ValueError(f"시트 '{ORDER_SHEET}' 가 없습니다")
        n_deposits = import_deposits(wb[DEPOSIT_SHEET])
        n_orders = import_orders(wb[ORDER_SHEET])
    finally:
        wb.close()
    return {"deposits": n_deposits, "orders": n_orders}


# ── ERP API 경로 ───────────────────────────────────────────────────────
def _erp_deposit_row(item: dict[str, Any]) -> dict[str, Any] | None:
    row = {
        "dps_ymd": _to_date(item.get("dps_ymd")),
        "dps_num": _to_str(item.get("dps_num")),
        "dpst_nm": _to_str(item.get("dpst_nm")),
        "dpst_nm_norm": normalize_name(item.get("dpst_nm")),
        "dps_amt": _to_int(item.get("dps_amt")),
        "prc_yn": _yn(item.get("prc_yn")),
        "mnu_prc_yn": "N",
        "note": _to_str(item.get("note")),
        "bank_cd": _to_str(item.get("bank_cd")),
        "bank_nm": _to_str(item.get("bank_nm")),
        "acc_num": _to_str(item.get("acc_num")),
        "source": SOURCE_ERP,
    }
    if not row["dps_ymd"] or not row["dps_num"]:
        return None
    return row


def _erp_order_row(item: dict[str, Any], seen_at: str) -> dict[str, Any] | None:
    ord_num = _to_str(item.get("ord_num"))
    if not ord_num:
        return None
    logs = item.get("amt_logs") or []
    isu = "Y" if (_to_int(item.get("prc_num")) > 0 or _to_int(item.get("isu_amt")) > 0) else "N"
    return {
        "ord_ymd": _to_date(item.get("ord_ymd")),
        "ord_num": ord_num,
        "cust_num": _to_str(item.get("cust_num")),
        "cust_nm": _to_str(item.get("cust_nm")),
        "cust_nm_norm": normalize_name(item.get("cust_nm")),
        "cash_dpst_nm": _to_str(item.get("cash_dpst_nm")),
        "cash_dpst_norm": normalize_name(item.get("cash_dpst_nm")),
        "acpt_amt_tot": _to_int(item.get("acpt_amt_tot")),
        "dlvr_cost_tot": _to_int(item.get("dlvr_amt_tot")),
        "amt_pay": _to_int(item.get("amt_pay")),
        "prc_yn": "N",                 # ERP 미입금 목록 → 미처리 (로컬 확정은 upsert 에서 유지)
        "enable_dsp_yn": "Y",
        "ord_nm": _to_str(item.get("ord_nm")),
        "isu_yn": isu,
        "rfd_acc_nm": _to_str(item.get("rfd_acc_nm")),
        "rfd_acc_norm": normalize_name(item.get("rfd_acc_nm")),
        "non_mem_ord_num": "",
        "source": SOURCE_ERP,
        "trdname": _to_str(item.get("trdname")) or None,
        "ceo_nm": _to_str(item.get("ceo_nm")) or None,
        "amt_logs_json": json.dumps(logs, ensure_ascii=False) if logs else "[]",
        "erp_seen_at": seen_at,
    }


def import_from_erp(
    date_fr: str, date_to: str, *, client=None,
    order_date_fr: str | None = None,
) -> dict[str, int]:
    """ERP API 로 입금·주문을 조회해 적재.

    date_fr/date_to : 입금일 범위 (YYYY-MM-DD 또는 YYYYMMDD)
    order_date_fr   : 주문 조회 시작일. 기본은 date_fr - DATE_WINDOW_DAYS*3 (과거 주문도 후보).
    """
    from .config import DATE_WINDOW_DAYS
    from .erp_api import ErpClient, from_erp_ymd

    init_schema()
    cli = client or ErpClient()
    d_fr = from_erp_ymd(date_fr) or date_fr
    d_to = from_erp_ymd(date_to) or date_to
    if order_date_fr:
        o_fr = from_erp_ymd(order_date_fr) or order_date_fr
    else:
        base = dt.date.fromisoformat(d_fr)
        o_fr = (base - dt.timedelta(days=DATE_WINDOW_DAYS * 3)).isoformat()
    o_to = d_to

    deposits = cli.fetch_deposits(d_fr, d_to)
    orders = cli.fetch_orders(o_fr, o_to)
    seen_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    n_dep = n_ord = 0
    with transaction() as conn:
        for item in deposits:
            row = _erp_deposit_row(item)
            if row:
                _upsert_deposit(conn, row, keep_manual=True)
                n_dep += 1

        seen_nums: list[str] = []
        for item in orders:
            row = _erp_order_row(item, seen_at)
            if row:
                _upsert_order(conn, row, keep_local_prc=True)
                seen_nums.append(row["ord_num"])
                n_ord += 1

        # 조회 기간 내 ERP 주문 목록에서 사라진 미처리 주문 → 매칭 풀 제외
        placeholders = ",".join(["?"] * len(seen_nums)) if seen_nums else "''"
        cur = conn.execute(
            f"""UPDATE orders SET enable_dsp_yn = 'N'
                WHERE source = ? AND ord_ymd BETWEEN ? AND ?
                  AND prc_yn = 'N' AND enable_dsp_yn = 'Y'
                  AND ord_num NOT IN ({placeholders})""",
            [SOURCE_ERP, o_fr, o_to, *seen_nums],
        )
        n_dropped = cur.rowcount if cur.rowcount is not None else 0

    return {
        "deposits": n_dep, "orders": n_ord, "orders_dropped": n_dropped,
        "deposit_range": f"{d_fr}~{d_to}", "order_range": f"{o_fr}~{o_to}",
    }


def _cli() -> None:
    p = argparse.ArgumentParser(description="BWS 입금매칭 데이터 적재")
    p.add_argument("--erp", nargs="*", metavar="DATE",
                   help="ERP API 로 적재. 날짜 2개(DATE_FR DATE_TO, YYYY-MM-DD) 또는 "
                        "생략 시 오늘 기준 최근 한 달")
    p.add_argument("--xlsx", metavar="PATH", nargs="?", const="",
                   help="엑셀로 적재 (경로 생략 시 config.XLSX_PATH)")
    a = p.parse_args()
    if a.erp is not None:
        if len(a.erp) == 0:
            d_fr, d_to = default_range()
        elif len(a.erp) == 2:
            d_fr, d_to = a.erp
        else:
            p.error("--erp 는 날짜를 생략하거나 DATE_FR DATE_TO 두 개를 지정하세요")
        counts = import_from_erp(d_fr, d_to)
        print(f"ERP 적재 완료: 입금={counts['deposits']} ({counts['deposit_range']}), "
              f"주문={counts['orders']} ({counts['order_range']}), 풀제외={counts['orders_dropped']}")
    else:
        counts = import_xlsx(a.xlsx or None)
        print(f"임포트 완료: 입금={counts['deposits']}, 주문={counts['orders']}")


if __name__ == "__main__":
    _cli()
