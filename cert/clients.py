"""수신 손글씨 → 거래처 정식명 (clients 이름·별칭과 비교, 공백·㈜ 무시)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from difflib import SequenceMatcher

SURE = 0.9        # 이 이상 닮고 다른 거래처와 MARGIN 넘게 벌어지면 확신
MARGIN = 0.1
MAYBE = 0.6       # 이 이상이면 가장 닮은 이름을 쓰되 [수신 확인], 아래면 손글씨 그대로 + [수신 확인]


@dataclass
class ClientHit:
    name: str
    sure: bool
    how: str = ""


def load_master(con: sqlite3.Connection):
    import watcher
    return watcher.load_client_master(con, rules=watcher.load_client_rules(watcher.ALIASES_YAML))


def match(master, text: str) -> ClientHit:
    text = (text or "").strip()
    if not text or master is None:
        return ClientHit(text, False, "수신 빈칸" if not text else "거래처 목록 없음")
    res = master.resolve_full(text)
    if res.name and not res.note and not res.manual:
        return ClientHit(res.name, res.hold is None, "" if res.hold is None else "같은 이름 거래처 여럿")
    key, _ = master.norm.key(text)
    scores: dict[str, float] = {}

    def add(k, name):
        r = SequenceMatcher(None, key, k, autojunk=False).ratio()
        scores[name] = max(r, scores.get(name, 0.0))
    for k, recs in master.by_key.items():
        add(k, recs[0].name)
    for k, (kind, target) in master.alias.items():
        add(k, master.by_reg[target].name if kind == "reg" else target)
    top = sorted(scores.items(), key=lambda kv: -kv[1])[:2]
    if not top or top[0][1] < MAYBE:
        return ClientHit(text, False, "거래처 목록에 없음")
    second = top[1][1] if len(top) > 1 else 0.0
    sure = top[0][1] >= SURE and top[0][1] - second >= MARGIN
    return ClientHit(top[0][0], sure, "" if sure else f"'{text}' 와 비슷한 이름")


def official(master, name: str) -> str:
    """전용 양식의 인쇄된 거래처명 → 정식명 (현황표 행 찾기용)."""
    if master is None:
        return name
    return master.resolve_full(name).name or name
