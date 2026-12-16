"""경리나라 견적서 → DB (quotes·quote_items) — 단가 산정 ③ '같은 거래처 6개월 내 견적서 유사품'의 재료.

[원칙] 견적서는 읽기만 한다. 만들기·수정·삭제·복사·인쇄 버튼은 누르지 않는다. 화면 조작은 메뉴(거래처 → 견적서)와
기간 칸(거래명세표 목록과 같은 칸이 있을 때만), 그리고 상세 보기: 품목이 없는 새 견적번호만(한 번에 최대 100건, 1초 간격)
상세 품목은 견적서 보기 팝업(목록 화면 함수 호출 또는 줄 클릭)을 열어 표를 읽고 닫는다 — 저장·수정·삭제·인쇄 버튼은 안 누름.

- 목록 줄: 화면 줄 숨은 JSON(거래명세표와 같은 tr#dataOneRow input#data) + 그동안 받은 XHR 응답 속 줄 목록.
  견적번호는 '20261214-D001' 꼴 값으로 찾고, 나머지 칸은 sheets.yaml quote_list.fields(비면 이름 추정)로.
- 견적일자 6개월(months) 넘은 것은 저장하지 않고 단가에도 안 씀.
- 처음 몇 번은 화면 글자를 logs/web_quote_list_<시각>.txt (+ 응답 logs/quote_list_api_<시각>.json)로 남겨 어디를 읽었는지 확인.
- 구조를 못 알아보면(견적번호 줄 0 · 품목 0) DB 를 바꾸지 않고 멈춤 — 덤프 경로를 출력.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"
MONTHS = 6
ALL_KEY = "*"                         # quote_reads: 전체 목록을 읽은 시각
QUOTE_NO_RE = re.compile(r"^\d{8}-[A-Za-z]{0,3}\d{2,5}$")
REG_RE = re.compile(r"^\d{3}-?\d{2}-?\d{5}$")
DATE_RE = re.compile(r"^(\d{4})[-./]?(\d{2})[-./]?(\d{2})")


# ---------------------------------------------------------------- DB
def ensure_tables(con: sqlite3.Connection) -> None:
    con.execute("CREATE TABLE IF NOT EXISTS quotes(quote_no TEXT PRIMARY KEY, quote_date TEXT, client TEXT,"
                " reg_no TEXT, total INTEGER, read_at TEXT, raw TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS quote_items(quote_no TEXT, seq INTEGER, item TEXT, spec TEXT, qty REAL,"
                " unit_price INTEGER, remark TEXT, PRIMARY KEY(quote_no, seq))")
    con.execute("CREATE TABLE IF NOT EXISTS quote_reads(key TEXT PRIMARY KEY, read_at TEXT)")


def months_ago(d: date, n: int = MONTHS) -> date:
    """d 에서 n달 전 같은 날 (말일 보정: 8/31 - 6달 → 2/28·29)."""
    y, m = divmod(d.year * 12 + d.month - 1 - n, 12)
    m += 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, m, min(d.day, day))
        except ValueError:
            continue
    return date(y, m, 28)


def since_of(today: date | None = None, months: int = MONTHS) -> str:
    return months_ago(today or date.today(), months).isoformat()


# ---------------------------------------------------------------- 파싱
def _s(v) -> str:
    return " ".join(str(v if v is not None else "").split())


def _int(v) -> int | None:
    s = re.sub(r"[^\d.-]", "", str(v if v is not None else ""))
    try:
        return int(round(float(s))) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def _num(v) -> float | None:
    s = re.sub(r"[^\d.-]", "", str(v if v is not None else ""))
    try:
        return float(s) if s not in ("", "-", ".") else None
    except ValueError:
        return None


def _cell_num(v) -> str:
    """숫자 칸 글자 → 첫 숫자 토큰만 ('1 1' → '1', '130,000 원' → '130,000'). 칸 안 여러 값을 이어 붙이지 않음."""
    for tok in _s(v).split(" "):
        if re.search(r"\d", tok):
            return tok
    return ""


def norm_date(v) -> str:
    m = DATE_RE.match(_s(v))
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


def fmt_reg(v) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return f"{d[:3]}-{d[3:5]}-{d[5:]}" if len(d) == 10 else ""


def _pick(raw: dict, key: str | None, pred=None, prefer=(), avoid=()):
    """칸 값: 설정 키가 있으면 그 값. 없으면 이름에 prefer 낱말이 든 키 → 그 밖 키 순서로 pred 맞는 첫 값.
    avoid 낱말이 든 키(공급자 SELR …)는 건너뜀. → (값, 키)."""
    if key:
        return raw.get(key), key
    keys = [k for k in raw if not any(a in k.upper() for a in avoid)]
    keys.sort(key=lambda k: (not any(p in k.upper() for p in prefer),))
    for k in keys:
        v = raw.get(k)
        if v in (None, "") or isinstance(v, (dict, list)):
            continue
        if pred is None or pred(k.upper(), v):
            return v, k
    return None, ""


def quote_no_of(raw: dict, fields: dict | None = None) -> str:
    v, _ = _pick(raw, (fields or {}).get("no"), lambda k, v: bool(QUOTE_NO_RE.match(_s(v))))
    v = _s(v)
    return v if QUOTE_NO_RE.match(v) else ""   # 칸을 고정해도 견적번호 꼴만 (빈 값·다른 응답의 같은 이름 칸 제외)


def quote_of(raw: dict, fields: dict | None = None) -> tuple[dict | None, dict]:
    """목록 줄(dict) → ({quote_no, quote_date, client, reg_no, total}, 쓴 키들). 견적번호 없으면 (None, {})."""
    f = fields or {}
    no = quote_no_of(raw, f)
    if not no:
        return None, {}
    used = {"no": f.get("no") or next((k for k, v in raw.items() if _s(v) == no), "")}
    d, used["date"] = _pick(raw, f.get("date"), lambda k, v: ("DATE" in k or "DT" in k or "일자" in k)
                            and bool(norm_date(v)), prefer=("ESTM", "QUOT", "REGS", "WRT", "ISSU"), avoid=("DTTM",))
    day = norm_date(d) or norm_date(no[:8])
    if not d:
        used["date"] = "(견적번호 앞 8자리)"
    client, used["client"] = _pick(raw, f.get("client"), lambda k, v: k.endswith("NM") and bool(_s(v)),
                                   prefer=("BUYR", "CUST", "TRCO", "CORP", "CMNM", "CLNT"),
                                   avoid=("SELR", "ITEM", "CHRG", "USER", "COLOR", "EMP", "WRTR", "REGR"))
    reg, used["reg_no"] = _pick(raw, f.get("reg_no"), lambda k, v: bool(REG_RE.match(_s(v))),
                                prefer=("BUYR", "CUST", "TRCO", "BSNN", "CORP_NO"), avoid=("SELR",))
    total, used["total"] = _pick(raw, f.get("total"), lambda k, v: ("SUM" in k or "TOT" in k) and _int(v) is not None,
                                 prefer=("SUM_AMT", "TOT_AMT", "TOTL"))
    return {"quote_no": no, "quote_date": day, "client": _s(client), "reg_no": fmt_reg(reg),
            "total": _int(total)}, used


ITEM_KEYS = {   # 품목 칸 이름 추정 (sheets.yaml quote_list.item_fields 가 있으면 그것)
    "item": ("ITEM_NM", "PRDT_NM", "GOODS_NM", "ITEM"),
    "spec": ("STND", "SPEC", "STD", "ITEM_STND", "ITEM_SPEC"),
    "qty": ("QTY", "QNTY", "QUANTITY", "CNT"),
    "unit_price": ("UNIT_PRC", "UNPR", "UPRC", "UNIT_AMT", "PRC"),
    "remark": ("RMRK", "BIGO", "NOTE", "MEMO", "DESC"),
}


def _item_key(raw: dict, name: str, fields: dict | None) -> str:
    if fields and fields.get(name):
        return fields[name]
    up = {k.upper(): k for k in raw}
    for cand in ITEM_KEYS[name]:
        if cand in up:
            return up[cand]
    for cand in ITEM_KEYS[name]:
        for ku, k in up.items():
            if cand in ku and not (name == "item" and ("CNT" in ku or "INFM" in ku)):
                return k
    return ""


def item_of(raw: dict, fields: dict | None = None) -> dict | None:
    """품목 줄 dict → {item, spec, qty, unit_price, remark}. 품목 이름·단가 칸이 없으면 None."""
    ki, kp = _item_key(raw, "item", fields), _item_key(raw, "unit_price", fields)
    if not ki or not kp:
        return None
    item = _s(raw.get(ki))
    if not item:
        return None
    get = (lambda n: raw.get(_item_key(raw, n, fields)) if _item_key(raw, n, fields) else None)
    return {"item": item, "spec": _s(get("spec")), "qty": _num(get("qty")), "unit_price": _int(raw.get(kp)),
            "remark": _s(get("remark"))}


def dict_lists(obj, depth: int = 0):
    """응답 JSON 속 dict 목록들 (깊이 6까지)."""
    if depth > 6:
        return
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            yield obj
        for x in obj:
            yield from dict_lists(x, depth + 1)
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from dict_lists(v, depth + 1)


def bodies_json(responses: list[dict]) -> list:
    """캡처한 응답들 → JSON 으로 읽히는 본문들 (경리나라는 '_JSON_=' 꼴 요청, 응답은 JSON)."""
    out = []
    for r in responses or []:
        body = r.get("body")
        if isinstance(body, (dict, list)):
            out.append(body)
            continue
        try:
            out.append(json.loads(body or ""))
        except (TypeError, ValueError):
            continue
    return out


def parse_list(rows: list[dict], responses: list[dict] | None = None, fields: dict | None = None,
               item_fields: dict | None = None) -> dict:
    """화면 줄 숨은 JSON + 응답 속 줄 목록 → {'quotes': {번호: 견적}, 'items': {번호: [품목…]}, 'keys': 쓴 키, 'raw': {번호: 원본}}.
    같은 번호는 한 번. 응답 속 품목 목록은 견적번호 칸이 있는 줄만 (어느 견적의 품목인지 알 수 있을 때만)."""
    quotes: dict[str, dict] = {}
    raws: dict[str, dict] = {}
    items: dict[str, list[dict]] = {}
    keys: dict = {}
    lists = [rows or []] + [lst for b in bodies_json(responses or []) for lst in dict_lists(b)]
    for lst in lists:
        for raw in lst:
            q, used = quote_of(raw, fields)
            if q is None:
                continue
            no = q["quote_no"]
            if no not in quotes:
                quotes[no], raws[no] = q, raw
                keys = keys or used
            elif not quotes[no]["client"] and q["client"]:
                quotes[no] = q
            it = item_of(raw, item_fields)   # 품목 줄 목록 (견적번호가 줄마다 있는 응답)
            if it is not None and it not in items.setdefault(no, []):
                items[no].append(it)
    return {"quotes": quotes, "items": {k: v for k, v in items.items() if v}, "keys": keys, "raw": raws}


def items_from_detail(body, item_fields: dict | None = None) -> list[dict]:
    """상세(읽기 API) 응답 → 품목 목록 (품목 이름·단가 칸이 있는 첫 dict 목록)."""
    for lst in dict_lists(body):
        got = [it for it in (item_of(r, item_fields) for r in lst) if it is not None]
        if got:
            return got
    return []


# ---------------------------------------------------------------- 상세: HTML 표 · 응답 분석 (quotes capture)
TABLE_HEAD = {   # 표 머리 글자 → 칸 (공백 무시, 앞에서부터 처음 맞는 것)
    "item": ("품목명", "품목", "품명"),
    "spec": ("규격",),
    "qty": ("수량",),
    "unit_price": ("단가",),
    "remark": ("비고", "적요"),
}
SKIP_ROW = re.compile(r"^(합계|소계|총계|계)$")


def _head_map(cells: list[str]) -> dict[str, int]:
    norm = [re.sub(r"\s+", "", c or "") for c in cells]
    out: dict[str, int] = {}
    for name, words in TABLE_HEAD.items():
        for w in words:
            i = next((i for i, c in enumerate(norm) if c == w or (c.startswith(w) and len(c) <= len(w) + 3)), None)
            if i is not None and i not in out.values():
                out[name] = i
                break
    return out


def items_from_table(rows: list[list[str]]) -> list[dict]:
    """표(줄마다 칸 글자) → 품목. 머리 줄에 '품목'·'단가'가 있어야 함. 품목 빈 줄·합계 줄은 건너뜀."""
    for h, cells in enumerate(rows):
        m = _head_map(cells)
        if "item" not in m or "unit_price" not in m:
            continue
        out = []
        for r in rows[h + 1:]:
            get = (lambda n: _s(r[m[n]]) if n in m and m[n] < len(r) else "")
            item = get("item")
            if not item or SKIP_ROW.match(item.replace(" ", "")):
                continue
            if _head_map(r).keys() >= {"item", "unit_price"}:
                break                                  # 다음 표 머리
            out.append({"item": item, "spec": get("spec"), "qty": _num(_cell_num(get("qty"))),
                        "unit_price": _int(_cell_num(get("unit_price"))), "remark": get("remark")})
        if out:
            return out
    return []


def html_tables(html: str) -> list[list[list[str]]]:
    """HTML → 표들 (칸 글자; 입력 칸이면 value · textarea 글자 · 선택된 option). 표 안 표는 따로.
    칸 안의 숨은 요소(style display:none)는 읽지 않음 — 수량 칸 '1<div class=item_qunt style=display:none>1</div>'
    를 '11' 로 붙여 읽던 문제. 칸(td) 자체가 숨어 있으면 빈 칸으로 둠(칸 위치는 유지)."""
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.tables: list[list[list[str]]] = []
            self.stack: list[list[list[str]]] = []
            self.cell: list[str] | None = None
            self.cells_stack: list[list[str] | None] = []
            self.in_ta = self.in_opt_sel = False
            self.hide: list[str] = []          # 칸 안 숨은 요소 태그 쌓기 (비면 보임)

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            hidden = bool(HIDDEN_STYLE.search(a.get("style") or ""))
            if self.cell is not None and tag not in VOID_TAGS and tag not in ("table", "tr", "td", "th"):
                if self.hide or hidden:
                    self.hide.append(tag)
                    return
            elif self.cell is not None and self.hide and tag in VOID_TAGS:
                return
            if tag == "table":
                self.cells_stack.append(self.cell)
                self.cell = None
                self.stack.append([])
            elif tag == "tr" and self.stack:
                self.stack[-1].append([])
            elif tag in ("td", "th") and self.stack:
                if not self.stack[-1]:
                    self.stack[-1].append([])
                self.cell = []
                self.hide = [tag] if hidden else []
            elif tag == "input" and self.cell is not None and (a.get("type") or "text").lower() not in (
                    "hidden", "checkbox", "radio", "button", "submit", "image"):
                self.cell.append(a.get("value") or "")
            elif tag == "textarea" and self.cell is not None:
                self.in_ta = True
            elif tag == "option" and self.cell is not None and "selected" in a:
                self.in_opt_sel = True
            elif tag == "br" and self.cell is not None:
                self.cell.append(" ")

        def handle_endtag(self, tag):
            if self.hide and tag not in ("td", "th", "tr", "table"):
                if self.hide[-1] == tag:
                    self.hide.pop()
                return
            if tag in ("td", "th") and self.cell is not None and self.stack and self.stack[-1]:
                self.stack[-1][-1].append(" ".join("".join(self.cell).split()))
                self.cell = None
                self.hide = []
            elif tag == "textarea":
                self.in_ta = False
            elif tag == "option":
                self.in_opt_sel = False
            elif tag == "table" and self.stack:
                t = [r for r in self.stack.pop() if r]
                if t:
                    self.tables.append(t)
                self.cell = self.cells_stack.pop() if self.cells_stack else None

        def handle_data(self, data):
            if self.cell is not None and not self.hide:
                self.cell.append(data)

    p = P()
    try:
        p.feed(html or "")
        p.close()
    except Exception:  # noqa: BLE001
        pass
    return p.tables


HIDDEN_STYLE = re.compile(r"display\s*:\s*none", re.I)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def items_from_html(html: str) -> list[dict]:
    for t in html_tables(html):
        got = items_from_table(t)
        if got:
            return got
    return []


def items_from_text(text: str, item_fields: dict | None = None) -> list[dict]:
    """상세 응답 본문 → 품목: JSON 이면 dict 목록에서, 아니면 HTML 표에서."""
    try:
        return items_from_detail(json.loads(text), item_fields)
    except (TypeError, ValueError):
        return items_from_html(text or "")


def api_name(url: str) -> str:
    """'https://ai.serp.co.kr/xxxx_r001.jct?a=1' → 'xxxx_r001.jct' · '…/tcmc/jsp/trgm_srch_etc.jsp?t=1' →
    'tcmc/jsp/trgm_srch_etc.jsp' (호스트 뒤 경로 — 요청은 '/'+이 값으로 보냄)."""
    from urllib.parse import urlsplit
    u = (url or "").split("?", 1)[0]
    return (urlsplit(u).path if "://" in u else u).lstrip("/")


PAGE_VALUE = "@page"        # detail_query 값: 이 이름의 값을 목록 화면(입력 칸·전역 변수)에서 가져옴
LONG_FORM_VALUE = 200       # 폼 값이 이보다 길면(세션·설정 덩어리) 적지 않고 PAGE_VALUE 로


def post_query(post: str | None) -> dict:
    """'_JSON_=%257B…' (두 번 인코딩) → dict. 일반 폼(a=1&b=2)이면 이름 → 값 (긴 값은 PAGE_VALUE — 세션 덩어리를
    설정·화면에 옮겨 적지 않음). 둘 다 아니면 {}."""
    from urllib.parse import parse_qsl, unquote
    s = post or ""
    if not s.startswith("_JSON_="):
        if "=" not in s:
            return {}
        return {k: (PAGE_VALUE if len(v) > LONG_FORM_VALUE else v) for k, v in parse_qsl(s, keep_blank_values=True)}
    v = s[len("_JSON_="):]
    for _ in range(3):
        try:
            got = json.loads(v)
            return got if isinstance(got, dict) else {}
        except ValueError:
            v = unquote(v)
    return {}


def query_template(query: dict, list_rows: list[dict]) -> tuple[dict, dict | None]:
    """상세 요청 값 중 목록 줄 숨은 값과 같은 것을 '{KEY}' 로 → (detail_query, 맞춘 목록 줄). 가장 많이 맞는 줄 기준.
    고유한 값(번호·순번)만 맞춤 — 빈 값·짧은 값(1~2자)은 고정값 그대로."""
    best, best_row, best_n = dict(query), None, 0
    for row in list_rows or []:
        vals = {}
        for k, v in row.items():
            sv = _s(v)
            if len(sv) >= 3 and not isinstance(v, (dict, list)):
                vals.setdefault(sv, k)
        tmpl, n = {}, 0
        for k, v in query.items():
            sv = _s(v)
            if isinstance(v, str) and len(sv) >= 3 and sv != PAGE_VALUE and sv in vals:
                key = k if _s(row.get(k)) == sv else vals[sv]
                tmpl[k], n = "{" + key + "}", n + 1
            else:
                tmpl[k] = v
        if n > best_n:
            best, best_row, best_n = tmpl, row, n
    return best, best_row


STACK_FN = re.compile(r"at (?:new |async )?([A-Za-z_$][\w$.]*) \(")
CALL_FN = re.compile(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(")
NOT_OPENER = {"open", "submit", "note", "dispatch", "handle", "add", "trigger", "each", "ready", "fire", "fireWith",
              "setTimeout", "function", "if", "for", "while", "switch", "return", "catch", "jQuery", "$", "eval",
              "parseInt", "parseFloat", "String", "Number", "JSON", "encodeURIComponent", "decodeURIComponent",
              "alert", "confirm", "preventDefault", "stopPropagation", "find", "attr", "val", "data", "closest",
              "parent", "parents", "text", "html", "on", "off", "click"}


def opener_candidates(scripts: dict | None, calls: list[dict] | None) -> list[dict]:
    """견적서 줄을 눌렀을 때 보기 팝업을 여는 목록 화면 함수 후보 → [{fn, from, note}] (앞일수록 유력).
    calls = window.open·form.submit 호출 스택(capture 가 사람이 누를 때 기록), scripts = 전역 함수 이름·줄 클릭 처리기.
    전역 함수 이름을 읽었으면 그 안에 있는 이름만 (함수로 부를 수 있는 것)."""
    scripts = scripts or {}
    funcs = set(scripts.get("functions") or [])
    out: list[dict] = []
    seen: set[str] = set()

    def add(name: str, frm: str, note: str) -> None:
        name = name[len("window."):] if name.startswith("window.") else name
        if "." in name or name in seen or name in NOT_OPENER or (funcs and name not in funcs):
            return
        seen.add(name)
        out.append({"fn": name, "from": frm, "note": note[:160]})

    for c in calls or []:
        what = f"{c.get('kind', '')} {c.get('url') or c.get('action') or ''}".strip()
        for ln in str(c.get("stack") or "").splitlines()[1:]:
            m = STACK_FN.search(ln)
            if m:
                add(m.group(1), "stack", what)
    for h in scripts.get("handlers") or []:
        where = f"{h.get('tag', '')}.{(h.get('cls') or '').replace(' ', '.')} '{h.get('text', '')}'"
        srcs = [("onclick", h.get("onclick") or "")] + [(f"jq {j.get('type')} on {j.get('on')} {j.get('selector') or ''}".strip(),
                                                         j.get("src") or "") for j in h.get("jq") or []]
        for frm, src in srcs:
            for m in CALL_FN.finditer(src):
                add(m.group(1), frm, where)
    return out


def quotes_with_items(con: sqlite3.Connection) -> set[str]:
    """품목이 이미 있는 견적번호 (quotes sync 가 상세를 다시 읽지 않음)."""
    ensure_tables(con)
    return {r[0] for r in con.execute("SELECT DISTINCT quote_no FROM quote_items")}


STATIC_EXT = re.compile(r"\.(js|css|png|jpe?g|gif|svg|ico|woff2?|ttf|eot|map)(\?|$)", re.I)


def analyze_capture(responses: list[dict], list_rows: list[dict] | None = None, dom_tables=None,
                    marker: str = "5개인 경우", item_fields: dict | None = None) -> dict:
    """quotes capture 결과 → 상세가 어디서 오는지.
    kind: 'api'(JSON 응답) · 'html_api'(HTML 조각 응답) · 'screen'(응답엔 없고 화면 표에만) · 'none'.
    → {kind, api, query, detail_query, items, has_marker, candidates:[{api, kind, n, has_marker}], note}"""
    cands = []
    rows = list(list_rows or [])
    for b in bodies_json(responses):                 # 목록 응답 줄 (요청 값 → {KEY} 맞춤용)
        for lst in dict_lists(b):
            rows += [r for r in lst if quote_no_of(r)]
    for r in responses or []:
        body = r.get("body")
        if not isinstance(body, str) or not body or STATIC_EXT.search(r.get("url") or ""):
            continue
        try:
            obj = json.loads(body)
            its, kind = items_from_detail(obj, item_fields), "api"
            text = json.dumps(obj, ensure_ascii=False)          # \uXXXX 로 온 한글도 표식 찾기
        except ValueError:
            its, kind, text = items_from_html(body), "html_api", body
        if its:
            cands.append({"api": api_name(r.get("url")), "kind": kind, "n": len(its), "items": its,
                          "has_marker": bool(marker) and marker in text, "query": post_query(r.get("post"))})
    cands.sort(key=lambda c: (not c["has_marker"], c["kind"] != "api", -c["n"]))
    brief = [{k: c[k] for k in ("api", "kind", "n", "has_marker")} for c in cands]
    if cands:
        c = cands[0]
        tmpl, row = query_template(c["query"], rows)
        note = "" if c["has_marker"] else f"응답에 '{marker}' 글자 없음 — 다른 견적서를 열었는지 확인"
        if c["query"] and row is None:
            note = (note + " · " if note else "") + "요청 값이 목록 줄 값과 안 맞음 — detail_query 직접 확인"
        return {"kind": c["kind"], "api": c["api"], "query": c["query"], "detail_query": tmpl,
                "matched_row": (quote_no_of(row) if row else ""), "items": c["items"],
                "has_marker": c["has_marker"], "candidates": brief, "note": note}
    for t in dom_tables or []:
        its = items_from_table(t)
        if its:
            hit = bool(marker) and any(marker in (i["remark"] + i["item"] + i["spec"]) for i in its)
            return {"kind": "screen", "api": "", "query": {}, "detail_query": {}, "matched_row": "", "items": its,
                    "has_marker": hit, "candidates": brief,
                    "note": "응답엔 품목이 없고 팝업 화면 표에만 있음 — 화면 글자 파싱으로 읽어야 함"}
    return {"kind": "none", "api": "", "query": {}, "detail_query": {}, "matched_row": "", "items": [],
            "has_marker": False, "candidates": brief,
            "note": "응답·화면 표 어디에서도 품목(품목·단가 머리) 못 찾음 — 팝업이 열린 채 Enter 를 눌렀는지 확인"}


# ---------------------------------------------------------------- 거래처
def client_names(con: sqlite3.Connection, name: str, reg_no: str = "") -> set[str]:
    """정식명 + client_name_aliases(옛 이름) + 같은 사업자번호의 clients 이름 → compact_name 키 집합."""
    from watcher import compact_name
    names = {name or ""}
    try:
        if reg_no:
            names |= {r for (r,) in con.execute("SELECT name FROM clients WHERE reg_no=?", (reg_no,))}
            names |= {r for (r,) in con.execute("SELECT alias FROM client_name_aliases WHERE reg_no=?", (reg_no,))}
        names |= {r for (r,) in con.execute("SELECT alias FROM client_name_aliases WHERE new_name=?", (name,))}
    except sqlite3.OperationalError:
        pass
    return {k for k in (compact_name(n)[0] for n in names if n) if k}


def same_client(q: dict, reg_no: str, keys: set[str]) -> bool:
    """견적의 거래처가 이 거래처인지: 둘 다 사업자번호가 있으면 번호로만 (동명 다른 회사 제외), 아니면 이름 키."""
    from watcher import compact_name
    qreg = fmt_reg(q.get("reg_no"))
    if reg_no and qreg:
        return qreg == fmt_reg(reg_no)
    return compact_name(q.get("client") or "")[0] in keys


def resolve_reg(con: sqlite3.Connection, client: str) -> str:
    """이름 → 사업자번호 (clients 정식명·별칭이 한 번호로만 풀릴 때)."""
    from watcher import compact_name
    key = compact_name(client or "")[0]
    if not key:
        return ""
    regs = set()
    try:
        for n, r in con.execute("SELECT name, reg_no FROM clients WHERE reg_no IS NOT NULL AND reg_no<>''"):
            if compact_name(n)[0] == key:
                regs.add(r)
        for a, r in con.execute("SELECT alias, reg_no FROM client_name_aliases"):
            if compact_name(a)[0] == key:
                regs.add(r)
    except sqlite3.OperationalError:
        return ""
    return next(iter(regs)) if len(regs) == 1 else ""


# ---------------------------------------------------------------- 저장
def merge(con: sqlite3.Connection, parsed: dict, details: dict[str, list[dict]] | None = None,
          months: int = MONTHS, today: date | None = None, client: str | None = None,
          complete: bool = False, now: str | None = None) -> dict:
    """읽은 견적 → quotes·quote_items. 6개월 넘은 견적은 넣지 않음. client 가 있으면 그 거래처 견적만.
    complete(목록을 기간 전체로 다 읽음)면 기간 안·같은 범위인데 이번에 안 보인 옛 견적은 지움(경리나라에서 지운 것).
    품목: details(상세 API) > 목록 응답 속 품목. 품목을 못 읽은 견적은 견적 줄만 (기존 품목은 그대로).
    → {'seen', 'saved', 'old', 'other_client', 'items', 'no_items', 'removed'}."""
    ensure_tables(con)
    today = today or date.today()
    since = since_of(today, months)
    now = now or datetime.now().isoformat(timespec="seconds")
    st = {"seen": 0, "saved": 0, "old": 0, "other_client": 0, "items": 0, "no_items": 0, "removed": 0}
    reg = resolve_reg(con, client) if client else ""
    keys = client_names(con, client, reg) if client else set()
    kept: set[str] = set()
    for no, q in parsed["quotes"].items():
        st["seen"] += 1
        if not q["quote_date"] or q["quote_date"] < since:
            st["old"] += 1
            continue
        if client and not same_client(q, reg, keys):
            st["other_client"] += 1
            continue
        if not q["reg_no"]:
            q = dict(q, reg_no=resolve_reg(con, q["client"]))
        kept.add(no)
        con.execute("INSERT INTO quotes(quote_no, quote_date, client, reg_no, total, read_at, raw) VALUES(?,?,?,?,?,?,?)"
                    " ON CONFLICT(quote_no) DO UPDATE SET quote_date=excluded.quote_date, client=excluded.client,"
                    " reg_no=excluded.reg_no, total=excluded.total, read_at=excluded.read_at, raw=excluded.raw",
                    (no, q["quote_date"], q["client"], q["reg_no"], q["total"], now,
                     json.dumps(parsed.get("raw", {}).get(no) or {}, ensure_ascii=False)[:4000]))
        st["saved"] += 1
        its = (details or {}).get(no) or parsed["items"].get(no) or []
        if not its:
            st["no_items"] += 1
            continue
        con.execute("DELETE FROM quote_items WHERE quote_no=?", (no,))
        for i, it in enumerate(its, 1):
            con.execute("INSERT INTO quote_items(quote_no, seq, item, spec, qty, unit_price, remark) VALUES(?,?,?,?,?,?,?)",
                        (no, i, it["item"], it["spec"], it["qty"], it["unit_price"], it["remark"]))
            st["items"] += 1
    if complete:
        for (no, qd, qc, qr) in con.execute("SELECT quote_no, quote_date, client, reg_no FROM quotes").fetchall():
            if no in kept or (qd or "") < since:
                continue
            if client and not same_client({"client": qc, "reg_no": qr}, reg, keys):
                continue
            con.execute("DELETE FROM quote_items WHERE quote_no=?", (no,))
            con.execute("DELETE FROM quotes WHERE quote_no=?", (no,))
            st["removed"] += 1
    # 6개월 지난 견적은 지움 (단가에 안 씀)
    for (no,) in con.execute("SELECT quote_no FROM quotes WHERE quote_date < ?", (since,)).fetchall():
        con.execute("DELETE FROM quote_items WHERE quote_no=?", (no,))
        con.execute("DELETE FROM quotes WHERE quote_no=?", (no,))
    mark_read(con, [reg or client] if client else [ALL_KEY], now)
    con.commit()
    return st


def mark_read(con: sqlite3.Connection, keys, now: str | None = None) -> None:
    ensure_tables(con)
    now = now or datetime.now().isoformat(timespec="seconds")
    for k in keys:
        if k:
            con.execute("INSERT INTO quote_reads(key, read_at) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET"
                        " read_at=excluded.read_at", (k, now))


def read_today(con: sqlite3.Connection, client: str = "", reg_no: str = "", today: date | None = None) -> bool:
    """그 거래처 견적 캐시를 오늘 읽었나 (전체 목록을 오늘 읽었거나, 그 거래처만 오늘 읽음)."""
    day = (today or date.today()).isoformat()
    try:
        for k in (ALL_KEY, reg_no, client):
            if not k:
                continue
            got = con.execute("SELECT read_at FROM quote_reads WHERE key=?", (k,)).fetchone()
            if got and str(got[0]).startswith(day):
                return True
    except sqlite3.OperationalError:
        return False
    return False


def read_age(con: sqlite3.Connection, client: str = "", reg_no: str = "", now: datetime | None = None) -> float | None:
    """그 거래처 견적 캐시를 읽은 지 몇 초 (전체 목록·그 사업자번호·그 이름 중 가장 최근). 읽은 적 없으면 None."""
    now = now or datetime.now()
    best = None
    try:
        for k in (ALL_KEY, reg_no, client):
            if not k:
                continue
            got = con.execute("SELECT read_at FROM quote_reads WHERE key=?", (k,)).fetchone()
            if not got or not got[0]:
                continue
            try:
                age = (now - datetime.fromisoformat(str(got[0]))).total_seconds()
            except ValueError:
                continue
            best = age if best is None else min(best, age)
    except sqlite3.OperationalError:
        return None
    return best


def summary_line(st: dict, dry_run: bool = False) -> str:
    return ((("(dry-run, DB 안 바꿈) " if dry_run else "") +
             f"견적서 {st['seen']}건 읽음: 저장 {st['saved']}건 (품목 {st['items']}줄, 품목 못 읽음 {st['no_items']}건), "
             f"6개월 넘음 {st['old']}·다른 거래처 {st['other_client']}·지움 {st['removed']}"))


# ---------------------------------------------------------------- 조회 (quotes find)
def find_items(con: sqlite3.Connection, client: str, query: str = "", today: date | None = None,
               months: int = MONTHS) -> list[dict]:
    """그 거래처(정식명·별칭·사업자번호)의 6개월 내 견적 품목 (최근 견적 먼저). query 가 있으면 품목·규격·비고에 포함된 줄만."""
    ensure_tables(con)
    since = since_of(today, months)
    reg = fmt_reg(client) or resolve_reg(con, client)
    keys = client_names(con, client, reg)
    q = re.sub(r"\s+", "", query or "").lower()
    out = []
    for no, qd, qc, qr, seq, item, spec, qty, up, rm in con.execute(
            "SELECT q.quote_no, q.quote_date, q.client, q.reg_no, i.seq, i.item, i.spec, i.qty, i.unit_price, i.remark"
            " FROM quotes q JOIN quote_items i ON i.quote_no=q.quote_no WHERE q.quote_date >= ?"
            " ORDER BY q.quote_date DESC, q.quote_no DESC, i.seq", (since,)):
        if not same_client({"client": qc, "reg_no": qr}, reg, keys):
            continue
        if q and q not in re.sub(r"\s+", "", f"{item} {spec} {rm}").lower():
            continue
        out.append({"quote_no": no, "quote_date": qd, "client": qc, "reg_no": qr, "seq": seq, "item": item or "",
                    "spec": spec or "", "qty": qty, "unit_price": up, "remark": rm or ""})
    return out


def format_items(rows: list[dict]) -> list[str]:
    if not rows:
        return []
    out = [f"{'견적일자':<10}  {'견적번호':<14} {'품목':<24} {'규격':<22} {'수량':>5} {'단가':>11}  비고"]
    for r in rows:
        qty = "" if r["qty"] is None else f"{r['qty']:g}"
        up = "" if r["unit_price"] is None else f"{r['unit_price']:,}"
        out.append(f"{r['quote_date']:<10}  {r['quote_no']:<14} {r['item'][:24]:<24} {r['spec'][:22]:<22} {qty:>5}"
                   f" {up:>11}  {r['remark']}")
    return out


# ---------------------------------------------------------------- 에이전트 자동 실행
INTERVAL_SEC = 30 * 60
CACHE_MAX_AGE_SEC = 2 * 60 * 60   # 거래처 견적 캐시가 이보다 오래되면 (동일품 이력 없는 행을 만났을 때) 그 거래처만 다시 읽음


def _default_runner(clients: list[str] | None) -> tuple[int, list[str]]:
    import contextlib
    import io

    from gyeongri import cli
    buf = io.StringIO()
    rc = 0
    with contextlib.redirect_stdout(buf):
        for c in (clients or [None]):
            rc = max(rc, cli.cmd_quotes_sync(months=MONTHS, client=c, dry_run=False))
    return rc, [ln for ln in buf.getvalue().splitlines() if ln.strip()]


def _default_lock():
    from gyeongri.lock import GyeongriLock
    return GyeongriLock("agent quotes sync")


class QuoteSync:
    """견적서 sync 자동 실행 (에이전트 바퀴 끝, agent.py _run_loop).
    - 하루 1회 전체: 오늘 전체 목록을 아직 안 읽었으면 (재시작 뒤 첫 바퀴 = 매일 06:00 재시작 뒤).
    - 거래처만: pricer 가 '동일품 이력 없음 + 그 거래처 캐시가 2시간 넘음'으로 want()를 부르면 이번 바퀴 끝에 그 거래처만.
      그 행은 이번 바퀴 견적을 미룬다(want()가 True) — 다음 바퀴에 새 캐시로 ③, 그래도 없으면 ④.
    - 전체 빈도 30분에 1회 (unreg_sync 처럼). 경리나라 잠금은 try_acquire — 바쁘면 다음 바퀴. 같은 거래처는 2시간에 한 번만 시도
      (읽기 실패로 캐시가 안 새로워져도 30분마다 다시 열지 않게).
    - enabled=False(sheets.yaml gyeongri.quote_list.auto)면 아무것도 안 함 — want() 는 늘 False (③는 있는 캐시로만).
    어떤 예외도 밖으로 안 냄."""

    def __init__(self, con: sqlite3.Connection | None = None, enabled: bool = True, runner=None, lock_factory=None,
                 clock=time.monotonic, interval: float = INTERVAL_SEC, headless=None, today=date.today,
                 now=datetime.now, max_age: float = CACHE_MAX_AGE_SEC):
        self.con = con
        self.enabled = enabled
        self.runner = runner or _default_runner
        self.lock_factory = lock_factory or _default_lock
        self.clock = clock
        self.interval = interval
        self.headless = headless
        self.today = today
        self.now = now
        self.max_age = max_age
        self.last_run: float | None = None
        self.pending: dict[str, str] = {}      # 이번 바퀴 끝에 읽을 거래처 (키 → 이름)
        self.tried: dict[str, float] = {}      # 거래처 키 → 마지막 시도 clock() (max_age 에 한 번)
        self._busy_logged = False
        self.full_tried: date | None = None    # 하루 1회 전체를 시도한 날 (실패해도 그날은 다시 안 함 — 매 30분 크롬 방지)

    def _due(self) -> bool:
        return self.last_run is None or self.clock() - self.last_run >= self.interval

    def _is_headless(self) -> bool:
        if self.headless is not None:
            return bool(self.headless)
        from gyeongri.web import headless_session
        return headless_session()

    def want(self, client: str, reg_no: str = "") -> bool:
        """pricer: 이 거래처 견적을 다시 읽어 볼까 → True 면 그 행 견적을 이번 바퀴 미룸."""
        if not self.enabled or not client or self.con is None:
            return False
        key = reg_no or client
        last = self.tried.get(key)
        if last is not None and self.clock() - last < self.max_age:
            return False
        age = read_age(self.con, client, reg_no, self.now())
        if age is not None and age < self.max_age:
            return False
        if key in self.pending:
            return True
        if not self._due() or self._is_headless():
            return False
        self.pending[key] = client
        return True

    def daily_due(self) -> bool:
        return (self.enabled and self.con is not None and self.full_tried != self.today()
                and not read_today(self.con, today=self.today()))

    def maybe_run(self) -> str:
        """→ 'off' / 'none' / 'wait' / 'headless' / 'busy' / 'ok' / 'fail'."""
        try:
            return self._maybe_run()
        except Exception as e:  # noqa: BLE001
            self.last_run = self.clock()
            self.pending.clear()
            logger.warning("견적서 sync 예외 — 30분 뒤 다시: {}: {}", type(e).__name__, e)
            return "fail"

    def _maybe_run(self) -> str:
        if not self.enabled:
            return "off"
        full = self.daily_due()
        if not full and not self.pending:
            return "none"
        if not self._due():
            return "wait"
        day = self.today()
        if self._is_headless():
            self.last_run = self.clock()
            for k in self.pending:
                self.tried[k] = self.clock()
            self.pending.clear()
            return "headless"
        lk = self.lock_factory()
        if not lk.try_acquire():
            if not self._busy_logged:
                logger.info("견적서 sync: 경리나라 사용 중 — 다음 바퀴에 다시")
                self._busy_logged = True
            return "busy"
        self._busy_logged = False
        targets = None if full else list(self.pending.values())
        if full:
            self.full_tried = day
        for k in self.pending:
            self.tried[k] = self.clock()
        self.pending.clear()
        try:
            logger.info("견적서 sync ({})", "하루 1회 전체" if targets is None else "거래처 " + ", ".join(targets))
            try:
                import hangwatch
                hangwatch.progress("견적서 sync")
            except Exception:  # noqa: BLE001
                pass
            rc, lines = self.runner(targets)
        finally:
            lk.release()
            self.last_run = self.clock()
        for ln in lines:
            logger.info("견적서 sync: {}", ln)
        if rc:
            logger.warning("견적서 sync 실패(종료 코드 {})", rc)
            return "fail"
        return "ok"
