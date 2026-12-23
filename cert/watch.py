"""현장성적서 폴더 감시 (agent.py run 바퀴마다 tick). config/sheets.yaml cert: — enabled false 면 아무것도 안 함.

새 PDF/JPG/PNG → 크기가 settle_sec 동안 그대로면 처리 (한 번에 한 파일 — 견적 바퀴를 오래 막지 않게).
바퀴 사이 대기 중에도 poll_sec 마다 확인 (wait_and_watch) — 스캔 버튼에서 종이까지 1분 안.
성공: 완료성적서\\ 에 제출용 PDF·검토 JPG, DB certs, 원본은 처리됨\\YYYY-MM\\, 문자 1통.
auto_print: [확인] 0칸 보고서는 곧바로 명세표 프린터로 (같은 ReportNo 는 한 번만, 결과는 certs.printed_at·print_error),
[확인] 이 있거나 확인필요 폴더로 가면 성적서 대신 안내문 1장 (현장 작업자가 프린터 앞에서 기다림 — cert/printing.py).
같은 거래처·같은 Tolerance 파일이 BUNDLE_SEC 안에 잇달아 들어오면 보고서 번호에 -1, -2 … (합치지는 않음).
사람이 봐야 하는 파일: 확인필요\\ 로 옮기고 문자. AI 장애: 원본을 그대로 두고 RETRY_SEC 뒤 다시, MAX_TRIES 번이면 확인필요.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

from loguru import logger

from cert import CertError
from cert.vision import FALLBACK, MODEL, CertVision, VisionError

DONE_DIR, CHECK_DIR = "처리됨", "확인필요"
RETRY_SEC, MAX_TRIES = 120, 3
BUNDLE_SEC = 600    # 이 안에 잇달아 들어온 같은 작업은 한 묶음
LIST_MAX = 8        # 문자에 적을 확인 칸 수

DEFAULTS = {"enabled": False, "inbox": "", "done": "", "auto_print": True, "model": MODEL, "fallback": FALLBACK,
            "settle_sec": 5, "poll_sec": 5, "angle_tol_deg": 5, "hold_notice": {}}


def options(cfg: dict | None) -> dict:
    return {**DEFAULTS, **((cfg or {}).get("cert") or {})}


def make_vision(opts: dict, progress=None) -> CertVision:
    return CertVision(model=opts["model"], fallback=opts["fallback"], progress=progress)


def unique(path: Path) -> Path:
    """같은 이름이 있으면 ' (2)' …"""
    n, out = 2, path
    while out.exists():
        out = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return out


def move(src: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    dst = unique(folder / src.name)
    shutil.move(str(src), str(dst))
    return dst


def message(reports, printed: dict | None = None, notice: str = "") -> str:
    """'성적서 해길상사 — 확인 2칸(공차 2행, 조도 1-3)' / '성적서 해길상사 완료' (공차별로 나뉘면 ' / ' 로 이음).
    printed: ReportNo → '' (인쇄됨) 또는 실패 사유 (없는 번호는 인쇄 안 함). notice: 안내문 인쇄 실패 사유."""
    out, printed = [], printed or {}
    for r in reports:
        who, ch = r.client or "(수신 미상)", r.checks
        if ch:
            more = f" 외 {len(ch) - LIST_MAX}" if len(ch) > LIST_MAX else ""
            out.append(f"{who} — 확인 {len(ch)}칸({', '.join(ch[:LIST_MAX])}{more})")
        elif r.report_no not in printed:
            out.append(f"{who} 완료")
        elif not printed[r.report_no]:
            out.append(f"{who} 완료·인쇄")
        else:
            out.append(f"{who} 완료 — 인쇄 실패({printed[r.report_no]}) — cert print {r.report_no}")
    return "성적서 " + " / ".join(out) + (f" · 안내문 인쇄 실패({notice})" if notice else "")


def wait_and_watch(certw, seconds: float, snapshots=None, wait=None, clock=time.monotonic) -> bool:
    """바퀴 사이 seconds 동안: poll_sec 마다 성적서 받은함 확인. 중지 요청이면 True (ops.wait_or_stop 과 같음)."""
    if wait is None:
        import ops
        wait = ops.wait_or_stop
    if certw is None:
        return wait(seconds)
    end, step = clock() + max(0.0, seconds), max(1.0, float(certw.opts["poll_sec"]))
    while True:
        if wait(min(step, max(0.0, end - clock()))):
            return True
        if clock() >= end:
            return False
        try:
            if certw.tick(snapshots) is not None and hasattr(certw, "progress_note"):
                certw.progress_note("성적서 끝 (대기 중)")      # 감시견: 처리한 바퀴 사이도 멈춤으로 안 봄
        except Exception:  # noqa: BLE001
            certw.con.rollback()
            logger.exception("성적서 처리 실패 — 다음에 다시")


class CertWatch:
    def __init__(self, cfg: dict, con: sqlite3.Connection, vision=None, master=None, clock=time.monotonic,
                 now=datetime.now, notify=None, progress=None, printer=None):
        self.cfg, self.con, self.opts = cfg, con, options(cfg)
        self.vision, self.master = vision, master
        self.clock, self.now, self.progress = clock, now, progress
        self.notify = notify
        self._printer = printer
        self.seen: dict[str, tuple[int, float]] = {}       # 경로 → (크기, 그 크기를 처음 본 시각)
        self.tries: dict[str, tuple[int, float]] = {}      # 경로 → (AI 실패 횟수, 다음 시도 시각)
        self._missing_logged = False

    @property
    def printer(self):
        if self._printer is None:
            from cert.printing import CertPrinter
            self._printer = CertPrinter(self.cfg)
        return self._printer

    @property
    def inbox(self) -> Path:
        return Path(self.opts["inbox"])

    def ready(self) -> list[Path]:
        """크기가 settle_sec 동안 안 변한 새 파일 (오래된 것부터)."""
        from cert.align import SCAN_EXT
        t, found, out = self.clock(), {}, []
        for p in self.inbox.iterdir():
            if p.suffix.lower() not in SCAN_EXT or p.name.startswith((".", "~")) or not p.is_file():
                continue
            st = p.stat()
            size, since = self.seen.get(str(p), (None, t))
            if size != st.st_size:
                since = t
            found[str(p)] = (st.st_size, since)
            if st.st_size > 0 and t - since >= float(self.opts["settle_sec"]) and t >= self.tries.get(str(p), (0, t))[1]:
                out.append((st.st_mtime, p))
        self.seen = found
        self.tries = {k: v for k, v in self.tries.items() if k in found}
        return [p for _, p in sorted(out)]

    def tick(self, snapshots: dict | None = None) -> Path | None:
        """한 바퀴: 준비된 파일 하나 처리. 처리(성공·확인필요)했으면 그 원본 경로."""
        if not self.opts["enabled"] or not self.opts["inbox"] or not self.opts["done"]:
            return None
        if not self.inbox.is_dir():
            if not self._missing_logged:
                logger.warning("성적서 받은함 없음: {}", self.inbox)
                self._missing_logged = True
            return None
        files = self.ready()
        if not files:
            return None
        path = files[0]
        try:
            self.process(path, snapshots)
        except CertError as e:
            self.fail(path, str(e), rescan=True)
        except VisionError as e:
            n = self.tries.get(str(path), (0, 0.0))[0] + 1
            if n < MAX_TRIES:
                self.tries[str(path)] = (n, self.clock() + RETRY_SEC)
                logger.warning("성적서 {} 판독 실패 {}회 ({}) — {}초 뒤 다시", path.name, n, e, RETRY_SEC)
                return None
            self.fail(path, f"[판독 실패] {e}")
        except OSError as e:          # 동기화·잠긴 파일 — 원본은 그대로, 다음에 다시
            n = self.tries.get(str(path), (0, 0.0))[0] + 1
            self.tries[str(path)] = (n, self.clock() + RETRY_SEC)
            logger.warning("성적서 {} 파일 오류 {}회: {}", path.name, n, e)
            if n == MAX_TRIES:
                self.send(f"성적서 {path.name} — [파일 오류] 처리 못 함 ({type(e).__name__})")
            return None
        except Exception as e:  # noqa: BLE001 — 한 파일 때문에 바퀴마다 같은 오류가 나지 않게 치움
            self.con.rollback()
            logger.exception("성적서 처리 오류 {}", path.name)
            self.fail(path, f"[처리 오류] {type(e).__name__}")
        return path

    def process(self, path: Path, snapshots: dict | None, items=None) -> list:
        """items 를 주면 현황표 행으로 그것을 씀 (cert read --redo). 이미 처리됨 폴더에 있는 원본은 그 자리에 둠."""
        from cert import clients, output, reader, sheetrows, store

        if self.vision is None:
            self.vision = make_vision(self.opts, self.progress)
        master = self.master or clients.load_master(self.con)
        month: list[str] = []
        if items is None:
            try:
                items = sheetrows.from_snapshots(self.cfg, snapshots or {}, month)
            except Exception:  # noqa: BLE001 — 대조는 있으면 좋은 것
                logger.exception("성적서 현황표 대조 준비 실패 — 손글씨대로")
                items = []
        reports = reader.read_file(path, self.vision, master, items, float(self.opts["angle_tol_deg"]),
                                   lambda no: store.exists(self.con, no), self.progress, month)
        arrived = path.stat().st_mtime
        bare = self.bundle(reports, arrived)
        done = Path(self.opts["done"])
        done.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="cert_") as tmp:
            made = [(r, *output.write(r, tmp)) for r in reports]      # 다 만든 뒤에 옮김
            stay = path.parent.parent == self.inbox / DONE_DIR
            kept = path if stay else move(path, self.inbox / DONE_DIR / f"{self.now():%Y-%m}")
            out: list[Path] = []
            try:
                for r, pdf, jpg in made:
                    for f in (pdf, jpg):
                        out.append(Path(shutil.copy2(f, done / f.name)))
                    store.add(self.con, r, kept, *out[-2:], now=self.now(), arrived=arrived)
                self.con.commit()
            except Exception:
                self.con.rollback()
                for f in out:
                    f.unlink(missing_ok=True)
                if not stay:
                    shutil.move(str(kept), str(path))                 # 원본을 되돌려 놓고 위에서 처리
                raise
        renamed = [x for x in (self.mark_first(rec) for rec in bare) if x]
        logger.info("성적서 {} → {}", path.name, ", ".join(r.base_name for r in reports))
        printed, notice = self.print_reports(reports, done, arrived)
        self.send(message(reports, printed, notice))
        odd = list(dict.fromkeys(r.mismatch for r in reports if r.mismatch))
        for old, new in renamed:
            odd.append(f"성적서 {old} 는 이제 {new} (먼저 인쇄한 종이에는 -1 없음 — 필요하면 cert print {new} --force)")
        if odd:
            self.send(" / ".join(odd))
        return reports

    def print_reports(self, reports, done: Path, arrived: float) -> tuple[dict, str]:
        """auto_print: [확인] 0칸 보고서는 인쇄(같은 ReportNo 두 번 안 함), [확인] 있는 보고서가 있으면 안내문 1장.
        → ({ReportNo: '' 또는 실패 사유}, 안내문 실패 사유)."""
        from cert import cli, printing, store
        if not self.opts["auto_print"]:
            return {}, ""
        printed: dict[str, str] = {}
        for r in reports:
            if r.checks:
                continue
            rec = store.get(self.con, r.report_no)
            if rec is None or rec["report_no"] != r.report_no or rec["printed_at"]:
                continue
            pdf = cli.result_file(rec, str(done))
            self.progress_note(f"성적서 인쇄 {r.report_no}")
            why = self.printer.print_pdf(pdf) if pdf is not None else "PDF 없음"
            printed[r.report_no] = why
            store.mark_printed(self.con, r.report_no, self.now(), why)
            self.con.commit()
            if why:
                logger.warning("성적서 {} 인쇄 실패: {}", r.report_no, why)
            else:
                logger.info("성적서 {} 인쇄 → {}", r.report_no, self.printer.name or "기본 프린터")
        held = [r for r in reports if r.checks]
        notice = ""
        if held:
            checks = [c for r in held for c in r.checks]
            foot = printing.hold_foot(held[0].client, held[0].kind, datetime.fromtimestamp(arrived), checks)
            notice = self.print_notice(foot, False, *printing.worker_fixes(held))
        return printed, notice

    def print_notice(self, foot: str, rescan: bool, fixes=(), only: bool = False) -> str:
        from cert import printing
        self.progress_note("성적서 안내문 인쇄")
        why = self.printer.print_notice(printing.notice_lines(self.opts, rescan, fixes, only), foot)
        if why:
            logger.warning("성적서 안내문 인쇄 실패: {}", why)
        else:
            logger.info("성적서 안내문 인쇄 ({})", foot)
        return why

    def progress_note(self, text: str) -> None:
        if self.progress is not None:
            try:
                self.progress(text)
            except Exception:  # noqa: BLE001
                pass

    def bundle(self, reports, arrived: float) -> list[dict]:
        """앞서 들어온 같은 작업이 있으면 그 번호를 이어 -2, -3 … 을 붙임. → 아직 꼬리가 없는 첫 장 기록들."""
        from cert import store
        bare = []
        for r in reports:
            got = store.bundle(self.con, r, arrived, BUNDLE_SEC)
            if not got:
                continue
            stem, n = store.split_no(got[-1]["report_no"])
            n = max(n, 1) + 1
            while store.exists(self.con, no := f"SH-{r.kind}-{r.day:%Y%m%d}-{stem}-{n}"):
                n += 1
            r.report_no = no
            bare += [rec for rec in got if store.split_no(rec["report_no"])[1] == 0]
        return bare

    def mark_first(self, rec: dict) -> tuple[str, str] | None:
        """꼬리 없이 나간 첫 장을 -1 로: 제출용 PDF·검토 그림을 새 번호로 다시 만들고 DB 도.
        파일이 없거나 열려 있거나 사람이 고쳤으면 그대로 둠 (다음 장이 들어올 때 다시 해 봄)."""
        from cert import cli, output, reader, store
        old, new = rec["report_no"], rec["report_no"] + "-1"
        made: list[Path] = []
        try:
            pdf = cli.result_file(rec, self.opts["done"])
            if pdf is None or pdf.stat().st_mtime > datetime.fromisoformat(rec["created_at"]).timestamp() + 60:
                logger.warning("성적서 {} 첫 장 번호를 못 바꿈: PDF 가 없거나 고쳐짐", old)
                return None
            r = reader.Report(rec["kind"], rec["client"], date.fromisoformat(rec["cert_date"]), new, rec["row_id"],
                              json.loads(rec["values_json"])["pages"], [], [])
            jpg = Path(rec["review_path"])
            files = [(pdf, pdf.with_name(pdf.name.replace(old, new)))]
            if jpg.is_file():
                files.append((jpg, jpg.with_name(jpg.name.replace(old, new))))
            with tempfile.TemporaryDirectory(prefix="cert_") as tmp:
                for (src, dst), name in zip(files, ("a.pdf", "a.jpg")):
                    if name == "a.pdf":
                        output.forms.filled_pdf(Path(tmp) / name, r.kind, r.pages, new, r.meta)
                    else:
                        output.retitle(src, r, Path(tmp) / name)
                    if dst.exists():
                        raise FileExistsError(dst)
                    made.append(dst)
                    shutil.copy2(Path(tmp) / name, dst)
            pdf.unlink()                      # 열려 있으면 여기서 실패 → 새 파일을 지우고 그대로 둠
            store.rename(self.con, old, new, files[0][1], files[1][1] if len(files) > 1 else jpg)
            self.con.commit()
            if len(files) > 1:
                try:
                    jpg.unlink()
                except OSError as e:
                    logger.warning("성적서 옛 검토 그림 {} 못 지움: {}", jpg.name, e)
            logger.info("성적서 {} → {} (묶음 첫 장)", old, new)
            return (old, new) if store.get(self.con, new).get("printed_at") else None
        except Exception as e:  # noqa: BLE001 — 첫 장 표시는 덤, 새 성적서는 이미 나감
            self.con.rollback()
            if made and not pdf.exists():
                shutil.copy2(made[0], pdf)      # DB 가 안 바뀌었으니 옛 이름으로라도 남김
            for f in made:
                f.unlink(missing_ok=True)
            logger.warning("성적서 {} 첫 장 번호를 못 바꿈: {}", old, e)
        return None

    def fail(self, path: Path, why: str, rescan: bool = False) -> None:
        """확인필요 폴더로 + (auto_print) 안내문 1장 — 정렬·QR·양식 버전 같은 스캔 문제면 '스캔 다시' 안내."""
        from cert import printing, store
        logger.warning("성적서 {} 확인필요: {}", path.name, why)
        try:
            at = datetime.fromtimestamp(path.stat().st_mtime)
        except OSError:
            at = self.now()
        try:
            move(path, self.inbox / CHECK_DIR)
        except OSError as e:
            self.tries[str(path)] = (MAX_TRIES, self.clock() + 3600)
            logger.warning("성적서 {} 를 확인필요로 못 옮김: {}", path.name, e)
        notice = ""
        if self.opts["auto_print"]:
            notice = self.print_notice(printing.fail_foot(path.name, at, why), rescan,
                                       ("marks",) if why.startswith("[정렬 실패]") else ())
        try:
            store.add_hold(self.con, path, why, notice if self.opts["auto_print"] else "-", self.now())
            self.con.commit()
        except sqlite3.Error as e:
            self.con.rollback()
            logger.warning("성적서 보류 기록 실패: {}", e)
        self.send(f"성적서 {path.name} — {why}" + (f" · 안내문 인쇄 실패({notice})" if notice else ""))

    def send(self, text: str) -> None:
        if self.notify is not None:
            self.notify(text)
            return
        import notifier
        notifier.cert_alert(text)
