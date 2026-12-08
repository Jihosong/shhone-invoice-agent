"""택배 봉투 자동 출력 — 명세표 인쇄 성공(명세표인쇄완료(AI)) 직후 택배로 나가는 건이면 봉투 프린터에서 봉투 1장.

봉투: A4 세로(210x297, 급지 방향) PDF 한 장 위에 봉투 자리(105 폭 x 220 길이)를 envelope.origin_mm {x, y}(종이 왼쪽 위
  기준 mm, 기본 x 52.5 = 가로 가운데)에 두고, 220x105 가로 봉투 내용을 그 사각형 안에 90도 돌려 그린다(봉투 긴 변 방향으로
  읽힘). 프린터가 봉투를 용지함 가운데로 물리는 자리를 종이 좌표로 그대로 맞추기 위함 — 사용자 지정 용지로는 종이 밖으로
  못 옮김. 아래 여백·회전은 봉투 사각형 안 기준. 설정(sheets.yaml envelope:)은 봉투마다 다시 읽음(재시작 없이 다음 봉투부터).
  봉투 내용 (맑은 고딕, 봉투를 가로로 놓고 본 기준). 왼쪽 위는 봉투에 이미 인쇄돼 있으니 비움.
  오른쪽 위 (세 줄, 오른쪽 정렬)  "거래명세표 재중" 12pt 굵게 / 구분 글자 9pt(용달 / 화물/택배 / 그 외 배송방법 값) /
              운임 '우리부담'일 때만 9pt "운임 삼화호닝 부담"
  오른쪽 아래 (두 줄, 오른쪽 정렬, 같은 크기 18pt 굵게)  "<상호> (<전화 첫 번호>)" / 받는곳(배송방법 화물인데 '경동'이
              없으면 '경동 ' 앞에). 한 줄이 봉투 폭 - 좌우 여백을 넘으면 두 줄 함께 축소(최소 12pt), 그래도 넘치면 주소만
              줄바꿈. 여백 envelope.margin_mm, 회전 envelope.rotate(0/180). 인쇄본에는 보조 선·글자 없음(시험지만 눈금).

주소록: 임가공 시트 '택배주소' 탭(1행 머리글, 2행부터). 열은 머리글 글자로 찾는다(사람이 열을 옮겨도 됨):
  거래처 | 배송방법 | 받는곳 | 전화 | 운임 | 메모 | 택배확실. 봉투 상호는 항상 거래처(A열) 글 그대로.
  조건 낱말은 메모의 '조건:' 뒤 쉼표 목록(예 '… 조건: 재생품, 본사'), '조건' 열이 있으면 그것도. 5분 캐시, 읽기 실패면 지난 캐시,
  캐시도 없으면 봉투만 건너뜀. 탭이 없으면 봉투 기능 전체 끔(5분마다 다시 확인 — 탭을 만들면 재시작 없이 켜짐).

트리거 (명세표 1장 = 봉투 1장, 우리 DB에 있는 AI 발행건만):
  - 현황표 거래처 칸에 '(택배)' 또는 '택배' 표기, 또는
  - 택배주소 탭에서 그 거래처 행의 택배확실 = '확실'.
  탭 매칭: 탭 거래처 칸의 본문과 괄호 안 이름 모두 후보 키(현황표 쪽도 '택배' 표기와 '(본사)'처럼 조건 낱말인
  괄호 꼬리를 떼고 본문·괄호 안 이름), 정규화는 watcher 거래처 키(compact_name + 별칭표 normalize), 안 맞으면
  별칭·마스터 해석(정식명)으로 한 번 더.
  조건 낱말(메모 '조건:' 뒤 / 조건 열): 이름 매칭이 2행 이상이면 현황표 거래처 칸(괄호·뗀 꼬리 포함)과
  D·E·Q·Y 글에 조건 낱말이 하나라도 있는 줄 → 없으면 조건 칸이 빈 줄 → 그래도 1줄이 아니면 '[택배 주소 N곳]'.
  탭 받는곳·전화가 비면 clients(사업자 주소·전화, 받는 회사 = 탭 줄 본문 이름 — 현황표 거래처 자신이면 그 사업자번호)로
  채움. 받는곳을 끝내 못 채우면 '[택배 주소 없음]'.
  후보가 정확히 1행이어야 출력. 2행 이상 → '[택배 주소 N곳 — 택배주소 탭 확인]' + 문자. 성공 → 산출근거 맨 앞
  '[봉투 HH:MM]'. 0행(표기 있음) → ① 캐시를 버리고 탭을 즉시 다시 읽어 한 번 더(사람이 K 직전에 넣은 줄) →
  ② 그래도 0행이면 clients(경리나라 거래처조회 → gyeongri sync)의 사업자 주소·전화로 봉투(배송방법 '택배', 운임 빈칸,
  상호 = 현황표 이름에서 '(택배)' 뗀 것) + 산출근거 '[봉투 HH:MM 사업자주소]' + 문자 + 택배주소 탭 맨 아래에 줄 추가
  (메모 '자동추가 YYYY-MM-DD — 확인 필요', 같은 거래처가 이미 있으면 안 함, 탭 쓰기 실패해도 봉투·명세표는 그대로) →
  ③ clients에도 주소가 없으면 상태 끝 '[택배 주소 없음 — 택배주소 탭 확인]' + 문자, 봉투 없음.
  인쇄 실패(명세표와 같은 대기열 확인 60초) → '[봉투 인쇄 실패]' + 문자. 어떤 경우에도 명세표 흐름은 막지 않는다.
"""
from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).resolve().parent
MM = 72 / 25.4
FONT_REGULAR = Path(r"C:\Windows\Fonts\malgun.ttf")
FONT_BOLD = Path(r"C:\Windows\Fonts\malgunbd.ttf")
DEFAULT_QUEUE = "SHHONE-봉투"
DEFAULTS = {
    "enabled": True,
    "size_mm": [220, 105],                 # 봉투 가로 x 세로 (가로로 놓고 본 기준)
    "paper_mm": [210, 297],                # 인쇄 지면 = A4 세로 (폭 x 길이, 급지 방향)
    "origin_mm": {"x": 52.5, "y": 0},      # 지면 위 봉투 자리 왼쪽 위 (봉투 폭 105 x 길이 220이 세로로 놓임)
    "margin_mm": {"left": 10, "right": 7, "top": 8, "bottom": 10},   # 오른쪽 아래 줄 폭 = 봉투 폭 - left - right
    "rotate": 0,                           # 0 / 180 (봉투 자리 안에서 — 봉투가 거꾸로 나오면 180)
    "address_sheet": "imgagong",           # 주소록이 있는 시트 (sheets.yaml sheets: 키)
    "address_tab": "택배주소",
    "cache_sec": 300,
    "pdf_dir": "data/envelopes",
    "print_settings": "noscale",           # SumatraPDF -print-settings (봉투는 1:1)
}
STEP_PT = 0.5
TITLE_PT = 12.0          # 오른쪽 위 '거래명세표 재중' (굵게)
SMALL_PT = 9.0           # 오른쪽 위 구분·운임 줄
BOTTOM_PT = 18.0         # 오른쪽 아래 상호줄·받는곳 (굵게, 같은 크기)
BOTTOM_MIN_PT = 12.0
TITLE = "거래명세표 재중"
FARE_LINE = "운임 삼화호닝 부담"
SAMPLE_NAME = "견본거래처(주)"

NOTE_MISSING = "택배 주소 없음 — 택배주소 탭 확인"
BIZ_TAG = "사업자주소"           # 산출근거 '[봉투 HH:MM 사업자주소]'
AUTO_MEMO = "자동추가 {day} — 확인 필요"
NOTE_FAIL = "봉투 인쇄 실패"


def note_multi(n: int) -> str:
    return f"택배 주소 {n}곳 — 택배주소 탭 확인"


# 상태 칸 끝 봉투 안내는 watcher.ENVELOPE_NOTE_RE 로 명세표발행완료/인쇄완료 행에서 지우지 않고 유지


def cfg_of(cfg_all: dict | None) -> dict:
    """sheets.yaml envelope: + 기본값. envelope: 절이 없으면 꺼짐 (enabled False)."""
    sec = (cfg_all or {}).get("envelope")
    c = dict(DEFAULTS)
    c.update(sec or {})
    if not sec:
        c["enabled"] = False
    for k in ("margin_mm", "origin_mm"):
        c[k] = {**DEFAULTS[k], **((sec or {}).get(k) or {})}
    return c


LIVE_YAML: Path | None = ROOT / "config" / "sheets.yaml"   # 봉투마다 envelope: 절을 다시 읽는 파일 (None = 안 읽음)
_live: dict = {"mtime": None, "sec": None, "sig": None}


def live_cfg(cfg_all: dict | None) -> dict:
    """봉투 1장마다: sheets.yaml envelope: 절을 다시 읽어(바뀐 때만 — mtime) 시작 때 설정 위에 얹음 → cfg_of.
    읽기·해석 실패면 지난 값(없으면 시작 때 값) — 봉투 흐름은 안 막음."""
    if LIVE_YAML is None:
        return cfg_of(cfg_all)
    try:
        mt = LIVE_YAML.stat().st_mtime_ns
        if mt != _live["mtime"]:
            import yaml
            with open(LIVE_YAML, encoding="utf-8") as f:
                sec = (yaml.safe_load(f) or {}).get("envelope")
            _live.update(mtime=mt, sec=sec)
    except Exception as e:  # noqa: BLE001
        logger.warning("봉투 설정 다시 읽기 실패 — 지난 값 사용: {}: {}", type(e).__name__, e)
    if _live["mtime"] is None:
        return cfg_of(cfg_all)
    ec = cfg_of({**(cfg_all or {}), "envelope": _live["sec"]})
    sig = (tuple(ec["size_mm"]), tuple(ec["paper_mm"]), tuple(sorted(ec["origin_mm"].items())),
           tuple(sorted(ec["margin_mm"].items())), ec.get("rotate"))
    if _live["sig"] is not None and sig != _live["sig"]:
        logger.info("봉투 설정 바뀜 → origin {} 여백 {} 회전 {} (이 봉투부터)", ec["origin_mm"], ec["margin_mm"], ec["rotate"])
    _live["sig"] = sig
    return ec


def printer_names(cfg_all: dict | None) -> tuple[str, str]:
    """(명세표 큐 — 비면 '' = 기본 프린터, 봉투 큐). sheets.yaml gyeongri.print.statement_printer / envelope_printer."""
    pc = (((cfg_all or {}).get("gyeongri") or {}).get("print") or {})
    return str(pc.get("statement_printer") or "").strip(), str(pc.get("envelope_printer") or DEFAULT_QUEUE).strip()


# ====================================================================== 거래처 표기
_DELIV_RE = re.compile(r"[\(\[]\s*택배\s*[\)\]]|택배")
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_CORP_ONLY_RE = re.compile(r"^\s*(?:주|유|합|사|재|개인|주식회사|유한회사)\s*$")


def strip_delivery(text: str | None) -> tuple[str, bool]:
    """현황표 거래처 칸 → ('택배' 표기를 뗀 글, 표기 있었나). '케이브레이커 (택배)' → ('케이브레이커', True).
    표기를 떼면 아무것도 안 남는 글(이름이 '택배'뿐)은 그대로."""
    t = unicodedata.normalize("NFKC", text or "")
    if not _DELIV_RE.search(t):
        return t.strip(), False
    out = " ".join(_DELIV_RE.sub(" ", t).split())
    out = re.sub(r"\(\s*\)", "", out).strip()
    return (out, True) if out else (t.strip(), False)


def name_parts(text: str | None) -> list[tuple[str, str]]:
    """거래처 표기 → [('body', 본문), ('paren', 괄호 안 이름)…]. '(주)'·'(개인)' 같은 법인 표시 괄호는 이름 아님.
    '위드테크 (케이브레이커)' → [('body','위드테크'), ('paren','케이브레이커')]."""
    t = unicodedata.normalize("NFKC", text or "")
    parens = [m.group(1).strip() for m in _PAREN_RE.finditer(t)]
    body = " ".join(_PAREN_RE.sub(lambda m: "(주)" if _CORP_ONLY_RE.match(m.group(1)) and "개인" not in m.group(1)
                                  else " ", t).split())
    out = [("body", body)] if body.strip() else []
    out += [("paren", p) for p in parens if p and not _CORP_ONLY_RE.match(p)]
    return out


# ====================================================================== 주소록 탭
HEADERS = {   # 열 이름 → 머리글에 들어 있는 글자 (공백 무시). 순서대로 — '택배확실'을 다른 것보다 먼저
    "sure": ("택배확실",), "cond": ("조건",), "method": ("배송방법",), "dest": ("받는곳", "주소"),
    "phone": ("전화", "연락처"), "fare": ("운임",), "memo": ("메모",), "client": ("거래처",),
}
REQUIRED = ("client", "dest")


_MEMO_COND_RE = re.compile(r"조건\s*:\s*([^\n]*)")   # 메모 '… 조건: 재생품, 본사' (NFKC 뒤라 전각 ':'도)


@dataclass
class AddrRow:
    rownum: int
    client: str
    method: str = ""
    dest: str = ""
    phone: str = ""
    fare: str = ""
    memo: str = ""
    sure: str = ""
    cond: str = ""

    @property
    def cond_words(self) -> list[str]:
        """메모의 '조건:' 뒤(그 줄 끝까지) + 조건 열 → 낱말 목록. '… 조건: 재생품, 본사' → ['재생품', '본사'].
        '조건:'이 없는 메모는 무시. 쉼표·가운뎃점·슬래시로 나눔."""
        out: list[str] = []
        texts = [m.group(1) for m in _MEMO_COND_RE.finditer(unicodedata.normalize("NFKC", self.memo or ""))]
        for t in texts + [unicodedata.normalize("NFKC", self.cond or "")]:
            for w in re.split(r"[,、·/;\n]", t):
                if w.strip() and w.strip() not in out:
                    out.append(w.strip())
        return out

    @property
    def is_sure(self) -> bool:
        return self.sure.replace(" ", "") == "확실"


def header_map(header: list[str]) -> dict[str, int]:
    """머리글 행 → {열 이름: 0부터 열 번호}. 한 칸은 한 이름에만."""
    cells = [re.sub(r"\s+", "", unicodedata.normalize("NFKC", h or "")) for h in header]
    out: dict[str, int] = {}
    used: set[int] = set()
    for name, words in HEADERS.items():
        for w in words:
            idx = next((i for i, c in enumerate(cells) if i not in used and c == w), None)
            if idx is None:
                idx = next((i for i, c in enumerate(cells) if i not in used and w in c), None)
            if idx is not None:
                out[name] = idx
                used.add(idx)
                break
    return out


def parse_rows(values: list[list[str]]) -> list[AddrRow]:
    """탭 값(1행 머리글) → 주소 행들 (거래처 빈 행은 뺌). 필수 머리글(거래처·받는곳)이 없으면 ValueError."""
    if not values:
        raise ValueError("택배주소 탭이 비었음")
    cols = header_map(values[0])
    miss = [n for n in REQUIRED if n not in cols]
    if miss:
        raise ValueError("택배주소 탭 머리글 없음: " + ", ".join({"client": "거래처", "dest": "받는곳"}[m] for m in miss))
    out = []
    for i, row in enumerate(values[1:], start=2):
        def g(name):
            j = cols.get(name)
            return str(row[j]).strip() if j is not None and j < len(row) else ""
        if not g("client"):
            continue
        out.append(AddrRow(i, g("client"), g("method"), g("dest"), g("phone"), g("fare"), g("memo"), g("sure"),
                           g("cond")))
    return out


class TabMissing(Exception):
    """택배주소 탭이 없음 → 봉투 기능 전체 끔."""


class AddressBook:
    """택배주소 탭 5분 캐시. get() → (행들 | None, 상태 'ok'|'stale'|'missing'|'fail').
    loader() → 탭 값(list[list[str]]); 탭이 없으면 TabMissing, 그 밖의 실패는 아무 예외."""

    def __init__(self, loader, ttl: float = 300, clock=time.monotonic):
        self.loader = loader
        self.ttl = ttl
        self.clock = clock
        self.rows: list[AddrRow] | None = None
        self.at: float | None = None
        self.state = ""
        self._warned = ""

    def _warn(self, key: str, msg: str) -> None:
        if self._warned != key:
            logger.warning(msg)
            self._warned = key

    def get(self) -> tuple[list[AddrRow] | None, str]:
        now = self.clock()
        if self.at is not None and now - self.at < self.ttl:
            return (self.rows, self.state) if self.state != "missing" else (None, "missing")
        try:
            rows = parse_rows(self.loader())
        except TabMissing as e:
            self.rows, self.at, self.state = None, now, "missing"
            self._warn("missing", f"택배주소 탭 없음 → 봉투 기능 꺼짐 ({e}) — 탭을 만들면 5분 안에 다시 켜짐")
            return None, "missing"
        except Exception as e:  # noqa: BLE001 — 읽기 실패: 지난 캐시
            if self.rows is not None:
                self._warn("fail", f"택배주소 탭 읽기 실패 → 지난 캐시 사용: {type(e).__name__}: {e}")
                return self.rows, "stale"
            self._warn("fail", f"택배주소 탭 읽기 실패, 캐시 없음 → 봉투 건너뜀 (명세표는 정상): {type(e).__name__}: {e}")
            return None, "fail"
        if self.state != "ok":
            logger.info("택배주소 탭 {}행 읽음", len(rows))
        self.rows, self.at, self.state, self._warned = rows, now, "ok", ""
        return rows, "ok"

    def refresh(self) -> tuple[list[AddrRow] | None, str]:
        """캐시를 버리고 지금 다시 읽기 (실패면 get 과 같이 지난 캐시)."""
        self.at = None
        return self.get()


def sheet_loader(cfg_all: dict, gc=None):
    """임가공 시트 '택배주소' 탭 값을 읽는 함수 (서비스 계정)."""
    ec = cfg_of(cfg_all)

    def load():
        import gspread

        from watcher import sheets_client
        client = gc or sheets_client(cfg_all["common"]["credentials_file"])
        sh = client.open_by_key(cfg_all["sheets"][ec["address_sheet"]]["spreadsheet_id"])
        try:
            ws = sh.worksheet(ec["address_tab"])
        except gspread.exceptions.WorksheetNotFound as e:
            raise TabMissing(ec["address_tab"]) from e
        return ws.get_all_values()
    return load


class TabWriter:
    """택배주소 탭 줄 추가 (서비스 계정). values() = 지금 탭 값(머리글 포함), append(row) = 맨 아래에 한 줄."""

    def __init__(self, cfg_all: dict, gc=None):
        self.cfg_all, self.gc, self._ws = cfg_all, gc, None

    def _sheet(self):
        if self._ws is None:
            from watcher import sheets_client
            ec = cfg_of(self.cfg_all)
            client = self.gc or sheets_client(self.cfg_all["common"]["credentials_file"])
            sh = client.open_by_key(self.cfg_all["sheets"][ec["address_sheet"]]["spreadsheet_id"])
            self._ws = sh.worksheet(ec["address_tab"])
        return self._ws

    def values(self) -> list[list[str]]:
        return self._sheet().get_all_values()

    def append(self, row: list[str]) -> None:
        # 표(A1부터) 바로 아래에 새 행을 끼워 넣음 — 행 수가 모자라도 늘어남
        self._sheet().append_row(row, value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A1")


# ====================================================================== 매칭
@dataclass
class Match:
    row: AddrRow
    side_text: str      # 현황표 이름과 맞아떨어진 쪽 (본문 또는 괄호 안) — 받는 회사 판정용(row_business)
    score: int

    @property
    def print_name(self) -> str:
        """봉투 상호 = 탭 거래처(A열) 글 그대로."""
        return " ".join(self.row.client.split())


def _keyer(master):
    if master is not None:
        return lambda s: master.norm.key(s or "")[0]
    from watcher import compact_name
    return lambda s: compact_name(s or "")[0]


DEFAULT_TAILS = ("본사",)   # 조건 열에 없어도 떼는 괄호 꼬리


def _cmp(text: str | None) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def strip_tails(text: str | None, words) -> tuple[str, list[str]]:
    """'코리아나까조(본사)' → ('코리아나까조', ['본사']). 괄호 안 글이 꼬리 낱말(조건 낱말·본사)이면 뗌."""
    want = {_cmp(w) for w in words if _cmp(w)}
    removed: list[str] = []

    def cut(m):
        if _cmp(m.group(1)) in want:
            removed.append(m.group(1).strip())
            return " "
        return m.group(0)
    out = " ".join(_PAREN_RE.sub(cut, unicodedata.normalize("NFKC", text or "")).split())
    return (out, removed) if out else ((text or "").strip(), [])


def tail_words(rows: list[AddrRow]) -> set[str]:
    return {w for r in rows for w in r.cond_words} | set(DEFAULT_TAILS)


def narrow(matches: list[Match], hay: str) -> list[Match]:
    """이름 매칭 2행 이상 → 조건 낱말이 hay(현황표 거래처 칸·D·E·Q·Y)에 있는 줄, 없으면 조건 칸이 빈 줄.
    어느 쪽도 없으면 그대로 (→ 2곳 멈춤)."""
    if len(matches) < 2:
        return matches
    h = _cmp(hay)
    hit = [m for m in matches if any(_cmp(w) in h for w in m.row.cond_words)]
    if hit:
        return hit
    plain = [m for m in matches if not m.row.cond_words]
    return plain or matches


def select_rows(rows: list[AddrRow], sheet_text: str, official: str | None = None, master=None,
                extra: str = "") -> list[Match]:
    """find_rows + 조건 좁히기. extra = 그 행(묶음)의 D·E·Q·Y 글."""
    return narrow(find_rows(rows, sheet_text, official, master), f"{sheet_text or ''} {extra or ''}")


def find_rows(rows: list[AddrRow], sheet_text: str, official: str | None = None, master=None) -> list[Match]:
    """현황표 거래처 칸(택배 표기 포함 가능) → 맞는 주소 행들 (행마다 하나, 가장 잘 맞는 쪽).
    1) 키가 같음(정확) > 현황표 키가 탭 키로 시작(뒤에 메모가 붙은 표기, 가장 긴 것만)
    2) 1)이 없으면 별칭·마스터 해석: 탭 쪽 이름을 master로 해석한 정식명 == 우리 묶음 정식명(official).
    현황표 쪽은 '택배' 표기와 꼬리 괄호('(본사)' 등 조건 낱말)를 떼고 찾음 (뗀 낱말은 select_rows 조건 판정에)."""
    key = _keyer(master)
    clean, _ = strip_delivery(sheet_text)
    clean, _ = strip_tails(clean, tail_words(rows))
    skeys = {k for k in [key(clean)] + [key(t) for _, t in name_parts(clean)] if k}
    best: dict[int, Match] = {}
    for r in rows:
        for side, txt in name_parts(r.client):
            k = key(txt)
            if not k:
                continue
            if k in skeys:
                score = 10000 + len(k) * 10 + (1 if side == "body" else 0)
            elif len(k) >= 2 and any(s.startswith(k) for s in skeys):
                score = len(k) * 10 + (1 if side == "body" else 0)
            else:
                continue
            if r.rownum not in best or score > best[r.rownum].score:
                best[r.rownum] = Match(r, txt, score)
    if best:
        top = max(m.score for m in best.values())
        exact = top >= 10000
        keep = [m for m in best.values() if (m.score >= 10000) == exact
                and (exact or m.score // 10 == top // 10)]
        return sorted(keep, key=lambda m: m.row.rownum)
    if master is None or not official:
        return []
    want = key(official)
    out = []
    for r in rows:
        for side, txt in name_parts(r.client):
            try:
                res = master.resolve_full(txt)
            except Exception:  # noqa: BLE001
                continue
            if res.name and res.hold is None and key(res.name) == want:
                out.append(Match(r, txt, 1 if side == "body" else 0))
                break
    return out


@dataclass
class Decision:
    kind: str                     # print | none | missing | multi
    match: Match | None = None
    matches: list[Match] = field(default_factory=list)
    marked: bool = False

    @property
    def note(self) -> str:
        return {"missing": NOTE_MISSING, "multi": note_multi(len(self.matches))}.get(self.kind, "")


def decide(matches: list[Match], marked: bool) -> Decision:
    """트리거 판정. 표기 있음: 0행 missing / 2행+ multi / 1행 print.
    표기 없음: 맞는 행 중 택배확실=확실이 없으면 none(탭에 있어도 안 뽑음), 있으면 1행 print / 2행+ multi."""
    if marked:
        if not matches:
            return Decision("missing", marked=True)
        if len(matches) > 1:
            return Decision("multi", matches=matches, marked=True)
        return Decision("print", matches[0], matches, True)
    if not any(m.row.is_sure for m in matches):
        return Decision("none", matches=matches)
    if len(matches) > 1:
        return Decision("multi", matches=matches)
    return Decision("print", matches[0], matches)


# ====================================================================== 봉투 내용
_PHONE_RE = re.compile(r"(?:\+?82[-\s]?)?\(?0\d{1,2}\)?[-.\s]?\d{3,4}[-.\s]?\d{4}|\d{3,4}-\d{4}")


def first_phone(text: str | None) -> str:
    """전화 칸의 첫 번째 번호만. '031-123-4567 / 010-1111-2222' → '031-123-4567'."""
    t = (text or "").strip()
    m = _PHONE_RE.search(t)
    if m:
        return m.group(0).strip()
    return re.split(r"[,/;\n]|\s{2,}", t)[0].strip()


def category(method: str | None) -> str:
    m = (method or "").strip()
    if m == "용달":
        return "용달"
    if m in ("택배", "화물"):
        return "화물/택배"
    return m


def destination(method: str | None, dest: str | None) -> str:
    d = " ".join((dest or "").split())
    if (method or "").strip() == "화물" and "경동" not in d:
        return f"경동 {d}".strip()
    return d


def fare_ours(fare: str | None) -> bool:
    return "우리부담" in re.sub(r"\s+", "", fare or "")


@dataclass
class Content:
    name: str
    phone: str = ""
    dest: str = ""
    category: str = ""
    fare_ours: bool = False


def content_for(match: Match) -> Content:
    r = match.row
    return Content(match.print_name, first_phone(r.phone), destination(r.method, r.dest), category(r.method),
                   fare_ours(r.fare))


# ====================================================================== 배치 (순수 계산 — 테스트 가능)
@dataclass
class Item:
    text: str
    x: float          # pt, 글자 왼쪽
    y: float          # pt, 기준선 (쪽 위에서)
    size: float
    bold: bool = False


class Fonts:
    def __init__(self, regular: Path = FONT_REGULAR, bold: Path = FONT_BOLD):
        import pymupdf
        if not Path(regular).exists() or not Path(bold).exists():
            raise FileNotFoundError(f"글꼴 없음: {regular} / {bold}")
        self.paths = {False: Path(regular), True: Path(bold)}
        self.f = {False: pymupdf.Font(fontfile=str(regular)), True: pymupdf.Font(fontfile=str(bold))}

    def width(self, text: str, size: float, bold: bool = False) -> float:
        return self.f[bold].text_length(text, fontsize=size)

    def asc(self, bold: bool = False) -> float:
        return self.f[bold].ascender

    def desc(self, bold: bool = False) -> float:
        return -self.f[bold].descender


def wrap(text: str, size: float, maxw: float, fonts: Fonts, bold: bool = False) -> list[str]:
    """낱말(공백) 단위 줄바꿈, 한 낱말이 폭보다 길면 글자 단위."""
    lines: list[str] = []
    cur = ""
    for word in (text or "").split():
        trial = f"{cur} {word}" if cur else word
        if fonts.width(trial, size, bold) <= maxw:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        cur = ""
        for ch in word:
            if fonts.width(cur + ch, size, bold) <= maxw or not cur:
                cur += ch
            else:
                lines.append(cur)
                cur = ch
    if cur:
        lines.append(cur)
    return lines


def name_line(c: Content) -> str:
    """오른쪽 아래 1줄: '<상호> (<전화 첫 번호>)' — 전화 없으면 상호만."""
    return f"{c.name} ({c.phone})" if c.phone else c.name


def fit_bottom(lines: list[str], maxw: float, fonts: Fonts) -> tuple[float, list[list[str]]]:
    """오른쪽 아래 줄들(상호줄, 받는곳)을 모두 같은 크기·굵게: 18pt에서 한 줄이라도 폭을 넘으면 0.5pt씩 함께 줄임
    (최소 12pt). 12pt에서도 넘치면 주소(마지막 줄)만 줄바꿈 — 상호줄은 그래도 넘칠 때만(드묾) 안전하게 줄바꿈."""
    size = BOTTOM_PT
    while size > BOTTOM_MIN_PT and any(fonts.width(t, size, True) > maxw for t in lines):
        size = max(BOTTOM_MIN_PT, size - STEP_PT)
    out = [[t] if fonts.width(t, size, True) <= maxw else wrap(t, size, maxw, fonts, True) for t in lines]
    return size, out


def layout(c: Content, cfg: dict | None = None, fonts: Fonts | None = None) -> list[Item]:
    """봉투 내용만 (보조 선·글자 없음). 모든 줄 오른쪽 정렬 (오른쪽 끝 = 봉투 폭 - 오른쪽 여백)."""
    cfg = {**DEFAULTS, **(cfg or {})}
    fonts = fonts or Fonts()
    w_mm, h_mm = cfg["size_mm"]
    m = {**DEFAULTS["margin_mm"], **(cfg.get("margin_mm") or {})}
    W, H = float(w_mm) * MM, float(h_mm) * MM
    R = W - float(m["right"]) * MM
    items: list[Item] = []

    def right(text, y, size, bold):
        items.append(Item(text, R - fonts.width(text, size, bold), y, size, bold))

    # 오른쪽 위 (위에서 아래로): 거래명세표 재중 12 굵게 / 구분 9 / 운임 우리부담이면 9
    top = [(TITLE, TITLE_PT, True)]
    if c.category:
        top.append((c.category, SMALL_PT, False))
    if c.fare_ours:
        top.append((FARE_LINE, SMALL_PT, False))
    y = float(m["top"]) * MM
    for t, s, b in top:
        y += fonts.asc(b) * s
        right(t, y, s, b)
        y += fonts.desc(b) * s + 1.2
    # 오른쪽 아래 (아래에서 위로 쌓음): '<상호> (<전화>)' / 받는곳 — 같은 크기 굵게
    maxw = W - float(m["left"]) * MM - float(m["right"]) * MM
    texts = [t for t in (name_line(c), c.dest) if t]
    if texts:
        size, wrapped = fit_bottom(texts, maxw, fonts)
        y = H - float(m["bottom"]) * MM
        for ln in reversed([ln for grp in wrapped for ln in grp]):
            right(ln, y - fonts.desc(True) * size, size, True)
            y -= (fonts.asc(True) + fonts.desc(True)) * size * 1.08
    return items


@dataclass
class Placement:
    """봉투 좌표(가로로 놓은 봉투: u 긴 변 0..W, v 짧은 변 0..H, pt, 위에서 아래) → 지면 좌표(A4 세로, pt).
    봉투 자리 = 지면 (ox, oy)에서 폭 H x 길이 W 사각형. rotate 0: 봉투 위쪽이 지면 왼쪽, 글이 아래에서 위로 읽힘
    (윈도우 '가로'와 같은 방향). rotate 180: 사각형 안에서 반 바퀴 (봉투 위쪽이 지면 오른쪽, 글이 위에서 아래로)."""
    ox: float
    oy: float
    W: float
    H: float
    rotate: int = 0

    @classmethod
    def of(cls, cfg: dict) -> "Placement":
        w_mm, h_mm = cfg["size_mm"]
        o = {**DEFAULTS["origin_mm"], **(cfg.get("origin_mm") or {})}
        return cls(float(o["x"]) * MM, float(o["y"]) * MM, float(w_mm) * MM, float(h_mm) * MM,
                   int(cfg.get("rotate") or 0) % 360)

    def pt(self, u: float, v: float) -> tuple[float, float]:
        if self.rotate == 180:
            return self.ox + (self.H - v), self.oy + u
        return self.ox + v, self.oy + (self.W - u)

    @property
    def text_angle(self) -> int:
        return 270 if self.rotate == 180 else 90

    @property
    def rect(self) -> tuple[float, float, float, float]:
        """지면 위 봉투 자리 (x0, y0, x1, y1) pt."""
        return self.ox, self.oy, self.ox + self.H, self.oy + self.W


def _new_page(cfg: dict):
    import pymupdf
    pw, ph = cfg.get("paper_mm") or DEFAULTS["paper_mm"]
    doc = pymupdf.open()
    page = doc.new_page(width=float(pw) * MM, height=float(ph) * MM)
    return doc, page


def _fonts_in(page, fonts: Fonts) -> None:
    page.insert_font(fontname="envr", fontfile=str(fonts.paths[False]))
    page.insert_font(fontname="envb", fontfile=str(fonts.paths[True]))


def _draw(page, items: list[Item], fonts: Fonts, place: Placement | None = None, color=(0, 0, 0)) -> None:
    """place 가 있으면 봉투 좌표 글을 봉투 자리 안에 돌려 그림, 없으면 지면 좌표 그대로(똑바로)."""
    import pymupdf
    _fonts_in(page, fonts)
    for it in items:
        x, y = place.pt(it.x, it.y) if place else (it.x, it.y)
        page.insert_text(pymupdf.Point(x, y), it.text, fontname="envb" if it.bold else "envr",
                         fontsize=it.size, color=color, rotate=place.text_angle if place else 0)


def _save(doc, page, path, cfg: dict) -> Path:
    try:
        doc.subset_fonts()
    except Exception:  # noqa: BLE001
        pass
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path), garbage=3, deflate=True)
    doc.close()
    return path


def render(c: Content, path, cfg: dict | None = None, fonts: Fonts | None = None) -> Path:
    """봉투 1장 PDF."""
    cfg = {**DEFAULTS, **(cfg or {})}
    fonts = fonts or Fonts()
    doc, page = _new_page(cfg)
    _draw(page, layout(c, cfg, fonts), fonts, Placement.of(cfg))
    return _save(doc, page, path, cfg)


def sample_content() -> Content:
    return Content(SAMPLE_NAME, "031-000-0000", "경기도 시흥시 견본로 123 (정왕동) 견본산업단지 1동 101호",
                   "화물/택배", True)


def render_test(path, cfg: dict | None = None, fonts: Fonts | None = None) -> Path:
    """시험지 (A4 세로 전체): 10mm 눈금(20mm 진하게) + 20mm 교차점마다 'x,y' 좌표 + 네 변 가장자리 좌표 숫자 +
    지금 origin 의 봉투 자리 테두리(점선) + 견본 내용(실제 배치 그대로). 봉투에 찍으면 봉투 모서리에 걸린 좌표가
    곧 그 모서리의 지면 위 위치 → 왼쪽 위 모서리 좌표 = origin_mm."""
    cfg = {**DEFAULTS, **(cfg or {})}
    fonts = fonts or Fonts()
    doc, page = _new_page(cfg)
    W, H = page.rect.width, page.rect.height
    pw, ph = (int(round(float(v))) for v in (cfg.get("paper_mm") or DEFAULTS["paper_mm"]))
    light, dark = (0.72, 0.72, 0.72), (0.35, 0.35, 0.35)
    for mm in range(0, pw + 1, 10):
        page.draw_line((mm * MM, 0), (mm * MM, H), color=dark if mm % 20 == 0 else light, width=0.4 if mm % 20 == 0 else 0.25)
    for mm in range(0, ph + 1, 10):
        page.draw_line((0, mm * MM), (W, mm * MM), color=dark if mm % 20 == 0 else light, width=0.4 if mm % 20 == 0 else 0.25)
    grid: list[Item] = []
    for x in range(0, pw + 1, 20):           # 교차점 좌표 — 봉투 어느 모서리에도 근처에 하나는 걸림
        for y in range(0, ph + 1, 20):
            grid.append(Item(f"{x},{y}", x * MM + 0.6 * MM, y * MM + 0.6 * MM + fonts.asc() * 5, 5))
    edge: list[Item] = []
    es = 7
    for x in range(10, pw, 10):              # 위·아래 변: x
        t = str(x)
        tx = x * MM - fonts.width(t, es) / 2
        edge += [Item(t, tx, 4 * MM + fonts.asc() * es, es), Item(t, tx, H - 4 * MM, es)]
    for y in range(10, ph, 10):              # 왼쪽·오른쪽 변: y
        t = str(y)
        ty = y * MM + fonts.asc() * es / 2 - 1
        edge += [Item(t, 4 * MM, ty, es), Item(t, W - 4 * MM - fonts.width(t, es), ty, es)]
    _draw(page, grid, fonts, color=(0.45, 0.45, 0.45))
    _draw(page, edge, fonts)
    place = Placement.of(cfg)
    x0, y0, x1, y1 = place.rect
    page.draw_rect((x0, y0, x1, y1), color=(0, 0, 0), width=1.0, dashes="[4 2] 0")
    o = {**DEFAULTS["origin_mm"], **(cfg.get("origin_mm") or {})}
    ew, eh = (float(v) for v in cfg["size_mm"])
    info = [Item(f"점선 = 지금 봉투 자리 origin_mm x {float(o['x']):g}, y {float(o['y']):g} (봉투 {ew:g}x{eh:g}, 회전 "
                 f"{int(cfg.get('rotate') or 0)}) · 시험 {datetime.now():%Y-%m-%d %H:%M}", 8 * MM, eh * MM * 0.42, 8),
            Item("봉투를 숫자가 바로 읽히게 돌려 놓고, 왼쪽 위 모서리에 걸린 좌표 = origin_mm x,y (10mm 눈금으로 끝수까지)",
                 8 * MM, eh * MM * 0.42 + 4.5 * MM, 8)]
    _draw(page, info + layout(sample_content(), cfg, fonts), fonts, place)
    return _save(doc, page, path, cfg)


# ====================================================================== 인쇄
def queue_exists(name: str, api=None) -> bool:
    if not name:
        return False
    if api is None:
        import win32print as api  # noqa: N813
    try:
        names = [p[2] for p in api.EnumPrinters(2 | 4)]   # 로컬 + 연결
    except Exception:  # noqa: BLE001
        return False
    return name in names


_state: dict = {"checked": False, "queue_ok": None, "warned": False}


def startup_check(cfg_all: dict, api=None) -> bool:
    """에이전트 시작 때: 두 큐 확인 → 로그. 봉투 큐가 없으면 WARNING 1줄 + 봉투 기능만 끔(명세표는 정상). → 봉투 큐 있음."""
    st_name, env_name = printer_names(cfg_all)
    try:
        if api is None:
            import win32print as api  # noqa: N813
        default = api.GetDefaultPrinter()
    except Exception as e:  # noqa: BLE001
        default = f"? ({type(e).__name__})"
    st_q = st_name or default
    st_ok = queue_exists(st_q, api)
    ok = queue_exists(env_name, api)
    _state.update(checked=True, queue_ok=ok)
    (logger.info if st_ok else logger.warning)("명세표 프린터 큐 {!r}{} {}", st_q, "" if st_name else " (기본 프린터)",
                                               "있음" if st_ok else "없음")
    if not cfg_of(cfg_all).get("enabled", True):
        logger.info("봉투 기능 꺼짐 (envelope.enabled: false)")
    elif ok:
        logger.info("봉투 프린터 큐 {!r} 있음 → 택배 봉투 자동 출력 켜짐", env_name)
    else:
        logger.warning("봉투 프린터 큐 {!r} 없음 → 봉투 기능 꺼짐 (명세표는 정상) — scripts/setup_envelope_queue.py", env_name)
        _state["warned"] = True
    return ok


def queue_ready(cfg_all: dict, api=None) -> bool:
    """봉투 큐가 쓸 수 있나 — 시작 때 확인 결과, 시작 확인 없이 쓰는 CLI면 그때 확인."""
    if not _state["checked"]:
        _state.update(checked=True, queue_ok=queue_exists(printer_names(cfg_all)[1], api))
    return bool(_state["queue_ok"])


@dataclass
class PrintResult:
    ok: bool
    reason: str = ""
    summary: str = ""


def send(pdf, queue_name: str, cfg: dict | None = None, queue=None, sender=None, wait_sec: float = 60.0) -> PrintResult:
    """봉투 PDF → 봉투 큐 (명세표와 같은 대기열 확인: 들어왔다 빠지거나 스풀러 인쇄 수 증가 = 성공, 60초)."""
    from gyeongri.printer import PrinterQueue, SumatraSender
    cfg = {**DEFAULTS, **(cfg or {})}
    try:
        queue = queue or PrinterQueue(queue_name)
        ready = queue.check_ready()
        sender = sender or SumatraSender(printer=queue_name, settings=cfg.get("print_settings") or None)
    except Exception as e:  # noqa: BLE001
        return PrintResult(False, f"프린터 준비 실패: {type(e).__name__}: {e}"[:80])
    if ready:
        return PrintResult(False, f"프린터 {ready}")
    before = queue.job_ids()
    proc = sender.start(pdf)
    w = queue.watch(before, timeout=wait_sec, appear_timeout=min(30.0, wait_sec))
    rc, err = sender.finish(proc)
    reason = w.reason if w.ok or not err else f"{w.reason} / {err}"
    return PrintResult(w.ok, reason, w.summary())


def pdf_path(cfg: dict, no: str, name: str, now: datetime | None = None) -> Path:
    base = Path(cfg.get("pdf_dir") or "data/envelopes")
    base = base if base.is_absolute() else ROOT / base
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", name or "봉투").strip("_")[:40]
    return base / f"{(now or datetime.now()):%Y%m}" / f"{no}_{safe}.pdf"


# ====================================================================== 명세표 인쇄 뒤 (print_flow.finish 가 부름)
BLOCK_COLUMNS = {"client_text": "TEXT", "envelope_at": "TEXT", "envelope_status": "TEXT"}
_book: AddressBook | None = None
_master = None


def address_book(cfg_all: dict) -> AddressBook:
    global _book
    if _book is None:
        _book = AddressBook(sheet_loader(cfg_all), ttl=float(cfg_of(cfg_all).get("cache_sec") or 300))
    return _book


def client_master(con):
    """거래처 정규화·별칭 (watcher 와 같은 것) — 실패하면 None (그때는 글자 키만)."""
    global _master
    if _master is None:
        try:
            import watcher
            rules = watcher.load_client_rules(watcher.ALIASES_YAML)
            _master = watcher.load_client_master(con, rules=rules)
        except Exception as e:  # noqa: BLE001
            logger.warning("봉투 매칭용 거래처 마스터 못 읽음 — 글자 키만: {}", e)
            return None
    return _master


def _block_info(con, block: dict) -> dict:
    try:
        r = con.execute("SELECT client_text, envelope_at, envelope_status, reg_no FROM issue_file_blocks WHERE block_id=?",
                        (block["block_id"],)).fetchone()
    except Exception:  # noqa: BLE001 — 칸 없음(옛 DB)
        r = None
    return {"client_text": (r[0] if r else None) or "", "envelope_at": r[1] if r else None,
            "envelope_status": r[2] if r else None, "reg_no": (r[3] if r else None) or block.get("reg_no") or ""}


# ====================================================================== 택배주소 탭에 없을 때: 사업자 주소
def business_address(con, reg_no: str | None, client: str | None) -> tuple[str, str] | None:
    """clients 의 사업장 주소·전화 (gyeongri sync 가 경리나라 거래처조회에서 채움). 사업자번호로, 없으면 정식명으로.
    주소가 없거나 서로 다른 주소가 둘 이상이면 None."""
    try:
        rows = []
        if reg_no:
            rows = con.execute("SELECT address, phone FROM clients WHERE reg_no=? AND COALESCE(address, '') != ''",
                               (reg_no,)).fetchall()
        if not rows and client:
            rows = con.execute("SELECT address, phone FROM clients WHERE name=? AND COALESCE(address, '') != ''",
                               (client,)).fetchall()
    except Exception:  # noqa: BLE001 — 칸 없음(옛 DB)
        return None
    addrs = {" ".join(a.split()) for a, _ in rows}
    if len(addrs) != 1:
        return None
    return addrs.pop(), next((t for _, t in rows if t), "")


def row_texts(con, row_ids) -> str:
    """묶음 행들의 D·E·Q(rows.watch_vals)·Y(item_text_seen, 없으면 item_text_agent) 글 — 조건 판정용."""
    import json
    out = []
    for rid in row_ids or []:
        try:
            r = con.execute("SELECT watch_vals, item_text_seen, item_text_agent FROM rows WHERE row_id=?", (rid,)).fetchone()
        except Exception:  # noqa: BLE001 — 칸 없음(옛 DB)
            return " ".join(out)
        if not r:
            continue
        try:
            wv = json.loads(r[0] or "{}")
        except ValueError:
            wv = {}
        out += [str(wv.get(k) or "") for k in ("main_msg", "spec_qty", "pre_note")]
        out.append((r[1] if r[1] is not None else r[2]) or "")
    return " ".join(t for t in out if t)


def row_business(con, m: Match, reg_no: str | None, official: str | None, master=None) -> tuple[str, str] | None:
    """탭 줄의 받는 회사 사업자 주소·전화. 줄 본문이 현황표 거래처 자신이면(본문 쪽으로 맞음) 묶음 사업자번호·정식명,
    다음 공정 회사 줄('인창기업 (코리아나까조)')이면 본문 이름(인창기업)을 마스터로 해석해서."""
    body = next((t for side, t in name_parts(m.row.client) if side == "body"), "")
    if not body or body == m.side_text:
        return business_address(con, reg_no, official)
    name, reg = body, None
    if master is not None:
        try:
            res = master.resolve_full(body)
            if res.name and res.hold is None:
                name, reg = res.name, res.reg_no
        except Exception:  # noqa: BLE001
            pass
    return business_address(con, reg, name)


def fill_blanks(c: Content, m: Match, biz: tuple[str, str] | None) -> Content:
    """탭 받는곳·전화가 빈 칸만 clients 값으로."""
    if biz is None:
        return c
    if not c.dest:
        c.dest = " ".join(biz[0].split())
    if not c.phone:
        c.phone = first_phone(biz[1])
    return c


def business_content(sheet_text: str, address: str, phone: str) -> Content:
    """사업자 주소 봉투: 배송방법 '택배' 취급, 운임 빈칸, 상호 = 현황표 이름에서 '(택배)' 뗀 것."""
    return Content(strip_delivery(sheet_text)[0], first_phone(phone), destination("택배", address), category("택배"), False)


def tab_row(header: list[str], name: str, address: str, phone: str, day) -> list[str]:
    """택배주소 탭 머리글에 맞춘 새 줄: 거래처 / 배송방법 '택배' / 받는곳 / 전화 / 메모 '자동추가 … — 확인 필요'.
    운임·택배확실은 빈칸."""
    cols = header_map(header)
    row = [""] * max(len(header), max(cols.values(), default=0) + 1)
    for k, v in (("client", name), ("method", "택배"), ("dest", address), ("phone", phone),
                 ("memo", AUTO_MEMO.format(day=f"{day:%Y-%m-%d}"))):
        if k in cols:
            row[cols[k]] = v
    return row


def add_tab_row(writer, sheet_text: str, official: str | None, master, name: str, address: str, phone: str,
                day) -> str:
    """탭을 다시 읽어 같은 거래처(본문·괄호·별칭 매칭)가 없을 때만 맨 아래에 줄 추가 → 'added' / 'dup' / 'fail'.
    어떤 예외도 밖으로 안 냄 (봉투·명세표는 그대로)."""
    try:
        values = writer.values()
        if find_rows(parse_rows(values), sheet_text, official, master):
            logger.info("택배주소 탭에 {!r} 이미 있음 — 줄 추가 안 함", name)
            return "dup"
        writer.append(tab_row(values[0], name, address, phone, day))
        logger.info("택배주소 탭 맨 아래에 줄 추가: {} / 택배 / {} / {}", name, address, phone)
        return "added"
    except Exception as e:  # noqa: BLE001
        logger.warning("택배주소 탭 줄 추가 실패 — 봉투·명세표는 정상: {}: {}", type(e).__name__, e)
        return "fail"


def _record(con, block_id: str, status: str, at: str | None = None) -> None:
    try:
        con.execute("UPDATE issue_file_blocks SET envelope_status=?, envelope_at=COALESCE(?, envelope_at)"
                    " WHERE block_id=?", (status, at, block_id))
        con.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("봉투 기록 실패 {}: {}", block_id, e)


def basis_mark(at: datetime, tag: str = "") -> str:
    return f"[봉투 {at:%H:%M}{' ' + tag if tag else ''}]"


def _label(block: dict) -> str:
    return f"{block.get('client') or '?'} {int(block.get('total') or 0):,}"


def after_print(con, cfg_all: dict, blocks: list[dict], wss: dict | None = None, *, book: AddressBook | None = None,
                master=None, sender=None, queue=None, notify: bool = True, now=None, write=None,
                tab_writer=None) -> list[dict]:
    """인쇄 확인된 명세표 묶음들 → 트리거면 봉투 1장씩. 어떤 예외도 밖으로 안 냄 (명세표 흐름은 그대로).
    → [{no, kind, ok, note, mark, pdf, reason, tab}]. write(con, cfg_all, marks, wss) = 시트 쓰기,
    tab_writer = 택배주소 탭 줄 추가(TabWriter) — 테스트는 가짜."""
    try:
        return _after_print(con, cfg_all, blocks, wss, book, master, sender, queue, notify, now, write, tab_writer)
    except Exception as e:  # noqa: BLE001
        logger.exception("봉투 처리 예외 — 명세표는 정상: {}", e)
        return []


def _after_print(con, cfg_all, blocks, wss, book, master, sender, queue, notify, now, write, tab_writer=None) -> list[dict]:
    import notifier
    ec = live_cfg(cfg_all) if blocks else cfg_of(cfg_all)
    if not ec.get("enabled", True) or not blocks:
        return []
    if not queue_ready(cfg_all):
        return []
    book = book or address_book(cfg_all)
    rows, state = book.get()
    if state == "missing" or rows is None:
        return []
    master = master if master is not None else client_master(con)
    _, env_queue = printer_names(cfg_all)
    out, marks = [], []
    for b in blocks:
        info = _block_info(con, b)
        if info["envelope_at"]:
            logger.info("봉투 {} 이미 출력({}) — 다시 안 뽑음", b["no"], info["envelope_at"])
            continue
        text = info["client_text"] or b.get("client") or ""
        _, marked = strip_delivery(text)
        extra = row_texts(con, b.get("row_ids"))
        d = decide(select_rows(rows, text, b.get("client"), master, extra), marked)
        biz = None
        if d.kind == "missing":
            # 사람이 K 누르기 직전에 탭에 넣은 줄 — 캐시를 버리고 즉시 다시 읽어 한 번 더
            refresh = getattr(book, "refresh", None)
            if refresh is not None:
                fresh, _ = refresh()
                if fresh is not None:
                    rows = fresh
                    d = decide(select_rows(rows, text, b.get("client"), master, extra), marked)
                    if d.kind != "missing":
                        logger.info("봉투 {} {!r}: 택배주소 탭 다시 읽어 찾음 ({})", b["no"], text, d.kind)
            if d.kind == "missing":
                biz = business_address(con, info["reg_no"], b.get("client"))
                if biz is not None:
                    d = Decision("biz", marked=True)
        c = None
        if d.kind == "print":
            c = content_for(d.match)
            if not c.dest or not c.phone:   # 탭 받는곳·전화 빈칸 → clients 사업자 주소·전화
                c = fill_blanks(c, d.match, row_business(con, d.match, info["reg_no"], b.get("client"), master))
                if not c.dest:
                    logger.warning("봉투 {} {!r}: 탭 {}행 받는곳 빈칸, clients 주소도 없음", b["no"], text, d.match.row.rownum)
                    d = Decision("missing", marked=d.marked)
        res = {"no": b["no"], "kind": d.kind, "ok": False, "note": "", "mark": "", "pdf": "", "reason": "", "tab": ""}
        if d.kind == "none":
            continue
        head = (b.get("row_ids") or [None])[0]
        if d.kind in ("missing", "multi"):
            res["note"] = d.note
            where = ", ".join(f"{m.row.rownum}행 {m.row.client}" for m in d.matches)
            logger.warning("봉투 {} {} {!r} → {}{}", b["no"], _label(b), text, d.note, f" ({where})" if where else "")
            _record(con, b["block_id"], d.kind)
            if notify:
                notifier.upload_failed(f"{notifier.PREFIX} {d.note}: {_label(b)}")
            marks.append({"block": b, "row_id": head, "note": d.note})
            out.append(res)
            continue
        try:   # 감시견(hangwatch)에 장마다 소식 — 봉투 실패는 장마다 최대 60초
            import hangwatch
            hangwatch.progress(f"봉투 {b['no']}")
        except Exception:  # noqa: BLE001
            pass
        if biz:
            c = business_content(text, *biz)
        at = now or datetime.now()
        try:
            pdf = render(c, pdf_path(ec, b["no"], c.name, at), ec)
            res["pdf"] = str(pdf)
            pr = send(pdf, env_queue, ec, queue=queue, sender=sender)
        except Exception as e:  # noqa: BLE001
            pr = PrintResult(False, f"봉투 만들기 실패: {type(e).__name__}: {e}"[:80])
        res["ok"], res["reason"] = pr.ok, pr.reason
        if biz:
            # 탭 맨 아래에 줄 추가 (같은 거래처 있으면 안 함) — 실패해도 봉투·명세표는 그대로
            res["tab"] = add_tab_row(tab_writer or TabWriter(cfg_all), text, b.get("client"), master, c.name,
                                     biz[0], biz[1], at)
            if res["tab"] == "added" and hasattr(book, "at"):
                book.at = None      # 다음 봉투는 새 줄까지 읽게
        if pr.ok:
            res["mark"] = basis_mark(at, BIZ_TAG if biz else "")
            if biz:
                logger.warning("봉투 {} {} {!r}: 택배주소 탭에 없어 사업자 주소로 출력 → {} / {} (탭 줄 {})",
                               b["no"], _label(b), text, c.dest, c.phone, res["tab"])
                if notify:
                    notifier.upload_failed(f"{notifier.PREFIX} {c.name} 택배주소 탭에 없어 사업자 주소로 봉투 출력"
                                           " — 탭 확인")
            logger.info("봉투 {} {} → {} ({} / {}) {}", b["no"], _label(b), c.name, c.dest, c.phone, pr.summary)
            _record(con, b["block_id"], "ok", at.isoformat(timespec="seconds"))
            marks.append({"block": b, "row_id": head, "basis": res["mark"]})
        else:
            res["note"] = NOTE_FAIL
            logger.warning("봉투 인쇄 실패 {} {}: {} {}", b["no"], _label(b), pr.reason, pr.summary)
            _record(con, b["block_id"], "fail")
            if notify:
                notifier.upload_failed(f"{notifier.PREFIX} 봉투 인쇄 실패({pr.reason}) — 직접 출력: {c.name} ({_label(b)})")
            marks.append({"block": b, "row_id": head, "note": NOTE_FAIL})
        out.append(res)
    if marks:
        try:
            (write or write_marks)(con, cfg_all, marks, wss)
        except Exception as e:  # noqa: BLE001
            logger.warning("봉투 표시 시트 쓰기 실패 — 봉투는 처리됨: {}", e)
    return out


def write_marks(con, cfg_all: dict, marks: list[dict], wss: dict | None = None, gc=None) -> int:
    """묶음 첫 행: 상태 끝 안내(지금 명세표발행완료/인쇄완료일 때만) / 산출근거 맨 앞 '[봉투 HH:MM]'.
    SheetWriter(쓰기 직전 다시 읽고 row_id로 옮겨 씀)에 '지금 칸 글 → 새 글' 함수로 넣음."""
    from watcher import ISSUED_STATES, SheetWriter, put_envelope_mark, sheets_client, split_status, status_cell
    n = 0
    by_sheet: dict[tuple, list[dict]] = {}
    for m in marks:
        if m.get("row_id"):
            by_sheet.setdefault((m["block"]["sheet"], m["block"]["tab"]), []).append(m)
    for (key, tab), ms in by_sheet.items():
        scfg = cfg_all["sheets"][key]
        cols = scfg["columns"]
        writer = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label=key, check=scfg,
                             ai_value=cfg_all["common"].get("author_ai_value", "AI"))
        gid = None
        for m in ms:
            r = con.execute("SELECT row_number, tab_gid FROM rows WHERE row_id=?", (m["row_id"],)).fetchone()
            if r is None:
                continue
            rownum, gid = r[0], r[1] or gid
            if m.get("note"):
                note = m["note"]

                def st(cur, note=note):
                    s, _ = split_status(cur, ISSUED_STATES)
                    return status_cell(s, note) if s in ISSUED_STATES else None
                writer.add(rownum, "status", st, [], row_id=m["row_id"])
            if m.get("basis") and "basis" in cols:
                writer.add(rownum, "basis", lambda cur, mk=m["basis"]: put_envelope_mark(cur, mk), [],
                           row_id=m["row_id"])
        if not writer.items:
            continue
        ws = (wss or {}).get(key)
        if ws is None or getattr(ws, "title", tab) != tab:
            gc = gc or sheets_client(cfg_all["common"]["credentials_file"])
            sh = gc.open_by_key(scfg["spreadsheet_id"])
            ws = sh.get_worksheet_by_id(int(gid)) if gid else sh.worksheet(tab)
        n += writer.flush(ws)
    return n


def count_today(con, day) -> int:
    """일일 요약 '봉투 N장'."""
    try:
        return con.execute("SELECT COUNT(*) FROM issue_file_blocks WHERE envelope_status='ok' AND envelope_at LIKE ?",
                           (day.isoformat() + "%",)).fetchone()[0]
    except Exception:  # noqa: BLE001
        return 0


# ====================================================================== CLI
def cmd_test(cfg_all: dict, size: str | None = None, pdf_only: bool = False, origin: str | None = None) -> int:
    ec = live_cfg(cfg_all)
    if origin:
        try:
            ox, oy = (float(v) for v in origin.replace("x", ",").split(","))
            ec["origin_mm"] = {"x": ox, "y": oy}
        except ValueError:
            print(f"--origin 형식: 52.5,0 (받은 값 {origin!r})")
            return 2
    if size:
        try:
            w, h = (float(v) for v in size.lower().split("x"))
            ec["size_mm"] = [w, h]
        except ValueError:
            print(f"--size 형식: 220x105 (받은 값 {size!r})")
            return 2
    path = ROOT / "data" / "probe" / f"envelope_test_{datetime.now():%Y%m%d_%H%M%S}.pdf"
    render_test(path, ec)
    print(f"봉투 시험지 {path} (A4 {ec['paper_mm'][0]:g}x{ec['paper_mm'][1]:g} 위 봉투 {ec['size_mm'][0]:g}x"
          f"{ec['size_mm'][1]:g}mm, origin {ec['origin_mm']}, 여백 {ec['margin_mm']}, 회전 {ec['rotate']})")
    try:
        from gyeongri.stamp import render_png
        png = render_png(path, path.with_suffix(".png"))
        print(f"미리보기 {png}")
    except Exception as e:  # noqa: BLE001
        print(f"미리보기 PNG 실패: {e}")
    if pdf_only:
        return 0
    return _print_cli(cfg_all, path, ec)


def _print_cli(cfg_all: dict, pdf: Path, ec: dict) -> int:
    from gyeongri import web as gw
    if gw.headless_session():
        import desktop_run
        print(desktop_run.hint("envelope test"))
        return 1
    _, q = printer_names(cfg_all)
    if not queue_exists(q):
        print(f"봉투 프린터 큐 {q!r} 없음 — python scripts/setup_envelope_queue.py")
        return 1
    pr = send(pdf, q, ec)
    print(f"인쇄 {'성공' if pr.ok else '실패(' + pr.reason + ')'} — 큐 {q!r} {pr.summary}")
    return 0 if pr.ok else 1


def cmd_print(cfg_all: dict, con, client: str, pdf_only: bool = False) -> int:
    """수동: 택배주소 탭에서 거래처를 찾아 봉투 1장 (트리거 확인 없이)."""
    ec = live_cfg(cfg_all)
    rows, state = AddressBook(sheet_loader(cfg_all), ttl=0).get()
    if rows is None:
        print(f"택배주소 탭 읽기 {state} — 봉투 안 뽑음")
        return 1
    master = client_master(con)
    official = None
    if master is not None:
        res = master.resolve_full(strip_delivery(client)[0])
        official = res.name if res.hold is None else None
    ms = select_rows(rows, client, official, master)
    if len(ms) != 1:
        print(f"{client!r}: 택배주소 탭 {len(ms)}행 맞음 — 정확히 1행이어야 함"
              + "".join(f"\n  {m.row.rownum}행 {m.row.client}" for m in ms))
        return 1
    c = content_for(ms[0])
    if not c.dest or not c.phone:
        c = fill_blanks(c, ms[0], row_business(con, ms[0], None, official, master))
    path = pdf_path(ec, "manual", c.name)
    render(c, path, ec)
    print(f"{ms[0].row.rownum}행 {ms[0].row.client!r} → 상호 {c.name!r} / 전화 {c.phone!r} / 받는곳 {c.dest!r} / "
          f"구분 {c.category!r}{' / 운임 우리부담' if c.fare_ours else ''}\n봉투 {path}")
    if pdf_only:
        return 0
    return _print_cli(cfg_all, path, ec)
