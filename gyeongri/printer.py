"""명세표 PDF 인쇄 (SumatraPDF) + 윈도우 기본 프린터 대기열 관찰 (win32print).

인쇄: tools/SumatraPDF.exe -print-to-default -silent -exit-when-done <pdf>. exe(20MB)는 저장소에 공식 배포 zip
(tools/SumatraPDF-3.6.1-64.zip, 9.6MB)으로 두고 처음 쓸 때 tools/SumatraPDF.exe 로 푼다(풀린 exe는 git 제외).
성공 근거: 대기열에 새 작업이 보였다가 빠짐, 또는 스풀러 누적 인쇄 수(TotalJobsPrinted) 증가 — 둘 중 하나.

인쇄 버튼을 누르기 전 대기열 작업 id를 적어 두고(job_ids), 누른 뒤 새 작업이 들어왔다가 빠지는 것을 최대 60초 본다(watch).
- 들어왔다가 빠짐 → 성공 (토너 부족 같은 경고는 note에만)
- 들어오지 않음 → 실패 '인쇄 작업이 대기열에 안 들어옴'
- 60초 안에 안 빠짐 → 실패, 사유 = 그동안 본 프린터·작업 오류 글자(용지 없음·오프라인·토너 없음 …) 또는 '대기열에서 안 빠짐'.
  그 작업은 대기열에서 지운다 (나중에 저절로 나와서 사람이 직접 인쇄한 것과 겹치지 않게).
인쇄 전 프린터가 이미 막힌 상태(오프라인·용지 없음·걸림·덮개·오류·일시 중지)면 인쇄하지 않고 실패 (blocking_reason).
"""
from __future__ import annotations

import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

# PRINTER_INFO_2.Status
PRINTER_STATUS = {
    0x00000001: "일시 중지", 0x00000002: "프린터 오류", 0x00000004: "삭제 중", 0x00000008: "용지 걸림",
    0x00000010: "용지 없음", 0x00000020: "수동 급지 대기", 0x00000040: "용지 문제", 0x00000080: "오프라인",
    0x00000400: "출력함 가득", 0x00001000: "사용 불가", 0x00020000: "토너 부족", 0x00040000: "토너 없음",
    0x00080000: "페이지 처리 실패", 0x00100000: "사용자 조치 필요", 0x00200000: "메모리 부족", 0x00400000: "덮개 열림",
    0x00800000: "서버 알 수 없음", 0x01000000: "절전",
}
# 이 중 하나면 인쇄해도 안 나옴 → 인쇄 전에 실패
BLOCKING = 0x1 | 0x2 | 0x4 | 0x8 | 0x10 | 0x40 | 0x80 | 0x400 | 0x1000 | 0x40000 | 0x100000 | 0x400000
PRINTER_ATTRIBUTE_WORK_OFFLINE = 0x400
# JOB_INFO_1.Status
JOB_STATUS = {
    0x0001: "일시 중지", 0x0002: "작업 오류", 0x0004: "삭제 중", 0x0020: "오프라인", 0x0040: "용지 없음",
    0x0200: "차단됨", 0x0400: "사용자 조치 필요", 0x1000: "다시 시작 중",
}
JOB_BAD = 0x0001 | 0x0002 | 0x0020 | 0x0040 | 0x0200 | 0x0400
JOB_CONTROL_DELETE = 5


def flag_words(value: int, table: dict[int, str]) -> list[str]:
    return [w for bit, w in table.items() if value & bit]


def printer_problems(status: int, attributes: int = 0) -> list[str]:
    """프린터 상태 → 글자 목록 (경고 포함)."""
    out = flag_words(status, PRINTER_STATUS)
    if attributes & PRINTER_ATTRIBUTE_WORK_OFFLINE and "오프라인" not in out:
        out.append("오프라인")
    return out


def blocking_reason(status: int, attributes: int = 0) -> str:
    """인쇄 전 확인: 막힌 상태면 사유 글자, 아니면 ''."""
    words = flag_words(status & BLOCKING, PRINTER_STATUS)
    if attributes & PRINTER_ATTRIBUTE_WORK_OFFLINE and "오프라인" not in words:
        words.append("오프라인")
    return "·".join(words)


@dataclass
class WatchResult:
    ok: bool
    reason: str = ""
    seconds: float = 0.0
    seen: bool = False          # 새 작업이 대기열에 보였나
    job: str = ""               # 작업 이름 (pDocument)
    pages: int = 0
    notes: list[str] = field(default_factory=list)   # 관찰 기록 (경고 등)
    counted: bool = False       # 스풀러 누적 인쇄 수가 늘었나

    def summary(self) -> str:
        head = "성공" if self.ok else f"실패({self.reason})"
        q = f"대기열 작업 '{self.job}' {self.pages}쪽 봄" if self.seen else "대기열에서 작업 못 봄"
        if self.ok:
            seen = q + (" · 스풀러 인쇄 수 +1" if self.counted else " → 빠짐")
        else:
            seen = q
        return f"{head} — {seen}, {self.seconds:.1f}초" + (f" [{', '.join(self.notes)}]" if self.notes else "")


class PrinterQueue:
    """기본 프린터 대기열. api = win32print 모듈 (테스트는 가짜)."""

    def __init__(self, name: str | None = None, api=None, clock=time.monotonic, sleep=time.sleep,
                 counter=None):
        if api is None:
            import win32print as api  # noqa: N813
        self.api = api
        self.name = name or api.GetDefaultPrinter()
        self.clock = clock
        self.sleep = sleep
        # 스풀러 누적 '인쇄된 작업 수' 읽기 (작은 작업은 0.1초 관찰 사이에 들어왔다 빠져 대기열에서 안 보일 수 있음)
        self.counter = counter if counter is not None else (lambda: spooler_jobs_printed(self.name))
        self.count_before: int | None = None

    def _open(self):
        return self.api.OpenPrinter(self.name)

    def info(self) -> tuple[int, int]:
        """(Status, Attributes)."""
        h = self._open()
        try:
            p = self.api.GetPrinter(h, 2)
            return int(p.get("Status") or 0), int(p.get("Attributes") or 0)
        finally:
            self.api.ClosePrinter(h)

    def jobs(self) -> list[dict]:
        h = self._open()
        try:
            return list(self.api.EnumJobs(h, 0, 999, 1))
        finally:
            self.api.ClosePrinter(h)

    def job_ids(self) -> set[int]:
        """인쇄 직전 호출: 지금 대기열 작업 id (+ 스풀러 누적 인쇄 작업 수를 적어 둠)."""
        try:
            self.count_before = self.counter()
        except Exception:  # noqa: BLE001
            self.count_before = None
        return {int(j["JobId"]) for j in self.jobs()}

    def _printed_since(self) -> int:
        if self.count_before is None:
            return 0
        try:
            now = self.counter()
        except Exception:  # noqa: BLE001
            return 0
        return max(0, (now or 0) - self.count_before) if now is not None else 0

    def check_ready(self) -> str:
        """인쇄 전: 막힌 상태면 사유 글자 ('' = 준비됨)."""
        st, attr = self.info()
        return blocking_reason(st, attr)

    def delete(self, job_id: int) -> bool:
        try:
            h = self._open()
            try:
                self.api.SetJob(h, job_id, 0, None, JOB_CONTROL_DELETE)
            finally:
                self.api.ClosePrinter(h)
            return True
        except Exception:  # noqa: BLE001
            return False

    def watch(self, before: set[int], timeout: float = 60.0, appear_timeout: float = 30.0,
              poll: float = 0.1) -> WatchResult:
        """before 에 없던 작업이 들어왔다가 빠지길 timeout초까지. appear_timeout 안에 안 들어오면 실패."""
        t0 = self.clock()
        mine: dict[int, dict] = {}
        problems: list[str] = []
        res = WatchResult(False)

        def note(words):
            for w in words:
                if w not in problems:
                    problems.append(w)

        next_count = 1.0
        while True:
            now = self.clock() - t0
            jobs = {int(j["JobId"]): j for j in self.jobs()}
            for jid, j in jobs.items():
                if jid not in before:
                    mine[jid] = j
                    note(flag_words(int(j.get("Status") or 0) & JOB_BAD, JOB_STATUS))
            st, attr = self.info()
            note(printer_problems(st, attr))
            if mine:
                res.seen = True
                last = mine[max(mine)]
                res.job, res.pages = str(last.get("pDocument") or ""), int(last.get("TotalPages") or 0)
                if not any(jid in jobs for jid in mine):    # 다 빠짐 → 성공
                    res.ok, res.seconds = True, round(now, 1)
                    res.notes = problems
                    return res
            if now >= next_count:   # 대기열에서 못 잡았어도 스풀러가 '인쇄됨'으로 셌으면 성공
                next_count = now + 1.0
                if self._printed_since() > 0:
                    res.ok, res.counted, res.seconds = True, True, round(now, 1)
                    if not mine:
                        res.job = "(대기열에서 못 봄)"
                    res.notes = problems
                    return res
            if not mine and now >= appear_timeout:
                res.reason = "인쇄 작업이 대기열에 안 들어옴" + (f" ({'·'.join(problems)})" if problems else "")
                break
            if now >= timeout:
                stuck = [jid for jid in mine if jid in jobs]
                bad = [p for p in problems if p not in ("토너 부족", "절전")]
                res.reason = ("·".join(bad) if bad else f"대기열에서 {int(timeout)}초 넘게 안 빠짐")
                deleted = [jid for jid in stuck if self.delete(jid)]
                if deleted:
                    res.reason += " (대기열에서 지움)"
                break
            self.sleep(poll)
        res.seconds = round(self.clock() - t0, 1)
        res.notes = problems
        return res


def spooler_jobs_printed(name: str, runner=None) -> int | None:
    """스풀러 성능 카운터 TotalJobsPrinted (스풀러 시작 뒤 누적). 못 읽으면 None."""
    import subprocess
    ps = ("(Get-CimInstance Win32_PerfRawData_Spooler_PrintQueue | Where-Object Name -eq '"
          + name.replace("'", "''") + "').TotalJobsPrinted")
    try:
        out = runner(ps) if runner is not None else subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=15,
            creationflags=0x08000000).stdout
        return int(str(out).strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- SumatraPDF
ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
SUMATRA_VERSION = "3.6.1"
SUMATRA_ZIP = TOOLS / f"SumatraPDF-{SUMATRA_VERSION}-64.zip"
SUMATRA_EXE = TOOLS / "SumatraPDF.exe"


def ensure_sumatra(exe: Path = SUMATRA_EXE, zip_path: Path = SUMATRA_ZIP) -> Path:
    """tools/SumatraPDF.exe (없으면 공식 zip에서 풀기)."""
    if exe.exists():
        return exe
    if not zip_path.exists():
        raise FileNotFoundError(f"{zip_path.name} 없음 — README '인쇄' 절의 출처에서 받아 tools/ 에")
    import zipfile
    with zipfile.ZipFile(zip_path) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".exe"))
        tmp = exe.with_suffix(".tmp")
        with z.open(name) as src, open(tmp, "wb") as dst:
            dst.write(src.read())
    tmp.replace(exe)
    return exe


def pdf_pages(path) -> int:
    """PDF 쪽 수 (/Type /Page 개수, /Pages 제외). PDF가 아니거나 못 읽으면 0."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return 0
    if not data.startswith(b"%PDF"):
        return 0
    return len(re.findall(rb"/Type\s*/Page(?![s\w])", data))


class SumatraSender:
    """받은 PDF 를 기본 프린터로 조용히 (창 없음). start → (대기열 관찰) → finish."""

    def __init__(self, exe: Path | None = None, popen=None, timeout: float = 60.0):
        self.exe = Path(exe) if exe else ensure_sumatra()
        self.popen = popen or subprocess.Popen
        self.timeout = timeout

    def args(self, pdf) -> list[str]:
        return [str(self.exe), "-print-to-default", "-silent", "-exit-when-done", str(pdf)]

    def start(self, pdf):
        return self.popen(self.args(pdf), creationflags=0x08000000, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL)

    def finish(self, proc) -> tuple[int | None, str]:
        """(종료 코드, 오류 글자). 안 끝나면 끄고 '응답 없음'."""
        try:
            rc = proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            return None, f"SumatraPDF {int(self.timeout)}초 응답 없음"
        return rc, "" if rc == 0 else f"SumatraPDF 종료 코드 {rc}"
