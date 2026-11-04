from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = ROOT_DIR / "bws.db"
XLSX_PATH = ROOT_DIR / "docs" / "은행입금처리 기초데이터.xlsx"
DEPOSIT_SHEET = "은행입금내역"
ORDER_SHEET = "무통장 주문내역"

DATE_WINDOW_DAYS = 30

# 화면 기본 조회 기간 / ERP 가져오기 기본 범위: 오늘 기준 최근 N일 (오늘 포함)
DEFAULT_RANGE_DAYS = 30
SIMILARITY_TOP_K = 3
PARTIAL_MATCH_THRESHOLD = 70
SIMILARITY_RECOMMEND_THRESHOLD = 40

# NAME_ONLY 금액차 가드: max/min 비율이 이 값을 넘으면 NAME_ONLY 후보에서 제외
# (예: 입금 36,000,000 vs 주문 385,000 같은 비현실적 매칭 차단).
# 합리적 부분입금/추가입금은 통과시키되, 자릿수가 다른 매칭만 차단.
NAME_ONLY_AMT_RATIO_GUARD = 3.0

# AMT_ONLY_PENDING/DUP 후보 저장 상한 — 너무 많은 후보(최대 149건 관측)는 UI를 마비시킴.
CANDIDATE_STORE_LIMIT = 15

# DUP 자동 확정: 같은 거래처(cust_nm)의 같은 입금자명/금액 미처리 주문 여러 건이면
# 가장 오래된 ord_ymd 의 주문을 자동 확정. 거래처가 섞이면 그대로 보류.
DUP_AUTO_FIFO = False

# UNMATCHED 추천 후보 금액차 가드 (원). 입금-주문 금액 차이가 이 값을 초과하면
# 추천에서 제외 — 장비 판매대금, 월 정산, 별도 견적 등 주문과 무관한 입금에
# 엉뚱한 후보 강제 노출 방지.
UNMATCHED_SUGGEST_AMT_DIFF_MAX = 100_000

# 월말 정산 거래처 — 매칭 풀에서 제외하고 집계만 보여줄 거래처들.
# 사용자(서형환) 확정 리스트. 각 항목은 {거래처명 정규화 키, 노출용 라벨, 비고}.
# 매칭 시 cust_nm/cash_dpst_nm/rfd_acc_nm 의 normalize_name() 결과가 keys 중 하나에
# 매칭(완전 또는 substring) 되면 월말정산 거래처로 식별.
# 월말정산/별도정산 거래처. 각 항목의 `exclude` 플래그:
#   True  → 매칭 풀에서 완전 제외 (개별 결제 없음 가정)
#   False → 매칭 풀에 그대로 두고 정보 라벨만 (개별 결제 가능 — 사용자 정책)
# 2026-05-21: 모든 거래처가 담당자 개별 주문 가능성 있으므로 일괄 exclude=False.
SETTLE_MONTHLY_CUSTOMERS: list[dict] = [
    # ── 모두 매칭 풀 유지 + 라벨만 ──
    {"label": "비즈하우스",          "aliases": ["비즈하우스", "bizhows"],           "exclude": False,  "note": "전 품목 월말정산"},
    {"label": "마플",                "aliases": ["마플", "마플코퍼", "marpple"],    "exclude": False,  "note": "전 품목 월말정산 (입금자: 주식회사마플코퍼)"},
    {"label": "범아인쇄",            "aliases": ["범아인쇄", "범아"],               "exclude": False,  "note": "각대봉투 품목만 월말정산 — 그 외는 일반 매칭 (DB에 품목 구분 부재)"},
    {"label": "컨티뉴",              "aliases": ["컨티뉴"],                         "exclude": False,  "note": "전 품목 월말정산 (담당자 결과에서 138건 묶음 확인)"},
    {"label": "주식회사 틸스",       "aliases": ["틸스", "위피엔피"],               "exclude": False,  "note": "전 품목 월말정산 (구.위피엔피)"},
    {"label": "주식회사 당근마켓",   "aliases": ["당근마켓", "당근페이", "당근페"], "exclude": False,  "note": "전 품목 월말정산 (입금자: 당근마켓 / 주식회사 당근페이)"},
    {"label": "당근서비스",          "aliases": ["당근서비스", "당근서"],          "exclude": False,  "note": "전 품목 월말정산 (입금자: 주식회사 당근서비스)"},
    {"label": "제제미미",            "aliases": ["제제미미"],                       "exclude": False,  "note": "전 품목 월말정산"},
    {"label": "주식회사 테이스트브로", "aliases": ["테이스트브로"],                  "exclude": False,  "note": "전 품목 월말정산"},
    {"label": "주식회사지랩스",      "aliases": ["지랩스"],                         "exclude": False,  "note": "전 품목 월말정산"},
    {"label": "아이스크림몰",        "aliases": ["아이스크림몰", "아이스크림미디"], "exclude": False,  "note": "전 품목 월말정산 (입금자: 아이스크림미디)"},
    {"label": "(주)미리디",          "aliases": ["미리디"],                         "exclude": False,  "note": "전 품목 월말정산"},
    {"label": "테크빌교육",          "aliases": ["테크빌"],                         "exclude": False,  "note": "월 결제 (입금자: 테크빌교육주식회)"},
    {"label": "쿠팡",                "aliases": ["쿠팡", "쿠팡페이"],               "exclude": False,  "note": "오픈마켓 채널 결제 — 별도 정산"},
    {"label": "지마켓",              "aliases": ["지마켓"],                         "exclude": False,  "note": "오픈마켓 채널 결제 — 별도 정산 (월 정산 아님)"},

    # ── 오픈마켓/플랫폼 정산 ──
    {"label": "11번가",              "aliases": ["11번가", "11ST", "11st"],         "exclude": False, "note": "오픈마켓 정산"},
    {"label": "(주)우아한형제들",    "aliases": ["우아한형제들"],                    "exclude": False, "note": "월 정산 (배달의민족)"},
    {"label": "(주)여기어때컴퍼니",  "aliases": ["여기어때"],                        "exclude": False, "note": "월 정산"},
    {"label": "(주)텐바이텐",        "aliases": ["텐바이텐"],                        "exclude": False, "note": "월 정산"},
    # ── 명시적으로 혼재 ──
    {"label": "두성종이",            "aliases": ["두성종이", "두성"],               "exclude": False, "note": "월 결제 + 개별 결제 혼재"},
    {"label": "(주)더스윙",          "aliases": ["더스윙"],                         "exclude": False, "note": "월 결제 + 개별 결제 혼재"},
]

# ──────────────────────────────────────────────────────────────
# 카드사 수수료 재입금 패턴 — 입금자명이 매칭되면 audit ⑤에서 가림.
# 카드사가 가맹점 정산 시 수수료 오차 발생 후 재입금하는 케이스.
# 일반 매칭 대상이 아니므로 ⑤ "둘 다 모름"에서 노이즈 제거.
# ──────────────────────────────────────────────────────────────
import re
CARD_REFUND_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^\s*삼성\s*\d+"), "삼성카드 수수료 재입금 (입금자: '삼성' + 가맹점번호)"),
    (re.compile(r"^\s*롯데\s*\d+"), "롯데카드 수수료 재입금 (입금자: '롯데' + 가맹점번호)"),
]


# ──────────────────────────────────────────────────────────────
# 기타 ⑤ "둘 다 모름" 탭에서 가릴 정기/오랜 거래처.
# 월말정산은 아니지만 개별 영업 건이라 자동 매칭 대상이 아님.
# 매칭 풀에는 영향 없음 (audit ⑤ 화면 노이즈 제거 전용).
# ──────────────────────────────────────────────────────────────
KNOWN_OTHER_VENDORS: list[dict] = [
    {"label": "(주)오레팜", "aliases": ["오레팜"], "note": "오랜 거래처 — 개별 영업 건, 자동 매칭 대상 아님"},
]
