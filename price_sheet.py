"""호닝파이프 단가표 — 구글 시트(sheets.pipe.price_sheet_id)에서 읽기.

사람이 고치는 원본은 구글 시트. 탭 셋 (1행 제목, 2행 머리글, 3행부터), 열 배치는 data/price_table.xlsx와 같음:
  삼화호닝          A 규격, B 길이, C 단가(수식), D 상수, E 1M당 가격
  대성연마/삼화연마  A 규격, B 길이, C 단가(수식), D 상수, E 빈칸, F 1M당 가격
  한국유압/영성기공  A 규격, B 길이, C 소관 단가, D 호닝 단가, E 상수, F 빈칸, G 1M당 호닝가격, H 1M당 소관가격
거래처별 표 선택·비율은 config/pipe_rules.yaml (pipe_rules.quote). tab_for_client 는 예전 매핑(price_clients/DEFAULT_CLIENTS) — 보조용.

읽기: 세 탭을 values_batch_get 한 번 (탭 이름의 '/'는 A1 표기 따옴표로 그대로), 5분 캐시(CACHE_SEC).
  머리글 확인 — 2행 '규격'·'상수'·'1M당' 글자가 기대 열에 없으면 그 탭은 시트 값을 쓰지 않음 (WARNING + 문자 하루 1회).
  읽기 실패·머리글 불일치 탭 → 지난 캐시 → 없으면 data/price_table.xlsx 같은 탭 (WARNING 1줄).
규격 정규화는 pricer.size_key 그대로 ('25x33(32)' → '25x33').
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).parent
CACHE_SEC = 300

DEFAULT_TAB = "삼화호닝"


@dataclass(frozen=True)
class Layout:
    xlsx_tab: str            # data/price_table.xlsx 탭 이름 (예비)
    factor: int              # 상수 열 (0부터)
    per_m: int               # 1M당 (호닝) 가격 열
    per_m_sogwan: int | None = None   # 1M당 소관가격 열 (있으면 소관은 이 값, ×0.9 안 함)


LAYOUTS = {
    "삼화호닝": Layout("삼화호닝", factor=3, per_m=4),
    "대성연마/삼화연마": Layout("대성연마삼화연마", factor=3, per_m=5),
    "한국유압/영성기공": Layout("한국유압영성기공", factor=4, per_m=6, per_m_sogwan=7),
}
DEFAULT_CLIENTS = {"대성연마": "대성연마/삼화연마", "삼화연마": "대성연마/삼화연마",
                   "한국유압": "한국유압/영성기공", "한국하이드로릭": "한국유압/영성기공", "영성기공": "한국유압/영성기공"}


def tab_layouts(scfg: dict) -> dict[str, Layout]:
    """설정 price_tabs {탭 이름: 표 종류(LAYOUTS 키)} → {시트 탭 이름: Layout}. 없으면 LAYOUTS 그대로."""
    tabs = scfg.get("price_tabs") or {}
    if not tabs:
        return dict(LAYOUTS)
    return {tab: LAYOUTS[kind] for tab, kind in tabs.items()}


def tab_for_client(scfg: dict, client: str) -> str:
    """거래처 → 단가표 탭 이름 (매핑에 없으면 기본 탭)."""
    m = scfg.get("price_clients") or DEFAULT_CLIENTS
    name = (client or "").strip()
    for k, tab in m.items():
        if k and k in name:
            return tab
    return scfg.get("price_default_tab") or DEFAULT_TAB


def a1_range(tab: str) -> str:
    """탭 이름을 A1 표기로 — '/'·공백이 있어도 따옴표로 감싸 그대로 (작은따옴표는 두 번)."""
    return "'" + tab.replace("'", "''") + "'!A1:H"


def _dec(v) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    s = str(v).replace(",", "").replace("₩", "").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d > 0 else None


def header_ok(header: list, lay: Layout) -> list[str]:
    """2행 머리글 검사 → 문제 목록 (빈 목록이면 정상)."""
    h = [str(x or "") for x in header] + [""] * 8

    def col(i):
        return chr(ord("A") + i)
    bad = []
    if "규격" not in h[0]:
        bad.append(f"A열 '규격' 아님({h[0]!r})")
    if "상수" not in h[lay.factor]:
        bad.append(f"{col(lay.factor)}열 '상수' 아님({h[lay.factor]!r})")
    for i in (lay.per_m, lay.per_m_sogwan):
        if i is not None and "1M당" not in h[i].replace("m당", "M당"):
            bad.append(f"{col(i)}열 '1M당' 아님({h[i]!r})")
    return bad


def parse_rows(rows: list[list], lay: Layout, label: str = ""):
    """3행부터 → {규격키: PriceEntry}. 제목/머리글/빈 행/가격 없는 행은 건너뜀."""
    from pricer import PriceEntry, size_key

    table = {}
    for row in rows:
        row = list(row) + [None] * 8
        key = size_key(row[0])
        per_m = _dec(row[lay.per_m])
        if key is None or per_m is None:
            continue
        factor = _dec(row[lay.factor]) or Decimal(1)
        sog = _dec(row[lay.per_m_sogwan]) if lay.per_m_sogwan is not None else None
        if key in table:
            logger.warning("단가표 {} 규격 중복 {} ({!r}) → 첫 값 사용", label, key, row[0])
            continue
        table[key] = PriceEntry(key, per_m, factor, sog)
    return table


def load_xlsx(path: Path, tab: str, lay: Layout):
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        ws = wb[lay.xlsx_tab]
        return parse_rows([list(r) for r in ws.iter_rows(min_row=3, values_only=True)], lay, f"{path.name}:{tab}")
    finally:
        wb.close()


def sheet_reader(cfg_all: dict, gc=None):
    """{탭: 값 2차원} 을 돌려주는 함수 — 세 탭을 API 한 번(values_batch_get)으로."""
    scfg = cfg_all["sheets"]["pipe"]

    def read(tabs: list[str]) -> dict[str, list[list]]:
        from watcher import sheets_client
        client = gc or sheets_client(cfg_all["common"]["credentials_file"])
        sh = client.open_by_key(scfg["price_sheet_id"])
        res = sh.values_batch_get([a1_range(t) for t in tabs], params={"valueRenderOption": "UNFORMATTED_VALUE"})
        return {t: vr.get("values", []) for t, vr in zip(tabs, res.get("valueRanges", []))}
    return read


class PriceTables:
    """단가표 묶음 — get(tab)으로 {규격: PriceEntry}. 시트 5분 캐시 → 지난 캐시 → xlsx 예비."""

    def __init__(self, scfg: dict, reader=None, xlsx: Path | None = None, clock=time.monotonic, alert=None):
        self.scfg = scfg
        self.layouts = tab_layouts(scfg)
        self.reader = reader
        path = Path(xlsx or scfg.get("price_table") or "data/price_table.xlsx")
        self.xlsx = path if path.is_absolute() else ROOT / path
        self.clock = clock
        self.alert = alert
        self.at: float | None = None
        self.tables: dict[str, dict] = {}    # 마지막으로 시트에서 읽은 정상 탭
        self.source: dict[str, str] = {}     # 탭 → 'sheet' / 'cache' / 'xlsx'
        self._xlsx: dict[str, dict] = {}

    def _alert(self, text: str) -> None:
        if self.alert is not None:
            self.alert(text)
            return
        try:
            import notifier
            notifier.daily_alert(f"{notifier.PREFIX} 단가표 시트 머리글 불일치: {text}")
        except Exception as e:  # noqa: BLE001
            logger.warning("문자 실패: {}", e)

    def _from_xlsx(self, tab: str) -> dict:
        if tab not in self._xlsx:
            self._xlsx[tab] = load_xlsx(self.xlsx, tab, self.layouts[tab])
        return self._xlsx[tab]

    def _fallback(self, tab: str, why: str) -> None:
        if tab in self.tables:
            self.source[tab] = "cache"
            logger.warning("단가표 시트 '{}' {} → 지난 캐시 사용", tab, why)
            return
        try:
            self.tables[tab] = self._from_xlsx(tab)
            self.source[tab] = "xlsx"
            logger.warning("단가표 시트 '{}' {} → {} 예비 사용 (규격 {}개)", tab, why, self.xlsx.name,
                           len(self.tables[tab]))
        except Exception as e:  # noqa: BLE001
            logger.error("단가표 '{}' {}, xlsx 예비도 실패: {}", tab, why, e)
            self.tables.pop(tab, None)

    def refresh(self, force: bool = False) -> None:
        now = self.clock()
        if not force and self.at is not None and now - self.at < CACHE_SEC:
            return
        self.at = now
        tabs = list(self.layouts)
        if self.reader is None or not self.scfg.get("price_sheet_id"):
            for t in tabs:
                if t not in self.tables:
                    self._fallback(t, "설정 없음(price_sheet_id)")
            return
        try:
            values = self.reader(tabs)
        except Exception as e:  # noqa: BLE001 — 읽기 실패: 탭마다 지난 캐시 → xlsx
            why = f"읽기 실패({type(e).__name__}: {e})"
            for t in tabs:
                self._fallback(t, why)
            return
        loaded = []
        for t in tabs:
            rows = values.get(t) or []
            bad = header_ok(rows[1] if len(rows) > 1 else [], self.layouts[t])
            if bad:
                msg = f"'{t}' 2행 " + ", ".join(bad)
                logger.warning("단가표 시트 머리글 불일치 {} → 그 탭은 시트 값 안 씀", msg)
                self._alert(msg)
                self._fallback(t, "머리글 불일치")
                continue
            self.tables[t] = parse_rows(rows[2:], self.layouts[t], t)
            self.source[t] = "sheet"
            loaded.append(f"{t} {len(self.tables[t])}")
        if loaded:
            logger.info("단가표 시트 로드: {}", ", ".join(loaded))

    def get(self, tab: str | None = None) -> dict:
        self.refresh()
        tab = tab or self.scfg.get("price_default_tab") or DEFAULT_TAB
        if tab not in self.layouts:
            raise KeyError(f"단가표 탭 없음: {tab}")
        return self.tables.get(tab) or {}

    def for_client(self, client: str) -> tuple[str, dict]:
        tab = tab_for_client(self.scfg, client)
        return tab, self.get(tab)


def compare_with_xlsx(pt: PriceTables) -> dict[str, list[str]]:
    """탭마다 시트 vs xlsx 단가(1M당·상수·소관) 다른 규격 목록 (보고용)."""
    pt.refresh(force=True)
    out = {}
    for tab in pt.layouts:
        sheet, xl = pt.tables.get(tab) or {}, pt._from_xlsx(tab)
        diffs = []
        for k in sorted(set(sheet) | set(xl)):
            a, b = sheet.get(k), xl.get(k)
            if a is None or b is None:
                diffs.append(f"{k} ({'시트에만' if b is None else 'xlsx에만'})")
            elif (a.per_m, a.factor, a.per_m_sogwan) != (b.per_m, b.factor, b.per_m_sogwan):
                diffs.append(f"{k} 시트 {a.per_m}×{a.factor}/{a.per_m_sogwan} ≠ xlsx {b.per_m}×{b.factor}/{b.per_m_sogwan}")
        out[tab] = diffs
    return out
