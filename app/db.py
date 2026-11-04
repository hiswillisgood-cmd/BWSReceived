"""SQLite 연결 및 스키마."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import DB_PATH


SCHEMA = """
CREATE TABLE IF NOT EXISTS deposits (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    dps_ymd       TEXT NOT NULL,
    dps_num       TEXT NOT NULL,
    dpst_nm       TEXT NOT NULL,
    dpst_nm_norm  TEXT NOT NULL,
    dps_amt       INTEGER NOT NULL,
    prc_yn        TEXT NOT NULL DEFAULT 'N',
    mnu_prc_yn    TEXT NOT NULL DEFAULT 'N',
    note          TEXT,
    bank_cd       TEXT,
    bank_nm       TEXT,
    acc_num       TEXT,
    UNIQUE(dps_ymd, dps_num, acc_num)
);

CREATE INDEX IF NOT EXISTS idx_deposits_prc ON deposits(prc_yn);
CREATE INDEX IF NOT EXISTS idx_deposits_amt ON deposits(dps_amt);
CREATE INDEX IF NOT EXISTS idx_deposits_ymd ON deposits(dps_ymd);
CREATE INDEX IF NOT EXISTS idx_deposits_norm ON deposits(dpst_nm_norm);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ord_ymd         TEXT NOT NULL,
    ord_num         TEXT NOT NULL UNIQUE,
    cust_num        TEXT,
    cust_nm         TEXT,
    cust_nm_norm    TEXT,
    cash_dpst_nm    TEXT,
    cash_dpst_norm  TEXT,
    acpt_amt_tot    INTEGER,
    dlvr_cost_tot   INTEGER,
    amt_pay         INTEGER NOT NULL,
    prc_yn          TEXT NOT NULL DEFAULT 'N',
    enable_dsp_yn   TEXT NOT NULL DEFAULT 'Y',
    ord_nm          TEXT,
    isu_yn          TEXT,
    rfd_acc_nm      TEXT,
    rfd_acc_norm    TEXT,
    non_mem_ord_num TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_prc ON orders(prc_yn);
CREATE INDEX IF NOT EXISTS idx_orders_amt ON orders(amt_pay);
CREATE INDEX IF NOT EXISTS idx_orders_ymd ON orders(ord_ymd);
CREATE INDEX IF NOT EXISTS idx_orders_enable ON orders(enable_dsp_yn);
CREATE INDEX IF NOT EXISTS idx_orders_cash_norm ON orders(cash_dpst_norm);
CREATE INDEX IF NOT EXISTS idx_orders_cust_norm ON orders(cust_nm_norm);

CREATE TABLE IF NOT EXISTS match_results (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    deposit_id    INTEGER NOT NULL UNIQUE REFERENCES deposits(id) ON DELETE CASCADE,
    order_id      INTEGER REFERENCES orders(id) ON DELETE SET NULL,
    status        TEXT NOT NULL,
    reason        TEXT,
    amount_diff   INTEGER DEFAULT 0,
    match_score   REAL DEFAULT 0,
    confirmed     INTEGER NOT NULL DEFAULT 0,
    confirmed_by  TEXT,
    confirmed_at  TEXT,
    candidates_json TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_match_status ON match_results(status);
CREATE INDEX IF NOT EXISTS idx_match_order ON match_results(order_id);
CREATE INDEX IF NOT EXISTS idx_match_confirmed ON match_results(confirmed);
"""


# 매칭 상태 코드 — 처리 분기 핵심값. UI/엔진/DB 공유.
STATUS_AUTO = "AUTO"
STATUS_PARTIAL_AUTO = "PARTIAL_AUTO"
STATUS_AMT_ONLY = "AMT_ONLY"
STATUS_AMT_ONLY_PENDING = "AMT_ONLY_PENDING"
STATUS_NAME_ONLY = "NAME_ONLY"
# DUP 폐기. 주문번호 앞 6자리(고객 고유번호)로 두 경우를 명확히 구분:
#   SAME_CUSTOMER_MULTI  — 같은 고객의 반복 주문. 개별/합산 입금 가능. (이전 DUP 대부분)
#   OTHER_CUSTOMER_SAME_AMT — 진짜로 다른 고객인데 우연히 이름·금액이 같음. 확인 필요.
STATUS_SAME_CUSTOMER_MULTI = "SAME_CUSTOMER_MULTI"
STATUS_OTHER_CUSTOMER_SAME_AMT = "OTHER_CUSTOMER_SAME_AMT"
STATUS_UNMATCHED = "UNMATCHED"
# 합산 입금(한 고객이 여러 주문을 합쳐서 한 번에 송금)
STATUS_BUNDLE_AUTO = "BUNDLE_AUTO"
STATUS_BUNDLE_PENDING = "BUNDLE_PENDING"

# AMT_ONLY(이름 0점 + 금액 단일 일치)는 자동확정에서 폐지 — 담당자 매칭 결과 비교 시
# 정확도 47.9%로 절반이 오매칭됨 (입금자명이 명백히 다른 거래처 주문에 우연 매칭).
# AMT_ONLY 케이스는 분류만 유지하고 reviewer가 보게 함 (REVIEW_STATUSES 에 포함).
AUTO_CONFIRM_STATUSES = {STATUS_AUTO, STATUS_PARTIAL_AUTO, STATUS_BUNDLE_AUTO}
REVIEW_STATUSES = {
    STATUS_AMT_ONLY, STATUS_AMT_ONLY_PENDING, STATUS_NAME_ONLY,
    STATUS_SAME_CUSTOMER_MULTI, STATUS_OTHER_CUSTOMER_SAME_AMT,
    STATUS_BUNDLE_PENDING,
}


def _needs_init() -> bool:
    """DB 파일이 없거나 0바이트(서버 가동 중 삭제·교체된 경우)면 스키마 재생성 필요."""
    try:
        return not DB_PATH.exists() or DB_PATH.stat().st_size == 0
    except OSError:
        return True


def connect() -> sqlite3.Connection:
    if _needs_init():
        _bootstrap()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _bootstrap() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ── 스키마 증분 마이그레이션 (기존 bws.db 보존) ─────────────────────────
# (테이블, 컬럼, 타입/기본값) — 없으면 ALTER TABLE ADD COLUMN.
MIGRATIONS: list[tuple[str, str, str]] = [
    # 데이터 출처: 'xlsx' | 'erp'
    ("deposits", "source", "TEXT"),
    ("orders", "source", "TEXT"),
    # ERP 주문내역 조회 v1.4 추가 필드
    ("orders", "trdname", "TEXT"),
    ("orders", "ceo_nm", "TEXT"),
    ("orders", "amt_logs_json", "TEXT"),       # 접수금액/배송비 변동 이력 (JSON 배열)
    ("orders", "erp_seen_at", "TEXT"),         # ERP 미입금 목록에서 마지막으로 관측된 시각
    # ERP 매핑 API(deposit-match) 반영 상태: NULL(미전송) | 'ok' | 'failed'
    ("match_results", "erp_sync_status", "TEXT"),
    ("match_results", "erp_sync_msg", "TEXT"),
    ("match_results", "erp_synced_at", "TEXT"),
    # 마지막으로 ERP 에 등록(C) 성공한 주문 id 목록 (JSON) — 해제(D)/재확정 판단용
    ("match_results", "erp_synced_order_ids", "TEXT"),
]

ERP_SYNC_OK = "ok"
ERP_SYNC_FAILED = "failed"


def _ensure_columns(conn: sqlite3.Connection) -> None:
    for table, column, decl in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_schema() -> None:
    with transaction() as conn:
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
