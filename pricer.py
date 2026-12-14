"""단가 산출 모듈.

v1: 호닝파이프(kind: pipe) — 구글 시트 단가표(price_sheet.py, 5분 캐시 → 지난 캐시 → data/price_table.xlsx 예비)로 결정적 계산.
    단가 규칙은 config/pipe_rules.yaml (pipe_rules.quote — 월말 결산과 같은 계산): 기본표 '삼화호닝', 소관 × 0.9.
    월말 거래처 그룹(대성·삼화연마 / 한국하이드로릭·영성기공)은 그룹 탭 → 없으면 기본표 × 비율, 5m 초과 가산
임가공(kind: job) — pricer_job 사다리(사전단가·동일품) → 미결은 pricer_ai(Claude, 일일 상한).
    confidence high만 견적완료. mid/low는 단가 + '[가견적-mid]'/'[가견적-low]' + 견적확인필요(발행 차단).
    사람이 상태 칸을 비우면 적힌 단가로 '견적완료(사람확인)', 단가를 고치면 고친 값으로 '견적완료(사람수정)'
    (job_quotes 표와 비교). 발행기·watcher는 둘 다 견적완료로 본다 (watcher.QUOTED_STATES)
    → 그 행은 lines(source='sheet')로 즉시 학습 (sheet_lines.py).

watcher가 한 바퀴 돈 뒤 그 결과(snapshot)를 받아 처리한다.
대상: 상태 '확정' + 작성자 빈칸 + 기존건 아님 + 안정화된 보류-미등록 행 (상태는 보류-미등록 그대로·발행 차단,
산출근거 '[가견적-미등록 거래처] …'). 호닝파이프: 단가표로 단가 → 해석되면 다시 계산해 견적완료(보류 중 사람이
고친 단가는 사람수정). 임가공: 거래처 없이 가견적 → 해석되면 재호출 없이 사전단가 → 견적완료, AI → 견적확인필요. 시트 쓰기는 시트당 batch_update 한 번
(agent.py run·issue: watcher와 같은 writer — 사람 '확인'/단가 수정 행은 중간 '확정' 없이 바로 견적완료(사람확인/사람수정)).
"""
from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from loguru import logger

from pricer_job import M_PENDING, RAYDEX_MAX_CONF, raydex_client, raydex_hint, raydex_mark, raydex_similar, split_raydex
from item_text import id_basis_tag
from watcher import (KEEP_MARK, QUOTE_SUFFIX, QUOTED_STATES, RECHECK_RE, ST_HCHECK, ST_QUOTED_EDIT, ST_QUOTED_OK,
                     ST_UNREG, SheetWriter, now_iso, strip_block_tag, with_block_tag)

ROOT = Path(__file__).parent
PRICE_SHEET = "삼화호닝"
SOGWAN_RATE = Decimal("0.9")

ST_CONFIRMED = "확정"
HUMAN_BASIS_RE = re.compile(r"^사람 (?:수정|확인)")  # 사람 확정 행의 산출근거 머리 (process_job)
ST_QUOTED = "견적완료"
ST_CHECK = "견적확인필요"
ST_LEGACY = "기존건-확인필요"
GAGYEON_RE = re.compile(r"^\[가견적-(mid|low)\]\s*")  # 임가공 가견적 표시 (단가는 적되 발행 차단)
# 보류-미등록 묶음 가견적 (호닝파이프 단가표 / 임가공 거래처 없이 사전단가 → AI 최대 mid). 상태는 보류-미등록 그대로
UNREG_TAG = "[가견적-미등록 거래처]"
UNREG_MAX_CONF = "mid"
_PRICE_CELL_RE = re.compile(r"\d[\d,]*(?:/\d[\d,]*)*")


# AI 일시 장애(시간 초과·연결·429·5xx, AiError.transient): 그 행은 이번 바퀴 건너뜀(시트·상태 그대로, WARNING).
# 같은 행 AI_FAIL_MARK번 연속이면 단가 비우고 산출근거 '[AI 응답 없음 — 재시도 중] …' + 견적확인필요 — 그 표시가 있는
# 견적확인필요 행(단가 빈칸)은 다음 바퀴에도 계속 AI를 다시 부른다. 한 바퀴에 일시 장애가 한 번 나면 그 바퀴의 나머지
# AI 행은 부르지 않고 건너뜀(셈 안 함) — 행마다 최대 ~140초(45초×3)씩 쌓여 감시견(4분)을 넘지 않게.
AI_RETRY_TAG = "[AI 응답 없음 — 재시도 중]"
AI_FAIL_MARK = 3


class AiUnavailable(Exception):
    """AI 일시 장애로 이 행을 이번 바퀴 건너뜀. counted=False면 이번 바퀴 앞 행의 장애 때문에 부르지도 않은 것."""

    def __init__(self, reason: str, counted: bool = True):
        super().__init__(reason)
        self.counted = counted


class QuoteDeferred(Exception):
    """③ 견적서: 그 거래처 견적 캐시가 오늘 것이 아니라 바퀴 끝에 다시 읽음 → 이 행은 이번 바퀴 건너뜀 (시트·DB 그대로)."""


HUMAN_KEEP_DAYS = 90  # 이 기간 안의 사람 단가는 재견적 대신 복원 (사양이 같을 때)
HUMAN_METHODS = ("사람수정", "사람확인")

CONF_RANK = {"low": 0, "mid": 1, "high": 2}
CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"   # 다품목 산출근거 품목 번호
# 사람 단가 개수 불일치 / 다품목 견적 불가 표시 (옛 표기 '단가 개수 불일치 (단가 2개 ≠ 품목 3개) | '도 뗌)
_MISMATCH_RE = re.compile(r"^(?:단가 개수 불일치 \([^)]*\)|\[단가 개수 불일치: [^\]]*\]|\[다품목 [^\]]*\]) \| ")


def mismatch_note(n_items: int, n_prices: int) -> str:
    return f"[단가 개수 불일치: 품목 {n_items}, 단가 {n_prices}]"


def merged_note(n_items: int, merged: bool) -> str:
    """갯수 불명 다품목을 사람 단가 하나로 한 품목 처리했을 때 산출근거 표시."""
    return f"한 품목(구경 {n_items}개) | " if merged else ""


def price_count_ok(price: str, n_items: int) -> bool:
    """사람 단가 칸: 숫자 하나(모든 품목 같은 단가) 또는 '/'로 품목 수만큼."""
    return len(price.split("/")) in (1, n_items)


def _job_body(body: str) -> str:
    """산출근거에서 에이전트 표시('[가견적-…]', '단가 개수 불일치 …')를 뗀 본문.
    재확인 표시 '[연마량 -0.3 추가(…) — 단가 재확인] 사람 단가 N 유지'는 사유만 남김 ('연마량 -0.3 추가(…) | …').
    맨 앞 '※레이덱스 유사품 (…) ' 표시는 남김."""
    mark, body = split_raydex(body)
    body = _MISMATCH_RE.sub("", GAGYEON_RE.sub("", body))
    m = RECHECK_RE.match(body)
    return mark + (f"{m.group(1)} | {body[m.end():]}".rstrip(" |") if m else body)


def awaiting_human(body: str) -> bool:
    """단가는 적혀 있고 사람 확인을 기다리는 행: 가견적, 사람 단가 유지 + 재확인 (watcher 견적 이후 변경),
    또는 단가 개수 불일치·다품목 견적 불가 표시 (사람이 단가를 적고 상태 칸을 비워도 단가를 지우지 않고 다시 검사)."""
    body = split_raydex(body)[1]
    return bool(GAGYEON_RE.match(body) or RECHECK_RE.match(body) or _MISMATCH_RE.match(body))


def _strip_human_head(text: str) -> str:
    """산출근거 앞 '사람 수정 …|'·'사람 확인 |' 머리 제거 (다시 사람 표시를 붙일 때 겹치지 않게)."""
    return re.sub(r"^(?:사람 (?:수정|확인)[^|]*(?:\| ?|$))+", "", text or "").strip()


def _fmt_won(price: str) -> str:
    """'25000' → '25,000', '6000/5000' → '6,000/5,000'."""
    return "/".join(f"{int(p):,}" if p.isdigit() else p for p in re.sub(r"[\s,]", "", price or "").split("/"))


def requote_result(rq: dict, price: str, basis: str, status: str) -> tuple[str, str, str]:
    """견적완료 후 큰 변경 재견적 결과 → (단가, 산출근거, 상태).
    high(견적완료) → '연마량 반영 재견적 25,000→32,000 | …'. mid/low → '[가견적-mid] 연마량 반영 재견적 … | …'
    + 견적확인필요. 단가를 못 냄(미결·AI 실패) → 이전 단가 유지 + '[가견적-low] … 실패 — 이전 단가 유지' + 견적확인필요
    (사람이 '확인'/비우면 적힌 이전 단가로 사람확인)."""
    old, kind = rq.get("old_price") or "", rq.get("kind") or "재견적"
    mark, basis = split_raydex(basis)
    if mark:
        p, b, st = requote_result(rq, price, basis, status)
        return p, mark + b, st
    price = "" if price in (None, "") else str(price)
    if not price:
        if not old:
            return price, f"{kind} 실패 | {basis}", ST_CHECK
        return old, f"{gagyeon_tag('low')} {kind} 실패 — 이전 단가 {_fmt_won(old)} 유지 | {basis}", ST_CHECK
    head = f"{kind} {_fmt_won(old) or '없음'}→{_fmt_won(price)}"
    g = GAGYEON_RE.match(basis)
    if g:
        return price, f"{g.group(0)}{head} | {basis[g.end():]}", status
    return price, f"{head} | {basis}", status


def plus_tag(inp) -> str:
    """'+' 누락 추정으로 나눈 다품목 행 → 산출근거 다품목 머리 앞 '[+ 누락 추정: N품목] ' (아니면 '')."""
    from job_parse import plus_inferred
    from pricer_job import _item_src_field

    n = plus_inferred(inp.raw.get(_item_src_field(inp.raw), ""))
    return f"[+ 누락 추정: {n}품목] " if n else ""


def with_hole_tag(basis: str, inp) -> str:
    """산출근거에 '[다홀 N] ' — 맨 앞 (가견적 표시 '[가견적-mid] '가 있으면 그 바로 뒤). 이미 있으면 그대로."""
    from pricer_job import hole_tag

    tag = hole_tag(inp)
    if not tag or tag in basis:
        return basis
    g = GAGYEON_RE.match(basis)
    return f"{g.group(0)}{tag}{basis[g.end():]}" if g else f"{tag}{basis}"


def gagyeon_tag(conf: str) -> str:
    return f"[가견적-{conf}]"


def spec_sig(kind: str, row: list, cols: dict) -> str | None:
    """사람 단가 복원 판정용 사양 서명 (JSON). 임가공: 품목 구간마다 [구경, 공차 하한, 상한, 기장, 수량].
    호닝파이프: [규격, 길이, 수량, 구분]. 난이도·메모·거래처 칸은 안 봄. 사양을 하나도 못 읽으면 None (→ 지문 비교)."""
    def cell(name):
        i = cols.get(name)
        return str(row[i - 1]).strip() if i and i - 1 < len(row) else ""

    if kind == "pipe":
        key = size_key(cell("size"))
        if key is None:
            return None
        return json.dumps([key, re.sub(r"\s+", "", cell("length")).lower(), re.sub(r"\s+", "", cell("qty")),
                           re.sub(r"[\s.]", "", cell("pipe_type")).upper()], ensure_ascii=False)
    from pricer_job import JobInput, split_items

    items = split_items(JobInput.from_sheet_row(row, cols, "", ""))
    sig = [[i.dia, i.tol_lo, i.tol_hi, i.length, i.qty] for i in items]
    if not any(s[0] is not None or (s[3] and s[4]) for s in sig):
        return None
    return json.dumps(sig)


def norm_price_cell(text) -> str:
    """'61,000' → '61000', '40,000 / 25,000' → '40000/25000'. 단가 모양이 아니면 ''."""
    s = re.sub(r"\s+", "", str(text or ""))
    return s.replace(",", "") if _PRICE_CELL_RE.fullmatch(s) else ""

H_P = "H.P"
SOGWAN = "소관"

_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[xX×*/]\s*(\d+(?:\.\d+)?)")


class QuoteError(ValueError):
    """견적확인필요 사유."""


@dataclass(frozen=True)
class PriceEntry:
    key: str            # '45x55'
    per_m: Decimal      # 1M당 단가 (원)
    factor: Decimal     # 가격인상 상수
    per_m_sogwan: Decimal | None = None   # 1M당 소관가격 (한국유압/영성기공 표) — 있으면 소관은 이 값, ×0.9 안 함


# ---------------------------------------------------------------- 파싱
def _num(s: str) -> str:
    """'45.0' → '45', '76.30' → '76.3'"""
    d = Decimal(s).normalize()
    return format(d, "f")


def size_key(text) -> str | None:
    """'45x55' / '45X55' / '45*55' / '45/55' / '25x33(32)' → '45x55' (괄호 부분 무시)."""
    if text is None:
        return None
    s = re.sub(r"\(.*?\)", "", str(text))
    m = _SIZE_RE.search(s)
    if not m:
        return None
    return f"{_num(m.group(1))}x{_num(m.group(2))}"


def parse_length(text) -> Decimal:
    s = str(text or "").replace(",", "").strip().lower()
    s = re.sub(r"\s*(mm|l)$", "", s)
    try:
        v = Decimal(s)
    except Exception:
        raise QuoteError(f"길이 파싱 실패({text!r})") from None
    if v <= 0:
        raise QuoteError(f"길이 파싱 실패({text!r})")
    return v


def parse_qty(text) -> int:
    s = str(text or "").replace(",", "").strip()
    m = re.fullmatch(r"(\d+)\s*(개|ea|EA|본|pcs|PCS)?", s)
    if not m or int(m.group(1)) <= 0:
        raise QuoteError(f"수량 파싱 실패({text!r})")
    return int(m.group(1))


def parse_pipe_type(text) -> str:
    raw = str(text or "").strip()
    if not raw:
        raise QuoteError("구분(H.P/소관) 없음")
    if "소관" in raw:
        return SOGWAN
    compact = re.sub(r"[\s.]", "", raw).upper()
    if compact == "HP" or "호닝" in raw:
        return H_P
    raise QuoteError(f"구분(H.P/소관) 인식 불가({raw!r})")


def round10(v: Decimal) -> int:
    """10원 단위 반올림."""
    return int((v / 10).quantize(Decimal(1), rounding=ROUND_HALF_UP) * 10)


# ---------------------------------------------------------------- 단가표
def load_price_table(path: str | Path, tab: str = PRICE_SHEET) -> dict[str, PriceEntry]:
    """data/price_table.xlsx 예비 단가표 한 탭 (기본 '삼화호닝': A 규격, D 상수, E 1M당) — price_sheet.LAYOUTS 열 배치."""
    import price_sheet

    return price_sheet.load_xlsx(Path(path), tab, price_sheet.LAYOUTS[tab])


def quote_pipe(table: dict[str, PriceEntry], size, length, qty, pipe_type) -> tuple[int, str]:
    """(단가, 산출근거). 실패 시 QuoteError(사유)."""
    kind = parse_pipe_type(pipe_type)
    key = size_key(size)
    if key is None:
        raise QuoteError(f"규격 파싱 실패({size!r})")
    entry = table.get(key)
    if entry is None:
        raise QuoteError(f"단가표에 규격 없음({key})")
    length_mm = parse_length(length)
    parse_qty(qty)

    own_sogwan = kind == SOGWAN and entry.per_m_sogwan is not None
    base = entry.per_m_sogwan if own_sogwan else entry.per_m
    rate = SOGWAN_RATE if kind == SOGWAN and not own_sogwan else Decimal(1)
    price = round10(base * entry.factor * length_mm / 1000 * rate)

    per_m = f"{base:,.0f}" if base == base.to_integral() else f"{base:,}"
    basis = f"단가표 {key} {per_m}/m{'(소관)' if own_sogwan else ''} × {_num(str(length_mm))}mm"
    if entry.factor != 1:
        basis += f" × 상수 {_num(str(entry.factor))}"
    if kind == SOGWAN and not own_sogwan:
        basis += " × 0.9(소관)"
    return price, basis


# ---------------------------------------------------------------- 시트 처리
class Pricer:
    def __init__(self, cfg: dict, con, dry_run: bool = False):
        self.cfg = cfg
        self.con = con
        self.dry_run = dry_run
        self._price_tables = None
        self._y_touched: set = set()       # 이번 process_job 바퀴에 Y를 다룬 행
        self._y_backfilled: set = set()    # 첫 바퀴 Y 채우기를 마친 탭 (key, 견적 탭 여부)
        self.quote_sync = None             # gyeongri.quotes_sync.QuoteSync (agent run 이 붙임) — ③ 캐시 다시 읽기 요청
        self._quote_judge = None

    def price_tables(self, scfg: dict):
        """구글 시트 단가표 (price_sheet.PriceTables — 5분 캐시, 실패 시 지난 캐시 → xlsx 예비)."""
        if self._price_tables is None:
            import price_sheet
            reader = price_sheet.sheet_reader(self.cfg) if scfg.get("price_sheet_id") else None
            self._price_tables = price_sheet.PriceTables(scfg, reader)
        return self._price_tables

    def table_for(self, scfg: dict, client: str = "") -> dict[str, PriceEntry]:
        """거래처별 단가표 (빈칸·매핑에 없는 거래처 → 기본 '삼화호닝')."""
        return self.price_tables(scfg).for_client(client)[1]

    def quote_row(self, scfg: dict, client: str, size, length, qty, pipe_type) -> tuple[int, str]:
        """config/pipe_rules.yaml 규칙으로 (단가, 산출근거) — 월말 결산(month_end)과 같은 계산. 실패는 QuoteError."""
        import price_sheet
        import pipe_rules
        rules = pipe_rules.load()
        default_tab = rules.get("default_table") or price_sheet.DEFAULT_TAB

        def tables(tab):   # 기본표는 table_for(scfg) — 테스트가 갈아 끼우는 자리
            if tab == default_tab:
                return self.table_for(scfg)
            return pipe_rules.tables_from(self.price_tables(scfg))(tab)
        q = pipe_rules.quote(rules, tables, client, size, length, qty, pipe_type)
        return q.price, q.basis

    def table_of_row(self, scfg: dict, client: str) -> dict[str, PriceEntry]:
        """행 거래처의 표 — 거래처별 표 매핑에 걸리는 거래처만 따로 찾고, 나머지는 table_for(scfg)."""
        import price_sheet
        tab = price_sheet.tab_for_client(scfg, client)
        if tab == (scfg.get("price_default_tab") or price_sheet.DEFAULT_TAB):
            return self.table_for(scfg)
        return self.table_for(scfg, client)

    @staticmethod
    def writer_for(snap: dict, cols: dict, scfg: dict, label: str):
        """(writer, watcher와 같이 쓰는지, 시작 시 쌓인 쓰기 수). agent.py run은 watcher writer를 같이 써서
        watcher의 중간 상태('확정')가 이 단계의 최종 상태로 덮인 채 한 번에 써짐."""
        w = snap.get("writer")
        if w is not None:
            return w, True, len(w)
        w = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label, check=scfg)
        w.quote = bool(snap.get("quote"))
        return w, False, 0

    def flush_own(self, writer, shared: bool, base: int, snap: dict) -> str:
        if shared:
            return f" 쓰기 대기={len(writer) - base} (watcher와 함께 씀)"
        if self.dry_run:
            return f" (dry-run, 미기록 쓰기 {len(writer)}건)"
        return f" 쓰기={writer.flush(snap['ws'], self.dry_run)}"

    def run_once(self, snapshots: dict[str, dict]) -> None:
        self._ai_down = None   # 이번 바퀴 AI 일시 장애 사유 (있으면 나머지 AI 행은 건너뜀)
        for key, scfg in self.cfg["sheets"].items():
            kind = scfg.get("kind")
            if kind not in ("pipe", "job") or key not in snapshots:
                continue
            try:
                if kind == "pipe":
                    self.process_pipe(key, scfg, snapshots[key])
                else:
                    self.process_job(key, scfg, snapshots[key])
            except Exception:
                logger.exception("pricer sheet={} 처리 실패", key)
        for key, scfg in self.cfg["sheets"].items():
            # 임가공 '견적' 탭 (watcher.QUOTE_SUFFIX 스냅샷): 견적·사람 확인·즉시 학습만 — 당월 탭과 같은 process_job
            qsnap = snapshots.get(key + QUOTE_SUFFIX)
            if scfg.get("kind") != "job" or qsnap is None:
                continue
            try:
                self.process_job(key, scfg, qsnap)
            except Exception:
                logger.exception("pricer sheet={} 견적 탭 처리 실패", key)
        if not self.dry_run:
            self.con.commit()

    def process_pipe(self, key: str, scfg: dict, snap: dict) -> None:
        cols = scfg["columns"]
        label = snap.get("label", key)
        # 쓰기는 row_id 기준 — watcher가 읽은 뒤 행이 삭제·이동되면 새 위치로, 내용이 바뀌었으면 보류
        writer, shared, base = self.writer_for(snap, cols, scfg, label)
        counts = Counter()

        def cell(row, name):
            return row[cols[name] - 1].strip()

        for r in snap["rows"]:
            # 동명확인: 기본 쪽 거래처로 가견적만 (동명확인에 막 들어온 바퀴에 한 번). 상태는 동명확인 그대로
            # → 견적완료가 안 되므로 발행 대상이 아님. 거래처 칸을 고치면 watcher가 확정 → 여기서 정식 견적.
            hcheck = r["status"] == ST_HCHECK and r.get("needs_quote")
            # 보류-미등록 (안정화 뒤): 단가표로 단가·산출근거만, 상태는 보류-미등록 그대로 (발행 차단)
            unreg = r["status"] == ST_UNREG and r.get("unreg_quote")
            if ((r["status"] != ST_CONFIRMED and not hcheck and not unreg) or r["author"] or r.get("legacy")
                    or r.get("protected")):  # protected: 재시작 첫 바퀴 보호 행
                continue
            row, rownum = r["row"], r["rownum"]
            rowref = f"{rownum} id={r['row_id']}"  # 로그 'row=59 id=1cce60ff' (정체는 id)

            def set_cell(rownum, name, value, row=row, r=r):
                writer.add(rownum, name, value, row, row_id=r["row_id"], expect_fp=r.get("fp"))

            tag = r.get("block_tag") or ""
            price_cell, body = cell(row, "unit_price"), strip_block_tag(cell(row, "basis"))
            row_client = r.get("client_resolved") or cell(row, "client")

            def quote_row(row=row, row_client=row_client):
                return self.quote_row(scfg, row_client, cell(row, "size"), cell(row, "length"),
                                      cell(row, "qty"), cell(row, "pipe_type"))

            def set_basis(text, tag=tag):
                set_cell(rownum, "basis", with_block_tag(tag, text) if tag else text)

            prev = self.job_quote_get(r["row_id"]) if body.startswith(UNREG_TAG) else None
            same_fp = prev is not None and prev[1] == (r.get("fp") or "")
            if unreg:
                if (price_cell and not body) or same_fp:
                    continue  # 사람이 적은 가격 / 이미 가견적함 (보류 중 사람이 고친 단가는 해제 때 사람수정)
                try:
                    price, basis = quote_row()
                    method = "단가표"
                except QuoteError as e:
                    price, basis, method = "", str(e), "실패"
                basis = f"{UNREG_TAG} {basis}"
                set_cell(rownum, "unit_price", price)
                set_basis(basis)
                self.job_quote_put(r["row_id"], price, r.get("fp"), method, "", basis)
                counts["미등록가견적"] += 1
                logger.info("pricer sheet={} row={} client={} {} : 가견적 {} ({})", label, rowref,
                            cell(row, "client"), ST_UNREG, f"{price:,}" if price else "-", basis)
                continue
            human_price = norm_price_cell(price_cell)
            if same_fp and r["status"] == ST_CONFIRMED and human_price and human_price != (prev[0] or ""):
                # 보류-미등록 가견적 행의 거래처가 해석됨 + 보류 중 사람이 단가를 고침 → 그 값으로
                new_status, msg = ST_QUOTED_EDIT, f"보류-미등록 해제, 사람 단가 {price_cell} 유지"
                basis = f"사람 수정 {price_cell} (에이전트 {prev[0] or '없음'}) | {body[len(UNREG_TAG):].lstrip()}"
                set_basis(basis)
                self.job_quote_human(r["row_id"], human_price, r.get("fp"), "사람수정", basis,
                                     spec_sig("pipe", row, cols))
            # 산출근거의 묶음 표시는 watcher가 붙인 것 — 그것만 있으면 근거 없는 것으로 봄
            elif price_cell and not body:
                # 사람이 적은 가격 → 건드리지 않음
                new_status, msg = ST_QUOTED, "사람 입력 가격 유지"
            elif restored := self.human_restore(r["row_id"], r.get("fp"), spec_sig("pipe", row, cols)):
                # 다시 계산하려는데 90일 이내 사람 단가 + 사양 같음 → 그 단가로 견적완료(사람수정)
                hp, day, old_basis = restored
                new_status = ST_QUOTED_EDIT
                basis = self.restored_basis(hp, day, old_basis)
                if norm_price_cell(price_cell) != hp:
                    set_cell(rownum, "unit_price", int(hp) if hp.isdigit() else hp)
                set_basis(basis)
                self.job_quote_human(r["row_id"], hp, r.get("fp"), "사람수정", basis, spec_sig("pipe", row, cols))
                msg = f"사람 단가 {hp} 복원 ({day} 사람 확정, 사양 같음 — 다시 계산 안 함)"
            else:
                try:
                    price, basis = quote_row()
                    if body.startswith(UNREG_TAG):  # 보류-미등록 가견적 행의 거래처가 해석됨 → 다시 계산해 확정
                        basis += " | 거래처 등록 후 확정"
                    set_cell(rownum, "unit_price", price)
                    set_basis(basis)
                    new_status, msg = ST_QUOTED, f"{price:,} ({basis})"
                except QuoteError as e:
                    set_cell(rownum, "unit_price", "")
                    set_basis(str(e))
                    new_status, msg = ST_CHECK, str(e)
            if hcheck:
                new_status = ST_HCHECK  # 단가만 적고 발행 보류
                msg += " (동명확인 — 발행 안 함)"
            else:
                set_cell(rownum, "status", new_status)
            counts[new_status] += 1
            r["status"] = new_status
            logger.info("pricer sheet={} row={} client={} {} : {}", label, rowref, cell(row, "client"), new_status, msg)
            if not self.dry_run:
                self.con.execute("UPDATE rows SET status=? WHERE row_id=?", (new_status, r["row_id"]))

        tail = self.flush_own(writer, shared, base, snap)
        logger.info("pricer sheet={} 견적완료={} (사람수정 {} 사람확인 {}) 견적확인필요={} 동명확인가견적={} 미등록가견적={}{}",
                    label, sum(counts[s] for s in QUOTED_STATES), counts[ST_QUOTED_EDIT], counts[ST_QUOTED_OK],
                    counts[ST_CHECK], counts[ST_HCHECK], counts["미등록가견적"], tail)

    # ------------------------------------------------------------ 임가공 (kind: job)
    def job_index(self):
        """DB lines(kind=job) 색인. 줄 수·마지막 id(import 후)나 client_aliases.yaml material_separate가 바뀌면 다시 만든다."""
        from cases import LineIndex, _has_unreg, load_job_lines, load_unreg_lines, material_separate_regs

        mat = material_separate_regs()
        n_unreg = "SUM(unreg IS NOT NULL)" if _has_unreg(self.con) else "0"   # 연결되면 줄 수가 같아도 다시 만듦
        key = (*self.con.execute(f"SELECT COUNT(*), MAX(id), {n_unreg} FROM lines WHERE kind='job'").fetchone(), mat)
        if getattr(self, "_job_index", None) is None or self._job_index[0] != key:
            self._job_index = (key, LineIndex.build(load_job_lines(self.con, material_separate=mat),
                                                    load_unreg_lines(self.con)))
        return self._job_index[1]

    def ai(self):
        """AiPricer (처음 필요할 때 생성). 만들 수 없으면 None → 미결 행은 견적확인필요."""
        if getattr(self, "_ai", None) is None:
            try:
                from pricer_ai import AiPricer

                self._ai = AiPricer(source="ops")
            except Exception as e:  # 키 없음·규칙 파일 없음 등
                logger.warning("AI 견적기 준비 실패 → 미결 행은 견적확인필요: {}", e)
                self._ai = False
        return self._ai or None

    def _ai_gate(self) -> None:
        """이번 바퀴에 이미 AI 일시 장애 → 부르지 않고 건너뜀."""
        if getattr(self, "_ai_down", None):
            raise AiUnavailable(f"이번 바퀴 AI 장애({self._ai_down})로 건너뜀", counted=False)

    def _ai_failed(self, e) -> None:
        """AiError → 일시 장애면 AiUnavailable (이번 바퀴 나머지 AI 행도 건너뜀), 아니면 그대로 돌아가 견적확인필요."""
        if getattr(e, "transient", False):
            self._ai_down = str(e)
            raise AiUnavailable(str(e)) from e

    def ai_skip(self, r: dict, label: str, rownum: int, client: str, e: AiUnavailable) -> bool:
        """AI 일시 장애로 건너뛴 행 기록 → 이번이 AI_FAIL_MARK번째 연속이면 True (표시할 차례)."""
        if not e.counted:
            return False
        fails = self.__dict__.setdefault("_ai_fails", {})
        n = fails[r["row_id"]] = fails.get(r["row_id"], 0) + 1
        rowref = f"{rownum} id={r['row_id']}"
        if n == AI_FAIL_MARK:
            logger.warning("pricer sheet={} row={} client={} AI 응답 없음 {}회 연속 ({}) → 견적확인필요 '{}' 표시,"
                           " 다음 바퀴에도 계속 시도", label, rowref, client, n, e, AI_RETRY_TAG)
            return True
        if n < AI_FAIL_MARK or n % 20 == 0:
            logger.warning("pricer sheet={} row={} client={} AI 응답 없음 ({}회 연속): {} → 이번 바퀴 건너뜀 (상태 그대로)",
                           label, rowref, client, n, e)
        return False

    def ai_ok(self, row_id) -> None:
        self.__dict__.setdefault("_ai_fails", {}).pop(row_id, None)

    # 에이전트가 적은 임가공 단가·그때 지문 — 사람이 상태를 비웠는지/단가를 고쳤는지 판정용.
    # price·fp는 마지막으로 확인된 단가(사람 확정 뒤엔 사람 단가) — 판정용.
    # agent_*는 에이전트 견적 그대로 남기고 human_*는 사람 확정 단가 → "에이전트 vs 사람" 교정 세션 재료.
    # human_spec·human_fp: 사람 확정 때의 사양 서명(spec_sig)·지문 — 재견적 대신 사람 단가 복원 판정 (human_restore)
    # 표 정의: 모듈 끝 JOB_QUOTES_CREATE / JOB_QUOTES_EXTRA / ensure_job_quotes

    def _job_quotes_table(self) -> None:
        """런타임 확인만 (만들기·칸 추가는 시작 때 schema.migrate → ensure_job_quotes)."""
        if getattr(self, "_jq_ready", False):
            return
        import dbmigrate
        dbmigrate.require(self.con, JOB_QUOTES_CREATE, {"job_quotes": JOB_QUOTES_EXTRA}, "pricer.job_quotes")
        self._jq_ready = True

    def job_quote_get(self, row_id) -> tuple[str, str] | None:
        """(에이전트가 적은 단가, 그때 행 지문) 또는 None."""
        self._job_quotes_table()
        return self.con.execute("SELECT price, fp FROM job_quotes WHERE row_id=?", (row_id,)).fetchone()

    def job_agent_price(self, row_id) -> str:
        """에이전트가 처음 적은 단가 (job_quotes.agent_price, 사람 확정 뒤에도 그대로). 없으면 ''."""
        self._job_quotes_table()
        got = self.con.execute("SELECT agent_price FROM job_quotes WHERE row_id=?", (row_id,)).fetchone()
        return (got[0] or "") if got else ""

    def job_quote_put(self, row_id, price, fp, method="", conf="", basis="") -> None:
        """에이전트 견적 기록 (agent_*도 같은 값, human_* 비움)."""
        if self.dry_run:
            return
        from datetime import datetime

        self._job_quotes_table()
        p = norm_price_cell(price)
        self.con.execute("INSERT OR REPLACE INTO job_quotes(row_id, price, fp, method, confidence, basis, quoted_at,"
                         " agent_price, agent_method, agent_conf, human_price, human_at)"
                         " VALUES (?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                         (row_id, p, fp or "", method, conf or "", basis, datetime.now().isoformat(timespec="seconds"),
                          p, method, conf or ""))

    def job_quote_human(self, row_id, price, fp, method, basis, spec=None) -> None:
        """사람 확정 기록: price·fp·method·basis는 사람 것으로, agent_*는 그대로 두고 human_price·human_at 기록.
        spec(spec_sig)·fp는 human_spec·human_fp로도 남김 → 나중에 재견적이 일어나도 사양이 같으면 이 단가로 복원."""
        if self.dry_run:
            return
        from datetime import datetime

        self._job_quotes_table()
        p, ts = norm_price_cell(price), datetime.now().isoformat(timespec="seconds")
        self.con.execute("UPDATE job_quotes SET price=?, fp=?, method=?, confidence='', basis=?, quoted_at=?,"
                         " human_price=?, human_at=?, human_spec=?, human_fp=? WHERE row_id=?",
                         (p, fp or "", method, basis, ts, p, ts, spec, fp or "", row_id))

    def human_restore(self, row_id, fp, spec) -> tuple[str, str, str] | None:
        """재견적하려는 행에 HUMAN_KEEP_DAYS 이내 사람 단가가 있고 사양이 같으면 (사람 단가, 확정일, 그때 산출근거).
        사양 비교: 둘 다 spec_sig가 있으면 서명 비교 (난이도·메모·거래처 칸 변경은 무관), 아니면 지문 비교
        (human_fp, 예전 기록은 사람 확정 행의 fp)."""
        from datetime import datetime, timedelta

        self._job_quotes_table()
        got = self.con.execute("SELECT human_price, human_at, human_spec, human_fp, fp, method, basis FROM job_quotes"
                               " WHERE row_id=?", (row_id,)).fetchone()
        if not got or not got[0] or not got[1]:
            return None
        hp, at, hspec, hfp, qfp, method, basis = got
        if at < (datetime.now() - timedelta(days=HUMAN_KEEP_DAYS)).isoformat(timespec="seconds"):
            return None
        if hspec and spec:
            same = hspec == spec
        else:
            same = (hfp or (qfp if method in HUMAN_METHODS else "")) == (fp or "") and bool(fp)
        return (hp, at[:10], basis or "") if same else None

    def agent_reuse(self, row_id, fp, status) -> tuple[str, str, str] | None:
        """확정 행인데 지난 에이전트 견적의 지문이 지금과 같음 (재견적 메모 없음) → (단가, 산출근거, 상태) 그대로.
        내용이 안 바뀌었으면 같은 견적 — AI를 다시 부르지 않음 (재시작·상태 칸 지워짐 등). 단가를 못 낸 기록은 다시 견적."""
        if status != ST_CONFIRMED or not fp or self.requote_get(row_id):
            return None
        self._job_quotes_table()
        got = self.con.execute("SELECT price, fp, method, confidence, basis FROM job_quotes WHERE row_id=?",
                               (row_id,)).fetchone()
        if not got:
            return None
        price, qfp, method, conf, basis = got
        basis = basis or ""
        if qfp != fp or not price or method in HUMAN_METHODS or basis.startswith(UNREG_TAG):
            return None
        return price, basis, (ST_QUOTED if conf == "high" and not GAGYEON_RE.match(split_raydex(basis)[1])
                              else ST_CHECK)

    def requote_clear(self, row_id) -> None:
        if self.dry_run:
            return
        try:
            self.con.execute("UPDATE rows SET requote=NULL WHERE row_id=? AND requote IS NOT NULL", (row_id,))
        except sqlite3.OperationalError:  # rows 표가 없는 DB (pricer 단독 테스트)
            pass

    @staticmethod
    def restored_basis(hp: str, day: str, old_basis: str) -> str:
        """복원 산출근거: '사람 수정 60000/50000 (복원: 2026-11-26 사람 단가, 사양 같음 — AI 호출 없음) | 그때 근거'."""
        tail = old_basis.split(" | ", 1)[1] if HUMAN_BASIS_RE.match(old_basis) and " | " in old_basis else old_basis
        tail = re.sub(r"^(?:사람 (?:수정|확인)[^|]*\| ?)+", "", _job_body(tail)).strip()
        head = f"사람 수정 {hp} (복원: {day} 사람 단가, 사양 같음 — AI 호출 없음)"
        return f"{head} | {tail}" if tail else head

    def learn_sheet_row(self, r: dict, row: list, cols: dict, title: str, unreg: bool = False) -> None:
        """사람이 확정한 임가공 행 → lines(source='sheet') 즉시 추가 (sheet_lines). 줄을 못 만들면 로그만.
        unreg=True: 보류-미등록 행 — 묶음 거래처 칸 표기로, 사업자번호 없이 (등록되면 link_unreg_lines가 연결)."""
        if self.dry_run:
            return
        from issuer.excel_upload import LineCtx, LineError, block_date, job_lines
        import sheet_lines

        if unreg:
            client, reg_no = r.get("client_text") or "", ""
        else:
            client, reg_no = r.get("client_resolved") or "", r.get("client_reg_no") or ""
        if not client:
            return
        try:
            day = block_date(r.get("block_date") or "", title)
            get = lambda name: (row[cols[name] - 1].strip() if cols.get(name) and cols[name] - 1 < len(row) else "")
            lines = job_lines(get, LineCtx(client, reg_no, day, self.job_index()))
        except LineError as e:
            logger.warning("시트 확정 줄 학습 건너뜀 row_id={} 거래처={}: {}", r["row_id"], client, e)
            return
        n = sheet_lines.add_sheet_lines(self.con, r["row_id"], client, reg_no, day, lines,
                                        note=sheet_lines.UNREG_NOTE if unreg else "시트 확정", unreg=unreg)
        logger.info("시트 확정 줄 학습 row_id={} 거래처={}{} {} 줄 {}", r["row_id"], client,
                    " (미등록 — 사업자번호 없음)" if unreg else "", day, n)

    def quote_job_row(self, inp, index, cutoff, max_conf=None) -> tuple[str, str, str, str, str]:
        """JobInput → (단가 칸, 산출근거, 상태, method, confidence). 사다리 → 미결이면 Claude.
        confidence high만 견적완료, mid/low는 '[가견적-mid/low]' + 견적확인필요, 실패는 단가 없이 견적확인필요.
        max_conf: AI 결과 confidence 상한 (보류-미등록 가견적 → mid). 사다리의 max_conf와 둘 중 낮은 쪽."""
        from pricer_job import multi_problem, split_items

        segs = split_items(inp)
        if len(segs) > 1 and (problem := multi_problem(inp.raw)):
            # 품목 4개 이상 / 품목별 수량 모름 → 견적하지 않음 (AI 비용 없음), 사람이 줄을 나누거나 수량을 적게
            src = inp.raw.get("spec_qty") or inp.raw.get("main_msg")
            return "", f"{problem} | {plus_tag(inp)}다품목 {len(segs)}품목: {src}", ST_CHECK, "다품목", ""
        rx_client = raydex_client(self.cfg)
        rx = [raydex_similar(s, index, cutoff, rx_client) for s in segs] if rx_client else [None] * len(segs)
        if any(rx):
            ln = next(x for x in rx if x)
            logger.info("레이덱스 유사품 거래처={} 입력 {!r} → {} (최대 {})", inp.client or "-",
                        inp.raw.get("spec_qty") or inp.raw.get("main_msg"), raydex_mark(ln).strip(), RAYDEX_MAX_CONF)
        if len(segs) > 1:
            out = self.quote_job_multi(inp, segs, index, cutoff, rx, max_conf)
        else:
            out = self._quote_job_one(inp, index, cutoff, max_conf, rx[0])
            if inp.holes > 1:   # 다홀품: 산출근거 앞 '[다홀 N]' (가견적 표시가 있으면 그 뒤 — 사람 확인 판정 유지)
                out = (out[0], with_hole_tag(out[1], inp)) + tuple(out[2:])
        if not any(rx):
            return out
        price, basis, status, method, conf = out
        if status == ST_QUOTED:  # high → 최대 mid: 사람이 단가를 정하게
            conf, status = RAYDEX_MAX_CONF, ST_CHECK
            basis = f"{gagyeon_tag(conf)} {re.sub(r' [|] high$', ' | ' + conf, basis)}"
        return price, raydex_mark(next(x for x in rx if x)) + basis, status, method, conf

    def _quote_job_one(self, inp, index, cutoff, max_conf=None, rx=None) -> tuple[str, str, str, str, str]:
        """품목 하나 견적 (quote_job_row 참고). rx: 레이덱스 유사품 줄 → AI 프롬프트 참고 문구 + 최대 mid."""
        from pricer_ai import AiError
        from pricer_job import M_PENDING, quote_ladder

        q = quote_ladder(inp, index, cutoff)
        if q.method == M_PENDING and q.no_history and (got := self.quote_from_quotes(inp, max_conf, rx)):
            return got
        if q.method == M_PENDING:
            head = f"{q.tag} 미결" if q.tag else "미결"   # 운영자 지시 행 → '[지시] 미결 | …'
            if self.dry_run:  # 시트에 안 쓰면 다음 바퀴에 또 미결 → 매 바퀴 API 비용. dry-run은 호출 안 함
                return "", f"{head} | {q.basis} | dry-run AI 생략", ST_CHECK, M_PENDING, ""
            ai = self.ai()
            if ai is None:
                return "", f"{head} | {q.basis} | AI 없음", ST_CHECK, M_PENDING, ""
            self._ai_gate()
            try:
                caps = [c for c in (q.max_conf, max_conf, RAYDEX_MAX_CONF if rx else None) if c]
                cap = min(caps, key=lambda c: CONF_RANK[c]) if caps else None
                extra = {"directive": q.directive} if q.directive else {}
                hint = " / ".join(h for h in (raydex_hint(rx) if rx else "", q.hint) if h)
                q = ai.quote(inp, index, cutoff, hint=hint, tag=inp.client, max_conf=cap, **extra)
            except AiError as e:
                self._ai_failed(e)
                return "", f"{head} | {q.basis} | {e}", ST_CHECK, M_PENDING, ""
        elif q.unit_price is None and not q.item_prices:
            # 계산할 수 없는 운영자 지시 ('[지시: cm²당 20원 — 기장 없음]') → 단가 없이 견적확인필요
            return "", q.label(), ST_CHECK, q.method, ""
        price = "/".join(str(p) for _, p in q.item_prices) if q.item_prices else q.unit_price
        if q.confidence == "high":
            return price, q.label(), ST_QUOTED, q.method, q.confidence
        return price, f"{gagyeon_tag(q.confidence)} {q.label()}", ST_CHECK, q.method, q.confidence or ""

    def quote_judge(self):
        """③ 2차 판정 AI (quote_price.QuoteJudge, claude-haiku-5-5). dry-run 이면 None (1차만)."""
        if self.dry_run:
            return None
        if self._quote_judge is None:
            from quote_price import QuoteJudge
            self._quote_judge = QuoteJudge()
        return self._quote_judge

    def quote_from_quotes(self, inp, max_conf=None, rx=None, use_ai: bool = True):
        """③ 같은 거래처 6개월 내 견적서 유사품 → (단가, 산출근거, 상태, method, conf) 또는 None (④로).
        1차(동일품 규칙) 일치 = high, 2차(Haiku '같다') = mid. 상한(max_conf·레이덱스)이 있으면 그 아래로 — 확인 흐름은 그대로.
        1차 실패 + 그 거래처 캐시가 오늘 것 아님 + 바퀴 끝 sync 가능 → QuoteDeferred (이 행은 다음 바퀴에)."""
        import quote_price

        if not inp.client or self.con is None:
            return None
        try:
            hit = quote_price.find(self.con, inp, None, use_ai=False)
            if hit is None and self.quote_sync is not None and self.quote_sync.want(inp.client, inp.reg_no):
                logger.info("견적서 캐시가 오늘 것 아님 거래처={} → 바퀴 끝에 그 거래처 견적서 다시 읽고 다음 바퀴에 견적",
                            inp.client)
                raise QuoteDeferred(inp.client)
            if hit is None and use_ai:
                hit = quote_price.find(self.con, inp, self.quote_judge(), use_ai=True)
        except QuoteDeferred:
            raise
        except Exception:  # noqa: BLE001 — 견적서 때문에 견적이 막히면 안 됨 (④로)
            logger.exception("견적서 유사품 찾기 실패 거래처={} → 논리 산출", inp.client)
            return None
        if hit is None:
            return None
        ql, how = hit
        conf = "high" if how == "1차" else "mid"
        caps = [c for c in (max_conf, RAYDEX_MAX_CONF if rx else None) if c]
        if caps:
            cap = min(caps, key=lambda c: CONF_RANK[c])
            conf = cap if CONF_RANK[conf] > CONF_RANK[cap] else conf
        body = (f"{quote_price.tag(ql)} {quote_price.M_QUOTE} | {how} {quote_price.desc(ql)}"
                + (" (같은 물건 — AI 판정)" if how == "2차" else "") + f" | {conf}")
        logger.info("견적서 유사품({}) 거래처={} {} {} {:,}원", how, inp.client, ql.quote_no, ql.quote_date, ql.unit_price)
        if conf == "high":
            return ql.unit_price, body, ST_QUOTED, quote_price.M_QUOTE, conf
        return ql.unit_price, f"{gagyeon_tag(conf)} {body}", ST_CHECK, quote_price.M_QUOTE, conf

    def quote_job_multi(self, inp, segs, index, cutoff, rx=None, max_conf=None) -> tuple[str, str, str, str, str]:
        """다품목 한 행 (E에 '+'로 품목 여럿, 3개까지): 품목마다 사다리, 미결 품목은 Claude 한 번 호출로 함께.
        단가 칸 '60000/55000/50000'(품목 순서), 산출근거 '다품목 3품목: ① … ② … ③ …'.
        모든 품목이 high → 견적완료. 하나라도 mid/low → '[가견적-최저]' + 견적확인필요 (산출근거 머리에 어느 품목이 왜인지).
        한 품목이라도 단가를 못 내면 단가 비우고 견적확인필요. max_conf: 줄 전체 상한 (보류-미등록 가견적 → mid)."""
        from pricer_ai import AiError
        from pricer_job import M_DIRECTIVE, M_PENDING, Quote, quote_ladder

        n = len(segs)
        qs = [quote_ladder(s, index, cutoff) for s in segs]
        for i, q in enumerate(qs):   # ③ 견적서 — 다품목은 1차(동일품 규칙)만, 캐시 다시 읽기 요청 없음
            if q.method == M_PENDING and q.no_history and inp.client and self.con is not None:
                import quote_price
                try:
                    hit = quote_price.find(self.con, segs[i], None, use_ai=False)
                except Exception:  # noqa: BLE001
                    logger.exception("견적서 유사품 찾기 실패 (다품목) 거래처={}", inp.client)
                    hit = None
                if hit is not None:
                    ql, _ = hit
                    qs[i] = Quote(quote_price.M_QUOTE, ql.unit_price, "high", quote_price.desc(ql),
                                  tag=quote_price.tag(ql))
        pending = [i for i, q in enumerate(qs) if q.method == M_PENDING]
        for i in pending:  # 레이덱스 유사품 품목 → AI 프롬프트 그 품목 줄에 참고 문구
            if rx and rx[i]:
                qs[i].hint = " / ".join(h for h in (raydex_hint(rx[i]), qs[i].hint) if h)

        def joined(quotes):
            return " ".join(f"{CIRCLED[i]} {q.label()}" for i, q in enumerate(quotes))

        head = f"{plus_tag(inp)}다품목 {n}품목"
        failed = [q for q in qs if q.method == M_DIRECTIVE and q.unit_price is None]
        if failed:  # 계산할 수 없는 운영자 지시 품목 → 단가 없이 견적확인필요 (AI 안 부름)
            return "", f"{failed[0].tag} {head}: {joined(qs)}", ST_CHECK, M_DIRECTIVE, ""
        if pending:
            why = None
            if self.dry_run:  # 매 바퀴 API 비용 방지 (단품과 같음)
                why = "dry-run AI 생략"
            elif (ai := self.ai()) is None:
                why = "AI 없음"
            else:
                self._ai_gate()
                try:
                    for i, q in zip(pending, ai.quote_multi(inp, segs, qs, index, cutoff, tag=inp.client)):
                        qs[i] = q
                except AiError as e:
                    self._ai_failed(e)
                    why = str(e)
            if why:
                return "", f"미결 | {head}: {joined(qs)} | {why}", ST_CHECK, M_PENDING, ""
        method = M_DIRECTIVE if all(q.method == M_DIRECTIVE for q in qs) else "다품목"
        price = "/".join(str(q.unit_price) for q in qs)
        weak = [(i, q.confidence or "low") for i, q in enumerate(qs) if q.confidence != "high"]
        conf = min((c for _, c in weak), key=lambda c: CONF_RANK[c]) if weak else "high"
        tag = "[지시] " if method == M_DIRECTIVE else ""
        if max_conf and CONF_RANK[conf] > CONF_RANK[max_conf]:
            conf = max_conf
            weak = weak or [(-1, max_conf)]
        if not weak:
            return price, f"{tag}{head}: {joined(qs)}", ST_QUOTED, method, "high"
        why = ", ".join(f"{CIRCLED[i]} {c}" if i >= 0 else f"줄 전체 최대 {c}" for i, c in weak)
        return price, f"{gagyeon_tag(conf)} {tag}{head} (확인: {why}): {joined(qs)}", ST_CHECK, method, conf

    def requote_get(self, row_id) -> dict | None:
        """watcher가 남긴 재견적 메모 (견적완료 후 큰 변경). 없으면 None."""
        try:
            got = self.con.execute("SELECT requote FROM rows WHERE row_id=?", (row_id,)).fetchone()
        except sqlite3.OperationalError:  # rows 표·열이 없는 DB (pricer 단독 테스트 등)
            return None
        try:
            return json.loads(got[0]) if got and got[0] else None
        except ValueError:
            return None

    def quote_unreg(self, inp, index, cutoff) -> tuple[str, str, str, str]:
        """보류-미등록 행 가견적 → (단가 칸, 산출근거, method, confidence). 거래처 없이(inp.client='') 사다리를 돌리므로
        동일품·거래처 과거 단가는 자연히 건너뜀: D열 사전단가 → AI(최대 mid). 산출근거 '[가견적-미등록 거래처] …'."""
        price, basis, _, method, conf = self.quote_job_row(inp, index, cutoff, max_conf=UNREG_MAX_CONF)
        mark, basis = split_raydex(basis)
        return price, f"{UNREG_TAG} {mark}{GAGYEON_RE.sub('', basis)}", method, conf

    @staticmethod
    def promote_unreg(inp, prev_method, prev_conf, body, index, cutoff) -> tuple[str, str]:
        """보류-미등록 가견적 행의 거래처가 해석됨 (내용 그대로) → (산출근거, 상태). AI 재호출 없음.
        사전단가 → 견적완료 high (해석된 거래처 과거 단가와 3배 이상 차이면 사전단가 규칙대로 '[가견적-low]' + 견적확인필요).
        AI·다품목 → 적힌 단가 그대로 '[가견적-mid/low]' + 견적확인필요."""
        from pricer_job import M_PRESET, quote_preset

        mark, rest = split_raydex(body[len(UNREG_TAG):].lstrip())
        if mark:  # 레이덱스 유사품 → 최대 mid (사람이 단가를 정함)
            conf = prev_conf if prev_conf in ("mid", "low") else RAYDEX_MAX_CONF
            return f"{mark}{gagyeon_tag(conf)} {GAGYEON_RE.sub('', rest)} | 거래처 등록 후", ST_CHECK
        if prev_method == M_PRESET:
            q = quote_preset(inp, index, cutoff)
            if q is not None and q.confidence == "low":
                return f"{gagyeon_tag('low')} {q.label()} | 거래처 등록 후", ST_CHECK
            label = re.sub(r" \| (?:mid|low)$", " | high", q.label() if q is not None else rest)
            return f"{label} | 거래처 등록 후 확정", ST_QUOTED
        conf = prev_conf if prev_conf in ("mid", "low") else UNREG_MAX_CONF
        return f"{gagyeon_tag(conf)} {rest} | 거래처 등록 후", ST_CHECK

    def name_writer(self):
        """Y열 품목명 AI (item_text.NameWriter, claude-haiku-5-5). dry-run·준비 실패면 None (기본 방식)."""
        if self.dry_run:
            return None
        if getattr(self, "_name_writer", None) is None:
            try:
                from item_text import NameWriter
                self._name_writer = NameWriter()
            except Exception as e:  # noqa: BLE001
                logger.warning("품목명 AI 준비 실패 → 기본 방식: {}", e)
                self._name_writer = False
        return self._name_writer or None

    def item_text_step(self, r: dict, row: list, cols: dict, snap: dict, set_cell, price, index, cutoff) -> bool:
        """견적 결과를 쓰는 바퀴에 Y열 '명세표 품목'도 씀. Y가 비었거나 DB item_text_agent와 똑같을 때만
        (사람이 지운 경우 포함 — 새로 만들어 다시 씀). 한 글자라도 다르면 사람 글 → 안 건드리고 True (산출근거 표시).
        Y열이 없는 탭·실패는 False (아무것도 안 함, 견적은 그대로)."""
        if not snap.get("item_col") or "item_text" not in cols:
            return False
        import item_text

        self._y_touched.add(r["row_id"])

        def cell(name):
            i = cols.get(name)
            return str(row[i - 1]).strip() if i and i - 1 < len(row) else ""

        y_now = cell("item_text")
        try:
            got = self.con.execute("SELECT item_text_agent FROM rows WHERE row_id=?", (r["row_id"],)).fetchone()
        except sqlite3.OperationalError:
            got = None
        agent = (got[0] if got else None) or ""
        if y_now and y_now != agent:
            if not self.dry_run:
                self.con.execute("UPDATE rows SET item_text_kept=1 WHERE row_id=?", (r["row_id"],))
            logger.info("pricer row={} id={} Y열 사람 글 유지 {!r} (재견적해도 안 건드림)", r["rownum"], r["row_id"], y_now)
            return True
        rt = item_text.RowText.from_get(lambda n: str(price or "") if n == "unit_price" else cell(n),
                                        r.get("client_resolved") or "", r.get("client_reg_no") or "")
        try:
            comp = item_text.compose(rt, index, cutoff, self.name_writer())
        except Exception:  # noqa: BLE001 — 품목명 때문에 견적이 막히면 안 됨
            logger.exception("pricer row={} id={} Y열 품목명 만들기 실패 (견적은 그대로)", r["rownum"], r["row_id"])
            return False
        if comp.text != y_now:
            set_cell(r["rownum"], "item_text", comp.text)
        if not self.dry_run:
            self.con.execute("UPDATE rows SET item_text_agent=?, item_text_at=?, item_text_src=?, item_text_kept=0"
                             " WHERE row_id=?", (comp.text, now_iso(), comp.src, r["row_id"]))
        logger.info("pricer row={} id={} Y열 품목명 {!r} ({})", r["rownum"], r["row_id"], comp.text, comp.method)
        return False

    def y_stale_agent(self, row_id: str, y: str) -> bool:
        """Y가 에이전트가 쓴 글 그대로(item_text_agent)인데 옛 품목명 규칙(item_text.RULES_VERSION 다름)으로 쓴 것."""
        from item_text import RULES_VERSION
        try:
            got = self.con.execute("SELECT item_text_agent, item_text_src FROM rows WHERE row_id=?",
                                   (row_id,)).fetchone()
        except sqlite3.OperationalError:
            return False
        return bool(got and got[0] and got[0] == y and not str(got[1] or "").startswith(f"{RULES_VERSION}:"))

    Y_BACKFILL_STATES = frozenset({*QUOTED_STATES, ST_CHECK, ST_HCHECK})   # 견적 계열 (견적완료·사람수정·사람확인·견적확인필요·동명확인)

    def y_empty(self, r: dict, row: list, cols: dict, snap: dict) -> bool:
        """Y열이 있는 탭·명세표번호 없음·Y 빈칸·이번 바퀴에 Y를 아직 안 다룸 → 지금 규칙으로 새로 만들 행.
        (T·U·V는 '비우면 복원', Y는 '비우면 재생성' — DB에 남은 이전 item_text_agent를 되돌리지 않음.)"""
        if not snap.get("item_col") or "item_text" not in cols or r["row_id"] in self._y_touched:
            return False

        def cell(name):
            i = cols.get(name)
            return str(row[i - 1]).strip() if i and i - 1 < len(row) else ""

        return not cell("item_text") and not ("statement_no" in cols and cell("statement_no"))

    def y_backfill(self, key: str, snap: dict, cols: dict, writer, cell, index, cutoff) -> int:
        """매 바퀴: Y열이 있는 탭의 견적 계열 행 중 명세표번호 없고 Y가 빈 행 → 지금 규칙으로 새로 만들어 채움
        (Y 기능 도입 전 견적 행·사람이 Y를 지운 행·복원 경로에서 빠진 행). 이전 item_text_agent를 되돌리지 않음.
        에이전트 시작 후 첫 바퀴에만(탭마다 한 번): Y가 에이전트 글 그대로인데 옛 규칙(RULES_VERSION)으로 쓴 것도 다시 씀.
        사람이 고친 Y·이번 바퀴에 Y를 다룬 행은 안 건드림. 같은 writer(batch)로."""
        if not snap.get("item_col") or "item_text" not in cols:
            return 0
        tab = (key, bool(snap.get("quote")))
        first = tab not in self._y_backfilled
        self._y_backfilled.add(tab)
        n = 0
        for r in snap["rows"]:
            if r.get("legacy") or r.get("frozen") or r["row_id"] in self._y_touched:
                continue
            if r["status"] not in self.Y_BACKFILL_STATES:
                continue
            row = r["row"]
            if "statement_no" in cols and cell(row, "statement_no"):
                continue
            y = cell(row, "item_text")
            if y and not (first and self.y_stale_agent(r["row_id"], y)):
                continue   # 사람 글 또는 에이전트 글 (옛 규칙 글은 첫 바퀴에만 다시 씀)

            def set_cell(rownum, name, value, row=row, r=r):
                writer.add(rownum, name, value, row, row_id=r["row_id"], expect_fp=r.get("fp"))

            index = index or self.job_index()
            self.item_text_step(r, row, cols, snap, set_cell, cell(row, "unit_price"), index, cutoff)
            n += 1
        if n:
            logger.info("pricer sheet={} {}Y열 품목명 채움 {}행 (견적 계열·명세표번호 없음·Y 빈 행{} — 지금 규칙으로 새로)",
                        snap.get("label", key), "첫 바퀴 " if first else "", n, " 또는 옛 규칙 에이전트 글" if first else "")
        return n

    def process_job(self, key: str, scfg: dict, snap: dict) -> None:
        """임가공 시트. 확정 행 → 사다리/Claude 견적. 견적확인필요 행 → 사람이 단가를 고쳤으면 그 값으로 견적완료.
        확정으로 돌아온 가견적 행(사람이 상태 칸을 비움, 내용 지문 그대로) → 적힌 단가로 견적완료.
        임가공은 아직 발행기 미연결."""
        from datetime import date, timedelta

        from pricer_job import JobInput, item_count, merged_qty, multi_problem

        cols = dict(scfg["columns"])
        cols.setdefault("pre_size", cols.get("stock_removal"))  # 시트 H 연마량/치대 = 정답지 pre_size
        if not self.dry_run:
            # 미등록 거래처 학습 줄: 그 사이 등록(clients add·import)·별칭이 생겼으면 사업자번호에 연결
            import sheet_lines
            try:
                sheet_lines.link_unreg_report(self.con, getattr(self, "alias_path", None))
            except Exception:
                logger.exception("미등록 거래처 학습 줄 연결 실패 (견적은 계속)")
        label = snap.get("label", key)
        writer, shared, base = self.writer_for(snap, scfg["columns"], scfg, label)
        counts = Counter()
        index = None
        cutoff = date.today() + timedelta(days=1)  # 운영: 오늘까지의 DB 자료 전부

        def cell(row, name):
            i = cols.get(name)
            return row[i - 1].strip() if i and i - 1 < len(row) else ""

        self._y_touched: set = set()   # 이번 바퀴에 Y를 다룬 행 (첫 바퀴 Y 채우기에서 뺌)
        for r in snap["rows"]:
            if r["author"] or r.get("legacy") or r.get("protected"):  # protected: 재시작 첫 바퀴 보호 행
                continue
            status = r["status"]
            hcheck = status == ST_HCHECK and r.get("needs_quote")
            row, rownum = r["row"], r["rownum"]
            rowref = f"{rownum} id={r['row_id']}"  # 로그 'row=59 id=1cce60ff' (정체는 id)
            price_cell, body = cell(row, "unit_price"), strip_block_tag(cell(row, "basis"))
            tag = r.get("block_tag") or ""

            def set_cell(rownum, name, value, row=row, r=r):
                writer.add(rownum, name, value, row, row_id=r["row_id"], expect_fp=r.get("fp"))

            if status == ST_QUOTED and HUMAN_BASIS_RE.match(body):
                # 사람 확정인데 상태가 그냥 '견적완료' (라벨 도입 전에 확정된 행 등) → 라벨만 바로잡음 (재학습 없음)
                new_status = ST_QUOTED_EDIT if body.startswith("사람 수정") else ST_QUOTED_OK
                set_cell(rownum, "status", new_status)
                counts[new_status] += 1
                r["status"] = new_status
                logger.info("pricer sheet={} row={} client={} {} → {} (산출근거 '{}')", label, rowref,
                            cell(row, "client"), status, new_status, body[:5])
                if not self.dry_run:
                    self.con.execute("UPDATE rows SET status=? WHERE row_id=?", (new_status, r["row_id"]))
                continue
            unreg = status == ST_UNREG and r.get("unreg_quote")
            if status not in (ST_CONFIRMED, ST_CHECK) and not hcheck and not unreg:
                continue

            def set_basis(text, tag=tag):
                set_cell(rownum, "basis", with_block_tag(tag, text) if tag else text)

            learn = False   # 사람 확정 → lines(source='sheet') 즉시 학습
            prev = self.job_quote_get(r["row_id"]) if status in (ST_CONFIRMED, ST_CHECK, ST_UNREG) else None
            same_fp = prev is not None and prev[1] == (r.get("fp") or "")
            if unreg:
                # 보류-미등록: 거래처 없이 가견적 한 번 (내용이 그대로면 다시 안 함 — AI 비용). 상태 칸은 watcher 것 그대로
                human_price = norm_price_cell(price_cell)
                if same_fp and body.startswith(UNREG_TAG) and human_price:
                    # 가견적 뒤 사람이 단가를 고침 / 상태 칸 '확인'·비움 → 미등록 거래처 학습 (상태는 보류-미등록 그대로)
                    rest = body[len(UNREG_TAG):].lstrip()
                    edited = human_price != (prev[0] or "")
                    if edited or (r.get("unreg_ok") and not HUMAN_BASIS_RE.match(rest)):
                        agent = self.job_agent_price(r["row_id"])
                        same = human_price == agent
                        who = "사람 확인" if same else f"사람 수정 {price_cell} (에이전트 {agent or '없음'})"
                        tail = _strip_human_head(rest)
                        basis = f"{UNREG_TAG} {who}" + (f" | {tail}" if tail else "")
                        set_basis(basis)
                        self.job_quote_human(r["row_id"], human_price, r.get("fp"), "사람확인" if same else "사람수정",
                                             basis, spec_sig("job", row, cols))
                        self.learn_sheet_row(r, row, cols, getattr(snap.get("ws"), "title", ""), unreg=True)
                        counts["미등록학습"] += 1
                        logger.info("pricer sheet={} row={} 거래처={!r} {} : {} → 미등록 거래처 학습 (사업자번호 없음)",
                                    label, rowref, r.get("client_text") or cell(row, "client"), ST_UNREG, who)
                    continue
                if (same_fp and body.startswith(UNREG_TAG)) or (price_cell and not body):
                    continue  # 이미 가견적함 / 사람이 적은 가격
                index = index or self.job_index()
                inp = JobInput.from_sheet_row(row, cols, "", "", date.today())
                inp.unreg_name = r.get("client_text") or ""   # 같은 표기의 미등록 학습 줄 → AI 참고
                try:
                    price, basis, method, conf = self.quote_unreg(inp, index, cutoff)
                except AiUnavailable as e:
                    counts["AI건너뜀"] += 1
                    if not self.ai_skip(r, label, rownum, cell(row, "client"), e) or body.startswith(AI_RETRY_TAG):
                        continue
                    # 상태는 watcher 것(보류-미등록) 그대로 — 산출근거만 표시 (UNREG_TAG가 없으니 다음 바퀴에 다시 가견적)
                    price, basis, method, conf = "", f"{AI_RETRY_TAG} 미결 | {e}", M_PENDING, ""
                else:
                    self.ai_ok(r["row_id"])
                set_cell(rownum, "unit_price", price)
                set_basis(basis)
                self.job_quote_put(r["row_id"], price, r.get("fp"), method, conf, basis)
                counts["미등록가견적"] += 1
                logger.info("임가공 가견적(미등록) sheet={} row={} 거래처={!r} | 단가 {} | {} | {} | {}", label, rowref,
                            cell(row, "client"), price or "-", method, conf or "-", ST_UNREG)
                continue
            human_price = norm_price_cell(price_cell)
            y_price = price_cell   # 복원 등 견적 외 경로에서 Y를 새로 만들 때 쓸 단가 (T에 쓰는 값)
            # AI 응답 없음 3회 표시 행 (단가 빈칸 그대로) → 견적확인필요여도 다시 견적
            ai_retry = not human_price and body.startswith(AI_RETRY_TAG)
            human_edit = human_price and prev is not None and (
                (status == ST_CHECK and human_price != (prev[0] or ""))
                or (status == ST_CONFIRMED and prev[1] == (r.get("fp") or "") and awaiting_human(body)))
            raw_in = JobInput.from_sheet_row(row, cols, "", "").raw if human_edit else None
            n_items = item_count(raw_in) if human_edit else 1
            problem = multi_problem(raw_in) if human_edit else None
            # 갯수 불명 + 사람 단가 숫자 하나 → 한 부품에 구경 여럿인 한 품목 (명세표 한 줄, 학습도 한 품목)
            merged = bool(problem) and merged_qty(raw_in, human_price) is not None
            if merged:
                problem = None
            if not problem and human_edit and not price_count_ok(human_price, n_items):
                problem = mismatch_note(n_items, len(human_price.split("/")))
            unreg_done = (status == ST_CONFIRMED and same_fp and body.startswith(UNREG_TAG)
                          and bool(prev[0]) and bool(human_price))
            if unreg_done:
                # 보류-미등록 가견적 행의 거래처가 해석됨 (월말 import·clients add·별칭) → 재호출 없이 넘김
                rest = body[len(UNREG_TAG):].lstrip()
                if HUMAN_BASIS_RE.match(rest) and human_price == prev[0]:
                    # 보류 중 사람이 정한 단가(미등록 거래처 학습) → 그 단가로 확정, 학습 줄은 사업자번호로 다시 씀
                    same = rest.startswith("사람 확인")
                    new_status = ST_QUOTED_OK if same else ST_QUOTED_EDIT
                    basis = rest
                    self.job_quote_human(r["row_id"], human_price, r.get("fp"), "사람확인" if same else "사람수정",
                                         basis, spec_sig("job", row, cols))
                    learn = True
                elif human_price != prev[0]:  # 보류 중에 사람이 단가를 고침 → 그 값으로
                    new_status = ST_QUOTED_EDIT
                    agent = self.job_agent_price(r["row_id"]) or prev[0]
                    basis = f"사람 수정 {price_cell} (에이전트 {agent}) | {_strip_human_head(rest)}"
                    self.job_quote_human(r["row_id"], human_price, r.get("fp"), "사람수정", basis,
                                         spec_sig("job", row, cols))
                    learn = True
                else:
                    index = index or self.job_index()
                    inp = JobInput.from_sheet_row(row, cols, r.get("client_resolved") or "",
                                                  r.get("client_reg_no") or "", date.today())
                    method, conf = self.con.execute("SELECT method, confidence FROM job_quotes WHERE row_id=?",
                                                    (r["row_id"],)).fetchone()
                    basis, new_status = self.promote_unreg(inp, method, conf, body, index, cutoff)
                set_basis(basis)
                msg = f"보류-미등록 해제 → {new_status} (단가 {price_cell}, 재호출 없음)"
            elif problem:
                # 단가 개수가 1도 품목 수도 아님 / 다품목 견적 불가(4개 이상·갯수 불명) → 견적확인필요 유지 + 산출근거에
                # 표시 (같은 표시가 이미 있으면 그대로)
                mark, rest = split_raydex(body)
                g, rc = GAGYEON_RE.match(rest), RECHECK_RE.match(rest)
                note = problem
                if rc:  # 재확인 표시는 남김 (사람이 '확인'하면 적힌 단가로 사람확인)
                    new_body = f"[{rc.group(1)} — 단가 재확인] | {note} | {_MISMATCH_RE.sub('', rest[rc.end():])}"
                else:
                    new_body = f"{g.group(0) if g else ''}{note} | {_job_body(rest)}"
                new_body = mark + new_body
                if new_body == body and status == ST_CHECK:
                    continue
                set_basis(new_body)
                new_status, msg = ST_CHECK, f"사람 단가 {price_cell} — {note}"
            elif status == ST_CHECK and not ai_retry:
                # 견적확인필요 + 사람이 단가를 고침(빈칸이던 것을 채운 것 포함) → 그 값으로 견적완료
                if prev is None or not human_price or human_price == (prev[0] or ""):
                    continue
                new_status = ST_QUOTED_EDIT
                basis = f"사람 수정 {price_cell} (에이전트 {prev[0] or '없음'}) | {merged_note(n_items, merged)}{_job_body(body)}"
                set_basis(basis)
                self.job_quote_human(r["row_id"], human_price, r.get("fp"), "사람수정", basis,
                                     spec_sig("job", row, cols))
                learn = True
                msg = f"사람 단가 {price_cell} → {new_status}"
            elif (status == ST_CONFIRMED and prev is not None and prev[1] == (r.get("fp") or "")
                  and human_price and (awaiting_human(body) or r.get("human_ok"))):
                # 가견적(또는 재확인) 행, 또는 견적확인필요였던 행(human_ok)인데 내용 그대로 확정으로 돌아옴
                # = 사람이 상태 칸을 비움/'확인' → 적힌 단가로 견적완료
                # 단가도 고쳤으면 사람수정, 상태 칸만 비웠으면 사람확인
                same = human_price == prev[0]
                new_status = ST_QUOTED_OK if same else ST_QUOTED_EDIT
                who = "사람 확인" if same else f"사람 수정 {price_cell} (에이전트 {prev[0] or '없음'})"
                basis = f"{who} | {merged_note(n_items, merged)}{_job_body(body)}"
                set_basis(basis)
                self.job_quote_human(r["row_id"], human_price, r.get("fp"), "사람확인" if same else "사람수정", basis,
                                     spec_sig("job", row, cols))
                learn = True
                msg = f"{who} (상태 칸 비움) → {new_status}"
            elif price_cell and not body:
                new_status, msg = ST_QUOTED, "사람 입력 가격 유지"
            elif restored := self.human_restore(r["row_id"], r.get("fp"), spec_sig("job", row, cols)):
                # 재견적하려는데 90일 이내 사람 단가 + 사양 같음 → 그 단가로 견적완료(사람수정), AI 호출 없음
                hp, day, old_basis = restored
                new_status = ST_QUOTED_EDIT
                basis = self.restored_basis(hp, day, old_basis)
                if norm_price_cell(price_cell) != hp:
                    set_cell(rownum, "unit_price", int(hp) if hp.isdigit() else hp)
                y_price = hp
                set_basis(basis)
                self.job_quote_human(r["row_id"], hp, r.get("fp"), "사람수정", basis, spec_sig("job", row, cols))
                self.requote_clear(r["row_id"])
                msg = f"사람 단가 {hp} 복원 ({day} 사람 확정, 사양 같음 — 재견적·AI 호출 안 함)"
            elif (reuse := self.agent_reuse(r["row_id"], r.get("fp"), status)) is not None:
                # 내용(지문) 그대로 다시 확정으로 옴 (상태 칸이 지워짐 등) → 지난 에이전트 견적 그대로, AI 호출 없음
                price, basis, new_status = reuse
                if norm_price_cell(price_cell) != price:
                    set_cell(rownum, "unit_price", int(price) if price.isdigit() else price)
                y_price = price
                set_basis(basis)
                msg = f"{price} 지난 견적 복원 (내용 그대로 — AI 호출 안 함)"
            else:
                index = index or self.job_index()
                inp = JobInput.from_sheet_row(row, cols, r.get("client_resolved") or "",
                                              r.get("client_reg_no") or "", date.today())
                rq = self.requote_get(r["row_id"]) if status == ST_CONFIRMED or ai_retry else None
                if rq:
                    old = rq.get("old_price") or ""
                    inp.change_note = rq["note"] + (f" (변경 전 견적 {_fmt_won(old)}원)" if old else "")
                try:
                    price, basis, new_status, method, conf = self.quote_job_row(inp, index, cutoff)
                except QuoteDeferred:
                    continue   # 바퀴 끝 견적서 sync 뒤 다음 바퀴에 (시트·DB·상태 그대로)
                except AiUnavailable as e:
                    counts["AI건너뜀"] += 1
                    if not self.ai_skip(r, label, rownum, inp.client or cell(row, "client"), e) or ai_retry:
                        continue   # 이번 바퀴 건너뜀 — 시트·DB·상태 그대로 (재견적 메모도 남겨 둠)
                    price, basis, new_status, method, conf = ("", f"{AI_RETRY_TAG} 미결 | {e}", ST_CHECK,
                                                              M_PENDING, "")
                    rq = None   # 재견적 메모는 남겨 둠 — 다음에 AI가 답하면 변경 설명과 함께 견적
                else:
                    self.ai_ok(r["row_id"])
                if rq:
                    price, basis, new_status = requote_result(rq, price, basis, new_status)
                    if not self.dry_run:
                        self.con.execute("UPDATE rows SET requote=NULL WHERE row_id=?", (r["row_id"],))
                if (idtag := id_basis_tag(inp.raw)) and method not in ("사전단가", "지시계산"):
                    basis = f"{basis} | {idtag}"   # 인도네시아어 해석이 견적에 쓰임 '[ID: 원문 → 해석]'
                set_cell(rownum, "unit_price", price)
                # Y열 '명세표 품목' — 견적을 T·U·V에 쓰는 같은 쓰기에 (재견적 포함). 사람 글이면 그대로 + 표시
                if self.item_text_step(r, row, cols, snap, set_cell, price, index, cutoff):
                    set_basis(basis, tag=tag if KEEP_MARK in tag else f"{tag} {KEEP_MARK}".strip())
                else:
                    set_basis(basis)
                self.job_quote_put(r["row_id"], price, r.get("fp"), method, conf, basis)
                raw = " ".join(f"{k}={v!r}" for k, v in inp.raw.items() if v)
                logger.info("임가공 견적 sheet={} row={} 거래처={} | 입력 {} | 단가 {} | {} | {} | {}", label, rowref,
                            inp.client or cell(row, "client"), raw, price or "-", method, conf or "-", new_status)
                msg = f"{price} ({basis})"
            if new_status in self.Y_BACKFILL_STATES:
                # 복원·사람 단가 확정 등 견적 외 경로: Y가 비었으면 T·U·V와 같은 batch에 지금 규칙으로 새로 만든 Y
                try:
                    if self.y_empty(r, row, cols, snap):
                        index = index or self.job_index()
                        self.item_text_step(r, row, cols, snap, set_cell, y_price, index, cutoff)
                        msg += " + Y열 비어 있음 → 지금 규칙으로 새로 만듦"
                except Exception:  # noqa: BLE001 — 품목명 때문에 견적·복원이 막히면 안 됨
                    logger.exception("pricer row={} Y열 새로 만들기 실패 (견적은 그대로)", rowref)
            if hcheck:
                new_status = ST_HCHECK
                msg += " (동명확인 — 발행 안 함)"
            else:
                set_cell(rownum, "status", new_status)
                if learn:  # 동명확인(거래처 미정)은 학습 안 함
                    self.learn_sheet_row(r, row, cols, getattr(snap.get("ws"), "title", ""))
            counts[new_status] += 1
            r["status"] = new_status
            logger.info("pricer sheet={} row={} client={} {} : {}", label, rowref, cell(row, "client"),
                        new_status, msg)
            if not self.dry_run:
                self.con.execute("UPDATE rows SET status=? WHERE row_id=?", (new_status, r["row_id"]))

        try:
            if n := self.y_backfill(key, snap, cols, writer, cell, index, cutoff):
                counts["Y채움"] += n
        except Exception:  # noqa: BLE001 — Y 채우기 때문에 견적 쓰기가 막히면 안 됨
            logger.exception("pricer sheet={} Y열 채우기 실패 (견적은 그대로)", label)
        tail = self.flush_own(writer, shared, base, snap)
        if counts["Y채움"]:
            tail = f" Y채움={counts['Y채움']}{tail}"
        if counts["AI건너뜀"]:
            tail = f" AI건너뜀={counts['AI건너뜀']}{tail}"
        if counts["미등록학습"]:
            tail = f" 미등록학습={counts['미등록학습']}{tail}"
        logger.info("pricer sheet={} 견적완료={} (사람수정 {} 사람확인 {}) 견적확인필요={} 동명확인가견적={} 미등록가견적={}{}", label,
                    sum(counts[s] for s in QUOTED_STATES), counts[ST_QUOTED_EDIT], counts[ST_QUOTED_OK],
                    counts[ST_CHECK], counts[ST_HCHECK], counts["미등록가견적"], tail)


# 에이전트가 적은 임가공 단가·그때 지문 — 사람이 상태를 비웠는지/단가를 고쳤는지 판정용 (Pricer.job_quote_*).
JOB_QUOTES_CREATE = ("CREATE TABLE IF NOT EXISTS job_quotes (row_id TEXT PRIMARY KEY, price TEXT, fp TEXT,"
                     " method TEXT, confidence TEXT, basis TEXT, quoted_at TEXT)")
JOB_QUOTES_EXTRA = {"agent_price": "TEXT", "agent_method": "TEXT", "agent_conf": "TEXT",
                    "human_price": "TEXT", "human_at": "TEXT", "human_spec": "TEXT", "human_fp": "TEXT"}


def ensure_job_quotes(con) -> None:
    """job_quotes 표·칸 맞춤 + 옛 행 채우기. 시작 때만 (schema.migrate)."""
    import dbmigrate
    dbmigrate.before_migration(con, JOB_QUOTES_CREATE, {"job_quotes": JOB_QUOTES_EXTRA})   # 바뀔 게 있으면 먼저 백업
    con.execute(JOB_QUOTES_CREATE)
    have = {r[1] for r in con.execute("PRAGMA table_info(job_quotes)")}
    new = [c for c in JOB_QUOTES_EXTRA if c not in have]
    for c in new:
        con.execute(f"ALTER TABLE job_quotes ADD COLUMN {c} {JOB_QUOTES_EXTRA[c]}")
    if set(new) & {"agent_price", "human_price"}:  # 옛 행 채우기: 에이전트 견적 행은 그대로, 사람 행은 산출근거 '(에이전트 X)'에서
        con.execute("UPDATE job_quotes SET agent_price=price, agent_method=method, agent_conf=confidence"
                    " WHERE agent_price IS NULL AND method NOT IN ('사람수정', '사람확인')")
        for rid, basis, price in con.execute(
                "SELECT row_id, basis, price FROM job_quotes WHERE method IN ('사람수정', '사람확인')").fetchall():
            m = re.search(r"\(에이전트 ([^)]*)\)", basis or "")
            agent = (m.group(1) if m else price) if (m or (basis or "").startswith("사람 확인")) else None
            con.execute("UPDATE job_quotes SET agent_price=?, human_price=? WHERE row_id=?",
                        (None if agent in (None, "없음") else norm_price_cell(agent), price, rid))
