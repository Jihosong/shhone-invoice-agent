"""수신 손글씨 → 거래처 정식명. 거의 그대로 쓴 이름(0.92) → 단골 목록(config/cert_clients.yaml) → 당월 탭 → 전체 clients 차례로 대조,
맞으면 멈춤. 제외 목록(exclude)의 거래처는 어느 단계에서도, AI 후보에도 안 나옴.

닮음은 한글 자모 단위 편집 거리 (킨↔윈 은 자모 둘 차이). 공백·㈜·(주)·영문 괄호는 무시.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path

import yaml
from loguru import logger

CLIENTS_YAML = Path(__file__).resolve().parent.parent / "config" / "cert_clients.yaml"
SAME_OK, REGULAR_OK, MONTH_OK, ALL_OK = 0.92, 0.75, 0.80, 0.90
MARGIN = 0.10                              # 전체 목록은 2등과 이만큼 벌어져야 채택
SAME, REGULAR, MONTH, ALL = "이름 일치", "단골 목록", "당월 탭", "전체 거래처"
_ENG_PAREN = re.compile(r"\(([a-z0-9.&\- ]*[a-z][a-z0-9.&\- ]*)\)")       # 정규화 키(소문자)에서
_CHO, _JUNG = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ", "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_JONG = " ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ"


@dataclass
class ClientHit:
    name: str
    sure: bool
    how: str = ""          # 확인할 이유 (sure 면 '')
    line: str = ""         # 고른 단계·점수 (예 '단골 목록 0.83 → (주)킨텍코리아')


def load_master(con: sqlite3.Connection):
    import watcher
    return watcher.load_client_master(con, rules=watcher.load_client_rules(watcher.ALIASES_YAML))


def official(master, name: str) -> str:
    """전용 양식의 인쇄된 거래처명 → 정식명 (현황표 행 찾기용)."""
    if master is None:
        return name
    return master.resolve_full(name).name or name


def lists(path: Path | None = None) -> tuple[list[str], list[str]]:
    """(단골, 제외) 이름들. 못 읽으면 경고만 (나머지 단계로 대조)."""
    try:
        data = yaml.safe_load(Path(path or CLIENTS_YAML).read_text(encoding="utf-8")) or {}
        return tuple([str(n).strip() for n in data.get(k) or [] if str(n or "").strip()] for k in ("regulars", "exclude"))
    except (OSError, yaml.YAMLError, AttributeError, TypeError) as e:
        logger.warning("성적서 단골·제외 거래처 목록 못 읽음 ({}) — 당월 탭·전체 목록으로만 대조", type(e).__name__)
        return [], []


# ---------------------------------------------------------------- 닮음
@lru_cache(maxsize=20000)
def jamo(s: str) -> str:
    """한글 음절 → 초성·중성·종성 (받침 없으면 둘). 다른 글자는 그대로."""
    out = []
    for ch in s:
        n = ord(ch) - 0xAC00
        if 0 <= n < 11172:
            out.append(_CHO[n // 588] + _JUNG[n % 588 // 28] + _JONG[n % 28].strip())
        else:
            out.append(ch)
    return "".join(out)


def similar(a: str, b: str) -> float:
    """1 − 자모 편집 거리 / 긴 쪽 자모 수."""
    a, b = jamo(a), jamo(b)
    if not a or not b:
        return 0.0
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (x != y))
    return 1 - row[-1] / max(len(a), len(b))


# ---------------------------------------------------------------- 고르기
class Picker:
    """한 파일에 쓰는 후보들. names 는 AI 에 보낼 목록, match() 는 읽은 뒤 대조."""

    def __init__(self, master=None, month=(), regular: list[str] | None = None,
                 exclude: list[str] | None = None):
        import watcher
        self.master = master
        self.norm = master.norm if master is not None else watcher.NameNormalizer()
        self.label: dict[str, str] = {}                   # AI 에 보낸 이름 → 정식명
        self.regular: list[tuple[str, list[str]]] = []    # (정식명, 비교 키들)
        conf = lists() if regular is None or exclude is None else ([], [])
        self._out = {k for n in (conf[1] if exclude is None else exclude) for k in (*self.keys(n), *self.keys(official(master, n)))}
        for n in conf[0] if regular is None else regular:
            if self.excluded(n):
                continue
            name = self._link(n)
            self.label[n] = name
            self.regular.append((name, self.keys(n, alias=True)))
        known = {name for name, _ in self.regular}
        self.month = [(n, self.keys(n)) for n in dict.fromkeys(month) if n and not self.excluded(n)]
        self.label.update((n, n) for n, _ in self.month if n not in known)

    @property
    def names(self) -> list[str]:
        """단골 먼저, 그다음 당월 탭 (같은 거래처는 한 번)."""
        return list(self.label)

    def keys(self, text: str, alias: bool = False) -> list[str]:
        """비교 키. alias 면 괄호 안 영문도 따로 하나."""
        full = self.norm.key(text)[0]
        key = _ENG_PAREN.sub("", full)
        return [k for k in (key or full.strip("()"), *(_ENG_PAREN.findall(full) if alias else ())) if k]

    def excluded(self, name: str) -> bool:
        return not self._out.isdisjoint(self.keys(name))

    def _link(self, name: str) -> str:
        if self.master is None:
            return name
        import watcher
        res = self.master.resolve_full(name)
        if res.name and not res.hold and not res.manual and not _ENG_PAREN.sub("", self.norm.key(res.note)[0]):
            return res.name
        watcher.warn_once(f"cert_clients.yaml 단골 '{name}': 거래처 목록(clients)에서 정식명을 못 찾음 → 적힌 이름 그대로 씀")
        return name

    @cached_property
    def everyone(self) -> list[tuple[str, list[str]]]:
        """거래처 목록 전체 + 별칭. 표기만 다른 같은 이름은 하나로."""
        m, out = self.master, {}
        if m is None:
            return []
        for recs in m.by_key.values():
            name = recs[0].name
            out.setdefault(self.norm.key(name)[0], (name, []))[1].extend(self.keys(name))
        for key, (kind, target) in m.alias.items():
            name = m.by_reg[target].name if kind == "reg" else target
            out.setdefault(self.norm.key(name)[0], (name, []))[1].append(_ENG_PAREN.sub("", key) or key)
        return [(name, keys) for name, keys in out.values() if not self.excluded(name)]

    @staticmethod
    def _rank(pool, key: str, pick: str) -> list[tuple[float, str]]:
        """(점수, 이름) 높은 차례. 동점이면 AI 가 고른 후보 먼저."""
        scored = [(max(similar(key, k) for k in keys), name) for name, keys in pool if keys]
        return sorted(scored, key=lambda s: (-s[0], s[1] != pick))

    def match(self, text: str, pick: str = "") -> ClientHit:
        """읽은 글자(+ AI 가 고른 후보) → 거래처. 거의 그대로 쓴 이름이면 단골보다 먼저 그 이름."""
        text = (text or "").strip()
        if not text:
            return ClientHit("", False, "수신 빈칸")
        key, pick = (self.keys(text) or [""])[0], self.label.get(pick.strip(), "")
        if same := [r for r in self._rank([*self.everyone, *self.month], key, pick) if r[0] >= SAME_OK]:
            score, name = same[0]
            tie = next((n for s, n in same if s == score and self.keys(n) != self.keys(name)), "")
            return self._take(SAME, score, name, text, pick, "" if pick == name else tie)
        best: tuple[float, str, str] | None = None
        for stage, pool, need in ((REGULAR, self.regular, REGULAR_OK), (MONTH, self.month, MONTH_OK)):
            if top := self._rank(pool, key, pick)[:1]:
                score, name = top[0]
                if score >= need:
                    return self._take(stage, score, name, text, pick)
                if best is None or score > best[0]:
                    best = (score, name, stage)
        why = f"손글씨 '{text}' 와 맞는 거래처 없음"
        if top := self._rank(self.everyone, key, pick):
            score, name = top[0]
            rival = next((r for r in top[1:] if self.keys(r[1]) != self.keys(name)), (0.0, ""))
            if score >= ALL_OK:
                if score - rival[0] >= MARGIN - 1e-9:
                    return self._take(ALL, score, name, text, pick)
                why = f"비슷한 거래처 '{rival[1]}' 도 있음"
            if best is None or score > best[0]:
                best = (score, name, ALL)
        if best is None:
            return ClientHit(text, False, "거래처 목록 없음")
        score, name, stage = best
        ai = f" (AI 후보 {pick})" if pick and pick != name else ""
        return ClientHit(name, False, why, f"못 정함 · 가장 가까운 이름 {stage} {score:.2f} → {name}{ai}")

    def _take(self, stage: str, score: float, name: str, text: str, pick: str, rival: str = "") -> ClientHit:
        name, why = self._among_same_name(name, text)
        if not why and rival:
            why = f"비슷한 거래처 '{rival}' 도 있음"
        if not why and pick and pick != name:
            why = f"AI 는 '{pick}' 로 봄"
        return ClientHit(name, not why, why, f"{stage} {score:.2f} → {name}")

    def _among_same_name(self, name: str, text: str) -> tuple[str, str]:
        """같은 이름으로 등록된 거래처가 여럿일 때 → (고른 이름, 확인할 이유).
        client_aliases.yaml 동명 규칙(기본 쪽)·별칭·영문 괄호까지 쓴 이름이면 그대로, 아니면 가장 최근에 거래한 쪽 + [확인]."""
        m = self.master
        if m is None:
            return name, ""
        full, plain = self.norm.key(text)[0], self.norm.key(name)[0]
        if plain in m.homonym:                            # 표시((주)·(개인))를 썼으면 그쪽, 없으면 기본 쪽
            return m.resolve_full(text if full == plain else plain).name or name, ""
        if full in m.alias or (_ENG_PAREN.search(full) and full in m.by_key):
            res = m.resolve_full(text)
            return res.name or name, "같은 이름 거래처 여럿" if res.hold else ""
        recs = self._same_key.get((self.keys(name) or [""])[0], [])
        if len({r.reg_no or r.name for r in recs}) < 2:
            return name, ""
        last = max(recs, key=lambda r: (str(r.last_date or ""), r.weight))
        return last.name, f"같은 이름 거래처 {len(recs)}곳 — 최근 거래 쪽"

    @cached_property
    def _same_key(self) -> dict[str, list]:
        out: dict[str, list] = {}
        for recs in self.master.by_key.values():
            for r in recs:
                if not self.excluded(r.name):
                    out.setdefault((self.keys(r.name) or [""])[0], []).append(r)
        return out
