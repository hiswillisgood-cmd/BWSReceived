"""엑셀 → SQLite 적재."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .config import DEPOSIT_SHEET, ORDER_SHEET, XLSX_PATH
from .db import init_schema, transaction
from .similarity import normalize_name


def _to_date(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    return s.split(" ")[0] if s else ""


def _to_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _to_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _yn(value: Any, default: str = "N") -> str:
    s = _to_str(value).upper()
    return s if s in ("Y", "N") else default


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
            }
            if not row["dps_ymd"] or not row["dps_num"]:
                continue
            conn.execute(
                """
                INSERT INTO deposits
                  (dps_ymd, dps_num, dpst_nm, dpst_nm_norm, dps_amt,
                   prc_yn, mnu_prc_yn, note, bank_cd, bank_nm, acc_num)
                VALUES
                  (:dps_ymd, :dps_num, :dpst_nm, :dpst_nm_norm, :dps_amt,
                   :prc_yn, :mnu_prc_yn, :note, :bank_cd, :bank_nm, :acc_num)
                ON CONFLICT(dps_ymd, dps_num, acc_num) DO UPDATE SET
                    dpst_nm = excluded.dpst_nm,
                    dpst_nm_norm = excluded.dpst_nm_norm,
                    dps_amt = excluded.dps_amt,
                    prc_yn = excluded.prc_yn,
                    mnu_prc_yn = excluded.mnu_prc_yn,
                    note = excluded.note,
                    bank_cd = excluded.bank_cd,
                    bank_nm = excluded.bank_nm
                """,
                row,
            )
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
            }
            if not row["ord_num"]:
                continue
            conn.execute(
                """
                INSERT INTO orders
                  (ord_ymd, ord_num, cust_num, cust_nm, cust_nm_norm,
                   cash_dpst_nm, cash_dpst_norm, acpt_amt_tot, dlvr_cost_tot,
                   amt_pay, prc_yn, enable_dsp_yn, ord_nm, isu_yn,
                   rfd_acc_nm, rfd_acc_norm, non_mem_ord_num)
                VALUES
                  (:ord_ymd, :ord_num, :cust_num, :cust_nm, :cust_nm_norm,
                   :cash_dpst_nm, :cash_dpst_norm, :acpt_amt_tot, :dlvr_cost_tot,
                   :amt_pay, :prc_yn, :enable_dsp_yn, :ord_nm, :isu_yn,
                   :rfd_acc_nm, :rfd_acc_norm, :non_mem_ord_num)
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
                    prc_yn = excluded.prc_yn,
                    enable_dsp_yn = excluded.enable_dsp_yn,
                    ord_nm = excluded.ord_nm,
                    isu_yn = excluded.isu_yn,
                    rfd_acc_nm = excluded.rfd_acc_nm,
                    rfd_acc_norm = excluded.rfd_acc_norm,
                    non_mem_ord_num = excluded.non_mem_ord_num
                """,
                row,
            )
            inserted += 1
    return inserted


def import_xlsx(path: Path | str | None = None) -> dict[str, int]:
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


if __name__ == "__main__":
    counts = import_xlsx()
    print(f"임포트 완료: 입금={counts['deposits']}, 주문={counts['orders']}")
