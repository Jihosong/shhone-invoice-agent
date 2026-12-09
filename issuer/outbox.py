"""발행기 1단계 '반자동' — 발행 조건이 맞은 묶음을 경리나라 엑셀일괄등록 파일로 data/outbox/에 둔다.

업로드는 사람이 한다. 흐름 (매 바퀴 watcher → pricer 다음):
0) 작성자 잠금(묶음 단위): 묶음 안 어느 행이든 사람 작성자가 있으면(다른 줄은 비어 있거나 AI여도) 사람 것 —
   마감·명세표발행대기·파일 담기 모두 안 함 (watcher가 이미 묶음 전체 사람처리로 둠).
1) 마감: 상태 명세표발행대기(/발행후수정-확인)인 묶음에서 사람이 아무 행의 작성자를 'AI'로 바꿨고 그 묶음이 파일에
   담겨 있으면 → 묶음 전체 명세표발행완료(AI), 모든 행 작성자 'AI'로 통일, rows.issued_at·issue_file_blocks.issued_at 기록.
   발행후수정-확인 행은 상태를 그대로 두고(사람 확인 전) '확인'하면 돌아갈 상태만 명세표발행완료(AI)로.
   임가공이면 행마다 발행 줄을 lines(source='sheet')로 즉시 학습 (sheet_lines.py, 월간 import가 공식 줄로 대체).
2) 명세표발행대기 표시: 묶음 단위 조건 —
   - 모든 품목 행 상태 견적완료(호닝파이프는 견적확인필요인데 사람이 단가를 적은 것도), 이번 바퀴에 바뀐 상태가 아님.
     임가공은 견적완료만 — 견적확인필요 행에는 에이전트 가견적 단가가 적혀 있다 (사람 확인은 pricer가 견적완료(사람수정/사람확인)로 바꿈)
   - 모든 행 작성자 빈칸, 기존건 아님 (보류·동명확인·사람처리·제외는 위 상태 조건에서 이미 빠짐)
   - 모든 행 발행 트리거 칸(시트 설정 issue_trigger — 임가공 K 검수완료, 호닝파이프 작업완료) TRUE,
     그중 하나 이상은 에이전트가 FALSE→TRUE를 직접 봄(work_end_flipped_at)
   - 줄을 만들 수 있음(거래처 사업자번호·날짜·규격·수량·단가) — 시트 kind에 builder가 있어야 함(pipe, job)
   - 아직 어느 파일에도 담긴 적 없는 묶음
   일부만 체크면 기다림. 체크가 먼저고 견적이 늦으면 견적완료된 다음 바퀴에 명세표발행대기.
   명세표발행대기가 된 때(rows.pending_at)·그 전 상태(rows.pre_pending)를 DB에 둔다.
3) 묶음 파일(bundle — `agent.py issue`, run 루프에서는 issue.bundle_interval_min마다):
   명세표발행대기인데 아직 파일에 없는 묶음을 모아 data/outbox/YYYYMMDD_HHMM.xls 한 파일(묶음 하나 = 명세표 한 장).
   담기 유예 issue.bundle_grace_min(시트 설정 bundle_grace_min이 우선 — 호닝파이프 0): 명세표발행대기가 된 뒤
   (유예 중 단가 칸이 바뀌면 watcher가 다시 셈) 이만큼 지난 묶음만 담는다.
   쓰기 직전 시트를 다시 읽어 상태 명세표발행대기·내용 그대로인 묶음만 담는다. DB issue_file_blocks의 block_id가
   PRIMARY KEY라 같은 묶음이 두 파일에 들어갈 수 없다(동시에 돌아도 DB가 막음). 산출근거 태그 뒤 '[→ 파일명]'.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from loguru import logger

import notifier
from issuer.excel_upload import (DEFAULT_MEMO_TEXT, LINE_BUILDERS, LineCtx, LineError, Statement, block_date, parse_price,
                                 write_xls)
from watcher import (QUOTED_STATES, REG_NO_RE, ST_ISSUED, ST_PENDING, ST_POST_EDIT, ST_SKIP, SheetWriter, bool_state,
                     now_iso, split_status, warn_once, with_block_tag)

ROOT = Path(__file__).resolve().parent.parent
ST_QUOTED = "견적완료"
ST_CHECK = "견적확인필요"
DEFAULT_OUTBOX = "data/outbox"


def group_blocks(snap_rows: list[dict]) -> list[tuple[str, list[dict]]]:
    blocks: dict[str, list[dict]] = {}
    for r in snap_rows:
        blocks.setdefault(r["block_id"], []).append(r)
    return list(blocks.items())


@dataclass
class Candidate:
    sheet: str
    tab: str
    rows: list[dict]
    statement: Statement


class Issuer:
    def __init__(self, cfg: dict, con: sqlite3.Connection, dry_run: bool = False, today: date | None = None):
        self.cfg = cfg
        self.con = con
        self.dry_run = dry_run
        self.today = today
        self.icfg = cfg.get("issue") or {}
        self.ai = cfg["common"].get("author_ai_value", "AI")
        from issuer import web_mode
        self.mode = web_mode.mode(cfg)
        self._mode_logged = False
        self.web_uploader_factory = None   # 테스트용 (None = 브라우저)
        self._uploads = None               # 바퀴 동안 같이 쓰는 업로더 (web_mode.RoundUploads)
        self.lock_skipped = False          # 이번 바퀴 경리나라 잠금(CLI 사용 중) 때문에 발행 건너뜀
        self._lock_busy_logged = None
        self.web_headless = None           # 테스트용 (None = 실제 세션 판정)
        self.color_retry_web = None        # 테스트용 (None = GyeongriWeb) — 인쇄 뒤 색 재시도
        self.renumber_web = None           # 테스트용 (None = GyeongriWeb) — 명세표번호 변경 점검
        self._handoff_swept = False        # 시작 1회: outbox에 남은 실패 파일 → 드롭박스 인계

    def log_mode_once(self) -> None:
        """첫 바퀴에 모드 한 줄 (agent.log)."""
        if self._mode_logged:
            return
        self._mode_logged = True
        if self.mode == "web":
            logger.info("issuer 모드: web — outbox 파일을 만들면 바로 경리나라 웹에 자동 업로드 (성공 시 명세표발행완료(AI)·"
                        "명세표번호·작성자 AI·색 {}, 실패 시 파일·상태 그대로 1단계로 후퇴)", self.icfg.get("web_color") or "노랑")
        else:
            logger.info("issuer 모드: file — outbox 파일만 만듦 (업로드는 사람)")

    # ------------------------------------------------------------------ 설정
    @property
    def memo_text(self) -> str:
        v = self.icfg.get("memo_text")
        return DEFAULT_MEMO_TEXT if v is None else str(v)

    def outbox_dir(self) -> Path:
        p = Path(self.icfg.get("outbox_dir") or DEFAULT_OUTBOX)
        return p if p.is_absolute() else ROOT / p

    def filed(self, sheet: str) -> dict[str, tuple[str, str | None, str | None]]:
        """block_id → (파일명, removed_at, issued_at)."""
        return {bid: (fn, rm, iss) for bid, fn, rm, iss in self.con.execute(
            "SELECT block_id, file_name, removed_at, issued_at FROM issue_file_blocks WHERE sheet=?", (sheet,))}

    @property
    def statement_date_mode(self) -> str:
        """issue.statement_date: issue(기본 — 명세표 일자 = 파일 만든 날) | intake(예전 — 블록 A열 입고일)."""
        v = str(self.icfg.get("statement_date") or "issue").strip().lower()
        return v if v in ("issue", "intake") else "issue"

    def issue_day(self) -> date:
        return self.today or date.today()

    def statement_day(self, intake: date) -> date:
        return intake if self.statement_date_mode == "intake" else self.issue_day()

    def filed_statement_day(self, block_id: str) -> date | None:
        """이미 파일에 담긴 묶음의 명세표 일자 (issue_file_blocks.block_date)."""
        r = self.con.execute("SELECT block_date FROM issue_file_blocks WHERE block_id=?", (block_id,)).fetchone()
        try:
            return date.fromisoformat(r[0]) if r and r[0] else None
        except ValueError:
            return None

    def grace(self, scfg: dict) -> timedelta:
        """명세표발행대기 → 파일 담기 유예. 시트 설정 bundle_grace_sec(초) > bundle_grace_min > issue.bundle_grace_min > 0."""
        if scfg.get("bundle_grace_sec") is not None:
            return timedelta(seconds=float(scfg["bundle_grace_sec"] or 0))
        v = scfg.get("bundle_grace_min", self.icfg.get("bundle_grace_min", 0))
        return timedelta(minutes=float(v or 0))

    def ready_now(self, snapshots: dict[str, dict]) -> list[str]:
        """시트 설정 bundle_now 시트 중 유예가 지난 명세표발행대기(파일 전) 묶음이 있는 시트 키들 — run 루프가
        bundle_interval_min을 기다리지 않고 그 바퀴에 바로 파일·업로드 (임가공 검수완료 → 명세표 딜레이 최소)."""
        keys = []
        now = datetime.now()
        for key, scfg in self.cfg["sheets"].items():
            snap = snapshots.get(key)
            if not scfg.get("bundle_now") or not snap:
                continue
            filed = self.filed(key)
            grace = self.grace(scfg)
            for bid, rows in group_blocks(snap["rows"]):
                if bid in filed or not all(r["status"] == ST_PENDING for r in rows):
                    continue
                ids = [r["row_id"] for r in rows]
                (last,) = self.con.execute(f"SELECT MAX(pending_at) FROM rows WHERE row_id IN "
                                           f"({','.join('?' * len(ids))})", ids).fetchone()
                if not last or now - datetime.fromisoformat(last) >= grace:
                    keys.append(key)
                    break
        return keys

    # ------------------------------------------------------------------ 바퀴
    def run_once(self, snapshots: dict[str, dict], bundle: bool = False, out_dir: Path | None = None,
                 only=None) -> Path | None:
        self.log_mode_once()
        for key, scfg in self.cfg["sheets"].items():
            if key not in snapshots:
                continue
            try:
                self.process_sheet(key, scfg, snapshots[key])
            except Exception:
                logger.exception("issuer sheet={} 처리 실패", key)
        if not self.dry_run:
            self.con.commit()
        if not bundle and only is None and not self.dry_run:
            only = self.ready_now(snapshots) or None   # bundle_now 시트: 유예 지난 묶음이 있으면 주기를 기다리지 않음
            bundle = only is not None
        web = self.mode == "web" and not self.dry_run
        self.lock_skipped = False
        gy_lock = None
        if web:   # 경리나라 사용 잠금 — CLI(gyeongri upload/print/… · outbox archive)가 쥐고 있으면 이 바퀴 발행은 다음 바퀴에
            from gyeongri.lock import GyeongriLock, describe
            gy_lock = GyeongriLock("agent")
            if not gy_lock.try_acquire():
                who = describe(gy_lock.holder())
                if self._lock_busy_logged != who:
                    logger.info("issuer web 모드: 경리나라 사용 중({}) — 이번 바퀴 발행 건너뜀, 다음 바퀴에", who)
                self._lock_busy_logged = who
                self.lock_skipped = True
                self.handoff_tick()
                return None
            if self._lock_busy_logged:
                logger.info("issuer web 모드: 경리나라 잠금 풀림 — 발행 다시")
            self._lock_busy_logged = None
        try:
            return self._web_round(snapshots, bundle, out_dir, only, web)
        finally:
            if gy_lock is not None:
                gy_lock.release()

    def _web_round(self, snapshots, bundle, out_dir, only, web) -> Path | None:
        """파일 묶기 + (web) 업로드·재시도·색 재시도. 이번 바퀴 outbox 파일들(새 파일 + 재시도)은 경리나라 탭 하나로."""
        if web:
            from issuer import web_mode
            color = self.icfg.get("web_color") or "노랑"
            self._uploads = web_mode.RoundUploads(
                self.web_uploader_factory or (lambda: web_mode.BrowserUploader(color, con=self.con, cfg=self.cfg)))
        try:
            path = self.bundle(snapshots, out_dir, only) if bundle else None
            if web:
                self.handoff_tick()
                try:   # 등록 전 단계에서 실패해 '재시도 대기'인 파일 — 5분 지나면 한 번 더
                    web_mode.retry_pending_uploads(self, snapshots, self.web_uploader_factory, self.web_headless,
                                                   uploads=self._uploads)
                except Exception:
                    logger.exception("자동 업로드 재시도 실패")
        finally:
            if web:
                self._uploads.finish()
                self._uploads = None
        if web:
            try:   # 인쇄는 됐는데 색(초록)이 안 바뀐 명세표 — 간격마다 다시 (대상 없으면 브라우저 안 엶)
                web_mode.retry_print_colors(self, self.color_retry_web, self.web_headless)
            except Exception:
                logger.exception("인쇄 뒤 색 재시도 실패")
            try:   # 경리나라에서 수정 저장해 번호가 바뀐 오늘 명세표 — 10분마다 (오늘 발행한 것 없으면 브라우저 안 엶)
                web_mode.renumber_check(self, self.renumber_web, self.web_headless)
            except Exception:
                logger.exception("명세표번호 점검 실패")
        return path

    def handoff_tick(self) -> None:
        """미업로드 인계 폴더: 시작 1회 남은 실패 파일 인계 + 바퀴마다 처리된 사본 → 처리완료. 실패는 경고만."""
        from issuer import handoff
        try:
            if not self._handoff_swept:
                self._handoff_swept = True
                handoff.sweep(self.con, self.cfg, self.outbox_dir())
            handoff.reconcile(self.con, self.cfg)
        except Exception as e:  # noqa: BLE001 — 드롭박스 문제로 발행기가 멈추면 안 됨
            logger.warning("미업로드 인계 정리 실패: {}", e)

    def _cell(self, scfg, r, name) -> str:
        cols = scfg["columns"]
        row = r["row"]
        if name not in cols:
            return ""
        i = cols[name] - 1
        return str(row[i] if row[i] is not None else "").strip() if i < len(row) else ""

    def process_sheet(self, key: str, scfg: dict, snap: dict) -> None:
        cols = scfg["columns"]
        label = snap.get("label", key)
        writer = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label, check=scfg, ai_value=self.ai)
        filed = self.filed(key)
        counts = Counter()
        for block_id, rows in group_blocks(snap["rows"]):
            if any(r.get("protected") for r in rows):
                continue  # 재시작 첫 바퀴 보호 (지문 그대로) — 상태 전환은 다음 바퀴에
            statuses = {r["status"] for r in rows}
            authors = [self._cell(scfg, r, "author") for r in rows]
            if self.human_author(scfg, rows):
                continue  # 묶음 안 사람 작성자가 하나라도 있으면 사람 것 — 마감·명세표발행대기 안 함
            closable = ST_PENDING in statuses or (ST_POST_EDIT in statuses and not (filed.get(block_id) or
                                                                                      (None,) * 3)[2])
            if closable and self.ai in authors:
                if block_id in filed:
                    self._close(key, label, scfg, block_id, rows, writer, filed[block_id][0], snap)
                    counts[ST_ISSUED] += 1
                else:
                    warn_once(f"issuer sheet={label} 묶음 {block_id} 작성자 AI인데 아직 파일에 없음 → 마감 안 함")
                continue
            if block_id in filed or scfg.get("kind") not in LINE_BUILDERS:
                continue
            if all(r["status"] == ST_PENDING for r in rows):
                continue  # 이미 명세표발행대기 (담기 유예 중) — 다시 표시하면 유예가 계속 다시 시작됨
            reason = self.waiting_reason(scfg, rows)
            if reason:
                continue
            try:
                self.statement(key, scfg, snap, block_id, rows, writer)
            except LineError as e:
                warn_once(f"issuer sheet={label} row={rows[0]['rownum']} 묶음 {block_id} 발행 조건은 맞지만 줄을 못 만듦: {e}")
                continue
            ts = now_iso()
            for r in rows:
                if r["status"] != ST_PENDING:
                    writer.add(r["rownum"], "status", ST_PENDING, r["row"], row_id=r["row_id"], expect_fp=r.get("fp"))
                if not self.dry_run:  # pre_pending: 유예 중 변경 규칙에 쓰는 그 전 상태 (이미 대기였던 행은 그대로)
                    self.con.execute(
                        "UPDATE rows SET status=?, pending_at=?,"
                        " pre_pending=CASE WHEN ?=? THEN pre_pending ELSE ? END WHERE row_id=?",
                        (ST_PENDING, ts, r["status"], ST_PENDING, r["status"], r["row_id"]))
                r["status"] = ST_PENDING
            counts[ST_PENDING] += 1
            logger.info("issuer sheet={} row={} client={} 묶음 {} ({}줄) → 명세표발행대기", label, rows[0]["rownum"],
                        rows[0].get("client_resolved"), block_id, len(rows))
        written = writer.flush(snap["ws"], self.dry_run)
        if counts:
            logger.info("issuer sheet={} 명세표발행대기={} 명세표발행완료(AI)={}{}", label, counts[ST_PENDING], counts[ST_ISSUED],
                        " (dry-run)" if self.dry_run else f" 쓰기={written}")

    def human_author(self, scfg: dict, rows: list[dict]) -> str | None:
        """묶음 작성자 잠금: 시트 칸 또는 watcher가 정한 묶음 작성자(메모 행·다른 줄 포함) 중 사람 값."""
        for r in rows:
            for a in (self._cell(scfg, r, "author"), r.get("author") or ""):
                if a and a != self.ai:
                    return a
        return None

    def waiting_reason(self, scfg: dict, rows: list[dict]) -> str | None:
        """명세표발행대기로 갈 수 없는 이유 (None = 조건 충족). 대부분 '아직 기다림'이라 로그는 안 남김."""
        trig = scfg.get("issue_trigger") or "work_end"  # 임가공 inspection(K 검수완료), 호닝파이프 work_end
        for r in rows:
            st = r["status"]
            if st != split_status(self._cell(scfg, r, "status"))[0]:
                return "이번 바퀴에 상태가 바뀜 (단가 칸이 아직 시트 값 기준이 아님)"
            if st == ST_CHECK and scfg.get("kind") == "job":
                return "견적확인필요 (임가공은 견적완료만 발행)"
            if st == ST_PENDING:
                pass  # 묶음 일부가 유예 중 재견적돼 다시 견적완료 → 나머지 대기 행과 함께 다시 명세표발행대기
            elif st == ST_CHECK:
                try:
                    parse_price(self._cell(scfg, r, "unit_price"))
                except LineError:
                    return "견적확인필요 (사람 단가 없음)"
            elif st not in QUOTED_STATES:
                return f"상태 {st or '사람처리'}"
            if self._cell(scfg, r, "author") or r.get("author"):
                return "작성자 있음"
            if r.get("legacy"):
                return "기존건"
            if bool_state(self._cell(scfg, r, trig)) != "TRUE":
                return f"{trig} 대기"
        if not any(r.get("work_end_flipped_at") for r in rows):
            return f"{trig} 전환을 에이전트가 보지 못함"
        return None

    @staticmethod
    def uses_item_text(scfg: dict, snap: dict) -> bool:
        """Y열 '명세표 품목'을 쓰는 탭: 임가공 + 시트 설정 item_text + 이 탭에 Y열이 있음 (watcher snap['item_col'])."""
        return scfg.get("kind") == "job" and "item_text" in scfg["columns"] and bool(snap.get("item_col"))

    def name_writer(self):
        """Y가 빈 채 발행할 때 품목명 AI (item_text.NameWriter). dry-run·준비 실패면 None (기본 방식)."""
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

    def make_item_text(self, scfg: dict, r: dict, ctx: LineCtx, writer: SheetWriter | None) -> str:
        """발행 직전 Y가 비어 있음 → 그때 만들어 Y에도 기록 (writer), DB item_text_agent. 같은 바퀴 두 번째부터는 기억한 글."""
        import item_text

        cache = self.__dict__.setdefault("_gen_y", {})
        text = cache.get(r["row_id"])
        if text is None:
            rt = item_text.RowText.from_get(lambda n: self._cell(scfg, r, n), ctx.client, ctx.reg_no)
            comp = item_text.compose(rt, ctx.index, (ctx.day or date.today()) + timedelta(days=1), self.name_writer())
            text = cache[r["row_id"]] = comp.text
            logger.info("issuer row={} id={} 발행 직전 Y 비어 있음 → 품목명 {!r} ({})", r["rownum"], r["row_id"], text,
                        comp.method)
            if not self.dry_run:
                self.con.execute("UPDATE rows SET item_text_agent=?, item_text_at=?, item_text_src=?, item_text_kept=0"
                                 " WHERE row_id=?", (text, now_iso(), comp.src, r["row_id"]))
        if writer is not None:
            writer.add(r["rownum"], "item_text", text, r["row"], row_id=r["row_id"], expect_fp=r.get("fp"))
        i = scfg["columns"]["item_text"] - 1   # 이 바퀴 안에서 다시 읽을 때 (파일 묶기) 같은 글
        if i < len(r["row"]):
            r["row"][i] = text
        else:
            r["row"] = list(r["row"]) + [""] * (i - len(r["row"])) + [text]
        return text

    def statement(self, key: str, scfg: dict, snap: dict, block_id: str, rows: list[dict],
                  writer: SheetWriter | None = None) -> Statement:
        first = rows[0]
        client, reg_no = first.get("client_resolved"), first.get("client_reg_no") or ""
        if not client:
            raise LineError("거래처 미해석")
        if not REG_NO_RE.match(reg_no):
            raise LineError(f"사업자번호 없음/형식 아님({reg_no!r})")
        intake = block_date(first.get("block_date") or "", getattr(snap.get("ws"), "title", ""), self.today)
        day = self.statement_day(intake)   # 명세표 일자 = 품목월일 (여러 입고일 묶음이어도 하나)
        builder = LINE_BUILDERS[scfg["kind"]]
        use_y = self.uses_item_text(scfg, snap)
        ctx = LineCtx(client, reg_no, day, self.job_index() if scfg["kind"] == "job" else None, use_item_text=use_y)
        lines, item_texts = [], {}
        for r in rows:
            get = (lambda name, r=r: self._cell(scfg, r, name))
            if use_y:   # Y열 글을 품목명으로 — 비어 있으면 그때 만들어 Y에도 씀
                y = get("item_text") or self.make_item_text(scfg, r, ctx, writer)
                item_texts[r["row_id"]] = y
                get = (lambda name, r=r, y=y: y if name == "item_text" else self._cell(scfg, r, name))
            try:
                lines.extend(builder(get, ctx))
            except LineError as e:
                raise type(e)(f"row={r['rownum']} {e}") from None
        return Statement(block_id, client, reg_no, day, lines, sheet=key, intake=intake, item_texts=item_texts)

    def job_index(self):
        """임가공 이력 표기용 DB lines(kind=job) 색인. 줄 수·마지막 id가 바뀌면 다시 만든다."""
        from cases import LineIndex, load_job_lines

        key = self.con.execute("SELECT COUNT(*), MAX(id) FROM lines WHERE kind='job'").fetchone()
        if getattr(self, "_job_index", None) is None or self._job_index[0] != key:
            self._job_index = (key, LineIndex.build(load_job_lines(self.con)))
        return self._job_index[1]

    def _close(self, key, label, scfg, block_id, rows, writer: SheetWriter, file_name: str,
               snap: dict | None = None) -> None:
        """사람이 업로드 후 작성자를 AI로 → 묶음 전체 명세표발행완료(AI) + 작성자 AI 통일.
        임가공이면 행마다 발행 줄을 lines(source='sheet')로 즉시 학습 (sheet_lines)."""
        ts = now_iso()
        for r in rows:
            if r["status"] in ("", None, ST_SKIP):  # 사람처리·제외 행은 손대지 않음
                continue
            if r["status"] == ST_POST_EDIT:
                # 사람 확인 전 — 상태는 그대로, '확인'하면 명세표발행완료(AI)로 돌아가게만
                if self._cell(scfg, r, "author") != self.ai:
                    writer.add(r["rownum"], "author", self.ai, r["row"], row_id=r["row_id"], expect_fp=r.get("fp"))
                if not self.dry_run:
                    self.con.execute("UPDATE rows SET pre_edit=?, author=?, issued_at=COALESCE(issued_at, ?)"
                                     " WHERE row_id=?", (ST_ISSUED, self.ai, ts, r["row_id"]))
                continue
            if r["status"] != ST_ISSUED:
                writer.add(r["rownum"], "status", ST_ISSUED, r["row"], row_id=r["row_id"], expect_fp=r.get("fp"))
            if self._cell(scfg, r, "author") != self.ai:
                writer.add(r["rownum"], "author", self.ai, r["row"], row_id=r["row_id"], expect_fp=r.get("fp"))
            r["status"] = ST_ISSUED
            if not self.dry_run:
                self.con.execute("UPDATE rows SET status=?, author=?, issued_at=COALESCE(issued_at, ?) WHERE row_id=?",
                                 (ST_ISSUED, self.ai, ts, r["row_id"]))
        if not self.dry_run:
            self.con.execute("UPDATE issue_file_blocks SET issued_at=COALESCE(issued_at, ?) WHERE block_id=?",
                             (ts, block_id))
            if scfg.get("kind") == "job" and snap is not None:
                self._learn(scfg, snap, rows)
        logger.info("issuer sheet={} row={} client={} 묶음 {} 작성자 AI 확인 → 명세표발행완료(AI) ({})", label, rows[0]["rownum"],
                    rows[0].get("client_resolved"), block_id, file_name)

    def _learn(self, scfg: dict, snap: dict, rows: list[dict]) -> None:
        """명세표발행완료(AI) 마감 묶음의 임가공 행 → lines(source='sheet'). 줄을 못 만든 행은 로그만 (마감은 그대로)."""
        import sheet_lines

        first = rows[0]
        client, reg_no = first.get("client_resolved") or "", first.get("client_reg_no") or ""
        if not client:
            return
        # 학습 줄 날짜 = 명세표 일자 (월간 import 공식 줄과 같은 날짜) — 파일에 담긴 묶음이면 그 기록, 아니면 지금 규칙
        day = self.filed_statement_day(first.get("block_id") or "")
        if day is None:
            try:
                day = self.statement_day(block_date(first.get("block_date") or "", getattr(snap.get("ws"), "title", ""),
                                                    self.today))
            except LineError as e:
                logger.warning("명세표발행완료(AI) 줄 학습 건너뜀 묶음 {}: {}", first.get("block_id"), e)
                return
        index = self.job_index()
        got = self.con.execute("SELECT item_texts FROM issue_file_blocks WHERE block_id=?",
                               (first.get("block_id") or "",)).fetchone()
        try:
            issued_y = json.loads(got[0]) if got and got[0] else {}   # 발행에 쓴 Y 글 → 학습 품목명
        except ValueError:
            issued_y = {}
        n = 0
        for r in rows:
            if r["status"] != ST_ISSUED:
                continue
            y = issued_y.get(r["row_id"])
            ctx = LineCtx(client, reg_no, day, index, use_item_text=y is not None)
            try:
                lines = LINE_BUILDERS["job"](lambda name, r=r, y=y: y if name == "item_text" and y is not None
                                             else self._cell(scfg, r, name), ctx)
            except LineError as e:
                logger.warning("명세표발행완료(AI) 줄 학습 건너뜀 row={}: {}", r["rownum"], e)
                continue
            n += sheet_lines.add_sheet_lines(self.con, r["row_id"], client, reg_no, day, lines, note="명세표발행완료(AI)")
        logger.info("명세표발행완료(AI) 줄 학습 묶음 {} 거래처={} {} 줄 {}", first.get("block_id"), client, day, n)

    # ------------------------------------------------------------------ 파일 묶음
    def candidates(self, snapshots: dict[str, dict], only=None) -> list[Candidate]:
        """명세표발행대기인데 아직 파일에 없는 묶음. 실제 실행이면 시트를 다시 읽어 상태·내용 그대로인 것만.
        only = 이 시트 키들만 (bundle_now)."""
        out = []
        for key, scfg in self.cfg["sheets"].items():
            if only is not None and key not in only:
                continue
            snap = snapshots.get(key)
            if not snap or scfg.get("kind") not in LINE_BUILDERS:
                continue
            filed = self.filed(key)
            blocks = [(bid, rows) for bid, rows in group_blocks(snap["rows"])
                      if bid not in filed and all(r["status"] == ST_PENDING for r in rows)
                      and not any(self._cell(scfg, r, "author") or r.get("author") for r in rows)]
            if not blocks:
                continue
            grace = self.grace(scfg)
            if grace:
                now = datetime.now()
                kept = []
                for bid, rows in blocks:
                    ids = [r["row_id"] for r in rows]
                    (last,) = self.con.execute(f"SELECT MAX(pending_at) FROM rows WHERE row_id IN "
                                               f"({','.join('?' * len(ids))})", ids).fetchone()
                    if last and now - datetime.fromisoformat(last) < grace:
                        logger.debug("issuer sheet={} 묶음 {} 담기 유예 중 (명세표발행대기 {} 이후 {}분)",
                                     snap.get("label", key), bid, last, grace.total_seconds() / 60)
                        continue
                    kept.append((bid, rows))
                blocks = kept
                if not blocks:
                    continue
            fresh = None if self.dry_run else self._fresh_rows(scfg, snap)
            ywriter = SheetWriter(scfg["columns"], scfg["data_start_row"], scfg["hash_columns"], snap.get("label", key),
                                  check=scfg, ai_value=self.ai)
            for bid, rows in blocks:
                if fresh is not None and not self._still_pending(scfg, rows, fresh):
                    logger.info("issuer sheet={} 묶음 {} 읽은 뒤 시트가 바뀜 → 이번 파일에서 뺌 (다음 바퀴에 재판정)",
                                snap.get("label", key), bid)
                    continue
                try:
                    st = self.statement(key, scfg, snap, bid, rows, ywriter)
                except LineError as e:
                    warn_once(f"issuer sheet={snap.get('label', key)} 묶음 {bid} 명세표발행대기지만 줄을 못 만듦: {e}")
                    continue
                out.append(Candidate(key, snap["ws"].title, rows, st))
            if len(ywriter) and not self.dry_run:   # 발행 직전 만든 Y 품목명 — 실패해도 발행은 계속 (DB에 글은 남음)
                try:
                    ywriter.flush(snap["ws"])
                except Exception as e:  # noqa: BLE001
                    logger.warning("issuer sheet={} Y열 품목명 쓰기 실패: {}", snap.get("label", key), e)
        return out

    def _fresh_rows(self, scfg, snap) -> dict[str, list[str]]:
        id_col = scfg["columns"]["row_id"] - 1
        fresh = {}
        for row in snap["ws"].get_all_values()[scfg["data_start_row"] - 1:]:
            rid = (row[id_col] if id_col < len(row) else "").strip()
            fresh.setdefault(rid, row)
        return fresh

    def _still_pending(self, scfg, rows, fresh) -> bool:
        writer = SheetWriter(scfg["columns"], scfg["data_start_row"], scfg["hash_columns"])
        for r in rows:
            row = fresh.get(r["row_id"])
            if row is None:
                return False
            now = {"row": row}
            if (self._cell(scfg, now, "status") != ST_PENDING or self._cell(scfg, now, "author")
                    or writer.fp(row) != r.get("fp")):
                return False
        return True

    def _file_name(self, out_dir: Path) -> str:
        base = datetime.now().strftime("%Y%m%d_%H%M")
        used = {fn for (fn,) in self.con.execute("SELECT file_name FROM issue_files")}
        name, n = f"{base}.xls", 1
        while name in used or (out_dir / name).exists():
            n += 1
            name = f"{base}_{n}.xls"
        return name

    def bundle(self, snapshots: dict[str, dict], out_dir: Path | None = None, only=None) -> Path | None:
        if not self.dry_run:
            self.con.commit()  # 아래 실패 시 rollback이 앞 단계 기록까지 되돌리지 않게
        cands = self.candidates(snapshots, only)
        if not cands:
            logger.info("issuer 파일 묶음: 새로 담을 명세표발행대기 묶음 없음")
            return None
        if out_dir is None:
            out_dir = Path(tempfile.mkdtemp(prefix="outbox_dryrun_")) if self.dry_run else self.outbox_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        name = self._file_name(out_dir)
        path = out_dir / name
        statements = [c.statement for c in cands]
        n_lines = sum(len(s.lines) for s in statements)
        total = sum(s.supply + s.tax for s in statements)
        if self.dry_run:
            write_xls(statements, path, self.memo_text)
        else:
            try:
                intakes = sorted({c.statement.intake.isoformat() for c in cands if c.statement.intake})
                self.con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total,"
                                 " issue_date, intake_dates) VALUES(?,?,?,?,?,?,?,?)",
                                 (name, now_iso(), str(path), len(cands), n_lines, total,
                                  self.issue_day().isoformat(), ",".join(intakes)))
                self.con.executemany(
                    "INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, reg_no, block_date,"
                    " n_lines, supply, tax, row_ids, intake_date, item_texts, client_text)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(c.statement.block_id, name, c.sheet, c.tab, c.statement.client, c.statement.reg_no,
                      c.statement.day.isoformat(), len(c.statement.lines), c.statement.supply, c.statement.tax,
                      json.dumps([r["row_id"] for r in c.rows]),
                      c.statement.intake.isoformat() if c.statement.intake else None,
                      json.dumps(c.statement.item_texts, ensure_ascii=False) if c.statement.item_texts else None,
                      (c.rows[0].get("client_text") or None) if c.rows else None)   # 택배 봉투: '(택배)' 표기 확인용
                     for c in cands])
                write_xls(statements, path, self.memo_text)
                self.con.commit()
            except Exception:
                self.con.rollback()
                path.unlink(missing_ok=True)
                logger.exception("issuer 파일 {} 만들기 실패 → 기록 되돌림 (같은 묶음이 이미 다른 파일에 있을 수 있음)", name)
                return None
            self._mark_basis(snapshots, cands, name)
            if self.mode != "web":
                notifier.file_created(name, statements)  # 문자 알림 1번 (즉시, 근무 외면 모았다가)
        for c in cands:
            s = c.statement
            logger.info("issuer {} ← {} {} {} {}줄 공급가 {:,} 세액 {:,} (묶음 {})", name, c.sheet, s.client,
                        s.day.isoformat(), len(s.lines), s.supply, s.tax, s.block_id)
        logger.info("issuer 파일 {}: 명세표 {}장 {}줄 합계 {:,}{}", path, len(cands), n_lines, total,
                    " (dry-run: 시트·DB 안 건드림)" if self.dry_run else
                    (" — web 모드: 바로 자동 업로드" if self.mode == "web" else " — 경리나라 엑셀일괄등록으로 올린 뒤 작성자를 AI로"))
        if self.mode == "web" and not self.dry_run:
            from issuer import web_mode
            try:
                web_mode.handle_new_file(self, path, cands, snapshots, self.web_uploader_factory, self.web_headless,
                                         uploads=self._uploads)
            except Exception:
                logger.exception("issuer web 모드: {} 처리 중 예외 — 파일은 outbox에 그대로, 직접 업로드 필요", name)
                web_mode.give_up(self, name, "예외", web_mode.failure_message("예외", name))
        return path

    def _mark_basis(self, snapshots, cands: list[Candidate], name: str) -> None:
        """산출근거 묶음 태그 뒤 '[→ 파일명]' (다음 바퀴부터는 watcher가 DB를 보고 같은 표시를 유지)."""
        by_sheet: dict[str, list[Candidate]] = {}
        for c in cands:
            by_sheet.setdefault(c.sheet, []).append(c)
        for key, cs in by_sheet.items():
            scfg = self.cfg["sheets"][key]
            if "basis" not in scfg["columns"]:
                continue
            writer = SheetWriter(scfg["columns"], scfg["data_start_row"], scfg["hash_columns"], check=scfg)
            for c in cs:
                for r in c.rows:
                    tag = (r.get("block_tag") or "") + f" [→ {name}]"
                    writer.add(r["rownum"], "basis", with_block_tag(tag.strip(), self._cell(scfg, r, "basis")),
                               r["row"], row_id=r["row_id"], expect_fp=r.get("fp"))
            writer.flush(snapshots[key]["ws"])


# ---------------------------------------------------------------- agent.py outbox
MANUAL_STATUS = "사람 업로드"


def archive_manual(con: sqlite3.Connection, outbox: Path, file_name: str, now: str | None = None,
                   no_file: bool = False) -> str:
    """사람이 1단계로 이미 업로드한 outbox 파일 정리: data/outbox/<파일> → data/outbox/uploaded/manual_<파일>,
    issue_files.auto_status='사람 업로드'. 시트·상태는 건드리지 않음. → 결과 한 줄.
    no_file: 파일이 이미 없어도(사람이 옮기거나 지움) issue_files 만 '사람 업로드'로 표시 (경리나라 확인 없음)."""
    from gyeongri import record
    name = Path(file_name).name
    src = outbox / name
    dest_dir = outbox / "uploaded"
    dest = dest_dir / f"manual_{name}"
    if dest.exists():
        return f"{name}: 이미 정리됨 ({dest})"
    record.require_upload_columns(con)
    known = con.execute("SELECT auto_status FROM issue_files WHERE file_name=?", (name,)).fetchone()
    if not src.exists():
        if not no_file:
            return f"{name}: outbox에 파일 없음 — 건너뜀 (파일 없이 '사람 업로드'로 표시하려면 --no-file)"
        if not known:
            return f"{name}: issue_files 기록 없음 — 표시할 것 없음"
        if known[0] == MANUAL_STATUS:
            return f"{name}: 이미 '사람 업로드'"
        con.execute("UPDATE issue_files SET auto_status=?, auto_step=?, auto_at=? WHERE file_name=?",
                    (MANUAL_STATUS, "파일 없음", now or now_iso(), name))
        con.commit()
        return f"{name}: 파일 없음 — issue_files '{known[0] or '-'}' → '{MANUAL_STATUS}' 표시"
    dest_dir.mkdir(parents=True, exist_ok=True)
    src.replace(dest)
    if known:
        con.execute("UPDATE issue_files SET path=?, auto_status=?, auto_step=?, auto_at=? WHERE file_name=?",
                    (str(dest), MANUAL_STATUS, "", now or now_iso(), name))
    con.commit()
    return f"{name} → {dest}" + ("" if known else "  (issue_files 기록 없음 — 파일만 옮김)")


def archive_checked(con: sqlite3.Connection, outbox: Path, names: list[str], web,
                    write_numbers=None) -> tuple[int, list[str]]:
    """outbox archive 안전장치: 파일 안 각 명세표(묶음: 명세표 일자·사업자번호·합계)를 경리나라 목록에서 찾아 본다.
    찾은 것은 issue_file_blocks.statement_no 기록, 파일의 명세표가 모두 있으면 그때만 '사람 업로드'로 옮김(archive_manual).
    하나라도 없으면 파일은 outbox에 그대로 + '경리나라에 없음 — gyeongri upload 필요'. web = 로그인된 GyeongriWeb(또는 가짜).
    write_numbers(blocks) — 번호를 찾은(또는 이미 기록된) 묶음을 시트 명세표번호 칸(W)에 쓰는 함수 → {시트/탭: [(셀, 값)]}
    (record.write_sheets numbers_only). 시트 쓰기 실패는 경고 줄만 (DB 기록·파일 정리는 그대로).
    → (종료 코드 0 = 모두 정리, 1 = 남은 것·실패, 출력 줄들)."""
    from gyeongri import record
    from gyeongri.web import StepResult
    record.require_upload_columns(con)
    used = {str(n) for (n,) in con.execute("SELECT statement_no FROM issue_file_blocks WHERE statement_no IS NOT NULL")}
    out, rc = [], 0
    for f in names:
        name = Path(f).name
        if not (outbox / name).exists():
            out.append(archive_manual(con, outbox, name))   # 이미 정리됨 / 파일 없음 안내
            continue
        blocks = record.file_blocks(con, name)
        if not blocks:
            out.append(f"{name}: issue_files 기록 없음 — 무엇이 담겼는지 몰라 옮기지 않음 (직접 확인)")
            rc = 1
            continue
        missing = 0
        numbered = []
        out.append(f"{name}: 명세표 {len(blocks)}장 경리나라 목록 확인")
        for b in blocks:
            total = int(b.get("supply") or 0) + int(b.get("tax") or 0)
            label = f"{b['client']} {b['block_date']} 합계 {total:,}"
            have = con.execute("SELECT statement_no FROM issue_file_blocks WHERE block_id=?", (b["block_id"],)).fetchone()
            if have and have[0]:
                out.append(f"  ✓ {label} → 이미 기록된 명세표번호 {have[0]}")
                numbered.append({**b, "no": str(have[0])})
                continue
            found = web.find_statements(b["block_date"], b.get("reg_no") or b["client"], total)
            if isinstance(found, StepResult):
                out.append(f"  ? {label} → 목록 조회 실패 [{found.data.get('step', '')}] {found.note}")
                missing += 1
                continue
            hit = next((r for r in found if str(r.get("no")) not in used), None)
            if hit is None:
                out.append(f"  ✗ {label} → 경리나라에 없음 — gyeongri upload 필요")
                missing += 1
                continue
            used.add(str(hit["no"]))
            con.execute("UPDATE issue_file_blocks SET statement_no=? WHERE block_id=?", (str(hit["no"]), b["block_id"]))
            con.commit()
            out.append(f"  ✓ {label} → 명세표번호 {hit['no']} 기록")
            numbered.append({**b, "no": str(hit["no"])})
        if numbered and write_numbers is not None:
            try:
                cells = write_numbers(numbered)
                out.append("  시트 명세표번호: " + (", ".join(f"{k} {a}={v}" for k, cs in cells.items() for a, v in cs)
                                                  or "쓴 셀 없음 (행 이동·삭제 또는 같은 값)"))
            except Exception as e:  # noqa: BLE001
                logger.warning("outbox archive: 시트 명세표번호 쓰기 실패 {}: {}", name, e)
                out.append(f"  ! 시트 명세표번호 쓰기 실패: {type(e).__name__}: {e} (DB엔 기록됨)")
        if missing:
            rc = 1
            out.append(f"  → {missing}장 경리나라에 없음 — 파일은 outbox에 그대로 (python agent.py gyeongri upload "
                       f"{outbox / name})")
        else:
            out.append("  → " + archive_manual(con, outbox, name))
    return rc, out


def old_pending(con: sqlite3.Connection, hours: float = 24, now: datetime | None = None) -> list[str]:
    """일일 요약 '오래된 발행대기': 명세표발행대기가 된 지 hours 넘은 행의 거래처(묶음당 하나), 또는 파일에는 담겼는데
    명세표번호 기록 없는(미업로드) 묶음 중 파일 만든 지 hours 넘은 것. → 거래처 이름 목록 (묶음당 하나)."""
    cut = ((now or datetime.now()) - timedelta(hours=hours)).isoformat(timespec="seconds")
    seen, out = set(), []
    for bid, client in con.execute(
            "SELECT block_id, COALESCE(client_resolved, '') FROM rows WHERE status=? AND pending_at IS NOT NULL"
            " AND pending_at < ? AND deleted_at IS NULL ORDER BY pending_at", (ST_PENDING, cut)):
        if bid not in seen:
            seen.add(bid)
            out.append(client or "?")
    try:
        rows = con.execute(
            "SELECT b.block_id, b.client FROM issue_file_blocks b JOIN issue_files f ON f.file_name=b.file_name"
            " WHERE b.statement_no IS NULL AND b.issued_at IS NULL AND b.removed_at IS NULL AND f.created_at < ?"
            " AND COALESCE(f.auto_status, '') != ? ORDER BY f.created_at", (cut, MANUAL_STATUS)).fetchall()
    except sqlite3.OperationalError:   # statement_no 열 없는 예전 DB
        rows = []
    for bid, client in rows:
        if bid not in seen:
            seen.add(bid)
            out.append(client or "?")
    return out


def format_outbox(con: sqlite3.Connection) -> list[str]:
    lines = []
    files = con.execute("SELECT file_name, created_at, n_blocks, n_lines, total FROM issue_files"
                        " ORDER BY created_at, file_name").fetchall()
    for fn, created, n_blocks, n_lines, total in files:
        lines.append(f"{fn}  ({created}, 명세표 {n_blocks}장 {n_lines}줄 합계 {total:,})")
        for bid, sheet, client, bdate, nl, supply, tax, removed, issued in con.execute(
                "SELECT block_id, sheet, client, block_date, n_lines, supply, tax, removed_at, issued_at"
                " FROM issue_file_blocks WHERE file_name=? ORDER BY rowid", (fn,)):
            st = Counter(s or "사람처리" for (s,) in con.execute(
                "SELECT status FROM rows WHERE block_id=? AND COALESCE(status, '') != '삭제됨'", (bid,)))
            status = next(iter(st)) if len(st) == 1 else ", ".join(f"{k}×{v}" for k, v in st.items()) or "-"
            extra = f" 뺌(수정됨 {removed})" if removed else ""
            extra += f" 발행 {issued}" if issued else ""
            lines.append(f"  {sheet} / {client} / {bdate} / {nl}줄 {supply + tax:,} / {status}{extra} / 묶음 {bid}")
    if not files:
        lines.append("outbox 파일 없음")
    return lines
