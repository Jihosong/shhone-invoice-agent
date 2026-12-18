"""성적서 인쇄 (2단계): 제출용 PDF 자동 인쇄 · 보류 안내문 — 명세표 프린터(gyeongri.print.statement_printer).

성공 근거는 명세표 인쇄와 같음(gyeongri/printer.py — 대기열에 들어왔다 빠짐 또는 스풀러 인쇄 수 +1). 다만 그동안
프린터·작업에 용지 없음·걸림·오프라인 같은 막힘이 보였으면 '빠졌어도' 실패로 본다 (명세표 '성공인데 종이 없음' 사례).
"""
from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path

from loguru import logger

# 이 둘은 경고일 뿐 종이는 나옴
HARMLESS = ("토너 부족", "절전")

NOTICE = {
    "check": ["성적서 확인 필요", "대표 또는 BENNY에게 문의하세요.", "─────",
              "Laporan inspeksi perlu dicek.", "Silakan hubungi Bapak Jiho atau BENNY."],
    "rescan": ["성적서 확인 필요", "스캔을 다시 해 주세요 (종이를 왼쪽 위 모서리에 맞춰)", "─────",
               "Laporan inspeksi perlu dicek.", "Silakan scan ulang (rapatkan kertas ke sudut kiri atas)"],
}
BIG, TITLE, SMALL = 26, 40, 12        # pt — 본문 24pt 이상


def notice_lines(opts: dict, rescan: bool) -> list[str]:
    """config cert.hold_notice.check / rescan (줄 목록, 비면 기본)."""
    key = "rescan" if rescan else "check"
    got = ((opts.get("hold_notice") or {}).get(key)) or NOTICE[key]
    return [str(x) for x in got]


def _wrap(text: str, font: str, size: float, room: float) -> list[str]:
    from reportlab.pdfbase.pdfmetrics import stringWidth
    out, cur = [], ""
    for word in text.split(" "):
        nxt = f"{cur} {word}".strip()
        if cur and stringWidth(nxt, font, size) > room:
            out.append(cur)
            cur = word
        else:
            cur = nxt
    return out + [cur] if cur else out


def notice_pdf(path, lines: list[str], foot: str) -> Path:
    """A4 한 장: 가운데 정렬 큰 글씨 lines (첫 줄 제목 굵게, '─' 로만 된 줄은 가로줄) + 아래 작은 글씨 foot."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    from cert import forms
    forms._fonts()
    w, h = A4
    room = w - 2 * 50
    c = canvas.Canvas(str(path), pagesize=A4)
    rows: list[tuple[str, str, float]] = []      # (글, 글꼴, 크기) / ('', 'RULE', 간격)
    for i, line in enumerate(lines):
        if line.strip() and not line.strip().strip("─-—_="):
            rows.append(("", "RULE", BIG))
            continue
        font, size = ("KRB", TITLE) if i == 0 else ("KR", BIG)
        rows += [(t, font, size) for t in _wrap(line, font, size, room)]
    gap = 1.45
    total = sum(s * gap for _, _, s in rows)
    y = h / 2 + total / 2 + 40
    for text, font, size in rows:
        y -= size * gap
        if font == "RULE":
            c.setLineWidth(1.2)
            c.line(w / 2 - 90, y + size * 0.4, w / 2 + 90, y + size * 0.4)
            continue
        c.setFont(font, size)
        c.drawCentredString(w / 2, y, text)
    y -= 50
    c.setFont("KR", SMALL)
    for t in _wrap(foot, "KR", SMALL, room):
        c.drawCentredString(w / 2, y, t)
        y -= SMALL * 1.5
    c.showPage()
    c.save()
    return Path(path)


def hold_foot(client: str, kind: str, at: datetime, checks: list[str]) -> str:
    """'태승기계 · 태승기계 양식 · 14:05 · 확인 2칸 (공차 2행, 조도 1-3)'."""
    from cert import forms
    title = forms.KINDS.get(kind, {}).get("title", kind)
    names = ", ".join(checks[:3]) + (" …" if len(checks) > 3 else "")
    return f"{client or '(수신 미상)'} · {title} 양식 · {at:%H:%M} · 확인 {len(checks)}칸 ({names})"


def fail_foot(name: str, at: datetime, why: str) -> str:
    return f"{name} · {at:%H:%M} · {why}"


class CertPrinter:
    """명세표 프린터 한 대. queue·sender 는 처음 인쇄할 때 만듦 (테스트는 가짜를 넣음)."""

    def __init__(self, cfg: dict | None, queue=None, sender=None):
        self.cfg, self.queue, self.sender = cfg or {}, queue, sender

    def _ready(self) -> str:
        """queue·sender 준비. 못 하면 사유."""
        if self.queue is not None and self.sender is not None:
            return ""
        from gyeongri import web as gw
        if gw.headless_session():
            return "원격 세션이라 프린터 못 씀"
        try:
            from envelope import printer_names
            from gyeongri.printer import PrinterQueue, SumatraSender
            self.queue = self.queue or PrinterQueue(printer_names(self.cfg)[0] or None)
            self.sender = self.sender or SumatraSender(printer=self.queue.name, settings="noscale")
        except Exception as e:  # noqa: BLE001
            self.queue = self.sender = None
            return f"프린터 준비 실패 {type(e).__name__}: {e}"[:120]
        return ""

    @property
    def name(self) -> str:
        return str(getattr(self.queue, "name", "") or "")

    def print_pdf(self, pdf) -> str:
        """한 파일 인쇄. '' = 종이 나옴, 아니면 실패 사유."""
        why = self._ready()
        if why:
            return why
        try:
            ready = self.queue.check_ready()
            if ready:
                return f"프린터 {ready}"
            before = self.queue.job_ids()
            proc = self.sender.start(pdf)
            w = self.queue.watch(before, timeout=60, appear_timeout=30)
            _, err = self.sender.finish(proc)
        except Exception as e:  # noqa: BLE001 — 인쇄 실패는 기록·문자로, 감시는 계속
            logger.exception("성적서 인쇄 예외 {}", Path(pdf).name)
            return f"예외 {type(e).__name__}"
        if not w.ok:
            return (w.reason or "실패") + (f" / {err}" if err else "")
        bad = [n for n in (getattr(w, "notes", None) or []) if n not in HARMLESS]
        if bad:      # 대기열에서는 빠졌지만 종이가 안 나왔을 수 있음
            return "·".join(bad)
        return ""

    def print_notice(self, lines: list[str], foot: str) -> str:
        with tempfile.TemporaryDirectory(prefix="cert_notice_") as tmp:
            pdf = notice_pdf(Path(tmp) / "성적서_확인필요_안내.pdf", lines, foot)
            return self.print_pdf(pdf)
