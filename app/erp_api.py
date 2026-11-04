"""ERP(레드프린팅 통합 API) 무통장 입금 연동 클라이언트.

명세: BWSDev/BWSAPIs/docs/dpst/
  - POST /api/dpst/bankdeposit   무통장 입금내역 조회   (v1.0)
  - POST /api/dpst/bankdorder    무통장 주문내역 조회   (v1.4, amt_logs 포함)
  - POST /api/dpst/deposit-match 입금-주문 매핑 등록/취소 (v1.1, 배치)

인증은 X-Api-Key 헤더. 키·서버주소는 환경변수 또는 프로젝트 루트 .env 에서 읽는다.
표준 라이브러리(urllib)만 사용 — 추가 의존성 없음.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ROOT_DIR

ERP_PROD_URL = "https://integration-api.redprinting.net"
ERP_DEV_URL = "https://dev-integration-api.redprinting.net"

_ENV_LOADED = False


def load_dotenv(path: Path | None = None) -> None:
    """프로젝트 루트 .env 를 os.environ 에 적재 (기존 환경변수 우선, 1회만)."""
    global _ENV_LOADED
    if _ENV_LOADED and path is None:
        return
    env_path = path or (ROOT_DIR / ".env")
    _ENV_LOADED = True
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")


@dataclass
class ErpSettings:
    base_url: str
    api_key: str
    app_name: str = "BWSReceived"
    timeout: float = 30.0
    push_enabled: bool = False          # 확정/해제 시 ERP 매핑 API 자동 전송 여부
    verify_ssl: bool = True

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    @property
    def env_label(self) -> str:
        if self.base_url.rstrip("/") == ERP_PROD_URL:
            return "운영"
        if self.base_url.rstrip("/") == ERP_DEV_URL:
            return "개발"
        return "사용자지정"

    def public_dict(self) -> dict[str, Any]:
        """키 값은 절대 노출하지 않는 상태 요약."""
        return {
            "base_url": self.base_url,
            "env_label": self.env_label,
            "api_key_set": bool(self.api_key),
            "app_name": self.app_name,
            "push_enabled": self.push_enabled,
            "configured": self.configured,
        }


def get_settings() -> ErpSettings:
    load_dotenv()
    return ErpSettings(
        base_url=(os.getenv("ERP_API_BASE_URL") or ERP_DEV_URL).rstrip("/"),
        api_key=os.getenv("ERP_API_KEY", "").strip(),
        app_name=os.getenv("ERP_APP_NAME", "BWSReceived").strip() or "BWSReceived",
        timeout=float(os.getenv("ERP_API_TIMEOUT", "30") or 30),
        push_enabled=_env_bool("ERP_PUSH_ENABLED", False),
        verify_ssl=_env_bool("ERP_VERIFY_SSL", True),
    )


class ErpApiError(RuntimeError):
    """ERP API 호출 실패 (네트워크/인증/명세상 success=false)."""

    def __init__(self, message: str, status: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


# ── 날짜 변환: 로컬 DB 는 ISO(YYYY-MM-DD), ERP 는 YYYYMMDD ────────────────
def to_erp_ymd(value: str) -> str:
    s = (value or "").strip().replace("-", "").replace("/", "").replace(".", "")
    if len(s) != 8 or not s.isdigit():
        raise ValueError(f"날짜 형식 오류 (YYYYMMDD 또는 YYYY-MM-DD 필요): {value!r}")
    return s


def from_erp_ymd(value: Any) -> str:
    s = str(value or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    s = s.replace("-", "").replace("/", "").replace(".", "")
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


@dataclass
class DepositMatchItem:
    dps_ymd: str                      # YYYY-MM-DD 또는 YYYYMMDD 모두 허용
    dps_num: int
    orders: list[dict[str, Any]] = field(default_factory=list)  # {ord_ymd, ord_num, amt_pay}

    def to_payload(self) -> dict[str, Any]:
        return {
            "dps_ymd": to_erp_ymd(self.dps_ymd),
            "dps_num": int(self.dps_num),
            "orders": [
                {
                    "ord_ymd": to_erp_ymd(str(o["ord_ymd"])),
                    "ord_num": str(o["ord_num"]),
                    "amt_pay": int(o.get("amt_pay") or 0),
                }
                for o in self.orders
            ],
        }


class ErpClient:
    def __init__(self, settings: ErpSettings | None = None):
        self.settings = settings or get_settings()

    # ── 저수준 호출 ────────────────────────────────────────────────
    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        s = self.settings
        if not s.configured:
            raise ErpApiError(
                "ERP API 설정 없음 — .env 에 ERP_API_KEY (및 ERP_API_BASE_URL) 를 지정하세요"
            )
        url = f"{s.base_url}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Api-Key": s.api_key,
                "X-App-Name": s.app_name,
            },
        )
        ctx = None
        if not s.verify_ssl:
            import ssl
            ctx = ssl._create_unverified_context()  # noqa: SLF001 - 사내 테스트 서버 전용
        try:
            with urllib.request.urlopen(req, timeout=s.timeout, context=ctx) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            if e.code == 401:
                raise ErpApiError("ERP API 인증 실패 (401) — X-Api-Key 확인", status=401) from e
            text = raw.decode("utf-8", "replace")[:300]
            raise ErpApiError(f"ERP API HTTP {e.code}: {text}", status=e.code) from e
        except urllib.error.URLError as e:
            raise ErpApiError(f"ERP API 연결 실패: {e.reason}") from e
        except TimeoutError as e:
            raise ErpApiError(f"ERP API 응답 시간 초과 ({s.timeout:.0f}s)") from e

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ErpApiError(f"ERP API 응답 JSON 파싱 실패 (HTTP {status})", status=status) from e
        if not isinstance(payload, dict):
            raise ErpApiError("ERP API 응답 형식 오류 (객체 아님)", status=status, payload=payload)
        return payload

    def _call(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """success=false 면 예외. 성공 시 전체 응답 반환."""
        payload = self._post(path, body)
        if not payload.get("success"):
            raise ErpApiError(payload.get("message") or "ERP API 처리 실패", payload=payload)
        return payload

    # ── 조회 ────────────────────────────────────────────────────────
    def fetch_deposits(
        self, date_fr: str, date_to: str, *,
        prc_yn: str | None = None, acc_num: str | None = None,
    ) -> list[dict[str, Any]]:
        body: dict[str, Any] = {"date_fr": to_erp_ymd(date_fr), "date_to": to_erp_ymd(date_to)}
        if prc_yn:
            body["prc_yn"] = prc_yn
        if acc_num:
            body["acc_num"] = acc_num
        payload = self._call("/api/dpst/bankdeposit", body)
        return list(payload.get("data") or [])

    def fetch_orders(self, date_fr: str, date_to: str) -> list[dict[str, Any]]:
        body = {"date_fr": to_erp_ymd(date_fr), "date_to": to_erp_ymd(date_to)}
        payload = self._call("/api/dpst/bankdorder", body)
        data = payload.get("data")
        # 명세 1.x 는 배열이지만, 테스트 시나리오 표에 'orders' 키 언급이 있어 양쪽 허용
        if isinstance(data, dict):
            data = data.get("orders") or []
        return list(data or [])

    # ── 매핑 등록/취소 ──────────────────────────────────────────────
    def deposit_match(
        self, row_state: str, items: list[DepositMatchItem]
    ) -> dict[str, Any]:
        """row_state: 'C' 등록 / 'D' 취소. 건별 결과는 응답 data 배열.

        전체 success=false 라도 건별 성공/실패가 섞일 수 있으므로 예외를 던지지 않고
        응답 전체를 반환한다 (공통 필수값 오류처럼 data=null 인 경우만 예외).
        """
        if row_state not in ("C", "D"):
            raise ValueError("row_state 는 'C' 또는 'D'")
        if not items:
            raise ValueError("deposits 1건 이상 필요")
        if row_state == "C" and any(not i.orders for i in items):
            raise ValueError("등록(C) 시 각 입금건에 orders 1건 이상 필요")
        body = {"row_state": row_state, "deposits": [i.to_payload() for i in items]}
        payload = self._post("/api/dpst/deposit-match", body)
        if payload.get("data") is None and not payload.get("success"):
            raise ErpApiError(payload.get("message") or "ERP 매핑 요청 거부", payload=payload)
        return payload

    def ping(self) -> dict[str, Any]:
        """연결/인증 확인용 — 하루치 입금내역 조회 (오늘)."""
        import datetime as dt
        today = dt.date.today().strftime("%Y%m%d")
        payload = self._call("/api/dpst/bankdeposit", {"date_fr": today, "date_to": today})
        return {"ok": True, "message": payload.get("message", ""), "rows": len(payload.get("data") or [])}
