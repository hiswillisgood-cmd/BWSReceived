# BWS 무통장 입금 매칭

은행 입금내역과 무통장 주문내역을 자동/반자동으로 매칭하는 사내 도구.
데이터는 **ERP 통합 API** 또는 **엑셀** 중 어느 쪽에서든 적재할 수 있다.

## 빠른 시작

```powershell
# 1) 의존성 설치 (한 번)
pip install -r requirements.txt

# 2) ERP 연동 설정 (한 번) — .env.example 을 복사해 ERP_API_KEY 입력
copy .env.example .env

# 3) 데이터 적재 — 둘 중 하나
python -m app.importer --erp                            # ERP API, 오늘 기준 최근 한 달
python -m app.importer --erp 2026-05-01 2026-05-31      # ERP API, 입금일 범위 지정
python -m app.importer                                  # 엑셀 (docs\은행입금처리 기초데이터.xlsx)

# 4) 서버 실행
python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

브라우저에서 `http://127.0.0.1:8765` 열기.

## ERP 연동

명세: `BWSDev/BWSAPIs/docs/dpst/` (레드프린팅 통합 API, `X-Api-Key` 인증)

| 용도 | ERP API | 앱 측 |
|---|---|---|
| 입금내역 가져오기 | `POST /api/dpst/bankdeposit` | 대시보드 [ERP 가져오기] / `POST /api/erp/import` |
| 미입금 주문 가져오기 | `POST /api/dpst/bankdorder` | 위와 동시에 (입금 기간 시작 90일 전부터 조회) |
| 확정 결과 ERP 등록/취소 | `POST /api/dpst/deposit-match` | 대시보드 [ERP 반영] / 확정·해제 시 즉시(옵션) |

`.env` 항목

| 키 | 설명 |
|---|---|
| `ERP_API_BASE_URL` | 개발 `https://dev-integration-api.redprinting.net` (기본) / 운영 `https://integration-api.redprinting.net` |
| `ERP_API_KEY` | 발급받은 키 (필수) |
| `ERP_APP_NAME` | ERP 로그용 호출자 식별명 (기본 `BWSReceived`) |
| `ERP_PUSH_ENABLED` | `true` 면 검토 화면에서 확정/해제할 때 ERP에 즉시 반영. `false`(기본)면 [ERP 반영] 버튼으로 일괄 전송 |

적재 정책
- 입금: ERP가 정본. 단 로컬에서 담당자가 확정한 건(`mnu_prc_yn='Y'`)의 처리여부는 재적재해도 유지.
- 주문: ERP 응답은 "미입금 주문" 목록. 조회 기간 안의 로컬 미처리 주문이 응답에서 사라지면 ERP에서 처리/취소된 것으로 보고 매칭 풀에서 제외(`enable_dsp_yn='N'`).
- 주문의 접수금액/배송비 변동 이력(`amt_logs`)은 저장되어 검토 화면에 "금액변경 N" 배지로 표시.
- ERP 반영 상태는 `match_results.erp_sync_status`(`ok`/`failed`/미반영)에 기록되고 검토 화면에 배지로 표시. 실패 건은 [ERP 반영]으로 재시도.

테스트: `python -m unittest tests.test_erp_flow -v` (모의 ERP 서버 `tests/mock_erp.py` 사용)

## 화면

- **대시보드 `/`** — 입금일자 범위 선택(기본: 오늘 기준 최근 한 달), 통계 카드, [매칭 실행] / [엑셀 재임포트] / ERP 연동 패널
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
| GET  | `/api/erp/status` | `ymd_from`, `ymd_to` — ERP 설정 요약(키 값 제외) + 기간 내 반영 현황 |
| POST | `/api/erp/ping` | ERP 연결/인증 확인 |
| POST | `/api/erp/import` | `ymd_from`, `ymd_to` — ERP에서 입금·주문 적재 |
| POST | `/api/erp/sync` | `ymd_from`, `ymd_to`, `include_failed` — 확정 건 ERP 일괄 등록 |
