"""스캔 파일 → 보고서(Report) 목록. 폴더·DB 는 건드리지 않음 (watch·cli 가 함).

쪽마다 정렬·양식 판별·칸 읽기 → 같은 양식·같은 공차/힌트끼리 묶기 → 현황표 대조 → 값 정규화·범위 검사.
"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
from loguru import logger

from cert import CertError, align, clients, forms, itemname, products, sheetrows, values
from cert.vision import CONF_OK, INK_MIN, Cell

HEAD_INHERIT = ("client", "insp_y", "insp_m", "insp_d", "item", "spec", "qty", "note")
UNUSED = ("in_y", "in_m", "in_d")          # 옛 버전 종이에만 있는 입고일자 — 안 읽음 (2026-12-17)


@dataclass
class Page:
    """읽은 한 쪽. text/conf/crop/ink 는 칸ID 별."""
    no: int
    kind: str
    layout: dict
    text: dict[str, str] = field(default_factory=dict)
    conf: dict[str, float] = field(default_factory=dict)
    ink: dict[str, float] = field(default_factory=dict)
    crop: dict[str, np.ndarray] = field(default_factory=dict)
    pick: str = ""                                     # AI 가 후보 목록에서 고른 수신
    inherited: set[str] = field(default_factory=set)   # 앞 장 값을 물려받은 칸
    note: str = ""                                     # QR 과 종이가 달랐던 사정
    filled: set[str] = field(default_factory=set)      # 빈 칸을 규칙으로 채운 칸 (나까조·해길)

    def empty(self, fid: str) -> bool:
        """정말 안 쓴 칸 (글씨가 있는데 못 읽은 칸은 아님)."""
        return not self.text.get(fid) and self.ink.get(fid, 0) < INK_MIN

    def low(self, fid: str) -> str:
        """읽기 자체가 미심쩍은 이유 ('' = 괜찮음)."""
        if fid in self.inherited or fid in self.filled or fid not in self.crop:
            return ""
        if self.conf[fid] < CONF_OK:
            return "판독 확신 낮음"
        has = self.ink[fid] >= INK_MIN
        if has and not self.text[fid]:
            return "글씨가 있는데 못 읽음"
        if self.text[fid] and not has:
            return "빈 칸으로 보이는데 글자가 읽힘"
        return ""


@dataclass
class Tile:
    """검토 그림 한 칸: 손글씨 조각 | 읽은 값."""
    label: str
    crop: np.ndarray | None
    value: str
    reason: str = ""          # 있으면 [확인] (빨간 테두리)
    note: str = ""            # 회색 작은 글씨 한 줄 (수신을 어느 단계·점수로 골랐는지)


@dataclass
class Report:
    kind: str
    client: str               # 제출용·파일 이름에 쓰는 거래처명
    day: date                 # 검사일자 (파일 이름·ReportNo)
    report_no: str
    row_id: str
    pages: list[dict]         # 제출용 장마다 {칸ID: 글자}
    tiles: list[Tile]
    source_pages: list[int]
    notes: list[str] = field(default_factory=list)
    mismatch: str = ""        # 제빙기 품목표와 안 맞을 때 보낼 문자 (나까조·해길)

    @property
    def checks(self) -> list[str]:
        return [t.label for t in self.tiles if t.reason]

    @property
    def base_name(self) -> str:
        who = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", self.client).strip(" ._") or "수신미상"
        return f"{who}_{self.day:%Y%m%d}_{self.report_no}" + ("_확인필요" if self.checks else "")

    @property
    def meta(self) -> str:
        p = self.pages[0]
        item = " ".join(v for v in (p.get("item") or forms.KINDS[self.kind]["item"], p.get("spec") or tol_text(p)) if v)
        return f"SHHONE QC Report {self.report_no} | {self.client} | {item} | 검사 {self.day.isoformat()}"


def tol_text(cells: dict) -> str:
    """태승 Tolerance 줄 → 'Ø57.15 +0~+0.025'."""
    b, lo, hi = (cells.get(k) or "" for k in ("tol_base", "tol_lo", "tol_hi"))
    return f"Ø{b} {lo}~{hi}" if b else ""


# ---------------------------------------------------------------- 쪽 읽기
def read_page(img, no: int, vision, tag: str = "", candidates=(), item_hints=()) -> Page:
    try:
        al = align.align(img)
        lay = forms.load_layout(al.kind, al.version)
    except CertError as e:
        raise CertError(f"{e} — {no}쪽") from None
    except KeyError as e:
        raise CertError(f"[양식 버전 모름] {e.args[0]} — {no}쪽") from None
    pg = Page(no, al.kind, lay, note=f"{no}쪽 {al.note}" if al.note else "")
    groups: dict[str, list[Cell]] = {}
    for fid, f in lay["fields"].items():
        if "fixed" in f or fid in UNUSED:
            continue
        c = Cell(fid, f["type"], align.crop(al.img, f["rect"], 2.0, lay["qr"]),
                 align.ink_mm2(al.img, f["rect"], f["border"], lay["qr"]))
        pg.crop[fid], pg.ink[fid] = c.img, c.ink
        groups.setdefault("table" if f["group"] == "table" else "head", []).append(c)
    for name in ("head", "table"):
        got = vision.read(groups.get(name) or [], f"{tag} {no}쪽 {al.kind} {name}".strip(), candidates, item_hints)
        for fid, a in got.items():
            pg.text[fid], pg.conf[fid] = a["text"], a["conf"]
            if fid == "client":
                pg.pick = a.get("pick", "")
    return pg


def read_pages(path, vision, progress=None, candidates=(), item_hints=()) -> list[Page]:
    path = Path(path)
    imgs = [(i, im) for i, im in enumerate(align.load_pages(path), 1) if not align.is_blank(im)]
    if not imgs:
        raise CertError("[빈 파일] 글자가 있는 쪽이 없음")
    out = []
    for i, im in imgs:
        if progress:
            progress(f"성적서 {path.name} {i}쪽")
        out.append(read_page(im, i, vision, path.name, candidates, item_hints))
    return out


# ---------------------------------------------------------------- 묶기
def inherit(pages: list[Page]) -> None:
    """둘째 장부터 통째로 비운 머리글·힌트는 같은 양식 앞 장 값으로 (수신, 검사일자, 규격 …, 힌트 전체)."""
    last: dict[str, Page] = {}
    for p in pages:
        prev = last.get(p.kind)
        if prev is not None:
            hint = [k for k, f in p.layout["fields"].items() if f["group"] == "hint"]
            for ids in (["client"], ["insp_y", "insp_m", "insp_d"], ["item"], ["spec"], ["qty"], ["note"], hint):
                ids = [k for k in ids if k in p.text]
                if ids and not any(p.text[k] or p.ink[k] >= INK_MIN for k in ids):
                    for k in ids:
                        p.text[k], p.conf[k] = prev.text[k], prev.conf[k]
                        p.inherited.add(k)
                    if ids == ["client"]:
                        p.pick = prev.pick
        last[p.kind] = p


def default_tol(pages: list[Page]) -> None:
    """나까조·해길: 공차 괄호가 비었으면 기본값. 조도·각도 괄호는 비운 채로 둠 (추측 안 함)."""
    for p in pages:
        if p.kind in products.NAMES and p.empty("tol_hint"):
            p.text["tol_hint"], p.conf["tol_hint"] = products.DEFAULT_TOL, 1.0
            p.filled.add("tol_hint")


def limits(p: Page, angle_spread=5) -> dict:
    """그 쪽의 공차·조도·각도 기준 (힌트 → 없으면 규격 글)."""
    t = p.text
    if "tol_base" in t:
        base = values.tight(t["tol_base"]).removeprefix("Ø")
        tol = values.parse_tol("Ø" + base) if base else values.Tol()
        tol = values.Tol(tol.base, sign_of(t["tol_lo"]), sign_of(t["tol_hi"]), tol.base_text)
        if tol.lo is not None and tol.hi is not None and tol.lo > tol.hi:
            tol = values.Tol(tol.base, tol.hi, tol.lo, tol.base_text)
    else:
        tol = values.parse_tol(hint_tol(t)) if t.get("tol_hint") else values.Tol()
        if tol == values.Tol() or (tol.base is None and tol.lo is None):
            tol = values.parse_tol(t.get("spec"))
    ra = (values.parse_limit(t.get("ra_lo")), values.parse_limit(t.get("ra_hi")))
    if ra == (None, None):
        ra = values.parse_ra_range(t.get("spec"))
    return {"tol": tol, "ra": ra, "ang": values.parse_angle(t.get("ang_hint"), angle_spread)}


def hint_tol(t: dict) -> str:
    """공차 힌트 글자. 인쇄된 'Ø' 뒤에 쓰므로 치수로 시작하면 Ø 를 붙임."""
    s = values.clean(t.get("tol_hint"))
    return "Ø" + s if re.match(r"\d{1,3}(?:\.\d+)?", s) and values.tight(s)[:2] not in ("0.", "0~", "0|") else s


def sign_of(text):
    m = re.match(rf"^([+-]?)({values.NUM})$", values.tight(text))
    return (-values.dec(m.group(2)) if m.group(1) == "-" else values.dec(m.group(2))) if m else None


def group_key(p: Page) -> tuple:
    lim = limits(p)
    tol = lim["tol"]
    key = (p.kind, tol.base, tol.lo, tol.hi, lim["ra"], lim["ang"])
    if p.kind in forms.TAG_FORMS:
        return key
    who = re.sub(r"\s", "", p.text.get("client", ""))
    return (*key, who, sheetrows.numbers(p.text.get("spec")))


def group(pages: list[Page]) -> list[list[Page]]:
    out: dict[tuple, list[Page]] = {}
    for p in pages:
        out.setdefault(group_key(p), []).append(p)
    return list(out.values())


# ---------------------------------------------------------------- 보고서
class Builder:
    """한 묶음(같은 양식·같은 기준의 쪽들) → Report."""

    def __init__(self, pages: list[Page], scan_day: date, master=None, sheet_items=(), angle_spread=5, taken=None,
                 picker: clients.Picker | None = None):
        self.pages, self.first = pages, pages[0]
        self.kind = self.first.kind
        self.scan_day, self.master, self.items = scan_day, master, list(sheet_items or ())
        self.spread = angle_spread
        self.picker = picker or clients.Picker(master)
        self.taken = taken or (lambda no: False)
        self.tiles: list[Tile] = []
        self.notes: list[str] = [p.note for p in pages if p.note]
        self.head: dict[str, str] = {}

    def add(self, p: Page, fid: str, label: str, value: str, reason: str = "", force: bool = False,
            note: str = "") -> None:
        """검토 칸 하나. 아무것도 안 쓰인 칸은 이유가 있을 때만."""
        reason = p.low(fid) or reason
        if value or reason or force or p.ink.get(fid, 0) >= INK_MIN:
            self.tiles.append(Tile(label, p.crop.get(fid), value, reason, note))

    def build(self) -> Report:
        day = self.header()
        self.same_head()
        lim = limits(Page(0, self.kind, self.first.layout, {**self.first.text, "spec": self.head.get("spec", "")}),
                     self.spread)
        self.hints(lim)
        body = self.numbered(lim) if self.kind in forms.ROWS else self.single(lim)
        pages = [{**self.head, **b} for b in body] or [dict(self.head)]
        return Report(self.kind, self.client, day, self.number(day), self.row_id, pages, self.tiles,
                      [p.no for p in self.pages], self.notes, self.product_check(lim, body))

    def product_check(self, lim: dict, body: list[dict]) -> str:
        """나까조·해길: 제빙기 품목표 대조. 각도 괄호가 비었으면 첫 줄 각도로. 표를 못 읽어도 성적서는 만듦."""
        if self.kind not in products.NAMES:
            return ""
        t = self.first.text
        ra = (values.parse_limit(t.get("ra_lo")), values.parse_limit(t.get("ra_hi")))
        angle = t.get("ang_hint") or (body[0].get("r1_ang", "") if body else "")
        try:
            return products.mismatch(self.kind, products.Written(lim["tol"], angle, ra, t.get("spec", ""),
                                                                 t.get("note", "")))
        except Exception:  # noqa: BLE001 — 알림용 대조라 막지 않음
            logger.exception("제빙기 품목표 대조 실패 — 건너뜀")
            return ""

    def number(self, day: date) -> str:
        tail = self.row_id[:6].upper()
        no = f"SH-{self.kind}-{day:%Y%m%d}-{tail}"
        while not tail or self.taken(no):       # 행을 못 찾았거나 그 행 번호를 이미 씀 (공차별 보고서·다시 찍은 스캔)
            tail = secrets.token_hex(3).upper()
            no = f"SH-{self.kind}-{day:%Y%m%d}-{tail}"
        return no

    # ------------------------------------------------------------ 머리글
    def header(self) -> date:
        p, t = self.first, self.first.text
        fixed = forms.KINDS[self.kind]
        if fixed["client"]:
            self.client = fixed["client"]
            official = clients.official(self.master, self.client)
        else:
            hit = self.picker.match(t.get("client", ""), p.pick)
            self.client = official = hit.name
            if hit.sure:                          # 후보와 기준 넘게 닮으면 판독 확신이 낮아도 채택
                p.conf["client"] = 1.0
            self.add(p, "client", "수신", hit.name, "" if hit.sure else hit.how, True, hit.line)
            if hit.line:
                self.notes.append(f"수신 '{t['client']}': {hit.line}")
        self.head["client"] = self.client
        day = self.scan_day
        ids = [f"insp_{k}" for k in "ymd"]
        shown, got, why = values.read_date(*(t.get(i, "") for i in ids), self.scan_day)
        low = next((p.low(i) for i in ids if p.low(i)), "")
        crop = [p.crop[i] for i in ids if i in p.crop]
        if got:
            day = got
        elif not any(shown) and not low:
            shown, why = (str(day.year), str(day.month), str(day.day)), ""
        self.head.update(zip(ids, shown))
        text = "-".join(shown) if any(shown) else ""
        if text or low or why:
            self.tiles.append(Tile("검사일자", hstack(crop), text, low or why))
        self.reconcile(official)
        for fid, label in (("qty", "수량"), ("note", "비고")):
            if fid in t:
                self.head[fid] = t[fid]
                self.add(p, fid, label, t[fid])
        return day

    def reconcile(self, official: str) -> None:
        """현황표 대조: 닮은 미출고 행이 있으면 규격 글자를 그 값으로. 품명은 itemname 규칙 ([확인] 안 붙임)."""
        p, t = self.first, self.first.text
        self.row_id = ""
        item, spec = t.get("item", ""), t.get("spec", "")
        if "spec" not in t:                       # 태승: 품목 표 없음 — Tolerance 로 행ID 만 찾음
            got, _ = sheetrows.best(self.items, official, "", tol_text(t))
            self.row_id = got.row_id if got else ""
            return
        if "item" in t:
            blank = p.ink.get("item", 0) < INK_MIN and "item" in p.crop      # 안 쓴 칸인데 읽힌 글자는 안 믿음
            item, how = ("", "") if blank else itemname.choose(item, not p.low("item"), self.items, official)
            self.head["item"] = item
            if not blank:
                self.tiles.append(Tile("품명", p.crop.get("item"), item, "", how))
        got, score = sheetrows.best(self.items, official, item, spec)
        why_spec = ""
        if got:
            self.row_id = got.row_id
            same = sheetrows.numbers(spec) == sheetrows.numbers(got.spec)
            if not same:
                why_spec = f"손글씨 '{spec}' 와 현황표 숫자가 다름"
            self.notes.append(f"현황표 {got.row_id} 대조({score:.2f}): 규격 '{spec}' → '{got.spec}'")
            spec = got.spec
            if same:
                p.conf["spec"] = 1.0              # 숫자까지 같은 행이 있음 → 읽기 확인됨
        self.head["spec"] = spec
        self.add(p, "spec", "규격", spec, why_spec)

    def same_head(self) -> None:
        """둘째 장부터 다시 쓴 머리글이 첫 장과 다르면 [확인] (제출용은 첫 장 값)."""
        for n, p in enumerate(self.pages[1:], 2):
            for fid in HEAD_INHERIT:
                if fid not in p.text or fid in p.inherited or fid == "item":
                    continue
                a, b = values.tight(self.first.text[fid]), values.tight(p.text[fid])
                if a != b and b:
                    self.tiles.append(Tile(f"{n}장째 {p.layout['fields'][fid]['label']}", p.crop[fid], p.text[fid],
                                           "첫 장과 다름"))

    def hints(self, lim: dict) -> None:
        for n, p in enumerate(self.pages, 1):
            for fid, f in p.layout["fields"].items():
                if f["group"] != "hint" or (n > 1 and fid in p.inherited):
                    continue
                raw, why = p.text.get(fid, ""), ""
                shown = raw
                if f["type"] == "signed" and raw:
                    d = sign_of(raw)
                    shown = values.signed(d) if d is not None else raw
                    printed_plus = forms.plus_printed(p.kind, p.layout["version"])       # v2 부터는 부호를 작업자가 씀
                    if d == 0:
                        shown = "+" + raw if printed_plus and raw[0] not in "+-" else raw
                    elif d is not None and raw[0] not in "+-" and not printed_plus:
                        why = "부호 없음 (+ 로 읽음)"
                elif f["type"] == "angle":
                    shown = re.sub(r"\s*[°도]$", "", raw)
                elif f["type"] in ("base", "tol"):
                    shown = raw.removeprefix("Ø").strip()
                if raw and not values.shape_ok(f["type"], raw):
                    why = "숫자 아님"
                if n == 1:
                    self.head[fid] = shown
                if fid in p.filled:
                    own = values.parse_tol(p.text.get("spec")).base
                    if own is not None and own != lim["tol"].base:
                        why = f"괄호가 비어 기본값 — 규격 Ø{values.plain(own)} 와 다름"
                label = f["label"] if n == 1 else f"{n}장째 {f['label']}"
                self.add(p, fid, label, shown, why)
        if self.kind in forms.TAG_FORMS and lim["tol"].base is None:
            p = self.first
            if not any(t.label == "공차 기준값" and t.reason for t in self.tiles):
                self.tiles.append(Tile("공차 기준값", p.crop.get("tol_base"), p.text.get("tol_base", ""), "기준값 없음"))

    # ------------------------------------------------------------ 측정값
    def measure(self, p: Page, fid: str, typ: str, lim: dict, label: str, first: bool = False) -> str:
        """칸 하나 정규화 + 범위 검사 → 제출용 글자 (검토 칸도 추가)."""
        raw, tol = p.text.get(fid, ""), lim["tol"]
        copied = fid in p.filled          # 첫 줄을 따라 채운 칸 — 확인은 첫 줄에서 한 번만
        if typ == "dev":
            base, text = tol.base, tol.base_text
            if base is None and self.own_base:
                base, text = values.dec(self.own_base), self.own_base
            v, rng = values.dev_value(raw, base, text, first), (tol.lo, tol.hi)
        elif typ == "num":
            v, rng = values.num_value(raw, tol.base), (tol.lo, tol.hi)
        elif typ == "ra":
            v, rng = values.ra_value(raw), lim["ra"]
        else:
            v, rng = values.angle_value(raw), lim["ang"]
        why = v.problem
        if not why and any(values.outside(n, *rng) for n in v.nums):
            why = "범위 밖 " + "~".join("" if r is None else values.plain(r) for r in rng)
        self.add(p, fid, label + (" (첫 줄과 같음)" if copied else ""), v.text, "" if copied else why)
        return v.text

    def find_base(self, pages: list[Page]) -> None:
        """Tolerance·규격에 기준값이 없으면 측정 칸에 적힌 기준값 (모두 같을 때만)."""
        own = {values.split_dev(p.text[k], None)[1] for p in pages for k, f in p.layout["fields"].items()
               if f["type"] == "dev" and p.text.get(k)} - {""}
        self.own_base = own.pop() if len(own) == 1 else ""

    def single(self, lim: dict) -> list[dict]:
        """기본·모베이스·씨에스엠: 한 장 = 한 개. 여러 장이면 장마다 그대로."""
        self.find_base(self.pages)
        out = []
        for n, p in enumerate(self.pages, 1):
            pre = f"{n}장째 " if len(self.pages) > 1 else ""
            out.append({fid: self.measure(p, fid, f["type"], lim, pre + f["label"], fid == "X_A")
                        for fid, f in p.layout["fields"].items() if f["group"] == "table"})
        return out

    def numbered(self, lim: dict) -> list[dict]:
        """나까조·해길·태승: 안 쓴 줄을 빼고 번호를 이어 매겨 다시 나눔."""
        self.find_base(self.pages)
        rows = []
        for p in self.pages:
            for i in range(1, forms.ROWS[self.kind] + 1):
                ids = [k for k, f in p.layout["fields"].items() if f["group"] == "table" and k.startswith(f"r{i}_")]
                meas = [k for k in ids if not k.endswith("_tag")]
                if any(p.text.get(k) or p.ink.get(k, 0) >= INK_MIN for k in meas):
                    rows.append((p, i, ids))
        if self.kind in products.NAMES:
            for part in ("tol", "ang"):
                self.fill_down(rows, part)
        tags = self.tags(rows) if self.kind in forms.TAG_FORMS else []
        per, out = forms.ROWS[self.kind], []
        for n, (p, i, ids) in enumerate(rows, 1):
            slot = (n - 1) % per + 1
            if slot == 1:
                out.append({f"no{k}": str(n + k - 1) for k in range(1, per + 1)})
            for fid in ids:
                part = fid.split("_", 1)[1]
                new = f"r{slot}_{part}"
                if part == "tag":
                    out[-1][new], why = tags[n - 1]
                    self.add(p, fid, f"TAG #{n}", tags[n - 1][0], why)
                    continue
                label = {"tol": f"공차 {n}행", "ang": f"각도 {n}행"}.get(part)
                if label is None:
                    if self.kind in forms.TAG_FORMS:
                        label = f"Ra #{n}" if part == "ra" else f"#{n} {part[2]}-{part[0]}"
                    else:
                        label = f"조도 {n}행" if part == "ra" else f"조도 {n}-{part[2:]}"
                out[-1][new] = self.measure(p, fid, p.layout["fields"][fid]["type"], lim, label, new == "r1_X_A")
        return out

    @staticmethod
    def fill_down(rows, part: str) -> None:
        """나까조·해길은 한 성적서에 품목 하나: 공차·각도를 첫 줄에만 썼으면 쓴 줄 모두 같은 값.
        아래 줄에 하나라도 썼으면(못 읽은 글씨 포함) 줄마다 잰 것으로 보고 그대로 둠. 조도에는 안 씀."""
        ids = [(p, f"r{i}_{part}") for p, i, _ in rows]
        if len(ids) < 2 or not ids[0][0].text.get(ids[0][1]) or not all(p.empty(fid) for p, fid in ids[1:]):
            return
        value = ids[0][0].text[ids[0][1]]
        for p, fid in ids[1:]:
            p.text[fid], p.conf[fid] = value, 1.0
            p.filled.add(fid)

    def tags(self, rows) -> list[tuple[str, str]]:
        """태승 TAG: 비었거나 1,2,3… 순번이면 장을 넘어 #1…로 다시 매김. 그 밖(제품 고유 번호)은 쓴 그대로."""
        raw = [values.clean(p.text.get(f"r{i}_tag", "")) for p, i, _ in rows]
        nums = [re.fullmatch(r"#?\s*(\d+)\s*번?", r) for r in raw]
        plain_no = all(not r or (m and int(m.group(1)) in (i, n))
                       for n, (r, m, (_, i, _)) in enumerate(zip(raw, nums, rows), 1))
        if plain_no:
            for n, (p, i, _) in enumerate(rows, 1):   # 순번은 자리로 정해지므로 읽기 확신은 안 따짐
                p.conf[f"r{i}_tag"] = 1.0
                p.ink[f"r{i}_tag"] = INK_MIN if p.text.get(f"r{i}_tag") else 0.0
            return [(f"#{n}", "") for n in range(1, len(rows) + 1)]
        return [(r, "" if r else "TAG 빈칸") for r in raw]


def hstack(imgs: list[np.ndarray]) -> np.ndarray | None:
    if not imgs:
        return None
    h = max(i.shape[0] for i in imgs)
    out = []
    for i in imgs:
        a = np.full((h, i.shape[1] + 8, 3), 255, np.uint8)
        a[:i.shape[0], :i.shape[1]] = i
        out.append(a)
    return np.hstack(out)


def scan_day(path) -> date:
    return date.fromtimestamp(Path(path).stat().st_mtime)


def read_file(path, vision, master=None, sheet_items=(), angle_spread=5, taken=None, progress=None,
              month=()) -> list[Report]:
    """파일 하나(여러 쪽 = 한 작업) → 보고서들. month = 당월 탭 거래처 정식명들. 사람이 봐야 하면 CertError, AI 가 안 되면 VisionError."""
    day = scan_day(path)
    picker = clients.Picker(master, month)
    pages = read_pages(path, vision, progress, picker.names, itemname.hints(sheet_items or ()))
    inherit(pages)
    default_tol(pages)
    used: set[str] = set()
    out = []
    for g in group(pages):
        r = Builder(g, day, master, sheet_items, angle_spread,
                    lambda no: no in used or bool(taken and taken(no)), picker).build()
        used.add(r.report_no)
        out.append(r)
        for n in r.notes:
            logger.info("성적서 {} — {}", r.report_no, n)
    return out
