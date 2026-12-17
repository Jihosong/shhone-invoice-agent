"""현장성적서 폴더 감시 (agent.py run 바퀴마다 tick). config/sheets.yaml cert: — enabled false 면 아무것도 안 함.

새 PDF/JPG/PNG → 크기가 settle_sec 동안 그대로면 처리 (한 바퀴에 한 파일 — 견적 바퀴를 오래 막지 않게).
성공: 완료성적서\\ 에 제출용 PDF·검토 JPG, DB certs, 원본은 처리됨\\YYYY-MM\\, 문자 1통.
사람이 봐야 하는 파일: 확인필요\\ 로 옮기고 문자. AI 장애: 원본을 그대로 두고 RETRY_SEC 뒤 다시, MAX_TRIES 번이면 확인필요.
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from pathlib import Path

from loguru import logger

from cert import CertError
from cert.vision import FALLBACK, MODEL, CertVision, VisionError

DONE_DIR, CHECK_DIR = "처리됨", "확인필요"
RETRY_SEC, MAX_TRIES = 120, 3
LIST_MAX = 8        # 문자에 적을 확인 칸 수

DEFAULTS = {"enabled": False, "inbox": "", "done": "", "auto_print": False, "model": MODEL, "fallback": FALLBACK,
            "settle_sec": 15, "angle_tol_deg": 5}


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


def message(reports) -> str:
    """'성적서 해길상사 — 확인 2칸(공차 2행, 조도 1-3)' / '성적서 해길상사 완료' (공차별로 나뉘면 ' / ' 로 이음)."""
    out = []
    for r in reports:
        who, ch = r.client or "(수신 미상)", r.checks
        if ch:
            more = f" 외 {len(ch) - LIST_MAX}" if len(ch) > LIST_MAX else ""
            out.append(f"{who} — 확인 {len(ch)}칸({', '.join(ch[:LIST_MAX])}{more})")
        else:
            out.append(f"{who} 완료")
    return "성적서 " + " / ".join(out)


class CertWatch:
    def __init__(self, cfg: dict, con: sqlite3.Connection, vision=None, master=None, clock=time.monotonic,
                 now=datetime.now, notify=None, progress=None):
        self.cfg, self.con, self.opts = cfg, con, options(cfg)
        self.vision, self.master = vision, master
        self.clock, self.now, self.progress = clock, now, progress
        self.notify = notify
        self.seen: dict[str, tuple[int, float]] = {}       # 경로 → (크기, 그 크기를 처음 본 시각)
        self.tries: dict[str, tuple[int, float]] = {}      # 경로 → (AI 실패 횟수, 다음 시도 시각)
        self._missing_logged = False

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
            self.fail(path, str(e))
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

    def process(self, path: Path, snapshots: dict | None) -> list:
        from cert import clients, output, reader, sheetrows, store

        if self.vision is None:
            self.vision = make_vision(self.opts, self.progress)
        master = self.master or clients.load_master(self.con)
        month: list[str] = []
        try:
            items = sheetrows.from_snapshots(self.cfg, snapshots or {}, month)
        except Exception:  # noqa: BLE001 — 대조는 있으면 좋은 것
            logger.exception("성적서 현황표 대조 준비 실패 — 손글씨대로")
            items = []
        reports = reader.read_file(path, self.vision, master, items, float(self.opts["angle_tol_deg"]),
                                   lambda no: store.exists(self.con, no), self.progress, month)
        done = Path(self.opts["done"])
        done.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="cert_") as tmp:
            made = [(r, *output.write(r, tmp)) for r in reports]      # 다 만든 뒤에 옮김
            kept = move(path, self.inbox / DONE_DIR / f"{self.now():%Y-%m}")
            out: list[Path] = []
            try:
                for r, pdf, jpg in made:
                    for f in (pdf, jpg):
                        out.append(Path(shutil.copy2(f, done / f.name)))
                    store.add(self.con, r, kept, *out[-2:], now=self.now())
                self.con.commit()
            except Exception:
                self.con.rollback()
                for f in out:
                    f.unlink(missing_ok=True)
                shutil.move(str(kept), str(path))                     # 원본을 되돌려 놓고 위에서 처리
                raise
        logger.info("성적서 {} → {}", path.name, ", ".join(r.base_name for r in reports))
        self.send(message(reports))
        odd = list(dict.fromkeys(r.mismatch for r in reports if r.mismatch))
        if odd:
            self.send(" / ".join(odd))
        return reports

    def fail(self, path: Path, why: str) -> None:
        logger.warning("성적서 {} 확인필요: {}", path.name, why)
        try:
            move(path, self.inbox / CHECK_DIR)
        except OSError as e:
            self.tries[str(path)] = (MAX_TRIES, self.clock() + 3600)
            logger.warning("성적서 {} 를 확인필요로 못 옮김: {}", path.name, e)
        self.send(f"성적서 {path.name} — {why}")

    def send(self, text: str) -> None:
        if self.notify is not None:
            self.notify(text)
            return
        import notifier
        notifier.cert_alert(text)
