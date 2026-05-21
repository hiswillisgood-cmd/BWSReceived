"""이름 정규화 및 유사도 계산."""
from __future__ import annotations

import re
from typing import Iterable

from rapidfuzz import fuzz
from rapidfuzz.distance import Levenshtein


# 회사 표기 토큰 — 정규화 시 제거 대상
_COMPANY_TOKENS = [
    "(주식회사)", "주식회사", "(주)", "㈜", "주)",
    "(유한회사)", "유한회사", "(유)",
    "(재단법인)", "재단법인", "(사단법인)", "사단법인",
    "(농업회사법인)", "농업회사법인",
    "(농)", "(영)", "(합)", "(합자)", "(합명)",
]

_PAREN_PATTERN = re.compile(r"[\(\[\{].*?[\)\]\}]")
_NON_WORD_PATTERN = re.compile(r"[\s\-_.,/]+")


def normalize_name(value: str | None) -> str:
    """입금자명/거래처명 정규화. 비교/색인용."""
    if not value:
        return ""
    s = str(value).strip()
    for token in _COMPANY_TOKENS:
        s = s.replace(token, "")
    s = _PAREN_PATTERN.sub("", s)
    s = _NON_WORD_PATTERN.sub("", s)
    return s.lower()


def score_pair(a: str, b: str) -> float:
    """0~100 유사도. 정규화된 문자열 비교.

    Fast path: 길이가 너무 다르면 fuzz.token_set_ratio 한 번만(저점수 빠른 반환).
    경계권(token_set_ratio ≥ 50 또는 길이 ≤6)에서만 fuzz.ratio + Levenshtein 까지 계산.
    """
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    if a in b or b in a:
        shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
        coverage = len(shorter) / len(longer) if longer else 0
        return 70.0 + 30.0 * coverage
    # Fast reject — 길이 차이가 너무 크면 ratio 가 70 이상 나올 가능성 없음
    la, lb = len(a), len(b)
    longer_len = la if la > lb else lb
    shorter_len = lb if la > lb else la
    if shorter_len * 2 < longer_len:
        # 짧은 쪽이 긴 쪽의 절반 미만 — 매우 낮은 점수 확실. 단 token_set_ratio 한 번만.
        return float(fuzz.token_set_ratio(a, b))
    # 1차: token_set_ratio (가장 빠르고 단어 순서/추가 토큰 잘 잡음)
    base = fuzz.token_set_ratio(a, b)
    if base >= 95.0:
        return float(base)
    # 경계권 (threshold 70 근처)에서만 정밀 측정
    if base >= 50.0 or longer_len <= 6:
        r = fuzz.ratio(a, b)
        if r > base:
            base = r
        # 한글 짧은 이름 1글자 오타 보정: 김도열↔김도연 같은 케이스 70점 통과시킴.
        if longer_len >= 3 and base < 80.0:
            d = Levenshtein.distance(a, b)
            if d == 1:
                return 80.0
            if d == 2 and longer_len >= 5:
                return max(base, 72.0)
    return float(base)


def best_score(deposit_norm: str, candidates: Iterable[str | None]) -> float:
    """입금자명 vs (입금자명/거래처명/환불계좌명) 3종 후보 중 최고 유사도."""
    return best_score_with_field(deposit_norm, candidates)[0]


def best_score_with_field(
    deposit_norm: str, candidates: Iterable[str | None]
) -> tuple[float, int]:
    """(최고 점수, 그 점수를 만든 후보 인덱스). 동률은 먼저 나온 것."""
    best = 0.0
    best_idx = -1
    for i, cand in enumerate(candidates):
        if not cand:
            continue
        s = score_pair(deposit_norm, cand)
        if s > best:
            best = s
            best_idx = i
    return best, best_idx
