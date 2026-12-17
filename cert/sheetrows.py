"""현황표 대조용: 당월 탭 미출고 행의 (거래처, 품명, 규격). 시트는 읽기만."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

MIN_SIMILAR = 0.75     # 규격(·품명) 닮음이 이 이상이어야 같은 물건으로 봄
TIE = 0.02             # 1·2등 차이가 이보다 작고 규격이 다르면 못 고름


@dataclass(frozen=True)
class SheetItem:
    row_id: str
    client: str
    item: str
    spec: str
    msg: str = ""      # 임가공 D열 글 (품명이 적히기도 함)


def _key(text) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    s = re.sub("[φϕ⌀ø∅]", "", s)
    return re.sub(r"[^0-9a-z가-힣.+\-]", "", s)


def numbers(text) -> tuple:
    """글 속 숫자들 (+0.0 = 0, 45.430 = 45.43) — 규격 숫자가 같은지 비교용."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    return tuple(float(n) for n in re.findall(r"\d+(?:\.\d+)?", s))


def similar(a, b) -> float:
    a, b = _key(a), _key(b)
    return SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0.0


def row_items(scfg: dict, row: list, client: str) -> list[SheetItem]:
    """시트 한 행 → 품목들 (임가공 '+' 다품목은 품목마다). 출고완료 행이면 빈 목록."""
    cols = scfg["columns"]

    def get(name):
        i = cols.get(name)
        return str(row[i - 1]).strip() if i and i <= len(row) and row[i - 1] is not None else ""
    if get("shipped").upper() == "TRUE" or not client:
        return []
    rid = get("row_id")
    if scfg.get("kind") == "pipe":
        spec = " / ".join(p for p in (get("size"), f"{get('length')}L" if get("length") else "") if p)
        return [SheetItem(rid, client, "호닝파이프", spec)] if spec else []
    from issuer.excel_upload import job_items
    from item_text import split_y
    parts = job_items(get)
    names = split_y(get("item_text")) if get("item_text") else []
    out = []
    for i, p in enumerate(parts):
        name = names[i] if len(names) == len(parts) else (names[0] if len(names) == 1 else "")
        spec = p.spec or p.plain
        if spec or name:
            out.append(SheetItem(rid, client, name, spec, get("main_msg")))
    return out


def from_snapshots(cfg: dict, snapshots: dict, names: list | None = None) -> list[SheetItem]:
    """에이전트 바퀴의 스냅샷에서 (시트 다시 안 읽음). names 를 주면 탭에 있는 거래처 정식명을 모두 담음 (출고완료 행도)."""
    out = []
    for key, snap in (snapshots or {}).items():
        scfg = (cfg.get("sheets") or {}).get(key)
        if not scfg or snap.get("quote"):
            continue
        for r in snap.get("rows") or []:
            client = r.get("client_resolved") or ""
            if names is not None and client and client not in names:
                names.append(client)
            out += row_items(scfg, r["row"], client)
    return out


def from_sheets(cfg: dict, master, open_book=None, names: list | None = None) -> list[SheetItem]:
    """CLI(cert read)용: 당월 탭을 한 번 읽음 (읽기 전용). names 는 from_snapshots 와 같음."""
    import watcher

    if open_book is None:
        gc = watcher.sheets_client(cfg["common"]["credentials_file"])
        open_book = gc.open_by_key
    out = []
    for scfg in (cfg.get("sheets") or {}).values():
        pick = watcher.pick_active_tab(open_book(scfg["spreadsheet_id"]).worksheets(),
                                       cfg["common"]["month_tab_pattern"], scfg.get("ignore_tabs") or [])
        if pick.error or pick.ws is None:
            continue
        client = ""
        cols = scfg["columns"]
        for row in pick.ws.get_all_values()[scfg["data_start_row"] - 1:]:
            row = list(row) + [""] * (max(cols.values()) - len(row))
            if row[cols["date"] - 1].strip():      # 묶음 첫 행 — 이어지는 줄은 위 거래처
                res = master.resolve_full(row[cols["client"] - 1])
                client = res.name or ""
                if names is not None and client and client not in names:
                    names.append(client)
            out += row_items(scfg, row, client)
    return out


def best(items: list[SheetItem], client: str, item: str, spec: str) -> tuple[SheetItem | None, float]:
    """그 거래처의 닮은 행 하나 (없거나 못 고르면 None)."""
    scored = []
    for s in items:
        if s.client != client or not s.spec or not spec:
            continue
        score = similar(spec, s.spec)
        if numbers(spec) and numbers(spec) == numbers(s.spec):
            score = max(score, 0.95)
        if item and s.item:
            score = 0.85 * score + 0.15 * similar(item, s.item)
        scored.append((score, s))
    scored.sort(key=lambda x: -x[0])
    if not scored or scored[0][0] < MIN_SIMILAR:
        return None, scored[0][0] if scored else 0.0
    top = scored[0]
    if any(top[0] - sc < TIE and _key(s.spec) != _key(top[1].spec) for sc, s in scored[1:]):
        return None, top[0]
    return top[1], top[0]
