# BWS 무통장 입금 매칭

은행 입금내역과 무통장 주문내역을 자동/반자동으로 매칭하는 사내 도구.

## 빠른 시작

```powershell
# 1) 의존성 설치 (한 번)
pip install -r requirements.txt

# 2) 엑셀 → SQLite 적재 (docs\은행입금처리 기초데이터.xlsx)
python -m app.importer

# 3) 서버 실행
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

브라우저에서 `http://127.0.0.1:8765` 열기.

## 화면

- **대시보드 `/`** — 입금일자 범위 선택, 통계 카드, [매칭 실행] / [엑셀 재임포트]
- **매칭 검토 `/review`** — 탭별 보기
  - **자동 확정** : `AUTO`, `PARTIAL_AUTO`, `AMT_ONLY` (이미 확정된 건, 해제 가능)
  - **검토 필요** : `AMT_ONLY_PENDING`, `NAME_ONLY`, `DUP` (담당자 확정/거부)
  - **미매칭** : `UNMATCHED` (Top-3 유사 후보 추천, 직접 검색 가능)
  - **전체**

## 매칭 분류 규칙

| 상태 | 조건 | 처리 |
|---|---|---|
| `AUTO` | 입금자명·금액 완전 일치 + 후보 1건 | 즉시 자동 확정 |
| `PARTIAL_AUTO` | 부분 이름 일치(≥70%) + 동일 금액 후보 단일 | 즉시 자동 확정 |
| `AMT_ONLY` | 이름 불일치 + 금액 일치 + 단일 후보 | 자동 확정, 사유 "입금자 확인 표기" |
| `AMT_ONLY_PENDING` | 이름 불일치 + 동일 금액 후보 다수 | 보류 → 담당자 선택 |
| `NAME_ONLY` | 이름 일치 + 금액 불일치 | 매칭하되 금액차 강조 → 담당자 재확인 |
| `DUP` | 이름·금액 모두 일치 + 후보 다수 | 동명이인 가능성 → 담당자 선택 |
| `UNMATCHED` | 후보 없음 | 유사도 기반 Top-3 추천, 직접 검색 |

**이름 비교 대상**: 주문의 `입금자명(CASH_DPST_NM)`, `거래처명(CUST_NM)`, `환불계좌명(RFD_ACC_NM)` 중 최고 점수.

**정규화**: `(주)`, `주식회사`, 괄호 안 내용, 공백·하이픈 제거 후 비교.

**날짜 윈도우**: 입금일 기준 과거 90일 ~ 미래 30일 사이 주문만 후보.

## 폴더 구조

```
app/
  config.py        설정 (DB 경로, 임계값 등)
  db.py            SQLite 스키마 + 연결
  similarity.py    이름 정규화 + 유사도 (rapidfuzz)
  importer.py      엑셀 → SQLite 적재
  matcher.py       매칭 엔진 (분류 / 확정 / 거부 / 통계)
  main.py          FastAPI 라우트
  templates/       Jinja2 템플릿 (base / dashboard / review)
  static/          app.css, app.js
bws.db             SQLite (런타임 생성)
docs/              원본 가이드 + 엑셀
```

## API 요약

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/api/run-match` | `ymd_from`, `ymd_to`, `reset` — 기간 매칭 실행 |
| POST | `/api/import` | 엑셀 재적재 (upsert) |
| POST | `/api/confirm` | `deposit_id`, `order_id` — 매칭 확정 |
| POST | `/api/reject` | `deposit_id` — 매칭 해제 |
| GET  | `/api/search-orders` | `q`, `limit` — 미매칭 주문 검색 |
