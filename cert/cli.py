"""agent.py cert blank|read|find|status|print."""
from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

from cert import CertError

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "cert"


def _cfg() -> dict:
    import watcher
    return watcher.load_config()


def cmd_blank(kind: str = "all", copies: int = 1, out: str | None = None, cfg: dict | None = None) -> int:
    """빈성적서 폴더(cert.blank_dir)의 10종 + 합본을 최신으로. --out 이면 그 폴더에 고른 종류만, --copies 면 N장 파일을 더 만듦."""
    from cert import blanks, forms
    kinds = list(forms.KINDS) if kind.lower() == "all" else [kind.upper()]
    if kinds[0] not in forms.KINDS:
        print(f"모르는 양식 {kind!r} — " + ", ".join(f"{k} {v['title']}" for k, v in forms.KINDS.items()) + ", all")
        return 1
    if copies < 1:
        print("--copies 는 1 이상")
        return 1
    folder = Path(out) if out else blanks.blank_dir(cfg if cfg is not None else _cfg()) or OUT / "blank"
    done = []
    try:
        if not out:
            done.append(blanks.save(folder))
        if out or copies > 1:
            done.append(blanks.save(folder, kinds, copies))
    except OSError as e:
        print(f"저장 실패 {folder}: {e}")
        return 1
    for s in done:
        for p in s.files:
            print(f"{p}  {'저장' if p in s.written else '그대로'}")
        for p in s.moved:
            print(f"{p}  옛 버전 옮김")
    errors = [e for s in done for e in s.errors]
    for e in errors:
        print("! " + e)
    return 1 if errors else 0


def save_aligned(src: Path, folder: Path) -> None:
    """쪽마다 <파일>_정렬.jpg (둘째 쪽부터 <파일>_2쪽_정렬.jpg): 정렬된 쪽 + 칸 이름·빨간 사각형. AI 를 안 부름."""
    import cv2

    from cert import align
    folder.mkdir(parents=True, exist_ok=True)
    try:
        pages = align.load_pages(src)
    except CertError as e:
        print(f"정렬 그림 없음: {e}")
        return
    for n, img in enumerate(pages, 1):
        if align.is_blank(img):
            continue
        try:
            al = align.align(img)
            got = align.draw_fields(al)
        except (CertError, KeyError) as e:
            print(f"{n}쪽 정렬 그림 없음: {e}")
            continue
        path = folder / (f"{src.stem}_정렬.jpg" if n == 1 else f"{src.stem}_{n}쪽_정렬.jpg")
        path.write_bytes(cv2.imencode(".jpg", got, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes())   # imwrite 는 한글 경로 안 됨
        print(f"{n}쪽 {al.kind}-{al.version}  정렬 {path}")


def cmd_read(path: str, db_path: str, out: str | None = None, vision=None, items=None, debug: bool = False) -> int:
    """읽기만: 값 출력 + 검토 JPG·제출용 PDF 미리보기를 data/cert/read/ 에. 원본·완료 폴더·DB·문자 안 건드림 (DB·시트는 읽기만)."""
    from cert import clients, output, reader, sheetrows, watch
    from cert.vision import VisionError

    src = Path(path)
    if not src.is_file():
        print(f"파일 없음: {src}")
        return 1
    folder = Path(out) if out else OUT / "read" / f"{src.stem}_{datetime.now():%Y%m%d_%H%M%S}"
    if debug:
        save_aligned(src, folder)
    cfg = _cfg()
    opts = watch.options(cfg)
    vision = vision or watch.make_vision(opts)
    con = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        master = clients.load_master(con)
    finally:
        con.close()
    month: list[str] = []
    if items is None:
        try:
            items = sheetrows.from_sheets(cfg, master, names=month)
        except Exception as e:  # noqa: BLE001 — 시트를 못 읽어도 판독 시험은 계속
            print(f"현황표 읽기 실패 ({type(e).__name__}) — 대조 없이 읽음")
            items = []
    try:
        reports = reader.read_file(src, vision, master, items, float(opts["angle_tol_deg"]), month=month)
    except (CertError, VisionError) as e:
        print(f"실패: {e}")
        return 1
    for r in reports:
        print(f"== {r.report_no}  {r.client}  검사 {r.day}  {len(r.pages)}장 (스캔 {', '.join(map(str, r.source_pages))}쪽)")
        for t in r.tiles:
            print(f"  {t.label:<14} {' '.join(t.value.split()) or '(빈칸)'}" + (f"   [확인] {t.reason}" if t.reason else ""))
        for n in r.notes:
            print("  · " + n)
        if r.mismatch:
            print("  ! " + r.mismatch)
        pdf, jpg = output.write(r, folder)
        print(f"  확인 {len(r.checks)}칸\n  검토 {jpg}\n  미리보기 {pdf}")
    print(f"AI {vision.calls}회 ${vision.cost:.4f}")
    return 0


def cmd_redo(path: str, con: sqlite3.Connection, cfg: dict | None = None, vision=None, items=None, printer=None,
             notify=None) -> int:
    """cert read <파일> --redo: 같은 스캔의 이전 기록(certs 행, 완료성적서의 제출용 PDF·검토 JPG)을 지우고
    감시와 똑같이 다시 처리 (DB·완료성적서·자동 인쇄). 처리됨 폴더의 원본은 그 자리에 둠. 문자 대신 화면에 출력."""
    from cert import clients, sheetrows, store, watch
    from cert.vision import VisionError

    src = Path(path).resolve()
    if not src.is_file():
        print(f"파일 없음: {src}")
        return 1
    cfg = cfg if cfg is not None else _cfg()
    opts = watch.options(cfg)
    if not opts["inbox"] or not opts["done"]:
        print("config cert.inbox·cert.done 이 비어 있음")
        return 1
    if opts["auto_print"] and printer is None:
        from gyeongri import web as gw
        if gw.headless_session():
            import desktop_run
            print(desktop_run.hint(f'cert read "{src}" --redo'))
            return 1
    store.ensure_tables(con)
    old = [dict(zip(store.ALL, r)) for r in con.execute(
        f"SELECT {', '.join(store.ALL)} FROM certs WHERE lower(source_path)=lower(?)", (str(src),))]
    gone: list[Path] = []
    for rec in old:
        for f in (result_file(rec, opts["done"]), Path(rec["review_path"] or "")):
            if f is not None and f.is_file():
                try:
                    f.unlink()
                except OSError as e:
                    print(f"이전 파일을 못 지움 (열려 있음?) {f}: {e} — 다시 처리 안 함")
                    return 1
                gone.append(f)
        con.execute("DELETE FROM certs WHERE report_no=?", (rec["report_no"],))
    con.commit()
    for rec in old:
        print(f"이전 기록 지움 {rec['report_no']}" + (f" (인쇄 {rec['printed_at']})" if rec["printed_at"] else ""))
    for f in gone:
        print(f"  지움 {f}")
    master = clients.load_master(con)
    if items is None:
        try:
            items = sheetrows.from_sheets(cfg, master, names=[])
        except Exception as e:  # noqa: BLE001 — 시트를 못 읽어도 다시 처리는 계속
            print(f"현황표 읽기 실패 ({type(e).__name__}) — 대조 없이 읽음")
            items = []
    w = watch.CertWatch(cfg, con, vision=vision, master=master, printer=printer,
                        notify=notify or (lambda text: print("알림: " + text)))
    try:
        reports = w.process(src, None, items)
    except (CertError, VisionError) as e:
        print(f"실패: {e}")
        return 1
    for r in reports:
        rec = store.get(con, r.report_no) or {}
        how = ("인쇄함 " + rec["printed_at"]) if rec.get("printed_at") else (
            f"인쇄 실패 ({rec['print_error']})" if rec.get("print_error") else
            f"보류 — 확인 {len(r.checks)}칸 ({', '.join(r.checks)})" if r.checks else "인쇄 안 함 (auto_print 꺼짐)")
        print(f"== {r.report_no}  {r.client}  검사 {r.day}  {how}\n  {rec.get('result_path', '')}")
    return 0


def cmd_find(con: sqlite3.Connection, query: str) -> int:
    from cert import store
    rows = store.find(con, query)
    for r in rows:
        print(f"{r['report_no']}  {r['client']}  {r['cert_date']}  {r['pages']}장"
              + (f"  확인 {r['n_check']}칸({r['checks']})" if r["n_check"] else "") + f"\n  {r['result_path']}")
    if not rows:
        print(f"{query!r} 성적서 없음")
    return 0 if rows else 1


def cmd_status(con: sqlite3.Connection, cfg: dict | None = None, today: date | None = None) -> int:
    from cert import store, watch
    from cert.align import SCAN_EXT
    opts = watch.options(cfg if cfg is not None else _cfg())
    day = (today or date.today()).isoformat()
    n, k = store.today_counts(con, day)
    printed, held = store.print_counts(con, day)
    print(f"감시 {'켜짐' if opts['enabled'] else '꺼짐'} — 오늘 처리 {n}건 (확인 칸 있는 것 {k}건)")
    print(f"자동 인쇄 {'켜짐' if opts['auto_print'] else '꺼짐'} — 오늘 인쇄 {printed}건 · 보류 {held}건")
    inbox = Path(opts["inbox"]) if opts["inbox"] else None

    def count(folder):
        return sum(p.suffix.lower() in SCAN_EXT for p in folder.iterdir()) if folder.is_dir() else 0
    if inbox:
        print(f"받은함 대기 {count(inbox)}개 · 확인필요 폴더 {count(inbox / watch.CHECK_DIR)}개  {inbox}")
    return 0


def result_file(rec: dict, done: str) -> Path | None:
    """결과 PDF. 사람이 '_확인필요' 를 떼는 등 이름을 바꿨으면 같은 폴더에서 ReportNo 로 찾음."""
    p = Path(rec["result_path"])
    if p.is_file():
        return p
    for folder in {p.parent, Path(done or p.parent)}:
        hit = sorted(folder.glob(f"*{rec['report_no']}*.pdf")) if folder.is_dir() else []
        hit = [f for f in hit if re.search(re.escape(rec["report_no"]) + r"(?!-?\d)", f.name)]      # 묶음의 다른 장(-2, -10) 말고
        if hit:
            return hit[0]
    return None


def cmd_print(con: sqlite3.Connection, report_no: str, cfg: dict | None = None, queue=None, sender=None,
              force: bool = False, printer=None) -> int:
    """제출용 PDF 를 명세표 프린터(gyeongri.print.statement_printer, 비면 기본 프린터)로.
    이미 인쇄한 번호는 PDF 를 그 뒤에 고쳤을 때만, 아니면 --force 로만 다시 인쇄."""
    from cert import store, watch
    from cert.printing import CertPrinter
    cfg = cfg if cfg is not None else _cfg()
    rec = store.get(con, report_no)
    if rec is None:
        print(f"{report_no!r} 성적서 없음 (cert find 로 찾기)")
        return 1
    pdf = result_file(rec, watch.options(cfg)["done"])
    if pdf is None:
        print(f"PDF 없음: {rec['result_path']}")
        return 1
    if rec["printed_at"] and not force:
        when = datetime.fromisoformat(rec["printed_at"])
        if pdf.stat().st_mtime <= when.timestamp():
            print(f"이미 인쇄함 {when:%m-%d %H:%M} — 그대로 다시 인쇄하려면 cert print {rec['report_no']} --force")
            return 1
        print(f"{when:%m-%d %H:%M} 인쇄 뒤 고친 PDF — 다시 인쇄")
    if rec["n_check"]:
        print(f"주의: 확인 {rec['n_check']}칸({rec['checks']}) 있는 성적서")
    if printer is None:
        if queue is None:
            from gyeongri import web as gw
            if gw.headless_session():
                import desktop_run
                print(desktop_run.hint(f"cert print {report_no}"))
                return 1
        printer = CertPrinter(cfg, queue, sender)
    why = printer.print_pdf(pdf)
    store.mark_printed(con, rec["report_no"], datetime.now(), why)
    con.commit()
    print(f"인쇄 {'성공' if not why else '실패(' + why + ')'} — {pdf.name} → {printer.name or '기본 프린터'}")
    return 0 if not why else 1
