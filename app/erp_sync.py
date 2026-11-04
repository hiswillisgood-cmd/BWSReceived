"""확정/해제 결과를 ERP 매핑 API(deposit-match)에 반영.

- push_confirm(deposit_id)  : 로컬 확정 → ERP 등록(C). 이미 다른 주문으로 등록돼 있으면
                              먼저 취소(D) 후 재등록.
- push_reject(deposit_id)   : 로컬 해제 → ERP 등록취소(D). ERP 에 등록된 적 없으면 no-op.
- sync_pending(ymd_from, ymd_to) : 기간 내 확정됐지만 아직 ERP 에 반영되지 않은(또는 실패한)
                              건을 배치로 등록. 자동확정(AUTO 등)도 포함.
- 결과는 match_results.erp_sync_status / erp_sync_msg / erp_synced_at 에 기록.

ERP 호출은 로컬 트랜잭션 밖에서 수행 — 로컬 확정은 항상 성공시키고, ERP 실패는
상태 컬럼('failed')로 남겨 재시도 가능하게 한다.
"""
from __future__ import annotations

import json
from typing import Any

from .db import ERP_SYNC_FAILED, ERP_SYNC_OK, STATUS_BUNDLE_AUTO, connect, transaction
from .erp_api import DepositMatchItem, ErpApiError, ErpClient

BATCH_SIZE = 50


def _order_ids_of(row) -> list[int]:
    """match_results 행의 확정 주문 id 목록 (합산이면 candidates_json 의 order_ids)."""
    ids: list[int] = []
    if row["status"] == STATUS_BUNDLE_AUTO and row["candidates_json"]:
        try:
            cands = json.loads(row["candidates_json"])
            if cands and "order_ids" in cands[0]:
                ids = [int(i) for i in cands[0]["order_ids"]]
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            ids = []
    if not ids and row["order_id"]:
        ids = [int(row["order_id"])]
    return ids


def _load_item(conn, deposit_id: int) -> tuple[Any, DepositMatchItem, list[int]] | None:
    row = conn.execute(
        """SELECT m.*, d.dps_ymd, d.dps_num
           FROM match_results m JOIN deposits d ON d.id = m.deposit_id
           WHERE m.deposit_id = ?""",
        (deposit_id,),
    ).fetchone()
    if not row:
        return None
    ids = _order_ids_of(row)
    orders: list[dict[str, Any]] = []
    if ids:
        ph = ",".join(["?"] * len(ids))
        for o in conn.execute(
            f"SELECT id, ord_ymd, ord_num, amt_pay FROM orders WHERE id IN ({ph})", ids
        ).fetchall():
            orders.append({"ord_ymd": o["ord_ymd"], "ord_num": o["ord_num"], "amt_pay": o["amt_pay"]})
    try:
        dps_num = int(str(row["dps_num"]).strip())
    except ValueError:
        raise ValueError(f"입금번호가 숫자가 아님 (ERP 전송 불가): {row['dps_num']!r}")
    return row, DepositMatchItem(dps_ymd=row["dps_ymd"], dps_num=dps_num, orders=orders), ids


def _record(conn, deposit_id: int, ok: bool, msg: str, synced_ids: list[int] | None) -> None:
    conn.execute(
        """UPDATE match_results SET
             erp_sync_status = ?, erp_sync_msg = ?,
             erp_synced_at = datetime('now','localtime'),
             erp_synced_order_ids = ?,
             updated_at = datetime('now','localtime')
           WHERE deposit_id = ?""",
        (ERP_SYNC_OK if ok else ERP_SYNC_FAILED, msg[:500],
         json.dumps(synced_ids) if synced_ids is not None else None, deposit_id),
    )


def _per_item_results(payload: dict[str, Any]) -> dict[tuple[str, int], tuple[bool, str]]:
    out: dict[tuple[str, int], tuple[bool, str]] = {}
    for r in payload.get("data") or []:
        try:
            key = (str(r.get("dps_ymd")), int(r.get("dps_num")))
        except (TypeError, ValueError):
            continue
        out[key] = (bool(r.get("success")), str(r.get("message") or ""))
    return out


def _key_of(item: DepositMatchItem) -> tuple[str, int]:
    return (item.to_payload()["dps_ymd"], int(item.dps_num))


def push_confirm(deposit_id: int, client: ErpClient | None = None) -> dict[str, Any]:
    """단건 확정 → ERP 등록. 반환: {ok, message}"""
    cli = client or ErpClient()
    conn = connect()
    try:
        loaded = _load_item(conn, deposit_id)
    finally:
        conn.close()
    if not loaded:
        return {"ok": False, "message": "매칭 레코드 없음"}
    row, item, ids = loaded
    if not item.orders:
        return {"ok": False, "message": "확정 주문 없음"}

    # 이전에 다른 주문 조합으로 ERP 등록돼 있으면 먼저 취소
    prev_ids: list[int] = []
    if row["erp_sync_status"] == ERP_SYNC_OK and row["erp_synced_order_ids"]:
        try:
            prev_ids = [int(i) for i in json.loads(row["erp_synced_order_ids"])]
        except (json.JSONDecodeError, TypeError, ValueError):
            prev_ids = []
    if prev_ids and set(prev_ids) == set(ids):
        return {"ok": True, "message": "이미 동일 매핑이 ERP 에 등록됨", "skipped": True}

    try:
        if prev_ids:
            cancel = cli.deposit_match("D", [DepositMatchItem(item.dps_ymd, item.dps_num, [])])
            res = _per_item_results(cancel).get(_key_of(item))
            if res and not res[0]:
                raise ErpApiError(f"기존 매핑 취소 실패: {res[1]}")
        payload = cli.deposit_match("C", [item])
    except (ErpApiError, ValueError) as e:
        with transaction() as conn:
            _record(conn, deposit_id, False, str(e), None)
        return {"ok": False, "message": str(e)}

    ok, msg = _per_item_results(payload).get(_key_of(item), (bool(payload.get("success")), payload.get("message", "")))
    with transaction() as conn:
        _record(conn, deposit_id, ok, msg, ids if ok else None)
    return {"ok": ok, "message": msg}


def push_reject(deposit_id: int, client: ErpClient | None = None) -> dict[str, Any]:
    """해제 → ERP 등록취소. ERP 에 등록된 적 없으면 상태만 초기화."""
    cli = client or ErpClient()
    conn = connect()
    try:
        row = conn.execute(
            """SELECT m.erp_sync_status, m.erp_synced_order_ids, d.dps_ymd, d.dps_num
               FROM match_results m JOIN deposits d ON d.id = m.deposit_id
               WHERE m.deposit_id = ?""",
            (deposit_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": False, "message": "매칭 레코드 없음"}
    was_registered = row["erp_sync_status"] == ERP_SYNC_OK and bool(row["erp_synced_order_ids"])
    if not was_registered:
        with transaction() as conn:
            conn.execute(
                """UPDATE match_results SET erp_sync_status = NULL, erp_sync_msg = NULL,
                         erp_synced_at = NULL, erp_synced_order_ids = NULL
                   WHERE deposit_id = ?""",
                (deposit_id,),
            )
        return {"ok": True, "message": "ERP 미등록 건 — 취소 불필요", "skipped": True}

    item = DepositMatchItem(dps_ymd=row["dps_ymd"], dps_num=int(str(row["dps_num"])), orders=[])
    try:
        payload = cli.deposit_match("D", [item])
    except (ErpApiError, ValueError) as e:
        with transaction() as conn:
            _record(conn, deposit_id, False, f"취소 실패: {e}", None)
        return {"ok": False, "message": str(e)}
    ok, msg = _per_item_results(payload).get(_key_of(item), (bool(payload.get("success")), payload.get("message", "")))
    with transaction() as conn:
        if ok:
            conn.execute(
                """UPDATE match_results SET erp_sync_status = NULL, erp_sync_msg = ?,
                         erp_synced_at = datetime('now','localtime'), erp_synced_order_ids = NULL
                   WHERE deposit_id = ?""",
                (f"취소됨: {msg}"[:500], deposit_id),
            )
        else:
            _record(conn, deposit_id, False, f"취소 실패: {msg}", json.loads(row["erp_synced_order_ids"]))
    return {"ok": ok, "message": msg}


def pending_count(ymd_from: str, ymd_to: str) -> dict[str, int]:
    conn = connect()
    try:
        r = conn.execute(
            """SELECT
                 SUM(CASE WHEN m.erp_sync_status IS NULL THEN 1 ELSE 0 END) AS pending,
                 SUM(CASE WHEN m.erp_sync_status = 'failed' THEN 1 ELSE 0 END) AS failed,
                 SUM(CASE WHEN m.erp_sync_status = 'ok' THEN 1 ELSE 0 END) AS synced
               FROM match_results m JOIN deposits d ON d.id = m.deposit_id
               WHERE d.dps_ymd BETWEEN ? AND ? AND m.confirmed = 1""",
            (ymd_from, ymd_to),
        ).fetchone()
    finally:
        conn.close()
    return {"pending": r["pending"] or 0, "failed": r["failed"] or 0, "synced": r["synced"] or 0}


def sync_pending(
    ymd_from: str, ymd_to: str, *, include_failed: bool = True,
    client: ErpClient | None = None,
) -> dict[str, Any]:
    """기간 내 확정 + 미반영/실패 건을 배치 등록. 반환: {sent, ok, failed, errors[]}"""
    cli = client or ErpClient()
    conn = connect()
    try:
        statuses = "m.erp_sync_status IS NULL" + (" OR m.erp_sync_status = 'failed'" if include_failed else "")
        ids = [r["deposit_id"] for r in conn.execute(
            f"""SELECT m.deposit_id FROM match_results m JOIN deposits d ON d.id = m.deposit_id
                WHERE d.dps_ymd BETWEEN ? AND ? AND m.confirmed = 1 AND ({statuses})
                ORDER BY d.dps_ymd, d.dps_num""",
            (ymd_from, ymd_to),
        ).fetchall()]
        items: list[tuple[int, DepositMatchItem, list[int]]] = []
        errors: list[dict[str, Any]] = []
        for did in ids:
            try:
                loaded = _load_item(conn, did)
            except ValueError as e:
                errors.append({"deposit_id": did, "message": str(e)})
                continue
            if not loaded or not loaded[1].orders:
                errors.append({"deposit_id": did, "message": "확정 주문 없음"})
                continue
            items.append((did, loaded[1], loaded[2]))
    finally:
        conn.close()

    n_ok = n_failed = 0
    for i in range(0, len(items), BATCH_SIZE):
        chunk = items[i:i + BATCH_SIZE]
        try:
            payload = cli.deposit_match("C", [it for _, it, _ in chunk])
        except (ErpApiError, ValueError) as e:
            with transaction() as conn:
                for did, _, _ in chunk:
                    _record(conn, did, False, str(e), None)
                    errors.append({"deposit_id": did, "message": str(e)})
            n_failed += len(chunk)
            continue
        results = _per_item_results(payload)
        with transaction() as conn:
            for did, it, oids in chunk:
                ok, msg = results.get(_key_of(it), (False, "응답에 결과 없음"))
                _record(conn, did, ok, msg, oids if ok else None)
                if ok:
                    n_ok += 1
                else:
                    n_failed += 1
                    errors.append({"deposit_id": did, "message": msg})

    # ValueError 로 전송조차 못 한 건도 failed 로 기록
    with transaction() as conn:
        for e in errors:
            if e["deposit_id"] not in {d for d, _, _ in items}:
                _record(conn, e["deposit_id"], False, e["message"], None)
    return {"sent": len(items), "ok": n_ok, "failed": n_failed + (len(ids) - len(items)), "errors": errors[:50]}
