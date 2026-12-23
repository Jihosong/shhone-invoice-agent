"""기본 양식(A·AC·AM·ACM) 품명: 또렷하면 쓴 그대로, 흐리면 흔한 낱말 → 그 거래처 당월 미출고 품명 차례로 맞춤, 안 되면 빈칸.

중요한 항목이 아니라 [확인] 을 붙이지 않음.
"""
from __future__ import annotations

import re
import unicodedata

from cert.clients import similar

WORDS = ("실린더라이너", "라이너", "실린더", "밸브", "PISTON", "피스톤", "PIPE", "파이프", "슬리브", "부싱", "하우징", "블록", "튜브",
         "바디", "로드")
OK = 0.70
HINT_MAX, HINT_LEN = 60, 30          # AI 에 보낼 당월 품명 수·길이 (D열에는 긴 작업 메모도 있음)


def _key(text: str) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", unicodedata.normalize("NFKC", text or "").lower())


def sheet_names(items, client: str | None = None) -> list[str]:
    """당월 탭 미출고 행의 D열 글과 명세표 품목명 (client 를 주면 그 거래처만). 숫자뿐인 메모는 뺌."""
    out = [" ".join(n.split()) for s in items if client is None or s.client == client for n in (s.msg, s.item)]
    return [n for n in dict.fromkeys(out) if len(re.findall(r"[A-Za-z가-힣]", n)) >= 2]


def hints(items) -> list[str]:
    """AI 에 힌트로 줄 품명: 흔한 낱말 + 당월 품명."""
    return list(dict.fromkeys((*WORDS, *[n for n in sheet_names(items) if len(n) <= HINT_LEN][:HINT_MAX])))


def choose(raw: str, clear: bool, items, client: str) -> tuple[str, str]:
    """읽은 글자 → (품명, 검토 그림에 쓸 한 줄)."""
    if clear or not raw:
        return raw, ""
    key = _key(raw)
    for where, names in (("후보 낱말", WORDS), ("당월 품명", sheet_names(items, client))):
        score, name = max(((similar(key, _key(n)), n) for n in names), key=lambda s: s[0], default=(0.0, ""))
        if score >= OK:
            return name, f"{where} {score:.2f} → {name} (읽은 글자 '{raw}')"
    return "", f"흐려서 빈칸 (읽은 글자 '{raw}')"
