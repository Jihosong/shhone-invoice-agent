"""shhone-invoice-agent 진입점.

사용:
    python agent.py run         # 시트 감시 → 단가 산출 → 거래명세표 발행 루프
    python agent.py import <거래명세표목록.xls> <품목별판매현황.xls>  # 경리나라 내려받기 → DB 적재
    python agent.py blocks      # 현재 월 탭의 묶음 목록 출력 (dry-run, 시트 수정 없음)
    python agent.py issue       # 한 바퀴 돌고 명세표발행대기 묶음을 data/outbox/YYYYMMDD_HHMM.xls 한 파일로
    python agent.py issue --dry-run  # 파일만 임시 폴더에 (시트·DB 안 건드림)
    python agent.py outbox      # outbox 파일별 포함 묶음·상태
    python agent.py outbox archive <파일…>  # 경리나라 목록에 실제로 있으면(명세표마다 확인·번호 기록·시트 W열) → uploaded/manual_<파일>, '사람 업로드'
    python agent.py outbox archive --no-file <파일…>  # 파일이 이미 없으면 issue_files 만 '사람 업로드' (경리나라 확인 없음)
    python agent.py aliases check     # config/client_aliases.yaml 검사 (틀린 줄 표시)
    python agent.py aliases suggest   # 시트의 미해석 거래처 → 마스터 후보 (yaml 주석 형식)
    python agent.py clients find <검색어>  # 마스터 이름 부분일치: 정식명/사업자번호/최근거래/올해 건수
    python agent.py clients add "<정식명>" <사업자번호>  # 경리나라 import에 없는 거래처 수동 등록
    python agent.py clients trend <거래처>  # 재주문 쌍(품목·날짜·단가 전후·변화율) + 동결형/인상형 판정 근거
    python agent.py backtest build [--year 2026]  # 임가공 월 탭 전부(읽기만) + DB 실제 단가 → data/backtest/ 정답지
    python agent.py backtest run --no-ai  # 정답지 match≠none 행에 사다리(사전단가·동일품) 채점 → results_noai.csv
    python agent.py backtest run --ai --limit 200 --seed 0  # 미결 행 표본 Claude 견적 채점 → results_ai.csv
    python agent.py backtest plus  # '+' 다품목 행만: 견적완료(high) 전후 비율 + high 행 품목별 ±10% 적중 (API 없음)
    python agent.py backtest inflation  # DB 같은 거래처·같은 품목 연도별 단가 변화율 → data/backtest/inflation.csv
    python agent.py notify test "문구"  # SMS 설정 확인용 실제 1통 발송 (.env NCP_*·SMS_*)
    python agent.py notify summary      # 지금 시점 일일 요약 1통 즉시 발송 (테스트용)
    python agent.py notify log [--today]  # 문자 전송 기록(sms_log)
    python agent.py cert blank [종류|all] [--copies N] [--out 폴더]  # 성적서 현장용 빈 양식
    python agent.py cert read <스캔파일> [--debug]  # 성적서 판독 시험 (읽기만) / cert find · status · print <ReportNo>
    python agent.py gyeongri check  # 경리나라 웹(크롬) 자동화 타당성 확인 — 데스크톱 세션에서 실행 (data/probe/web_*)
    python agent.py gyeongri upload <xls> [--dry-run]  # 웹 엑셀일괄등록 (중복 확인·대조, dry-run은 저장 안 누름)
    python agent.py gyeongri find --date 2026-11-27 [--client 이름|사업자번호] [--total 합계]  # 목록 조회
    python agent.py gyeongri color <명세표번호…> <색>   # 메모 색 (노랑·초록·파랑·주황·빨강·하양)
    python agent.py gyeongri manager <명세표번호…> <이름>  # 공급자 담당자 (웹에 바꾸는 화면 없음 — 사유 반환)
    python agent.py gyeongri status  # 크롬·로그인·오늘 업로드 건수
    python agent.py gyeongri login-test [--restart]  # 로그인 시험: 정책 → 로그인 → 로그아웃 → 다시 로그인
    scripts/desktop_run.bat <위 인자…>  # SSH(화면 없음)에서 화면 필요 명령을 데스크톱 세션에서 실행·출력·종료 코드
    python agent.py gyeongri sync [--days 62] [--clients-only|--no-clients] [--dry-run]
        # 올린 명세표를 번호로 다시 찾아 지금 거래일·합계 기록 (import 전에 자동) + 거래처조회 → clients 보강
    python agent.py gyeongri quotes sync [--months 6] [--client 이름] [--dry-run]  # 견적서 목록 → DB (읽기 전용)
    python agent.py gyeongri quotes capture [--timeout 300]  # 사람이 견적서 상세 팝업을 여는 동안 응답 기록 (읽기 전용)
    python agent.py gyeongri quotes find <거래처> [검색어]  # 그 거래처 6개월 내 견적 품목·단가·일자 (DB 만)
    python agent.py gyeongri print <번호…>   # 명세표 인쇄(기본 프린터·대기열 확인) → 초록·명세표인쇄완료(AI) (데스크톱 세션)
    python agent.py gyeongri print-test     # 여백 눈금 시험지 1장 + 거래처명 스탬프 (print_margin_mm·stamp 로 조정)
    python agent.py gyeongri stamp-sample [pdf] [--name 이름]  # 인쇄 없이 스탬프 사본 + data/probe/stamp_sample.png
    python agent.py gyeongri print-pending  # 우리가 올린 것 중 인쇄 기록 없는 노랑만 인쇄 + 초록 (재실행해도 중복 없음)
    python agent.py envelope test [--origin 52.5,0] [--pdf-only]  # A4 좌표 시험지 (10mm 눈금·좌표·봉투 자리·견본)
    python agent.py envelope print <거래처> [--pdf-only]  # 택배주소 탭에서 찾아 봉투 1장 (수동)
    python agent.py monthend <탭> [--out 폴더] [--upload]  # 호닝파이프 월말 결산을 Q1 체크 없이 (Q1·문자 안 건드림)
    python agent.py stock status            # 호닝파이프 재고: 줄마다 부족/정상·마지막 문자 시각 (재고현황 읽기 전용)·차감 시작 시각
    python agent.py stock moves <행ID|규격>  # 재고 변동 기록 (차감·취소·조정·되돌림)
    python agent.py stock undo <행ID>        # 그 행 차감 되돌림 (재고 C += 본 수, 절단완료를 풀 때까지 다시 안 뺌)
    python agent.py ai test     # Claude API 짧은 호출 1번: 응답 시간·모델·오류 (키·네트워크·프록시 확인)
    python agent.py calibrate   # 화면 좌표/비전 보정
"""
import argparse


def _file_log() -> None:
    import sys
    from pathlib import Path

    from loguru import logger

    # 콘솔만으로는 사고 뒤 원인을 못 찾음 → 파일에도 남김 (10MB 회전, 14개 보관)
    log_dir = Path(__file__).parent / "logs"
    log_dir.mkdir(exist_ok=True)
    logger.add(log_dir / "agent.log", rotation="10 MB", retention=14, encoding="utf-8", enqueue=True)
    if not sys.stderr.isatty():
        # 작업 스케줄러(run_agent.bat → logs/run_stdout.log): 같은 내용은 agent.log에 있으니 콘솔 출력은 경고 이상만
        # (run_stdout.log는 재시작 때만 회전 — 커지지 않게)
        logger.remove(0)
        logger.add(sys.stderr, level="WARNING")


def _pipeline(dry_run: bool):
    import notifier
    import pricer
    import watcher
    from issuer.outbox import Issuer

    cfg = watcher.load_config()
    w = watcher.Watcher(cfg, dry_run=dry_run)
    w.defer_flush = True  # watcher+pricer 쓰기를 한 번에 (사람 확인 행은 같은 바퀴에 견적완료(사람확인/사람수정)까지)
    if not dry_run:  # 문자 알림 — watcher와 같은 DB 연결 (dry-run이면 문자 없음)
        inst = notifier.setup(cfg, w.con, background=True)   # HTTP는 전송 스레드 — 문자가 느려도 감시 계속
        if str((cfg.get("issue") or {}).get("mode") or "file").lower() == "web":
            from issuer import web_mode
            inst.print_wait_counter = lambda: web_mode.count_print_waiting(cfg)   # 일일 요약 '인쇄 대기(노랑)'
        try:   # 명세표·봉투 프린터 큐 확인 — 봉투 큐 없으면 WARNING 1줄 + 봉투 기능만 끔
            import envelope
            envelope.startup_check(cfg)
        except Exception as e:  # noqa: BLE001
            from loguru import logger
            logger.warning("프린터 큐 확인 실패 — 봉투 기능 꺼짐: {}", e)
            envelope._state.update(checked=True, queue_ok=False)
    return cfg, w, pricer.Pricer(cfg, w.con, dry_run=dry_run), Issuer(cfg, w.con, dry_run=dry_run)


def _quote_cycle(w, p) -> None:
    """시트 감시 → 상태(입력중/확정/기존건 …) → 확정 행 단가 산출 → 둘의 시트 쓰기를 시트당 한 번에.
    켠 뒤 첫 바퀴는 watcher 보호 모드 (지문 그대로인 행은 상태·쓰기 없음). 첫 바퀴에 대량 재견적이 감지되면
    watcher가 RestartGuardError (DB 되돌림·쓰기 버림) → _guarded가 ERROR로 끝냄."""
    try:
        w.run_once()
        p.run_once(w.snapshots)
    finally:
        w.flush_writes()


GUARD_EXIT = 3  # 대량 재견적 가드 — run_agent.bat이 다시 띄우지 않음 (사람이 원인 확인 후 시작). 2는 이중 실행.


class GuardStop(SystemExit):
    """종료 코드 GUARD_EXIT + 사유 문구 (str)."""

    def __init__(self, msg: str):
        super().__init__(GUARD_EXIT)
        self.msg = msg

    def __str__(self) -> str:
        return self.msg


def _guarded(fn):
    """재시작 후 대량 재견적 감지(watcher.RestartGuardError) → 종료 코드 3 (시트·DB 그대로)."""
    import sys

    import watcher

    try:
        return fn()
    except watcher.RestartGuardError as e:
        print(f"중단: {e}", file=sys.stderr)
        raise GuardStop(f"중단: {e}") from None


def _start_checks(args: argparse.Namespace) -> None:
    """시작 로그 + 재시작 반복(10분 안 3회 이상) 감지 → 오류 문자 1통 (data/restarts.json)."""
    import os

    from loguru import logger

    import notifier
    import ops

    logger.info("에이전트 시작 (PID {}, 버전 {}){}", os.getpid(), ops.git_version(), " [dry-run]" if args.dry_run else "")
    if args.dry_run:
        return
    try:
        if ops.consume_planned_restart():
            logger.info("{} 후 시작 — 재시작 반복 감지에서 셈하지 않음", ops.PLANNED_LOG)
            return
        n = ops.record_start()
    except OSError as e:
        logger.warning("재시작 기록 실패: {}", e)
        return
    if n:
        logger.error("재시작 반복: 10분 안에 {}회 시작", n)
        notifier.alert(f"에이전트가 10분 안에 {n}회 재시작됨 — logs/agent.log·run_stdout.log 확인"
                       " (반복이 멈출 때까지 추가 문자 없음)")


def cmd_run(args: argparse.Namespace) -> None:
    """감시 루프. 치명적 예외(대량 재견적 가드 포함)로 끝나면 마지막 오류 문자를 보내고 종료 (Ctrl+C는 문자 없음).
    data/agent.lock으로 이중 실행 방지 (살아 있는 PID가 쥐고 있으면 종료 코드 2). data/agent.stop(agent_ctl stop)이
    생기면 정상 종료. 무응답 감시견(hangwatch): 4분 넘게 바퀴가 안 끝나면 스택 logs/hang_<시각>.txt + 오류 문자 + 종료 코드 1."""
    import hangwatch
    import notifier
    import ops

    _file_log()
    from loguru import logger

    lock = ops.RunLock()
    try:
        lock.acquire()
    except ops.AlreadyRunning as e:
        logger.warning("{} — 이번 실행은 종료", e)
        print(str(e))
        raise SystemExit(2) from None
    try:
        ops.clear_stop()
        _start_checks(args)
        alert = None if args.dry_run else hangwatch.send_alert
        hangwatch.check_backstop(alert=alert)   # 직전 실행이 C 수준 비상 정지로 끝났으면 기록 옮기고 문자
        hangwatch.start(alert=alert, heartbeat=None if args.dry_run else ops.write_heartbeat)
        try:
            _run_loop(args)
        except KeyboardInterrupt:
            notifier.tick(summary=False)
            raise
        except BaseException as e:
            reason = str(e) if isinstance(e, SystemExit) else f"{type(e).__name__}: {e}"
            if not isinstance(e, SystemExit):
                logger.exception("run 치명적 예외로 종료")
            if not args.dry_run:
                if ops.storm_alerted():
                    logger.warning("재시작 반복 중 — 종료 문자 생략: {}", reason)
                else:
                    notifier.fatal(reason)
            raise
    finally:
        notifier.close(wait=20)   # 전송 스레드에 남은 문자 마무리·sms_log 저장
        hangwatch.stop()
        lock.release()
        ops.clear_stop()


def _run_loop(args: argparse.Namespace) -> None:
    import time

    from loguru import logger

    import hangwatch
    import notifier
    import ops

    cfg, w, p, iss = _pipeline(args.dry_run)
    interval = int(cfg["common"].get("poll_interval_sec", 15))
    bundle_every = float((cfg.get("issue") or {}).get("bundle_interval_min", 3)) * 60
    last_bundle = None
    cycles = 0
    import unreg_sync
    unreg = unreg_sync.UnregSync()
    from gyeongri import quotes_sync
    qauto = bool(((cfg.get("gyeongri") or {}).get("quote_list") or {}).get("auto", False))
    quotes = quotes_sync.QuoteSync(getattr(w, "con", None), enabled=qauto and not args.dry_run)
    if p is not None:
        p.quote_sync = quotes   # pricer: 동일품 이력 없음 + 그 거래처 캐시가 2시간 넘음 → 그 거래처만 바퀴 끝에 다시 읽기 (그 행은 한 바퀴 미룸)
    import month_end
    monthly = month_end.MonthEndWatch(cfg) if "pipe" in (cfg.get("sheets") or {}) else None
    import stock
    stockw = stock.StockWatch(cfg, w.con) if "pipe" in (cfg.get("sheets") or {}) else None
    if not args.dry_run:   # 현장용 빈 양식을 드롭박스 빈성적서 폴더에 최신으로 (cert.enabled 와 상관없음)
        from cert import blanks
        blanks.at_start(cfg)
        hangwatch.progress("성적서 빈 양식 끝")
    certw = None
    if (cfg.get("cert") or {}).get("enabled") and not args.dry_run:
        from cert.watch import CertWatch
        certw = CertWatch(cfg, w.con, progress=hangwatch.progress)
    while True:
        started = time.monotonic()
        _guarded(lambda: _quote_cycle(w, p))
        cycles += 1
        hangwatch.progress("견적 바퀴 끝")   # 다음 발행기 단계(업로드 최대 3분)는 여기부터 셈
        # 명세표발행대기 표시·명세표발행완료(AI) 마감, 주기마다 outbox 파일 묶음 (dry-run이면 파일 안 만듦 → agent.py issue --dry-run)
        due = not args.dry_run and (last_bundle is None or started - last_bundle >= bundle_every)
        iss.run_once(w.snapshots, bundle=due)
        if due and not getattr(iss, "lock_skipped", False):   # CLI가 경리나라를 쓰느라 건너뛴 묶기는 다음 바퀴에 다시
            last_bundle = started
        if monthly is not None:   # 호닝파이프 당월·직전 달 탭 Q1 체크 → 월말 결산 (Q1:X1 읽기 1회)
            try:
                monthly.tick(w, iss, dry_run=args.dry_run)
            except Exception:
                logger.exception("월말 결산 확인 실패")
            hangwatch.progress("월말 결산 확인 끝")
        if stockw is not None:   # 호닝파이프 절단완료 → 재고현황 차감·최소재고 경고 (재고표 읽기 1회)
            try:
                stockw.tick(w, dry_run=args.dry_run)
            except Exception:
                w.con.rollback()
                logger.exception("재고 차감 실패 — 다음 바퀴에 다시")
            hangwatch.progress("재고 차감 끝")
        if not args.dry_run:   # 보류-미등록 행이 있으면 거래처 sync (30분에 1회, 같은 행에 신규 0곳 2회 연속이면 2시간·문자 1통) → 다음 바퀴에 해제
            unreg.maybe_run(w.snapshots)
            if certw is not None:   # 현장성적서 스캔 → 완료성적서 (한 바퀴에 한 파일)
                try:
                    certw.tick(w.snapshots)
                except Exception:
                    logger.exception("성적서 처리 실패 — 다음 바퀴에 다시")
                hangwatch.progress("성적서 끝")
            quotes.maybe_run()   # 견적서: 하루 1회 전체(재시작 뒤 첫 바퀴) + 요청된 거래처만 — 30분에 최대 1회 (gyeongri.lock)
        w.api.report()  # 1분마다 Sheets API 호출 수 (한도 사용자당 60/분)
        notifier.tick()  # 문자: 파일 생성 즉시·확인 필요 10분 묶음·조용 시간 이월·매일 일일 요약
        hangwatch.round_done()  # 감시견 + data/heartbeat.json (status '마지막 바퀴 완료')
        if args.once and cycles >= 2:  # 첫 바퀴는 보호 모드라 --once는 보호 바퀴 + 평소 한 바퀴
            return
        from cert.watch import wait_and_watch   # 대기 중에도 성적서 받은함을 cert.poll_sec(5초)마다
        if wait_and_watch(certw, interval - (time.monotonic() - started), w.snapshots):  # agent_ctl stop → 정상 종료
            if ops.stop_reason() == ops.STOP_REASON_RESTART:   # agent_ctl restart (매일 06:00 작업 등)
                logger.info("중지 요청(data/agent.stop) → {}", ops.PLANNED_LOG)
                try:
                    ops.mark_planned_restart()   # 다음 시작은 재시작 반복 감지에서 셈하지 않음
                except OSError as e:
                    logger.warning("계획된 재시작 표시 실패: {}", e)
            else:
                logger.info("중지 요청(data/agent.stop) → 정상 종료")
            notifier.tick(summary=False)
            return


ISSUE_BUSY_MSG = "에이전트 실행 중 — 발행은 에이전트가 처리합니다"


def cmd_issue(args: argparse.Namespace) -> None:
    """수동 발행 한 번. run과 같은 잠금(data/agent.lock) — 에이전트가 돌고 있으면 안내만 하고 종료 코드 2
    (둘이 같은 시트·outbox를 동시에 만지지 않게)."""
    import ops

    lock = ops.RunLock()
    try:
        lock.acquire()
    except ops.AlreadyRunning:
        print(ISSUE_BUSY_MSG)
        raise SystemExit(2) from None
    try:
        if not args.dry_run:
            _file_log()
        _, w, p, iss = _pipeline(args.dry_run)
        for _ in range(2):  # 첫 바퀴는 보호 모드 (지문 그대로인 행은 손대지 않음) → 평소 한 바퀴 더
            _guarded(lambda: _quote_cycle(w, p))
        path = iss.run_once(w.snapshots, bundle=True)
        if not args.dry_run:
            import notifier

            notifier.tick(summary=False)
            notifier.close(wait=20)
        print(path if path else "새로 담을 명세표발행대기 묶음 없음")
    finally:
        lock.release()


def cmd_outbox(args: argparse.Namespace) -> None:
    import watcher
    from issuer.outbox import Issuer, format_outbox

    con = _db()
    if args.action == "archive":
        # 안전장치: 파일 안 명세표가 경리나라 목록에 실제로 있는 것만 '사람 업로드'로 (화면 필요 — SSH면 desktop_run)
        import sys
        from pathlib import Path

        import desktop_run
        from gyeongri.web import GyeongriWeb, headless_session
        from issuer.outbox import archive_checked
        if not args.files:
            raise SystemExit("사용: agent.py outbox archive [--no-file] <파일…>")
        outbox = Issuer(watcher.load_config(), con).outbox_dir()
        if getattr(args, "no_file", False):
            # 파일이 이미 없는 것(사람이 옮기거나 지움): 경리나라 확인 없이 issue_files 만 '사람 업로드'로 — 화면·잠금 불필요
            from issuer.outbox import archive_manual
            rc = 0
            for f in args.files:
                if (outbox / Path(f).name).exists():
                    print(f"{Path(f).name}: outbox에 파일이 있음 — --no-file 없이 실행 (경리나라 목록 확인 후 정리)")
                    rc = 1
                    continue
                print(archive_manual(con, outbox, f, no_file=True))
            sys.exit(rc)
        if headless_session():
            print("화면 없음(SSH·세션 0) — 경리나라 목록 확인이 필요해 거부. "
                  + desktop_run.hint("outbox archive " + " ".join(args.files)))
            sys.exit(1)
        web = GyeongriWeb()
        cfg = watcher.load_config()
        from gyeongri import record
        try:
            res = web.open()
            if res.ok:
                res = web.ensure_logged_in()
            if not res.ok:
                print(f"경리나라 로그인 실패 [{res.data.get('step', '')}] {res.note} — 아무것도 옮기지 않음")
                sys.exit(1)
            rc, lines = archive_checked(con, outbox, args.files, web,
                                        write_numbers=lambda bs: record.write_sheets(con, cfg, bs, numbers_only=True))
        finally:
            web.detach()
        for line in lines:
            print(line)
        sys.exit(rc)
    if args.action:
        raise SystemExit(f"모르는 동작: {args.action} (archive 만 있음)")
    for line in format_outbox(con):
        print(line)


def cmd_import(args: argparse.Namespace) -> None:
    from pathlib import Path

    import feedback
    from config.settings import settings

    Path(settings.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    files = args.files
    if files[0] == "clients":  # python agent.py import clients <거래처목록.xls>
        if len(files) != 2:
            raise SystemExit("사용: python agent.py import clients <거래처목록.xls>")
        feedback.main_clients(files[1], settings.DB_PATH)
        return
    if len(files) != 2:
        raise SystemExit("사용: python agent.py import <매출거래명세표목록.xls> <품목별판매현황.xls>")
    if not getattr(args, "no_sync", False):
        # 월말 대조 전: 우리가 올린 명세표를 번호로 경리나라에서 다시 읽어 지금 거래일·합계를 기록 (화면 없으면 건너뜀, 실패해도 계속)
        try:
            from gyeongri import cli as gcli
            from gyeongri import lock
            from gyeongri.web import headless_session
            lk = None if headless_session() else lock.cli_acquire("cli import sync",
                                                                  out=lambda m: print(m, flush=True))
            if lk is None and not headless_session():
                print("번호 확인 건너뜀: 경리나라 잠금 못 잡음")
            else:
                try:
                    gcli.cmd_sync()
                finally:
                    if lk is not None:
                        lk.release()
        except Exception as e:  # noqa: BLE001
            print(f"번호 확인 건너뜀: {type(e).__name__}: {e}")
    feedback.main(files[0], files[1], settings.DB_PATH)


def format_blocks(snap_rows: list[dict]) -> list[str]:
    """watcher 스냅샷 행 → 묶음당 한 줄: 거래처 / 날짜 / 행번호 / 상태."""
    from collections import Counter

    blocks: dict[str, list[dict]] = {}
    for r in snap_rows:
        blocks.setdefault(r["block_id"], []).append(r)
    lines = []
    for rows in blocks.values():
        rownums = ",".join(str(r["rownum"]) for r in rows)
        st = Counter(r["status"] or "사람처리" for r in rows)
        status = next(iter(st)) if len(st) == 1 else ", ".join(f"{k}×{v}" for k, v in st.items())
        lines.append(f"{rows[0]['block_label']} / {rows[0]['block_date']} / 행 {rownums} / {status}")
    return lines


def cmd_blocks(args: argparse.Namespace) -> None:
    import watcher

    w = watcher.Watcher(watcher.load_config(), dry_run=True)
    # 목록만 (dry-run) — 재시작 보호 바퀴 없이 평소 판정으로 보여 줌 (견적 탭 포함)
    w._first_done.update(k + s for k in w.cfg["sheets"] for s in ("", watcher.QUOTE_SUFFIX))
    w.run_once()  # dry-run: 시트 쓰기 없음, DB 롤백
    for key, snap in w.snapshots.items():
        print(f"== {snap['label']} / {snap['ws'].title} ({len({r['block_id'] for r in snap['rows']})}묶음)")
        for line in format_blocks(snap["rows"]):
            print("  " + line)


def _db():
    import sqlite3

    from config.settings import settings

    return sqlite3.connect(settings.DB_PATH)


def cmd_aliases_check(args: argparse.Namespace) -> None:
    import sys
    from pathlib import Path

    import clients_cli
    import watcher

    path = Path(args.file) if args.file else watcher.ALIASES_YAML
    if not path.exists():
        sys.exit(f"{path} 없음")
    problems = clients_cli.check_aliases(path, _db())
    for line, level, msg in problems:
        print(f"{path.name}:{line}  [{level}] {msg}")
    n_err = sum(1 for _, level, _ in problems if level == "오류")
    print(f"검사 끝: 오류 {n_err}, 경고·안내 {len(problems) - n_err}")
    sys.exit(1 if n_err else 0)


def cmd_aliases_suggest(args: argparse.Namespace) -> None:
    import clients_cli

    texts = args.text or clients_cli.unresolved_from_sheets()
    con = _db()
    for t in texts:
        print(clients_cli.suggestion_line(con, t))


def cmd_clients_find(args: argparse.Namespace) -> None:
    from datetime import date

    import clients_cli

    clients_cli.print_find(_db(), " ".join(args.query), args.year or str(date.today().year))


def cmd_clients_add(args: argparse.Namespace) -> None:
    import sys

    import feedback
    import watcher

    if not watcher.REG_NO_RE.match(args.reg_no):
        sys.exit(f"사업자번호 형식 아님: {args.reg_no!r} (000-00-00000)")
    con = _db()
    msg, ok = feedback.add_manual_client(con, args.name, args.reg_no)
    print(msg)
    if ok:
        print(clients_add_link_line(con))
    sys.exit(0 if ok else 1)


def clients_add_link_line(con) -> str:
    """clients add 뒤: 미등록 거래처 학습 줄(사업자번호 없음)을 새 등록·별칭에 연결 → 출력 한 줄 (건별은 앞에 출력)."""
    import sheet_lines

    n = sheet_lines.link_unreg_report(con, log=print)
    con.commit()
    return f"미등록 거래처 학습 줄 연결: {n}줄 (남은 미연결 {sheet_lines.count_unreg(con)}줄)"


def cmd_clients_trend(args: argparse.Namespace) -> None:
    import sqlite3
    import sys
    from pathlib import Path

    import clients_cli
    from config.settings import settings

    db = Path(settings.DB_PATH)
    db = db if db.is_absolute() else Path(__file__).parent / db
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)  # DB 읽기 전용
    sys.exit(0 if clients_cli.print_trend(con, " ".join(args.query)) else 1)


def cmd_backtest_build(args: argparse.Namespace) -> None:
    import backtest

    backtest.build(args.year, samples=args.samples, none_samples=args.none_samples, seed=args.seed)


def cmd_backtest_run(args: argparse.Namespace) -> None:
    import backtest

    backtest.run_scores(args.year, ai=args.ai, limit=args.limit, seed=args.seed, top=args.top)


def cmd_backtest_plus(args: argparse.Namespace) -> None:
    import backtest

    backtest.run_plus(args.year, top=args.top)


def cmd_backtest_inflation(args: argparse.Namespace) -> None:
    import sqlite3
    from pathlib import Path

    import inflation
    from config.settings import settings

    db = Path(settings.DB_PATH)
    db = db if db.is_absolute() else Path(__file__).parent / db
    inflation.run(sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True))  # DB 읽기 전용


def _notifier_standalone():
    import notifier
    import watcher

    con = _db()
    try:
        cfg = watcher.load_config()
    except Exception:  # noqa: BLE001 — 설정 파일이 깨져도 기본값으로 시험 발송
        cfg = {}
    return notifier.Notifier(cfg, con), con


def cmd_notify_test(args: argparse.Namespace) -> None:
    import sys

    n, _ = _notifier_standalone()
    if n.missing():
        print(f"SMS 미설정: .env에 {', '.join(n.missing())} 없음 → 보내지 않음 (로그 '[SMS-미설정]')")
    text = " ".join(args.text) or "문자 알림 시험"
    ok = n.send("test", text)
    n.save()
    print(("전송 성공" if ok else "전송 실패 (agent.py notify log --today 로 사유 확인)") + f": {n.creds.get('SMS_TO')}")
    sys.exit(0 if ok else 1)


def cmd_notify_summary(args: argparse.Namespace) -> None:
    import sys

    n, _ = _notifier_standalone()
    text = n.summary()
    print(text)
    ok = n.send("summary", text)
    n.save()
    print("전송 성공" if ok else "전송 실패 (agent.py notify log --today 로 사유 확인)")
    sys.exit(0 if ok else 1)


def cmd_notify_log(args: argparse.Namespace) -> None:
    import notifier

    for line in notifier.format_log(_db(), today_only=args.today, limit=args.limit):
        print(line)


def cmd_gyeongri_check(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import check

    sys.exit(check.main())


def cmd_gyeongri_upload(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_upload(args.xls, dry_run=args.dry_run, color=args.color))


def cmd_gyeongri_find(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_find(args.date, args.client, args.total))


def cmd_gyeongri_color(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    if len(args.items) < 2:
        sys.exit("사용: gyeongri color <명세표번호…> <색>")
    sys.exit(cli.cmd_color(args.items[:-1], args.items[-1]))


def cmd_gyeongri_manager(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    if len(args.items) < 2:
        sys.exit("사용: gyeongri manager <명세표번호…> <이름>")
    sys.exit(cli.cmd_manager(args.items[:-1], args.items[-1]))


def cmd_gyeongri_sync(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    if getattr(args, "probe_clients", False):
        sys.exit(cli.cmd_probe_clients())
    sys.exit(cli.cmd_sync(args.days, statements=not args.clients_only, clients=not args.no_clients,
                          dry_run=args.dry_run))


def cmd_gyeongri_quotes(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    if args.quotes_cmd == "sync":
        sys.exit(cli.cmd_quotes_sync(args.months, args.client, args.dry_run))
    if args.quotes_cmd == "capture":
        sys.exit(cli.cmd_quotes_capture(args.timeout))
    sys.exit(cli.cmd_quotes_find(" ".join(args.client), " ".join(args.query or [])))


def cmd_gyeongri_print(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_print(args.nos))


def cmd_gyeongri_print_pending(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_print_pending(args.days))


def cmd_gyeongri_login_test(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_login_test(restart=args.restart, logout=not args.no_logout, grant=not args.no_grant))


def cmd_gyeongri_stamp_sample(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_stamp_sample(args.pdf, args.name))


def cmd_gyeongri_print_test(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_print_test())


def cmd_gyeongri_status(args: argparse.Namespace) -> None:
    import sys

    from gyeongri import cli

    sys.exit(cli.cmd_status())


def cmd_envelope_test(args: argparse.Namespace) -> None:
    import sys

    import envelope
    import watcher

    sys.exit(envelope.cmd_test(watcher.load_config(), args.size, args.pdf_only, args.origin))


def cmd_envelope_print(args: argparse.Namespace) -> None:
    import sqlite3
    import sys

    import envelope
    import watcher
    from config.settings import settings

    con = sqlite3.connect(settings.DB_PATH)
    try:
        rc = envelope.cmd_print(watcher.load_config(), con, " ".join(args.client), args.pdf_only)
    finally:
        con.close()
    sys.exit(rc)


def cmd_ai_test(args: argparse.Namespace) -> None:
    import sys

    import aitest

    sys.exit(aitest.main(timeout=args.timeout))


def cmd_pipe_price(args: argparse.Namespace) -> None:
    import sys

    import price_sheet
    import watcher
    from pricer import SOGWAN, H_P, QuoteError

    cfg = watcher.load_config()
    scfg = cfg["sheets"]["pipe"]
    pt = price_sheet.PriceTables(scfg, price_sheet.sheet_reader(cfg) if scfg.get("price_sheet_id") else None)
    import pipe_rules
    try:
        q = pipe_rules.quote(pipe_rules.load(), pipe_rules.tables_from(pt), args.client or "", args.size,
                             args.length, "1", SOGWAN if args.sogwan else H_P)
    except QuoteError as e:
        print(f"견적 불가: {e}")
        sys.exit(1)
    print(f"{q.price:,}원  [{q.table} · {pt.source.get(q.table, '-')}]  {q.basis}")


def cmd_monthend(args: argparse.Namespace) -> None:
    """agent.py monthend <탭> [--out 폴더] [--no-upload] — Q1 체크 없이 그 탭으로 월말 결산 (확인·재생성용).
    기본은 Q1 을 건드리지 않고 문자도 안 보냄. 삼화연마 경리나라 등록은 --upload 를 줄 때만 (에이전트가 돌고 있으면
    경리나라 잠금을 기다림)."""
    import sys
    from pathlib import Path

    import month_end
    import watcher

    cfg = watcher.load_config()
    scfg = cfg["sheets"]["pipe"]
    gc = watcher.sheets_client(cfg["common"]["credentials_file"])
    sh = gc.open_by_key(scfg["spreadsheet_id"])
    ws = sh.worksheet(args.tab)
    trig = (sh.values_batch_get([month_end._a1(ws.title, month_end.TRIGGER_RANGE)],
                                params={"valueRenderOption": "UNFORMATTED_VALUE"})
            .get("valueRanges", [{}])[0].get("values") or [[]])[0]
    issuer = None
    if args.upload:
        from issuer.outbox import Issuer
        con = _db()
        issuer = Issuer(cfg, con)
    mw = month_end.MonthEndWatch(cfg)
    rep = mw.run_tab(ws, trig, issuer, folder=Path(args.out) if args.out else None, upload=bool(args.upload),
                     reset=False)
    if rep is None:
        print("월말 결산 실패 — logs/agent.log 확인")
        sys.exit(1)
    for s in rep.lines():
        print(s)
    for name, lay in rep.layout.items():
        print(f"  {name}: 표 {lay['rows']}줄, 글자 {lay['pt']}pt, {lay['pages']}쪽")
    print(f"파일: {rep.folder}")


def cmd_stock(args: argparse.Namespace) -> None:
    """agent.py stock status | moves <행ID|규격> | undo <행ID>."""
    import stock

    con = _db()
    try:
        if args.stock_cmd == "status":
            import watcher
            table = None
            try:   # 재고현황 탭 읽기 전용 — 못 읽으면 DB 마지막 판정만
                table = stock.read_table(watcher.load_config())
            except Exception as e:  # noqa: BLE001
                print(f"재고현황 읽기 실패 ({type(e).__name__}: {e}) — DB 기록만")
            lines = stock.cmd_status(con, table)
        elif args.stock_cmd == "moves":
            lines = stock.cmd_moves(con, args.ref, args.limit)
        else:
            import watcher
            lines = [stock.undo(watcher.load_config(), con, args.row_id.strip())]
    finally:
        con.close()
    for s in lines:
        print(s)


def cmd_cert(args: argparse.Namespace) -> None:
    """agent.py cert blank | read | find | status | print."""
    import sys

    from cert import cli

    sys.stdout.reconfigure(errors="replace")      # 파이프(cp949)로 받으면 '—' 에서 죽지 않게
    if args.cert_cmd == "blank":
        sys.exit(cli.cmd_blank(args.kind, args.copies, args.out))
    if args.cert_cmd == "read" and not args.redo:
        from config.settings import settings
        sys.exit(cli.cmd_read(args.file, settings.DB_PATH, args.out, debug=args.debug))
    con = _db()
    try:
        if args.cert_cmd == "read":
            rc = cli.cmd_redo(args.file, con)
        elif args.cert_cmd == "find":
            rc = cli.cmd_find(con, " ".join(args.query))
        elif args.cert_cmd == "status":
            rc = cli.cmd_status(con)
        else:
            rc = cli.cmd_print(con, args.report_no, force=args.force)
    finally:
        con.close()
    sys.exit(rc)


def cmd_calibrate(args: argparse.Namespace) -> None:
    print("calibrate: TODO")


def main() -> None:
    parser = argparse.ArgumentParser(prog="agent", description="shhone-invoice-agent")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="시트 감시 및 발행 루프 실행")
    p_run.add_argument("--once", action="store_true", help="한 바퀴만 돌고 종료")
    p_run.add_argument("--dry-run", action="store_true", help="시트/DB에 쓰지 않고 요약만 출력")
    p_run.set_defaults(func=cmd_run)
    p_imp = sub.add_parser("import", help="경리나라 내려받기 DB 적재 (명세표목록 품목별판매현황 | clients 거래처목록)")
    p_imp.add_argument("files", nargs="+", metavar="FILE",
                       help="<매출거래명세표목록.xls> <품목별판매현황.xls>  또는  clients <거래처목록.xls>")
    p_imp.add_argument("--no-sync", action="store_true", help="import 전 명세표번호 확인(gyeongri sync) 건너뜀")
    p_imp.set_defaults(func=cmd_import)
    sub.add_parser("blocks", help="현재 월 탭 묶음 목록 출력 (dry-run)").set_defaults(func=cmd_blocks)
    p_iss = sub.add_parser("issue", help="명세표발행대기 묶음 → data/outbox/YYYYMMDD_HHMM.xls (경리나라 엑셀일괄등록)")
    p_iss.add_argument("--dry-run", action="store_true", help="파일만 임시 폴더에 만들고 시트·DB 안 건드림")
    p_iss.set_defaults(func=cmd_issue)
    p_ob = sub.add_parser("outbox", help="outbox 파일별 포함 묶음·상태 / archive <파일…>: 사람이 올린 파일 정리")
    p_ob.add_argument("action", nargs="?", help="archive: data/outbox/uploaded/manual_<파일>로 옮기고 '사람 업로드' 표시")
    p_ob.add_argument("files", nargs="*")
    p_ob.add_argument("--no-file", action="store_true",
                      help="archive: 파일이 이미 없어도 issue_files 를 '사람 업로드'로 표시 (경리나라 확인 없음)")
    p_ob.set_defaults(func=cmd_outbox)
    p_al = sub.add_parser("aliases", help="거래처 별칭표").add_subparsers(dest="aliases_cmd", required=True)
    p_chk = p_al.add_parser("check", help="client_aliases.yaml 검사")
    p_chk.add_argument("--file", help="검사할 yaml (기본 config/client_aliases.yaml)")
    p_chk.set_defaults(func=cmd_aliases_check)
    p_sug = p_al.add_parser("suggest", help="미해석 거래처 후보 (기본: 두 시트 활성 탭에서 수집)")
    p_sug.add_argument("text", nargs="*", help="직접 줄 시트 표기 (없으면 시트에서 수집)")
    p_sug.set_defaults(func=cmd_aliases_suggest)
    p_cl = sub.add_parser("clients", help="거래처 마스터").add_subparsers(dest="clients_cmd", required=True)
    p_find = p_cl.add_parser("find", help="이름 부분일치 검색")
    p_find.add_argument("query", nargs="+")
    p_find.add_argument("--year", help="건수 집계 연도 (기본 올해)")
    p_find.set_defaults(func=cmd_clients_find)
    p_add = p_cl.add_parser("add", help="거래처 수동 등록 (source=manual)")
    p_add.add_argument("name", help="정식명")
    p_add.add_argument("reg_no", help="사업자번호 000-00-00000")
    p_add.set_defaults(func=cmd_clients_add)
    p_tr = p_cl.add_parser("trend", help="재주문 쌍과 동결형/인상형 판정 근거 (DB 읽기 전용)")
    p_tr.add_argument("query", nargs="+", help="거래처 이름 (정규화 일치 또는 부분일치 하나)")
    p_tr.set_defaults(func=cmd_clients_trend)
    p_bt = sub.add_parser("backtest", help="임가공 견적 백테스트").add_subparsers(dest="backtest_cmd", required=True)
    p_btb = p_bt.add_parser("build", help="임가공 시트 월 탭 전부 + DB 실제 단가 → data/backtest/imgagong_<연도>.csv/.xlsx")
    p_btb.add_argument("--year", type=int, default=2026)
    p_btb.add_argument("--samples", type=int, default=30, help="콘솔에 보일 시트 원문 샘플 수")
    p_btb.add_argument("--none-samples", type=int, default=20, help="콘솔에 보일 match=none 샘플 수")
    p_btb.add_argument("--seed", type=int, default=0)
    p_btb.set_defaults(func=cmd_backtest_build)
    p_btr = p_bt.add_parser("run", help="정답지 채점: --no-ai 사다리 a·b만 / --ai 미결 행 Claude 견적(B단계)")
    g = p_btr.add_mutually_exclusive_group()
    g.add_argument("--no-ai", dest="ai", action="store_false", help="사전단가·동일품만 (기본)")
    g.add_argument("--ai", dest="ai", action="store_true", help="미결 행 일부를 Claude로 채점")
    p_btr.set_defaults(ai=False, func=cmd_backtest_run)
    p_btr.add_argument("--year", type=int, default=2026)
    p_btr.add_argument("--limit", type=int, default=200, help="--ai: Claude로 채점할 미결 행 수")
    p_btr.add_argument("--seed", type=int, default=0)
    p_btr.add_argument("--top", type=int, default=20, help="틀린 것 상위 N건")
    p_btp = p_bt.add_parser("plus", help="'+' 다품목 행 전후 비교 (견적완료 비율·±10% 적중, API 없음)")
    p_btp.add_argument("--year", type=int, default=2026)
    p_btp.add_argument("--top", type=int, default=10, help="high로 간 행 예시 N건")
    p_btp.set_defaults(func=cmd_backtest_plus)
    p_bt.add_parser("inflation", help="DB 같은 거래처·같은 품목 연도별 단가 변화율 → data/backtest/inflation.csv"
                    ).set_defaults(func=cmd_backtest_inflation)
    p_nt = sub.add_parser("notify", help="문자 알림 (NCP SENS)").add_subparsers(dest="notify_cmd", required=True)
    p_ntt = p_nt.add_parser("test", help="설정 확인용 실제 1통 발송")
    p_ntt.add_argument("text", nargs="*", help="보낼 문구")
    p_ntt.set_defaults(func=cmd_notify_test)
    p_nt.add_parser("summary", help="지금 시점 일일 요약 1통 즉시 발송 (테스트용)").set_defaults(func=cmd_notify_summary)
    p_ntl = p_nt.add_parser("log", help="sms_log 출력")
    p_ntl.add_argument("--today", action="store_true", help="오늘 것만")
    p_ntl.add_argument("--limit", type=int, default=50)
    p_ntl.set_defaults(func=cmd_notify_log)
    p_gy = sub.add_parser("gyeongri", help="경리나라 웹(크롬) 자동화").add_subparsers(dest="gyeongri_cmd", required=True)
    p_gy.add_parser("check", help="열기→로그인→팝업→엑셀일괄등록·목록·인쇄 반응 확인 (업로드·인쇄 안 함)"
                    ).set_defaults(func=cmd_gyeongri_check)
    p_gyu = p_gy.add_parser("upload", help="엑셀일괄등록 업로드 (중복 확인 → 대조 → 저장 → 기록)")
    p_gyu.add_argument("xls")
    p_gyu.add_argument("--dry-run", action="store_true", help="파일 읽힘 화면·대조까지만 (저장 안 누름)")
    p_gyu.add_argument("--color", help="성공하면 그 명세표 메모 색 (예: 노랑)")
    p_gyu.set_defaults(func=cmd_gyeongri_upload)
    p_gyf = p_gy.add_parser("find", help="매출거래명세표 목록에서 날짜·거래처·합계로 찾기")
    p_gyf.add_argument("--date", required=True, help="YYYY-MM-DD")
    p_gyf.add_argument("--client", help="이름(부분) 또는 사업자번호")
    p_gyf.add_argument("--total", type=int, help="합계(공급가액+세액)")
    p_gyf.set_defaults(func=cmd_gyeongri_find)
    p_gyc = p_gy.add_parser("color", help="메모 색 바꾸기: color <명세표번호…> <색>")
    p_gyc.add_argument("items", nargs="+")
    p_gyc.set_defaults(func=cmd_gyeongri_color)
    p_gym = p_gy.add_parser("manager", help="공급자 담당자: manager <명세표번호…> <이름>")
    p_gym.add_argument("items", nargs="+")
    p_gym.set_defaults(func=cmd_gyeongri_manager)
    p_gy.add_parser("status", help="크롬·로그인·오늘 업로드 건수").set_defaults(func=cmd_gyeongri_status)
    p_gyl = p_gy.add_parser("login-test", help="로그인 실제 시험: 정책 확인 → 로그인 → 로그아웃 → 스스로 다시 로그인")
    p_gyl.add_argument("--restart", action="store_true", help="먼저 전용 크롬을 완전히 종료하고 다시 띄움")
    p_gyl.add_argument("--no-logout", action="store_true", help="로그아웃·재로그인 단계 생략")
    p_gyl.add_argument("--no-grant", action="store_true", help="CDP 임시 로컬 네트워크 권한 없이 (프로필 허용만 시험)")
    p_gyl.set_defaults(func=cmd_gyeongri_login_test)
    p_gyp = p_gy.add_parser("print", help="명세표 인쇄(기본 프린터, 대기열 확인) → 초록·명세표인쇄완료(AI): print <번호…>")
    p_gyp.add_argument("nos", nargs="+", help="명세표번호(TRANS_STAT_SEQ)")
    p_gyp.set_defaults(func=cmd_gyeongri_print)
    p_gypp = p_gy.add_parser("print-pending", help="우리가 올린 것 중 인쇄 기록(printed_at) 없는 노랑만 인쇄 + 초록 (재실행해도 중복 없음)")
    p_gypp.add_argument("--days", type=int, default=31, help="최근 며칠 안에 올린 것 (기본 31)")
    p_gypp.set_defaults(func=cmd_gyeongri_print_pending)
    p_gy.add_parser("print-test", help="여백 눈금 시험지 1장 인쇄 (gyeongri.print_margin_mm·stamp 적용)"
                    ).set_defaults(func=cmd_gyeongri_print_test)
    p_gst = p_gy.add_parser("stamp-sample", help="인쇄 없이 거래처명 스탬프 사본 + data/probe/stamp_sample.png")
    p_gst.add_argument("pdf", nargs="?", help="받은 명세표 PDF (기본: data/printed 에서 가장 최근)")
    p_gst.add_argument("--name", help="스탬프 거래처명 (기본: DB 묶음 거래처 → 파일명)")
    p_gst.set_defaults(func=cmd_gyeongri_stamp_sample)
    p_gys = p_gy.add_parser("sync", help="올린 명세표를 번호로 다시 찾아 지금 거래일·합계 기록 (월말 대조용) + "
                                         "거래처조회 목록으로 clients 보강 (신규·빈 칸만, 덮어쓰기·삭제 없음)")
    p_gys.add_argument("--clients-only", action="store_true", help="거래처 목록 보강만")
    p_gys.add_argument("--no-clients", action="store_true", help="명세표번호 확인만 (거래처 목록 안 읽음)")
    p_gys.add_argument("--dry-run", action="store_true", help="거래처 보강을 DB 사본에만 해 보고 숫자만")
    p_gys.add_argument("--days", type=int, default=62, help="최근 며칠 안에 올린 것 (기본 62)")
    p_gys.add_argument("--probe-clients", action="store_true", help="거래처조회 화면 조사만 (덤프·응답 저장, 읽기 전용)")
    p_gys.set_defaults(func=cmd_gyeongri_sync)
    p_gq = p_gy.add_parser("quotes", help="견적서 (읽기 전용 — 만들기·수정·삭제·인쇄 없음)").add_subparsers(
        dest="quotes_cmd", required=True)
    p_gqs = p_gq.add_parser("sync", help="거래처 → 견적서 목록을 읽어 quotes·quote_items 에 (화면 글자 logs/web_quote_list_*)")
    p_gqs.add_argument("--months", type=int, default=6, help="최근 몇 달 (기본 6)")
    p_gqs.add_argument("--client", help="그 거래처 견적만 저장 (이름·사업자번호)")
    p_gqs.add_argument("--dry-run", action="store_true", help="DB 사본에만 해 보고 숫자만")
    p_gqs.set_defaults(func=cmd_gyeongri_quotes)
    p_gqc = p_gq.add_parser("capture", help="견적서 상세가 어디서 오는지 기록: 목록(오늘)을 연 채 사람이 상세 팝업을 열고 Enter "
                                           "→ logs/quote_detail_api_* · web_quote_detail_* · quote_list_scripts_* (에이전트는 아무것도 안 누름)")
    p_gqc.add_argument("--timeout", type=int, default=300, help="Enter 기다리는 최대 초 (기본 300)")
    p_gqc.set_defaults(func=cmd_gyeongri_quotes)
    p_gqf = p_gq.add_parser("find", help="그 거래처 6개월 내 견적 품목·단가·일자: find <거래처> [검색어] (DB 만)")
    p_gqf.add_argument("client", nargs=1)
    p_gqf.add_argument("query", nargs="*")
    p_gqf.set_defaults(func=cmd_gyeongri_quotes)
    p_env = sub.add_parser("envelope", help="택배 봉투 (봉투 프린터 큐)").add_subparsers(dest="envelope_cmd", required=True)
    p_envt = p_env.add_parser("test", help="A4 좌표 시험지: 10mm 눈금·20mm 좌표·지금 origin 봉투 자리·견본 내용")
    p_envt.add_argument("--size", help="가로x세로 mm (기본 envelope.size_mm, 예 220x105)")
    p_envt.add_argument("--origin", help="이번만 봉투 자리 x,y mm (기본 envelope.origin_mm, 예 52.5,0)")
    p_envt.add_argument("--pdf-only", action="store_true", help="PDF·PNG만 만들고 인쇄 안 함")
    p_envt.set_defaults(func=cmd_envelope_test)
    p_envp = p_env.add_parser("print", help="택배주소 탭에서 거래처를 찾아 봉투 1장 (수동): print <거래처>")
    p_envp.add_argument("client", nargs="+", help="거래처 (현황표 표기 또는 탭 거래처 칸의 본문·괄호 안 이름)")
    p_envp.add_argument("--pdf-only", action="store_true", help="PDF만 만들고 인쇄 안 함")
    p_envp.set_defaults(func=cmd_envelope_print)
    p_pp = sub.add_parser("pipe", help="호닝파이프 단가표 (구글 시트)").add_subparsers(dest="pipe_cmd", required=True)
    p_ppp = p_pp.add_parser("price", help="현재 시트 기준 단가 1건: price <규격> <길이mm> [--client 거래처] [--sogwan]")
    p_ppp.add_argument("size")
    p_ppp.add_argument("length")
    p_ppp.add_argument("--client", default="", help="거래처 (대성연마·한국유압 등은 그 표)")
    p_ppp.add_argument("--sogwan", action="store_true", help="소관 (기본 H.P)")
    p_ppp.set_defaults(func=cmd_pipe_price)
    p_me = sub.add_parser("monthend", help="호닝파이프 월말 결산 (Q1 체크 없이 탭 지정): monthend <탭> [--out 폴더]")
    p_me.add_argument("tab", help="호닝파이프 시트 탭 이름 (예: 11월, 당월)")
    p_me.add_argument("--out", help="저장 폴더 (기본 issue.handoff_dir\\월말\\YYYY-MM)")
    p_me.add_argument("--upload", action="store_true", help="삼화연마 말일자 명세표를 경리나라에 등록·인쇄까지 (기본은 안 함)")
    p_me.set_defaults(func=cmd_monthend)
    p_st = sub.add_parser("stock", help="호닝파이프 재고 자동 차감").add_subparsers(dest="stock_cmd", required=True)
    p_st.add_parser("status", help="재고 줄마다 부족/정상 상태·마지막 문자 시각").set_defaults(func=cmd_stock)
    p_stm = p_st.add_parser("moves", help="변동 기록: moves <행ID 또는 규격(30x40)>")
    p_stm.add_argument("ref")
    p_stm.add_argument("--limit", type=int, default=50)
    p_stm.set_defaults(func=cmd_stock)
    p_stu = p_st.add_parser("undo", help="그 행 차감 되돌림: undo <행ID>")
    p_stu.add_argument("row_id")
    p_stu.set_defaults(func=cmd_stock)
    p_ce = sub.add_parser("cert", help="성적서(호닝 검사 보고서)").add_subparsers(dest="cert_cmd", required=True)
    p_ceb = p_ce.add_parser("blank", help="현장용 빈 양식 PDF: blank [A|AC|P|H|T|M|C|S|AM|ACM|all]")
    p_ceb.add_argument("kind", nargs="?", default="all")
    p_ceb.add_argument("--copies", type=int, default=1, help="한 파일에 몇 장 (기본 1)")
    p_ceb.add_argument("--out", help="저장 폴더 (기본 config cert.blank_dir = 빈성적서 폴더)")
    p_ceb.set_defaults(func=cmd_cert)
    p_cer = p_ce.add_parser("read", help="스캔을 읽기만 (정확도 시험): 값 출력 + 검토 JPG. 원본·완료성적서·DB·문자 안 건드림 (--redo 면 다시 처리)")
    p_cer.add_argument("file")
    p_cer.add_argument("--dry-run", action="store_true", help="안 줘도 같음 - read 는 늘 읽기만 함")
    p_cer.add_argument("--out", help="검토 JPG 폴더 (기본 data/cert/read/<파일>_<시각>)")
    p_cer.add_argument("--debug", action="store_true", help="정렬된 쪽에 칸 자리를 빨간 사각형으로 그린 _정렬.jpg 도 저장")
    p_cer.add_argument("--redo", action="store_true",
                       help="같은 스캔의 이전 기록(DB·완료성적서 PDF·검토 JPG)을 지우고 감시처럼 다시 처리 (DB·완료성적서·자동 인쇄)")
    p_cer.set_defaults(func=cmd_cert)
    p_cef = p_ce.add_parser("find", help="만든 성적서 찾기: find <ReportNo 또는 거래처>")
    p_cef.add_argument("query", nargs="+")
    p_cef.set_defaults(func=cmd_cert)
    p_ce.add_parser("status", help="오늘 처리·인쇄·보류 수").set_defaults(func=cmd_cert)
    p_cep = p_ce.add_parser("print", help="제출용 PDF 를 명세표 프린터로 (수동): print <ReportNo>")
    p_cep.add_argument("report_no")
    p_cep.add_argument("--force", action="store_true", help="이미 인쇄한 번호도 그대로 다시 인쇄")
    p_cep.set_defaults(func=cmd_cert)
    p_ai = sub.add_parser("ai", help="Claude API").add_subparsers(dest="ai_cmd", required=True)
    p_ait = p_ai.add_parser("test", help="짧은 호출 1번 — 응답 시간·모델·오류, 오늘 ai_calls.jsonl 요약")
    p_ait.add_argument("--timeout", type=float, default=45.0, help="요청 timeout 초 (재시도 없음, 기본 45)")
    p_ait.set_defaults(func=cmd_ai_test)
    sub.add_parser("calibrate", help="화면 좌표/비전 보정").set_defaults(func=cmd_calibrate)
    args = parser.parse_args()
    _migrate_at_start()
    run_with_gyeongri_lock(args)


# 경리나라(크롬) 화면을 쓰는 CLI 명령 — data/gyeongri.lock 을 잡고 실행 (에이전트와 동시 사용 방지)
GY_LOCK_CMDS = {"check", "upload", "find", "color", "manager", "status", "login-test", "sync", "print", "print-test",
                "print-pending"}


def gyeongri_lock_owner(args: argparse.Namespace) -> str | None:
    """이 명령이 경리나라를 쓰면 잠금 owner 이름('cli gyeongri upload'), 아니면 None."""
    if args.command == "gyeongri" and getattr(args, "gyeongri_cmd", None) in GY_LOCK_CMDS:
        return f"cli gyeongri {args.gyeongri_cmd}"
    if (args.command == "gyeongri" and getattr(args, "gyeongri_cmd", None) == "quotes"
            and getattr(args, "quotes_cmd", None) in ("sync", "capture")):   # quotes find 는 DB 만
        return f"cli gyeongri quotes {args.quotes_cmd}"
    if (args.command == "outbox" and getattr(args, "action", None) == "archive" and getattr(args, "files", None)
            and not getattr(args, "no_file", False)):
        return "cli outbox archive"
    return None


def run_with_gyeongri_lock(args: argparse.Namespace, acquire=None) -> None:
    """경리나라를 쓰는 명령이면 잠금을 잡고(에이전트가 쓰는 중이면 최대 3분 기다림, 못 잡으면 종료 코드 4) 실행.
    화면 없는 세션(SSH)은 명령이 스스로 거절·desktop_run 안내를 하므로 잠그지 않음 (desktop_run 이 띄운 쪽이 잠금)."""
    import sys

    owner = gyeongri_lock_owner(args)
    if owner is None:
        args.func(args)
        return
    from gyeongri.web import headless_session
    if headless_session():
        args.func(args)
        return
    from gyeongri import lock
    lk = (acquire or (lambda o: lock.cli_acquire(o, out=lambda m: print(m, flush=True))))(owner)
    if lk is None:
        sys.exit(4)
    try:
        args.func(args)
    finally:
        lk.release()


def _migrate_at_start() -> None:
    """DB 스키마 맞추기 — 모든 명령 진입 때 한 번 (런타임 경로는 확인만: dbmigrate.require)."""
    import schema
    from config.settings import settings

    schema.migrate_path(settings.DB_PATH)


if __name__ == "__main__":
    main()
