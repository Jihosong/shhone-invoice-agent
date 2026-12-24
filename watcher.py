"""구글시트 작업현황표 감시 모듈.

config/sheets.yaml 설정에 따라 시트별 활성 월 탭을 폴링한다.
- 행 지문(hash_columns)으로 변경을 감지해 SQLite rows 테이블에 기록
- 비어 있는 row_id 칸에 ID 부여
- 상태 열(입력중/확정/제외-월말일괄 …) 갱신
- 발행 트리거 칸(시트 설정 issue_trigger — 임가공 inspection=K 검수완료 후 거래명세표 출력, 호닝파이프 work_end=G 절단 완료).
  기존건 규칙: 처음 발견했을 때 이미 트리거 칸(또는 작업완료·출고완료)이 TRUE인 행은 '기존건-확인필요'로
  고정(견적·발행 대상 아님). 알고 있던 행의 트리거 칸이 FALSE→TRUE로 바뀐 순간만
  work_end_flipped_at에 기록 → 발행 대상은 이 값이 있는 행뿐. (DB 열 이름 work_end_*는 옛 이름 그대로 —
  rows.trigger_col에 어느 칸 기준인지 적고, 트리거 칸이 바뀌면 그 바퀴 값을 새 기준으로 삼아 전환으로 보지 않음)
  기존건 판정은 rows.legacy에 고정 저장하고, 시트 상태는 작성자 우선:
  작성자가 사람 값이면 기존건이어도 상태를 비움(사람처리), 빈칸일 때만 '기존건-확인필요'.
묶음(block) 규칙 (두 시트 공통):
  날짜 칸이 있는 행 = 묶음 첫 행. 거래처(client_resolved)는 이 행의 거래처 칸에서만 해석
  (별칭표 config/client_aliases.yaml > 마스터 정확일치 > 최장 일치, ㈜/(주)/주식회사/공백 무시),
  일치 뒤 남은 글자는 client_note. 동명(같은 이름에 사업자번호 둘 이상)은 별칭 사업자번호 >
  최근 12개월 거래가 있는 번호가 하나뿐이면 그쪽(산출근거 '동명→최근거래 번호') > 보류-동명.
  homonyms(별칭표의 동명 규칙) 이름: 원문의 (주)/(개인) 표시로 확정, 표시 없으면 묶음 전체 '동명확인'
  (기본 쪽으로 단가만, 발행 안 함). 거래처 칸만 고치면 다음 바퀴에 바로 확정.
  manual_clients 표기: 해석 없이 묶음 전체 사람처리, 산출근거에 '[수동처리: 사유]'.
  날짜 없는 행 = 바로 위 묶음의 이어지는 줄 — 거래처 칸은 통째로 client_note.
  item_columns 중 하나라도 있으면 품목 행(견적·발행 대상), 없으면 메모 행(건너뜀, 상태 비움).
  작성자 잠금은 묶음 단위: 묶음 안 어느 행이든(보통 날짜 있는 첫 행, 메모 행 포함) 사람 작성자가 있으면
  묶음 전체 사람처리 — 다른 줄 작성자가 비어 있어도. 기존건-확인필요·명세표발행대기·명세표발행완료(AI) 판정보다 우선.
  서로 다른 작성자가 섞이면(예: 1행 고문, 2행 AI) 사람처리 + WARNING.
  첫 행 거래처를 못 찾으면 묶음 전체 '보류-미등록'. 호닝파이프는 안정화 뒤 pricer가 단가표로 단가·산출근거
  ('[가견적-미등록 거래처] 단가표 …', 상태 그대로) → 해석되면 다시 계산해 견적완료(보류 중 사람이 고친 단가는 사람수정).
  임가공은 안정화 뒤 pricer가 거래처 없이 가견적
  (사전단가 → AI 최대 mid, 산출근거 '[가견적-미등록 거래처] …', 상태는 보류-미등록 그대로·발행 차단).
  거래처가 나중에 해석되면 재호출 없이 사전단가 → 견적완료, AI → 견적확인필요(가견적 유지).
  로그: 거래처 판정(동명확인·수동처리·미등록 등)·작성자 섞임은 그 묶음의 판정이 바뀔 때만 찍음(매 폴링 반복 안 함).
  '트리거 칸(임가공 검수완료(K)·파이프 작업완료) 체크 → 발행 후보'는 묶음이 발행 조건(작성자 없음·기존건/보류/제외 아님·전 행 체크)을 만족할 때만.
  첫 묶음보다 위의 날짜 없는 행은 건너뜀. block_id = 묶음 첫 행의 row_id.
  확정 판정도 묶음 단위: 묶음 last_change = 묶음 안 품목 행 last_change 중 최신.
  확정 대기(common.quote_settle_sec, 옛 설정 quote_settle_min)가 안 지났으면 묶음 전체 '입력중', 지났으면 묶음 전체 함께 '확정'.
  한 행이라도 바뀌면(알던 묶음에 행이 추가돼도) 견적 이후 단계 행까지 묶음 전체가 다시 입력중.
  보류-* 행이 하나라도 있으면 제외·사람처리·명세표발행완료(AI) 행을 뺀 묶음 전체를 같은 보류로.
  보류-미등록·보류-동명(같은 이름에 사업자번호 둘 이상)은 매 바퀴 재검사 → 풀리면 자동 해제.
  보류-화면이상은 유지, 사람이 묶음 안 아무 행의 상태 칸을 비우면 묶음 전체 재평가.
  산출근거 칸 맨 앞에 "[거래처(비고) 날짜 n/총줄수]" 묶음 표시 (품목 행 기준 순번) —
  에이전트가 처리하는 행에만 (사람처리·제외-월말일괄 행은 안 건드림).
행 정체성 = row_id(V열 등)만, 변경 여부 = hash_columns 지문만. 행 번호 이동, 묶음 안 순번/총줄수 변화,
  위쪽 행 삭제는 '변경'이 아님 (산출근거 태그 n/m만 갱신). 시트에서 row_id가 사라진 행은 DB status
  '삭제됨'(시트에는 안 씀) → 스냅샷·pricer 대상 아님. 같은 row_id가 다시 나타나면(실행 취소) 복원.
시트 쓰기는 탭당 batch_update 한 번으로 모으되, 행 번호가 아니라 row_id 기준(SheetWriter):
  쓰기 직전 다시 읽어 현재 행 번호로 옮겨 쓰고, 그 사이 삭제·수정된 행에는 쓰지 않음.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import gspread
import yaml
from gspread.utils import rowcol_to_a1
from loguru import logger

import notifier
from config.settings import settings
from feedback import norm_text
from issuer.excel_upload import LineError, block_date
from job_parse import norm as norm_job_text, parse_chidae, parse_dias

SHEETS_YAML = Path(__file__).parent / "config" / "sheets.yaml"
SHEET_LABELS = {"imgagong": "임가공", "pipe": "파이프"}  # 로그 표시용 (yaml에 label 키가 있으면 그것 우선)

ST_TYPING = "입력중"
ST_CONFIRMED = "확정"
ST_QUOTED = "견적완료"
ST_QUOTED_EDIT = "견적완료(사람수정)"   # 견적확인필요 행에서 사람이 단가 칸을 고쳐 확정
ST_QUOTED_OK = "견적완료(사람확인)"     # 가견적 행 상태 칸만 비워 적힌 단가로 확정
QUOTED_STATES = frozenset({ST_QUOTED, ST_QUOTED_EDIT, ST_QUOTED_OK})  # 발행기·watcher는 셋 다 견적완료로 봄
ST_ISSUED = "명세표발행완료(AI)"  # 사람이 업로드 후 작성자 AI → 묶음 마감
ST_PRINTED = "명세표인쇄완료(AI)"  # (2단계용 예약) 발행 후 인쇄까지 끝남 — watcher는 발행완료와 똑같이 유지
ISSUED_STATES = frozenset({ST_ISSUED, ST_PRINTED})
ST_SKIP = "제외-월말일괄"
ST_LEGACY = "기존건-확인필요"
ST_UNREG = "보류-미등록"
ST_HOMONYM = "보류-동명"
ST_SCREEN = "보류-화면이상"
ST_CHECK = "견적확인필요"
ST_HCHECK = "동명확인"  # homonyms 이름인데 법인/개인 표시 없음 → 기본 쪽으로 가견적만, 발행 안 함
ST_DELETED = "삭제됨"  # DB 전용 (시트에 쓰지 않음): 시트에서 row_id가 사라진 행
ST_PENDING = "명세표발행대기"  # 발행 조건 충족 → data/outbox 파일에 담김(또는 담길 예정), 사람이 업로드
# 파일에 담긴 뒤(또는 명세표발행완료(AI) 뒤) 단가에 영향 주는 칸이 바뀜 → 재견적 없이 사람 확인.
# 산출근거 맨 앞 '[발행 후 변경: H -0.5 추가 → 경리나라 수정 여부 확인]'. 사람이 상태 칸에 '확인'(또는 비움)
# → 원래 상태(명세표발행대기 / 명세표발행완료(AI))로. 옛 '명세표발행대기-수정됨'은 이 상태로 통합
ST_POST_EDIT = "발행후수정-확인"
NEW_LINE_NOTE = "줄 추가(파일에 없음)"  # 발행후수정-확인 설명 — 파일 row_id 집합에 없는 줄 (post_edit_step)
POST_EDIT_NOTE_KEEP = 3  # 확인 전까지 쌓이는 변경 설명 (최근 N개)
# 파일에 담긴 뒤 사람 작성자가 붙음 → 사람처리지만 경리나라 중복 발행 확인 필요. 사람이 상태 칸을 비우면 보통 사람처리
ST_HUMAN_CHECK = "사람처리-명세표중복확인"
# 출고 먼저 된 묶음 (시트 설정 ship_first_check — 임가공): 출고완료 TRUE 줄 + 작성자 없음 + 우리 기록에 명세표 없음
# → 자동 발행 안 하고 묶음 전체 '출고후-명세표확인 [경리나라에서 명세표 발행 여부 확인]' + 확인 필요 문자(즉시).
# 사람이 '확인'(또는 비움) → 그 전 상태(rows.pre_ship)로 돌아가 정상 발행, 다시 표시 안 함(rows.ship_ack).
# 제외-월말일괄·작성자 선택(사람처리)·기존건·이미 발행된 묶음은 해당 없음.
ST_SHIP = "출고후-명세표확인"
SHIP_NOTE = "경리나라에서 명세표 발행 여부 확인"
# 단가(에이전트 또는 사람)를 가진 상태 — 재시작 첫 바퀴 대량 재견적 판정의 분모
QUOTE_HELD = frozenset({*QUOTED_STATES, ST_CHECK, ST_PENDING, ST_POST_EDIT, ST_HCHECK})
# 옛 상태 이름 → 새 이름. 시트에 옛 이름이 남아 있으면 새 이름으로 보고 다음 쓰기에 바꿔 씀 (DB는 ensure_columns가 이전)
LEGACY_STATUS_NAMES = {"발행대기": ST_PENDING, "발행대기-수정됨": ST_POST_EDIT, "AI발행": ST_ISSUED,
                       "AI발행-인쇄됨": ST_PRINTED, "사람처리-발행확인": ST_HUMAN_CHECK,
                       "명세표발행대기-수정됨": ST_POST_EDIT}
# 상태 칸에 사람이 적는 '확인' 표시 — 상태 칸을 비운 것과 똑같이 취급 (견적확인필요 → 견적완료(사람확인) 등)
HUMAN_OK_WORDS = frozenset({"확인", "ok"})  # casefold 비교: ok / OK / Ok
HOLD_PREFIX = "보류-"
# 산출근거 칸 맨 앞 묶음 표시 "[거래처(비고) 날짜 n/총줄수] "
# 뒤에 붙는 안내 "[동명확인: …]" / "[수동처리: …]" / "[주의: …]" / 발행 파일 "[→ 20261126_1430.xls]",
# 맨 앞 "[발행 후 변경: …]"도 에이전트 표시로 함께 뗀다
# 거래처 이름에 괄호가 든 경우('주]한영산업', '[주]한영산업', '○○산업[주]')도 표시 하나로 봄: 이름 안의 짝 맞는 [..],
# 또는 바로 뒤가 글자인 외짝 '['·']'까지 허용 (이걸 못 떼면 매 바퀴 표시가 하나씩 앞에 쌓임 — 2026-11-30 한영산업)
_TAG_INNER = r"(?:[^\[\]]|\[[^\[\]\s]*\]|[\[\]](?=[^\s\[\]]))*"
_BLOCK_MARK = (rf"\[(?:{_TAG_INNER} \d+/\d+|(?:동명확인|수동처리|주의|발행 후 변경):{_TAG_INNER}|→ [^\[\]]*"
               r"|품목 사람글 유지|작성자 AI 표기 제거 — 사람 입력)\]")   # item_text.KEEP_MARK / AI_STRIP_MARK
BLOCK_TAG_RE = re.compile(rf"^(?:{_BLOCK_MARK} ?)+")
# 산출근거·상태 칸의 에이전트 표시 전부 (멱등 정리용): 묶음 표시·안내·[→ 파일]·[자동업로드 …]·[견적만]·
# [검수완료 — 단가 확인 필요]·[변경 …]·[… — 단가 재확인]. 같은 표시가 한 칸에 둘 이상이면 첫 것만 남김.
AGENT_MARK_RE = re.compile(rf"({_BLOCK_MARK}|\[자동업로드 [^\[\]]*\]|\[견적만\]|\[검수완료 — 단가 확인 필요\]"
                           r"|\[변경 [^\[\]]*\]|\[[^\[\]]* — 단가 재확인\])( ?)")
ROW_ID_RE = re.compile(r"^[0-9a-f]{8}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS rows(
  row_id TEXT PRIMARY KEY, sheet TEXT, tab TEXT, row_number INTEGER,
  fingerprint TEXT, first_seen TEXT, last_change TEXT,
  status TEXT, author TEXT, issued_at TEXT);
-- 발행기 1단계(반자동): data/outbox/에 만든 엑셀일괄등록 파일과 거기 담긴 묶음
CREATE TABLE IF NOT EXISTS issue_files(
  file_name TEXT PRIMARY KEY, created_at TEXT, path TEXT, n_blocks INTEGER, n_lines INTEGER, total INTEGER);
-- block_id PRIMARY KEY → 같은 묶음이 두 파일에 들어갈 수 없음 (DB가 막음)
CREATE TABLE IF NOT EXISTS issue_file_blocks(
  block_id TEXT PRIMARY KEY, file_name TEXT NOT NULL, sheet TEXT, tab TEXT, client TEXT, reg_no TEXT,
  block_date TEXT, n_lines INTEGER, supply INTEGER, tax INTEGER, row_ids TEXT,
  removed_at TEXT, issued_at TEXT);
"""
# issue_file_blocks: 파일에 담긴 뒤 사람 작성자 → 사람처리-명세표중복확인 표시한 때 / 사람이 상태 칸을 비워 확인한 때
FILE_BLOCK_EXTRA = {"human_flag_at": "TEXT", "human_ack_at": "TEXT",
                    # block_date = 명세표 일자(발행일 — issue.statement_date: issue), intake_date = 입고일(블록 A열)
                    "intake_date": "TEXT",
                    # 발행에 실제로 쓴 Y열 '명세표 품목' 글 {row_id: 글} — 발행 뒤 Y 변경 → 발행후수정-확인, 시트 학습 품목명
                    "item_texts": "TEXT",
                    # 택배 봉투 (envelope.py): 묶음 거래처 칸 원문('(택배)' 표기 확인) / 봉투 출력 시각·결과(ok|fail|missing|multi)
                    "client_text": "TEXT", "envelope_at": "TEXT", "envelope_status": "TEXT"}
# issue_files: issue_date = 발행일(파일 만든 날), intake_dates = 담긴 묶음 입고일들(쉼표)
ISSUE_FILE_EXTRA = {"issue_date": "TEXT", "intake_dates": "TEXT"}
# 기존 DB에는 없을 수 있는 열 → 없으면 ALTER
EXTRA_COLUMNS = {"work_end_state": "TEXT", "shipped_state": "TEXT", "work_end_flipped_at": "TEXT",
                 "legacy": "INTEGER", "block_id": "TEXT", "client_resolved": "TEXT", "client_note": "TEXT",
                 "deleted_at": "TEXT", "client_reg_no": "TEXT", "item_fp": "TEXT", "watch_vals": "TEXT",
                 "tab_gid": "TEXT", "requote": "TEXT",
                 # 발행 트리거 칸 이름(work_end_state가 어느 칸 값인지) / 명세표발행대기가 된 때·그 전 상태
                 # (파일 담기 유예·유예 중 변경 규칙) / 발행후수정-확인 전 상태·변경 설명
                 "trigger_col": "TEXT", "pending_at": "TEXT", "pre_pending": "TEXT", "pre_edit": "TEXT",
                 "post_edit_note": "TEXT",
                 # 1 = DB에 새로 부여했지만 시트 행ID 칸에 아직 못 씀 (쓰기 실패·보류). 다음 바퀴에 같은 내용(지문)의
                 # ID 없는 행이 있으면 그 ID를 다시 씀 → 같은 행이 새 행으로 안 보임. 끝내 안 나타나면 '삭제됨' 대신 DB에서 지움.
                 "id_unwritten": "INTEGER",
                 # 출고후-명세표확인 전 상태 / 사람이 확인한 때 (묶음 안 한 줄이라도 있으면 묶음 확인됨)
                 "pre_ship": "TEXT", "ship_ack": "TEXT",
                 # Y열 '명세표 품목' (item_text.py): 에이전트가 마지막으로 쓴 글·때·입력 지문(D·E·Q·U + 참고 이력 id) /
                 # 지난 바퀴에 본 Y 글 (발행 뒤 변경 감지) / 1 = 재견적 때 사람 글이라 안 건드림 ('[품목 사람글 유지]')
                 "item_text_agent": "TEXT", "item_text_at": "TEXT", "item_text_src": "TEXT",
                 "item_text_seen": "TEXT", "item_text_kept": "INTEGER",
                 # 사람이 넣은 작성자 'AI'를 지운 때 (시트 설정 author_ai_guard) — 산출근거 AI_STRIP_MARK 유지용
                 "ai_stripped_at": "TEXT"}
TRIGGER_LABELS = {"work_start": "작업시작", "work_end": "작업완료", "inspection": "검수완료(K)"}
# 상태 칸 끝 에이전트 안내 '[…]' — '견적확인필요 [검수완료 — 단가 확인 필요]'. 판정은 앞부분(상태)으로, 안내는 매 바퀴 다시 정함.
STATUS_NOTE_RE = re.compile(r"^(.*?\S)\s*\[([^\[\]]*)\]\s*$")
INSPECTION_NOTE = "검수완료 — 단가 확인 필요"
# Y열 '명세표 품목' (item_text.py와 같은 글)
ITEM_MISMATCH_NOTE = "품목 수 불일치 — Y열 확인"   # 상태 칸 안내 — Y 조각 수 ≠ 품목 수
KEEP_MARK = "[품목 사람글 유지]"                    # 산출근거 묶음 표시 — 재견적 때 사람이 쓴 Y 그대로 둠
AI_STRIP_MARK = "[작성자 AI 표기 제거 — 사람 입력]"   # 산출근거 묶음 표시 — 발행 기록 없는 작성자 'AI'를 지움
Y_CHANGE_DESC = "Y 품목 변경"                        # 발행후수정-확인 설명


def split_status(text: str, known: set[str] | frozenset = frozenset()) -> tuple[str, str]:
    """상태 칸 → (상태, 안내). '견적확인필요 [검수완료 — 단가 확인 필요]' → ('견적확인필요', '검수완료 — 단가 확인 필요').
    known을 주면 앞부분이 아는 상태일 때만 나눔 (사람이 쓴 모르는 글자는 그대로).
    끝 안내가 여러 개 쌓였으면('… [a] [a]') 전부 떼고 마지막 것 하나만 안내로 (다음 쓰기에 하나로 정리됨)."""
    text = (text or "").strip()
    head, notes = text, []
    while (m := STATUS_NOTE_RE.match(head)):
        head = m.group(1).strip()
        notes.append(m.group(2).strip())
        if known and head in known:
            break
    if not notes or (known and head not in known):
        return text, ""
    return head, notes[0]


def dedupe_marks(text: str) -> str:
    """칸 안의 같은 에이전트 표시는 하나만 (첫 것). 바뀐 게 없으면 원문 그대로."""
    seen: set[str] = set()

    def rep(m: re.Match) -> str:
        if m.group(1) in seen:
            return ""
        seen.add(m.group(1))
        return m.group(0)

    out = AGENT_MARK_RE.sub(rep, text or "")
    return out.rstrip() if out != (text or "") else (text or "")


def status_cell(status: str, note: str = "") -> str:
    return f"{status} [{note}]" if status and note else status

# ---------------------------------------------------------------- 견적완료 이후 변경 (임가공)
# 어느 칸이 바뀌었는지 알려고 행마다 이 칸들의 마지막 값을 rows.watch_vals(JSON)에 둔다.
WATCH_SPEC = ("main_msg", "spec_qty", "difficulty")   # D·E·F: 사양
WATCH_STOCK = "stock_removal"                         # H: 연마량/치대
WATCH_NOTES = {"pre_note": "세부정보"}  # Q 물품 세부 정보 (2026-11-30 S→Q) — 지시문·사양 메모: D·E·F와 같은 대접
WATCH_FIELDS = (*WATCH_SPEC, WATCH_STOCK, *WATCH_NOTES)
REQUOTE_SPEC = (*WATCH_SPEC, *WATCH_NOTES)           # '사양 변경' 칸 (D·E·F·Q) — 자동 행 재견적 / 사람 행 재확인
PRICE_FIELDS = (*WATCH_SPEC, WATCH_STOCK, *WATCH_NOTES)  # 단가에 영향 주는 칸 (D·E·F·H·Q) — 발행 후 변경·유예 다시 셈
# 사람 단가를 유지한 채 재확인을 요청한 표시 (산출근거 맨 앞, 묶음 표시 뒤). 사람이 '확인'/비우면 pricer가
# 견적완료(사람확인), 단가를 고치면 견적완료(사람수정) — 가견적 표시 '[가견적-…]'과 같은 대접
RECHECK_RE = re.compile(r"^\[([^\[\]]*) — 단가 재확인\](?: 사람 단가 [\d,/]+ 유지)?(?: \| |\s*$)")
CHIDAE_DEFAULTS = {"post_quote_recheck": True,          # 사양·연마량 변경: 자동 행 재견적, 사람 단가 행 견적확인필요
                   "post_quote_chidae_ratio": 0,        # 0(기본) = H 변경은 크기와 상관없이 재견적/재확인.
                   #   0보다 크면: |치대| ÷ 구경 이 이상일 때만 (아래 mm·nodia_mm 기준도 함께), 미만은 표시만
                   "post_quote_chidae_mm": 1.0,         # (ratio > 0일 때) 또는 |치대| 이 이상(mm)이면 재확인
                   "post_quote_chidae_nodia_mm": 0.2,   # (ratio > 0일 때) 구경을 모르면 |치대| 이 이상(mm)이면 재확인
                   # 사람 단가 행(견적완료(사람확인/사람수정)): H 변경량 ÷ 구경 이 이상일 때만 재확인 (구경 모르면
                   # post_quote_chidae_nodia_mm). 0 이하면 크기와 상관없이. D·Q 변경은 사람 행에선 표시만 (E·F만 재확인)
                   "human_recheck_chidae_ratio": 0.004}
HUMAN_RECHECK_SPEC = ("spec_qty", "difficulty")       # 사람 단가 행을 재확인시키는 사양 칸 (E·F) — D·Q는 표시만
# 산출근거 끝의 변경 표시 "[변경 11/27 14:05: H -0.3 추가]" — 한 행에 최근 CHANGE_TAG_KEEP개까지 누적
HUMAN_BASIS_RE = re.compile(r"^사람 (?:수정|확인)")  # 사람 확정 행의 산출근거 머리 (pricer와 같음)
CHANGE_TAG_RE = re.compile(r"\[변경 [^\[\]]*\]")
CHANGE_TAIL_RE = re.compile(r"(?:\s*\[변경 [^\[\]]*\])+\s*$")
CHANGE_TAG_KEEP = 3

# ---------------------------------------------------------------- 재시작 첫 바퀴 보호
# 프로세스를 켠 뒤 시트마다 첫 바퀴는 '보호 모드': 지문(hash_columns)이 DB와 같은 행은 상태·단가·산출근거를
# 어떤 경우에도 바꾸지 않고(시트 쓰기·DB 상태·pricer·issuer 모두 건너뜀) 다음 바퀴부터 평소대로.
# 첫 바퀴에 '견적을 가진 행'(QUOTE_HELD) 중 다시 견적 단계(입력중/확정)로 갈 행이 RESTART_GUARD 비율을 넘고
# RESTART_GUARD_MIN행 이상이면 ERROR '재시작 후 대량 재견적 감지' + 중단 (DB 되돌림, 시트 쓰기·AI 없음).
RESTART_GUARD = 0.2       # sheets.yaml common.restart_requote_guard 로 조정 (0 이면 끔)
RESTART_GUARD_MIN = 3
READ_FAIL_ALERT = 3       # 시트 처리(읽기) 연속 실패 이 횟수에 오류 문자


class RestartGuardError(RuntimeError):
    """재시작 첫 바퀴에 대량 재견적 감지 → 에이전트 중단."""


def _short(v: str, n: int = 20) -> str:
    v = " ".join((v or "").split()).replace("[", "(").replace("]", ")")
    return v[:n] + "…" if len(v) > n else v


def change_desc(letter: str, old: str, new: str) -> str:
    """'H -0.3 추가' / 'H -0.3 삭제' / 'E Ø50 …→Ø50 …'."""
    old, new = _short(old), _short(new)
    if not old:
        return f"{letter} {new} 추가"
    if not new:
        return f"{letter} {old} 삭제"
    return f"{letter} {old}→{new}"


def append_change_tag(body: str, tag: str, keep: int = CHANGE_TAG_KEEP) -> str:
    """산출근거 끝 변경 표시들에 tag를 더하고 최근 keep개만 남김."""
    m = CHANGE_TAIL_RE.search(body)
    tags = CHANGE_TAG_RE.findall(m.group(0)) if m else []
    base = body[:m.start()] if m else body
    return " ".join(x for x in [base.rstrip()] + (tags + [tag])[-keep:] if x)


def _fmt_price(cell_text: str) -> str:
    """'5000' → '5,000', '5000/4000' → '5,000/4,000'."""
    parts = re.sub(r"[\s,]", "", cell_text or "").split("/")
    return "/".join(f"{int(p):,}" if p.isdigit() else p for p in parts)


def _blank_stock(v: str) -> bool:
    return norm_job_text(v) in ("", "일반")


def stock_change(old: str, new: str, spec_text: str, rules: dict) -> tuple[str, bool]:
    """H(연마량/치대) 변경 → (설명, 재확인 필요). post_quote_chidae_ratio ≤ 0(기본)이면 크기와 상관없이
    (삭제 포함) 재확인. ratio > 0이면: 구경(spec_text의 Ø 중 가장 작은 것) 대비 |치대|가 ratio 이상이거나
    mm 이상이면 재확인, 구경을 모르면 nodia_mm 기준, 값을 못 읽으면 재확인, 지우면 설명만."""
    old, new = (old or "").strip(), (new or "").strip()
    always = float(rules.get("post_quote_chidae_ratio") or 0) <= 0
    if _blank_stock(new):
        return f"연마량 {old} 삭제", always
    desc = f"연마량 {new} 추가" if _blank_stock(old) else f"연마량 {old}→{new}"
    v = parse_chidae(new)
    if v is None:
        return f"{desc}(값 해석 못함)", True
    dias = [d for d in parse_dias(spec_text) if d > 0]
    if dias:
        ratio = v / min(dias)
        need = always or ratio >= float(rules["post_quote_chidae_ratio"]) - 1e-12             or v >= float(rules["post_quote_chidae_mm"])
        return f"{desc}(구경 대비 {ratio * 100:.1f}%)", need
    return f"{desc}(구경 모름)", always or v >= float(rules["post_quote_chidae_nodia_mm"]) - 1e-12


def human_stock_change(old: str, new: str, spec_text: str, rules: dict) -> tuple[str, bool]:
    """사람 단가 행의 H 변경 → (설명, 재확인 필요). 변경량(|새 치대 − 옛 치대|, 빈칸·일반 = 0) ÷ 구경(가장 작은 Ø)이
    human_recheck_chidae_ratio(기본 0.004) 이상이면 재확인, 구경을 모르면 변경량 ≥ post_quote_chidae_nodia_mm(0.2mm).
    값을 못 읽으면 재확인. ratio ≤ 0이면 크기와 상관없이 재확인."""
    old, new = (old or "").strip(), (new or "").strip()
    limit = float(rules.get("human_recheck_chidae_ratio") or 0)
    if _blank_stock(new):
        desc = f"연마량 {old} 삭제"
    else:
        desc = f"연마량 {new} 추가" if _blank_stock(old) else f"연마량 {old}→{new}"
    vo = 0.0 if _blank_stock(old) else parse_chidae(old)
    vn = 0.0 if _blank_stock(new) else parse_chidae(new)
    if vo is None or vn is None:
        return f"{desc}(값 해석 못함)", True
    amount = abs(vn - vo)
    dias = [d for d in parse_dias(spec_text) if d > 0]
    if dias:
        ratio = amount / min(dias)
        need = ratio >= limit - 1e-12
        if not _blank_stock(new):
            desc += f"(구경 대비 {ratio * 100:.1f}%)"
    else:
        need = amount >= float(rules["post_quote_chidae_nodia_mm"]) - 1e-12
        if not _blank_stock(new):
            desc += "(구경 모름)"
    return desc, limit <= 0 or need


def stock_note(old: str, new: str, desc: str) -> str:
    """재견적 AI 프롬프트에 넣을 연마량 변경 한 줄: '연마량 -0.5 추가됨(구경 대비 1.0%), 치대 반영'."""
    old, new = (old or "").strip(), (new or "").strip()
    if _blank_stock(new):
        return f"연마량 {old} 삭제됨, 치대 없이 반영"
    head = f"연마량 {new} 추가됨" if _blank_stock(old) else f"연마량 {old}→{new} 변경됨"
    m = re.search(r"\([^()]*\)$", desc)
    return f"{head}{m.group(0) if m else ''}, 치대 반영"


def post_quote_states(status_values: list[str]) -> set[str]:
    """'견적완료' 이후 단계로 보는 상태들 — 내용이 그대로면 유지 (제외는 별도 규칙).
    견적완료(사람수정/사람확인)은 status_values에 없어도 포함.
    기존건은 시트 값이 아니라 DB(rows.status)로만 판정한다
    보류-미등록/보류-동명은 매 바퀴 거래처 마스터로 다시 판정 (조건이 풀리면 자동 해제)
    보류-화면이상은 유지 — 사람이 묶음 안 한 행의 상태 칸을 비우면 묶음 전체 재평가
    동명확인은 매 바퀴 다시 판정 (거래처 칸을 고치면 확정으로)"""
    st = list(status_values)
    return (set(st[st.index(ST_QUOTED):]) | QUOTED_STATES) - {ST_SKIP, ST_LEGACY, ST_UNREG, ST_HOMONYM, ST_HCHECK,
                                                              ST_HUMAN_CHECK, ST_SHIP}


def known_states(status_values: list[str]) -> set[str]:
    """시트 상태 칸에 에이전트가 쓰는 값 전부. 이 밖의 글자(+ 사람 확인 표시 제외)는 모르는 값 → 손대지 않음."""
    return set(status_values) | QUOTED_STATES | {
        ST_TYPING, ST_CONFIRMED, ST_ISSUED, ST_PRINTED, ST_SKIP, ST_LEGACY, ST_UNREG, ST_HOMONYM, ST_SCREEN, ST_HCHECK,
        ST_PENDING, ST_POST_EDIT, ST_HUMAN_CHECK, ST_CHECK, ST_SHIP}


def ensure_columns(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.before_migration(con, SCHEMA, {"rows": EXTRA_COLUMNS, "issue_file_blocks": FILE_BLOCK_EXTRA,
                                             "issue_files": ISSUE_FILE_EXTRA})   # 바뀔 게 있으면 먼저 백업
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(rows)")}
    for name, typ in EXTRA_COLUMNS.items():
        if name not in have:
            con.execute(f"ALTER TABLE rows ADD COLUMN {name} {typ}")
    have = {r[1] for r in con.execute("PRAGMA table_info(issue_file_blocks)")}
    for name, typ in FILE_BLOCK_EXTRA.items():
        if name not in have:
            con.execute(f"ALTER TABLE issue_file_blocks ADD COLUMN {name} {typ}")
            if name == "intake_date":  # 칸을 처음 만들 때: 그 전 기록은 명세표 일자 = 입고일(예전 규칙)
                con.execute("UPDATE issue_file_blocks SET intake_date=block_date")
    have = {r[1] for r in con.execute("PRAGMA table_info(issue_files)")}
    for name, typ in ISSUE_FILE_EXTRA.items():
        if name not in have:
            con.execute(f"ALTER TABLE issue_files ADD COLUMN {name} {typ}")
            if name == "issue_date":
                con.execute("UPDATE issue_files SET issue_date=substr(created_at, 1, 10)")
            elif name == "intake_dates":
                con.execute("UPDATE issue_files SET intake_dates=(SELECT group_concat(d, ',') FROM (SELECT DISTINCT"
                            " b.block_date AS d FROM issue_file_blocks b WHERE b.file_name=issue_files.file_name"
                            " ORDER BY d))")
    migrate_status_names(con)
    con.commit()


def migrate_status_names(con: sqlite3.Connection) -> int:
    """DB에 남은 옛 상태 이름(rows.status) → 새 이름. sheet 학습 줄 비고('AI발행')도 함께. 바꾼 행 수."""
    n = 0
    for old, new in LEGACY_STATUS_NAMES.items():
        n += con.execute("UPDATE rows SET status=? WHERE status=?", (new, old)).rowcount
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lines'").fetchone():
        have = {r[1] for r in con.execute("PRAGMA table_info(lines)")}
        if {"note", "source"} <= have:
            con.execute("UPDATE lines SET note=? WHERE source='sheet' AND note='AI발행'", (ST_ISSUED,))
    if n:
        logger.info("DB 상태 이름 이전 {}행 ({})", n, ", ".join(f"{o}→{v}" for o, v in LEGACY_STATUS_NAMES.items()))
    return n


def bool_state(value: str) -> str:
    """체크박스 셀 값 → 'TRUE'/'FALSE'."""
    return "TRUE" if value.strip().upper() == "TRUE" else "FALSE"


# 산출근거 맨 앞 '[봉투 HH:MM]' (envelope.py — 택배 봉투 출력 시각). 묶음 표시보다 앞에 두고 다시 쓸 때도 유지.
ENVELOPE_MARK_RE = re.compile(r"^(?:\[봉투 \d{1,2}:\d{2}(?: 사업자주소)?\] ?)+")   # 사업자주소 = 택배주소 탭에 없어 clients 주소로 뽑음
# 상태 칸 끝 봉투 안내 — 명세표발행완료/인쇄완료인 동안 watcher가 지우지 않음 (사람이 지우면 그대로 없어짐)
ENVELOPE_NOTE_RE = re.compile(r"^(?:택배 주소 (?:없음|\d+곳) — 택배주소 탭 확인|봉투 인쇄 실패)$")


def envelope_lead(basis: str) -> str:
    """산출근거 맨 앞 봉투 표시 ('' = 없음)."""
    m = ENVELOPE_MARK_RE.match(basis or "")
    return m.group(0).strip() if m else ""


def put_envelope_mark(basis: str, mark: str) -> str:
    """산출근거 맨 앞에 '[봉투 HH:MM]' (이미 있던 봉투 표시는 바꿈)."""
    rest = ENVELOPE_MARK_RE.sub("", basis or "", count=1)
    return f"{mark} {rest}" if rest else mark


def strip_block_tag(basis: str) -> str:
    """산출근거에서 맨 앞 묶음 표시를 뗀 나머지 (맨 앞 봉투 표시도 뗌 — 다시 붙이는 건 with_block_tag)."""
    return BLOCK_TAG_RE.sub("", ENVELOPE_MARK_RE.sub("", basis or "", count=1), count=1)


def with_block_tag(tag: str, basis: str, lead: str = "") -> str:
    """산출근거 맨 앞 묶음 표시를 tag로 (멱등: 이미 붙은 표시는 떼고 다시, 같은 표시 중복은 하나로).
    basis 맨 앞(또는 lead)에 봉투 표시가 있으면 그것을 묶음 표시 앞에 그대로 둠."""
    lead = lead or envelope_lead(basis)
    rest = strip_block_tag(basis)
    out = dedupe_marks(f"{tag} {rest}" if rest else tag)
    return f"{lead} {out}" if lead else out


def load_config(path: Path = SHEETS_YAML) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def fingerprint(values: list[str]) -> str:
    return hashlib.sha1("|".join(values).encode("utf-8")).hexdigest()


def rref(rownum, row_id) -> str:
    """로그용 행 표시 'row=59 id=1cce60ff' — 행 번호는 지금 자리일 뿐, 행의 정체는 id(row_id)."""
    return f"row={rownum} id={row_id or '-'}"


def col_letter(col: int) -> str:
    return re.sub(r"\d", "", rowcol_to_a1(1, col))


def header_changes(values: list[list[str]], scfg: dict) -> list[tuple[str, str, str, str]]:
    """시트 설정 header_check {열 이름: 기대 머리글}과 헤더 행(header_rows의 마지막 행) 비교 (공백 무시, 포함 비교).
    다른 칸 → [(열 글자, 열 이름, 기대, 실제)]. 설정 없으면 []. 열 이름 설정이 없으면 열 글자 '?'."""
    expect = scfg.get("header_check") or {}
    if not expect:
        return []
    hrow = int(scfg.get("header_rows") or 1)
    header = values[hrow - 1] if len(values) >= hrow else []
    out = []
    for name, want in expect.items():
        col = (scfg.get("columns") or {}).get(name)
        if not col:
            out.append(("?", name, str(want), ""))
            continue
        got = header[col - 1] if col - 1 < len(header) else ""
        if name in OPTIONAL_COLUMNS and not (got or "").strip():
            continue   # 이 탭에 없는 선택 열 (Y 명세표 품목) — 비교 안 함
        if re.sub(r"\s+", "", str(want)) not in re.sub(r"\s+", "", got or ""):
            out.append((col_letter(col), name, str(want), (got or "").strip()))
    return out


OPTIONAL_COLUMNS = frozenset({"item_text"})   # 없는 탭도 있는 열 — 머리글 비교·쓰기를 그 탭에서만 건너뜀


def item_text_available(ws, values: list[list[str]], scfg: dict) -> bool:
    """이 탭에 Y열 '명세표 품목'이 있는지: 시트 설정에 item_text 열이 있고, 탭 열 수(ws.col_count)가 그 열 이상.
    열 수를 모르면(테스트 가짜 등) 머리글 행들 중 그 칸에 글이 있는지로."""
    col = (scfg.get("columns") or {}).get("item_text")
    if not col or scfg.get("kind") != "job":
        return False
    n = getattr(ws, "col_count", None)
    if isinstance(n, int):
        return n >= col
    hrows = values[:int(scfg.get("header_rows") or 1)]
    return any(len(r) >= col and str(r[col - 1]).strip() for r in hrows)


def header_problems(values: list[list[str]], scfg: dict) -> list[str]:
    """머리글 글자 불일치 설명 ['T열(status) 기대 '상태' 실제 '총 작업 시간'', …] — WARNING용 (처리는 계속).
    열 밀림 판정은 column_shift (내용 기준)."""
    return [f"{name} 열 설정 없음" if letter == "?" else f"{letter}열({name}) 기대 {want!r} 실제 {got!r}"
            for letter, name, want, got in header_changes(values, scfg)]


CHECKBOX_FIELDS = ("work_start", "work_end", "inspection", "shipped")   # 값이 TRUE/FALSE여야 하는 칸
SHIFT_MIN_BAD_STATUS = 3   # 상태 칸의 '상태 아닌 값'이 이 수 이상 + 채워진 칸의 절반 넘으면 열 밀림
_HEX_LETTER_RE = re.compile(r"[a-f]")
_default_known: set[str] | None = None


def _data_rows(values: list[list[str]], scfg: dict) -> list[list[str]]:
    start = int(scfg.get("data_start_row") or 2) - 1
    return [r for r in values[start:] if any(str(c).strip() for c in r)]


def _cells(rows: list[list[str]], col: int) -> list[str]:
    return [v for r in rows if (v := (str(r[col - 1]) if col - 1 < len(r) else "").strip())]


def status_text_known(text: str, known: set[str]) -> bool:
    """상태 칸 글자가 상태로 보이는지 (아는 상태 + 끝 안내, 옛 이름, 사람 '확인'/ok, 보류-*)."""
    head = split_status(text, known | set(LEGACY_STATUS_NAMES))[0]
    return (head in known or head in LEGACY_STATUS_NAMES or head.casefold() in HUMAN_OK_WORDS
            or head.startswith(HOLD_PREFIX))


def _known_default() -> set[str]:
    """SheetWriter처럼 common 설정이 없는 곳: sheets.yaml status_values (읽기 실패면 코드 상수만)."""
    global _default_known
    if _default_known is None:
        try:
            _default_known = known_states((load_config().get("common") or {}).get("status_values") or [])
        except Exception:  # noqa: BLE001
            _default_known = known_states([])
    return _default_known


def column_shift(values: list[list[str]], scfg: dict, known: set[str] | None = None) -> list[str]:
    """열 밀림 판정 (머리글 글자가 아니라 내용으로). 문제 설명 목록 — 하나라도 있으면 그 탭은 읽기·쓰기 중단.
    시트 설정 header_check가 있는 시트만 (안전장치를 켠 시트). 데이터 행이 없으면 [].
    - 행ID: 우리 형식(8자리 16진) 값이 설정한 row_id 열보다 다른 열에 같거나 더 많으면 밀림.
      다른 열은 a~f 글자가 든 값만 셈 (날짜 '20261130' 같은 8자리 숫자 오인 방지).
      아직 행ID가 하나도 없는 새 탭은 쓰는 칸(row_id·status) 머리글로만 확인.
    - 상태: 채워진 상태 칸 중 상태가 아닌 글자가 SHIFT_MIN_BAD_STATUS개 이상이고 절반 넘으면 밀림."""
    if not scfg.get("header_check"):
        return []
    rows = _data_rows(values, scfg)
    if not rows:
        return []
    cols = scfg.get("columns") or {}
    out = []
    id_col = cols.get("row_id")
    if id_col:
        counts: Counter = Counter()
        for r in rows:
            for i, c in enumerate(r):
                v = str(c).strip()
                if ROW_ID_RE.match(v) and (i == id_col - 1 or _HEX_LETTER_RE.search(v)):
                    counts[i + 1] += 1
        mine = counts.pop(id_col, 0)
        stray = sorted((c, n) for c, n in counts.items() if n >= max(1, mine))
        if stray:
            where = ", ".join(f"{col_letter(c)}열 {n}개" for c, n in stray)
            out.append(f"행ID 값이 {where}에 있음 (설정 {col_letter(id_col)}열 {mine}개)")
        elif not mine:
            out += [f"행ID 없는 탭 — {letter}열({name}) 머리글 기대 {want!r} 실제 {got!r}"
                    for letter, name, want, got in header_changes(values, scfg) if name in ("row_id", "status")]
    st_col = cols.get("status")
    if st_col:
        known = known if known is not None else _known_default()
        vals = _cells(rows, st_col)
        odd = [v for v in vals if not status_text_known(v, known)]
        if len(odd) >= SHIFT_MIN_BAD_STATUS and len(odd) * 2 > len(vals):
            out.append(f"{col_letter(st_col)}열(상태)에 상태가 아닌 값 {len(odd)}/{len(vals)}개 (예: {odd[0]!r})")
    return out


def column_hints(values: list[list[str]], scfg: dict, today: date | None = None) -> list[str]:
    """보조 확인 (WARNING만, 처리는 계속): 체크박스 칸(작업시작·작업완료·검수완료·출고완료)이 TRUE/FALSE,
    날짜 칸이 날짜 형식인지. 채워진 칸의 절반 넘게 안 맞을 때만. header_check가 있는 시트만."""
    if not scfg.get("header_check"):
        return []
    rows = _data_rows(values, scfg)
    cols = scfg.get("columns") or {}
    out = []
    for name in CHECKBOX_FIELDS:
        if name in cols:
            vals = _cells(rows, cols[name])
            odd = [v for v in vals if v.upper() not in ("TRUE", "FALSE")]
            if odd and len(odd) * 2 > len(vals):
                out.append(f"{col_letter(cols[name])}열({name}) TRUE/FALSE 아닌 값 {len(odd)}/{len(vals)}개 "
                           f"(예: {odd[0]!r})")
    if "date" in cols:
        today = today or date.today()
        vals = _cells(rows, cols["date"])
        odd = []
        for v in vals:
            try:
                block_date(v, "", today)
            except Exception:  # noqa: BLE001 — LineError 등 해석 못 함
                odd.append(v)
        if odd and len(odd) * 2 > len(vals):
            out.append(f"{col_letter(cols['date'])}열(date) 날짜 아닌 값 {len(odd)}/{len(vals)}개 (예: {odd[0]!r})")
    return out


CURRENT_TAB = "당월"  # 이 이름의 탭이 있으면 위치·달과 무관하게 그것을 감시
# 임가공 시트의 견적 탭 (sheets.yaml 시트 설정 quote_tab에 탭 이름 — 비우면(기본) 기능 꺼짐, 2026-12-09 '견적' 탭 삭제):
# 당월 탭과 같은 열 배치로 견적만
# (사다리·지시문·사람 확인·즉시 학습 동일, 작업완료·발행·명세표 처리 없음). 스냅샷 키는 '<시트>#견적'.
QUOTE_TAB = "견적"   # 예전 탭 이름 (참고용 — 기본값 아님)
QUOTE_SUFFIX = "#견적"
QUOTE_TAB_SETTLE_SEC = 15     # common.quote_tab_settle_sec 기본값 (초)
QUOTE_SETTLE_SEC = 15         # common.quote_settle_sec 기본값 (초)
# 레이덱스 본인 거래처(sheets.yaml raydex_filter.client) → 묶음 전체 사람처리, 산출근거 '[수동처리: 레이덱스 — 거래 단절]'
RAYDEX_CUT_REASON = "레이덱스 — 거래 단절"


def settle_seconds(common: dict, quote: bool = False) -> float:
    """확정 대기(초). quote_settle_sec / quote_tab_settle_sec 우선, 없으면 옛 분 단위 설정 × 60, 그것도 없으면 기본값."""
    sec, mins, default = (("quote_tab_settle_sec", "quote_tab_settle_min", QUOTE_TAB_SETTLE_SEC) if quote
                          else ("quote_settle_sec", "quote_settle_min", QUOTE_SETTLE_SEC))
    if common.get(sec) is not None:
        return float(common[sec])
    if common.get(mins) is not None:
        return float(common[mins]) * 60
    return float(default)
QUOTE_FREEZE_DAYS = 30        # 행 날짜(없으면 처음 본 날)가 이만큼 지나면 '[견적만]' 붙이고 더는 안 건드림
QUOTE_ONLY_TAG = "[견적만]"


@dataclass
class TabPick:
    """감시할 탭 선택 결과. error가 있으면 그 시트 처리 중단, warning은 처리하되 경고."""
    ws: object = None
    error: str = ""
    warning: str = ""


def prev_month(month: int) -> int:
    return 12 if month == 1 else month - 1


def pick_active_tab(worksheets, pattern: str, ignore: list[str], today: date | None = None) -> TabPick:
    """① '당월' 탭(위치 무관) ② 오늘 달의 'N월' 탭 ③ 직전 달 'N월' 탭 + 경고 (1월이면 12월).
    같은 단계에서 맞는 탭이 둘 이상이면(' 당월'·'당월', '12월'·' 12월') 오류 → 처리 중단."""
    today = today or date.today()
    rx = re.compile(pattern)
    tabs = [ws for ws in sorted(worksheets, key=lambda w: w.index) if ws.title.strip() not in ignore]

    def one(hit, what):
        if len(hit) > 1:
            names = ", ".join(repr(ws.title) for ws in hit)
            return TabPick(error=f"{what} 탭이 {len(hit)}개 ({names}) → 이 시트 처리 중단 (하나만 남기세요)")
        return TabPick(hit[0]) if hit else None

    def month_of(title):
        t = title.strip()
        m = re.match(r"(\d{1,2})", t) if rx.match(t) else None
        return int(m.group(1)) if m else None

    pick = one([ws for ws in tabs if ws.title.strip() == CURRENT_TAB], f"'{CURRENT_TAB}'")
    if pick:
        return pick
    pick = one([ws for ws in tabs if month_of(ws.title) == today.month], f"당월({today.month}월)")
    if pick:
        return pick
    pm = prev_month(today.month)
    pick = one([ws for ws in tabs if month_of(ws.title) == pm], f"직전 달({pm}월)")
    if pick and pick.ws is not None:
        pick.warning = (f"'{CURRENT_TAB}'·'{today.month}월' 탭 없음 → 직전 달 탭 '{pick.ws.title}' 감시 "
                        f"(새 달 탭을 만들거나 '{CURRENT_TAB}'으로 이름을 바꾸세요)")
    return pick or TabPick()


def date_cell_month(text: str, today: date) -> int | None:
    """날짜 칸 → 달 (해석 못 하면 None). 연도 보정은 block_date와 같이 오늘 기준."""
    if not (text or "").strip():
        return None
    try:
        return block_date(text, "", today).month
    except LineError:
        return None


_CORP_RE = re.compile(r"\(주\)|주식회사|^주\)")


def compact_name(text: str) -> tuple[str, list[int]]:
    """비교용 키: NFKC(㈜→(주))·소문자, 공백·(주)·주식회사 제거.
    반환 (키, 키의 각 글자가 원문 몇 번째 글자에서 왔는지)."""
    chars: list[tuple[str, int]] = []
    for i, ch in enumerate(text or ""):
        for c in unicodedata.normalize("NFKC", ch).lower():
            if not c.isspace():
                chars.append((c, i))
    joined = "".join(c for c, _ in chars)
    drop = {k for m in _CORP_RE.finditer(joined) for k in range(m.start(), m.end())}
    kept = [(c, i) for k, (c, i) in enumerate(chars) if k not in drop]
    return "".join(c for c, _ in kept), [i for _, i in kept]


class NameNormalizer:
    """표기 변환표 (client_aliases.yaml normalize:) — compact_name 키에 차례로 적용.
    시트 표기·마스터 등록명·별칭 모두 같은 변환을 거치므로 'ENG↔이엔지'처럼 양방향인 것도
    한쪽으로 모으면 된다. 영문만으로 된 원표기(ENG 등)는 앞뒤가 영문자가 아닐 때만 바꾼다
    (ENGINEERING 안의 eng는 그대로). 키 글자 → 원문 위치 대응은 바뀐 구간의 마지막 원문 위치로 유지."""

    def __init__(self, pairs: list[tuple[str, str]] | None = None):
        self.rules = []
        for src, dst in pairs or []:
            s, d = compact_name(src)[0], compact_name(dst)[0]
            if not s or s == d:
                continue
            pat = re.escape(s)
            if re.fullmatch(r"[a-z0-9]+", s):
                pat = r"(?<![a-z])" + pat + r"(?![a-z])"
            self.rules.append((re.compile(pat), d))

    def __bool__(self) -> bool:
        return bool(self.rules)

    def apply(self, key: str, idx: list[int]) -> tuple[str, list[int]]:
        for rx, dst in self.rules:
            out, oidx, pos = [], [], 0
            for m in rx.finditer(key):
                out.append(key[pos:m.start()])
                oidx += idx[pos:m.start()]
                out.append(dst)
                oidx += [idx[m.end() - 1]] * len(dst)
                pos = m.end()
            if pos:
                out.append(key[pos:])
                oidx += idx[pos:]
                key, idx = "".join(out), oidx
        return key, idx

    def key(self, text: str) -> tuple[str, list[int]]:
        k, idx = compact_name(text)
        return self.apply(k, idx) if self.rules else (k, idx)


REG_NO_RE = re.compile(r"^\d{3}-\d{2}-\d{5}$")
ALIASES_YAML = Path(__file__).parent / "config" / "client_aliases.yaml"
_warned: set[str] = set()


def warn_once(msg: str) -> None:
    """매 폴링 다시 만드는 마스터의 같은 경고를 프로세스당 한 번만."""
    if msg not in _warned:
        _warned.add(msg)
        logger.warning(msg)


def load_client_rules(path: Path | None) -> dict:
    """config/client_aliases.yaml → {'aliases': {표기: 정식명|번호}, 'homonyms': {이름: {법인, 개인, 기본}},
    'manual': {표기: 사유}, 'normalize': [(원표기, 바꿀 표기)]}. 파일이 없으면 모두 빈 값."""
    data = {}
    if path and Path(path).exists():
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

    def strmap(section):
        return {str(k): str(v) for k, v in (data.get(section) or {}).items() if k is not None and v is not None}

    homonyms = {str(k): {str(a): str(b) for a, b in (v or {}).items() if b is not None}
                for k, v in (data.get("homonyms") or {}).items() if isinstance(v, dict) or v is None}
    return {"aliases": strmap("aliases"), "homonyms": homonyms, "manual": strmap("manual_clients"),
            "normalize": [(k, v) for k, v in strmap("normalize").items() if k.strip() and v.strip()]}


_CORP_MARK_RE = re.compile(r"\(주\)|주\)|주식회사")  # NFKC 후 (㈜ → (주))
_INDIV_MARK_RE = re.compile(r"\(\s*개인\s*\)")
NOTE_LEAD_RE = re.compile(r"^\s*(\(주\)|㈜|주식회사|주\)|\(\s*개인\s*\))")


# 거래처 칸 맨 앞 택배 표기 ('(택배) 케이브레이커') — 봉투 트리거 표기, 거래처 해석에서는 뗌 (envelope.strip_delivery)
LEAD_DELIVERY_RE = re.compile(r"^\s*(?:[\(\[（]\s*택배\s*[\)\]）]|택배(?=[\s(\[（]))\s*")
_PAREN_RE = re.compile(r"\(([^()]*)\)")  # NFKC 뒤 — 전각 （ ） 도 ( ) 로


def ceo_key(text: str | None) -> str:
    """대표자명 비교 키: NFKC·소문자, 공백 전부 제거."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()


def client_label(rec) -> str:
    """안내문용 '이름(대표자명)' — 대표자명이 비어 있으면 이름만."""
    return f"{rec.name}({rec.ceo})" if rec.ceo else rec.name


@dataclass
class CeoHit:
    """시트 비고의 괄호 문구가 후보 대표자명과 일치한 결과."""
    recs: list  # 일치한 후보 (사업자번호별 하나) — 둘 이상이면 동명이인
    ceo: str  # 일치한 대표자명 (등록 표기)
    note: str  # 일치한 괄호를 뺀 비고


def ceo_pick(note: str, pool) -> CeoHit | None:
    """비고(note)의 괄호 문구들을 후보(pool)의 대표자명과 하나씩 대조 (공백 무시, ( ) / （ ） 모두).
    일치한 괄호는 식별자로 보고 비고에서 뺌. 어떤 대표자명과도 안 맞는 괄호는 그대로 비고."""
    t = unicodedata.normalize("NFKC", note or "")
    spans, recs, ceo = [], {}, ""
    for m in _PAREN_RE.finditer(t):
        k = ceo_key(m.group(1))
        hit = [c for c in pool if c.ceo and ceo_key(c.ceo) == k] if k else []
        if hit:
            spans.append(m.span())
            ceo = ceo or hit[0].ceo
            for c in hit:
                recs.setdefault(c.reg_no or c.name, c)
    if not spans:
        return None
    rest = "".join(t[a:b] for a, b in zip([0] + [e for _, e in spans], [s for s, _ in spans] + [len(t)]))
    rest = NOTE_LEAD_RE.sub("", re.sub(r"\s+", " ", rest)).strip()
    return CeoHit(list(recs.values()), ceo, rest)


def entity_mark(raw: str) -> str | None:
    """정규화 전 원문의 법인/개인 표시: '법인' / '개인' / None(없음) / '둘다'."""
    t = unicodedata.normalize("NFKC", raw or "")
    corp, indiv = bool(_CORP_MARK_RE.search(t)), bool(_INDIV_MARK_RE.search(t))
    return "둘다" if corp and indiv else "법인" if corp else "개인" if indiv else None


@dataclass
class ClientRecord:
    name: str
    reg_no: str
    weight: float
    last_date: str | None = None
    ceo: str | None = None  # 대표자명 (거래처 목록 import) — 시트 '거래처(대표명)'으로 동명 구분


@dataclass
class Resolution:
    """거래처 해석 결과. hold=None이면 확정(reg_no 있음, 마스터에 번호가 없는 월말일괄 거래처는 빈 값)."""
    name: str | None
    note: str
    reg_no: str | None = None
    hold: str | None = None  # None / ST_UNREG / ST_HOMONYM / ST_HCHECK(동명확인: 기본 쪽 번호로 가견적, 발행 안 함)
    how: str = ""  # 별칭 / 마스터 / 동명규칙 / 수동
    basis: str = ""  # 산출근거 묶음 표시에 붙일 말 (예: '동명→최근거래 140-04-14907')
    candidates: list[ClientRecord] = field(default_factory=list)  # 보류 시 후보 (로그용)
    notice: str = ""  # 산출근거 묶음 표시 뒤 별도 [..] (동명확인 안내)
    manual: str | None = None  # manual_clients 사유 → 묶음 전체 사람처리


class ClientMaster:
    """거래처 해석: 별칭표 > 마스터 정확일치 > 마스터 최장(앞부분) 일치 (긴 쪽 우선,
    같은 길이면 manual_clients > 별칭 > homonyms > 마스터).

    manual_clients: 해석 없이 묶음 전체 사람처리 (사유는 산출근거에).
    homonyms(동명 규칙): 원문에 (주)/주)/㈜/주식회사 → 법인 번호, (개인) → 개인 번호로 확정.
    괄호 안 대표자명이 homonyms에 적힌 후보 중 정확히 한 곳과 일치해도 확정(표시와 같은 순위 — 둘이 다른
    곳을 가리키면 동명확인). homonyms에 안 적힌 번호의 대표자명은 보지 않음(yaml 명시 지정이 우선).
    표시·대표자명 모두 없거나, 대표자명이 두 후보 이상에 같으면(동명이인) '동명확인' — 기본 쪽 번호로
    가견적만, 발행 안 함. 아래 최근거래·보류-동명 규칙은 homonyms에 없는 이름에만.
    별칭에 사업자번호를 적은 표기(예: "금강ENG(김철수)": "000-00-00000")는 무엇보다 우선.

    정규화 키(compact_name)가 같은 등록이 여럿이면(같은 이름의 동명, 또는 '(주)대양상사'/'대양상사'):
    사업자번호가 하나뿐이면 확정, 둘 이상이면 괄호 안 대표자명이 정확히 한 곳과 일치하면 그쪽('대표명 일치 X'),
    대표자명이 둘 이상에 같으면(동명이인) 추측하지 않고 보류. 대표자명 일치가 없을 때만
    최근 12개월(last_date) 거래가 있는 번호가 정확히 하나면 그쪽으로 확정('동명→최근거래 번호'). 아니면 이름이 하나 → 보류-동명,
    표기가 다른 등록 여럿 → 추측하지 않고 보류-미등록(후보는 로그). 별칭에 사업자번호를 적으면 그게 최우선."""

    def __init__(self, entries, aliases: dict[str, str] | None = None, today: date | None = None,
                 homonyms: dict[str, dict] | None = None, manual: dict[str, str] | None = None,
                 normalize: list[tuple[str, str]] | None = None):
        self.norm = NameNormalizer(normalize)  # 표기 변환표 — 별칭보다 먼저 (모든 키에 적용)
        self.by_key: dict[str, list[ClientRecord]] = {}
        self.by_reg: dict[str, ClientRecord] = {}
        self.by_name: dict[str, list[ClientRecord]] = {}
        self.alias: dict[str, tuple[str, str]] = {}  # 키 → ('reg', 번호) | ('name', 정식명)
        self.alias_errors: list[str] = []
        self.homonym: dict[str, tuple[str, dict[str, ClientRecord], str]] = {}  # 키 → (이름, {법인/개인: 등록}, 기본)
        self.manual: dict[str, str] = {}  # 키 → 사유
        today = today or date.today()
        self.cutoff = (today - timedelta(days=365)).isoformat()
        for e in entries:
            rec = ClientRecord(e[0], "", e[1]) if len(e) == 2 else ClientRecord(*e)
            key, _ = self.norm.key(rec.name or "")
            if not key:
                continue
            if rec.weight < 0 and key in self.by_key:  # skip_clients 보충분: 마스터에 이미 있으면 무시
                continue
            rec.reg_no = (rec.reg_no or "").strip()
            self.by_key.setdefault(key, []).append(rec)
            self.by_name.setdefault(rec.name, []).append(rec)
            if rec.reg_no and (rec.reg_no not in self.by_reg or rec.weight > self.by_reg[rec.reg_no].weight):
                self.by_reg[rec.reg_no] = rec
        for alias, target in (aliases or {}).items():
            akey, _ = self.norm.key(alias)
            target = (target or "").strip()
            if not akey or not target:
                self.alias_errors.append(f"별칭 {alias!r}: 빈 값")
            elif REG_NO_RE.match(target):
                if target in self.by_reg:
                    self.alias[akey] = ("reg", target)
                else:
                    self.alias_errors.append(f"별칭 {alias!r}: 사업자번호 {target} 가 마스터에 없음")
            else:
                name = self._find_name(target)
                if name:
                    self.alias[akey] = ("name", name)
                else:
                    self.alias_errors.append(f"별칭 {alias!r}: 등록명 {target!r} 가 마스터에 없음")
        for name, spec in (homonyms or {}).items():
            hkey, _ = self.norm.key(name)
            sides, bad = {}, []
            for side in ("법인", "개인"):
                reg = (spec.get(side) or "").strip()
                if not reg:
                    continue
                if REG_NO_RE.match(reg) and reg in self.by_reg:
                    sides[side] = self.by_reg[reg]
                else:
                    bad.append(f"{side} {reg!r}")
            default = (spec.get("기본") or "").strip()
            if bad:
                self.alias_errors.append(f"동명 {name!r}: 사업자번호 형식 아님/마스터에 없음 ({', '.join(bad)})")
            elif default not in sides:
                self.alias_errors.append(f"동명 {name!r}: 기본 {default!r} 는 법인/개인 중 적힌 쪽이어야 함")
            elif hkey:
                self.homonym[hkey] = (name, sides, default)
        for text, reason in (manual or {}).items():
            mkey, _ = self.norm.key(text)
            if mkey:
                self.manual[mkey] = reason.strip() or "수동처리"
        for msg in self.alias_errors:
            warn_once("client_aliases.yaml " + msg + " → 무시")

    def _find_name(self, target: str) -> str | None:
        """정식명 찾기: 그대로 → NFKC·공백 정리(㈜=(주)) 일치. (정규화 키만 같은 다른 등록은 안 받음)"""
        if target in self.by_name:
            return target
        nt = norm_text(target)
        return next((n for n in self.by_name if norm_text(n) == nt), None)

    def __len__(self) -> int:
        return len(self.by_key)

    def active(self, rec: ClientRecord) -> bool:
        return bool(rec.last_date) and str(rec.last_date) >= self.cutoff

    def _decide(self, cands: list[ClientRecord], note: str, how: str) -> Resolution:
        regs = list(dict.fromkeys(c.reg_no for c in cands if c.reg_no))
        names = list(dict.fromkeys(c.name for c in cands))
        hit = ceo_pick(note, cands)
        if hit:
            note = hit.note  # 대표자명 괄호는 식별자 — 비고에서 뺌
        if len(regs) <= 1:
            best = max(cands, key=lambda c: (bool(c.reg_no), c.weight))
            return Resolution(best.name, note, best.reg_no or None, how=how)
        if hit:
            if len(hit.recs) == 1:
                best = max((c for c in cands if c.reg_no == hit.recs[0].reg_no), key=lambda c: c.weight)
                return Resolution(best.name, note, best.reg_no, how=how, basis=f"대표명 일치 {hit.ceo}",
                                  candidates=cands)
            cands = hit.recs  # 동명이인: 최근거래로 추측하지 않고 보류
            names = list(dict.fromkeys(c.name for c in cands))
            if len(names) == 1:
                return Resolution(names[0], note, None, ST_HOMONYM, how, candidates=cands)
            return Resolution(None, note, None, ST_UNREG, how, candidates=cands)
        active = list(dict.fromkeys(c.reg_no for c in cands if c.reg_no and self.active(c)))
        if len(active) == 1:
            best = max((c for c in cands if c.reg_no == active[0]), key=lambda c: c.weight)
            return Resolution(best.name, note, best.reg_no, how=how, basis=f"동명→최근거래 {best.reg_no}",
                              candidates=cands)
        if len(names) == 1:
            return Resolution(names[0], note, None, ST_HOMONYM, how, candidates=cands)
        return Resolution(None, note, None, ST_UNREG, how, candidates=cands)

    def _homonym(self, entry, text: str, note: str) -> Resolution:
        """homonyms 이름: 주)/(개인) 표시 = 괄호 대표자명 일치 (같은 순위, 후보는 yaml에 적힌 번호만)."""
        name, sides, default = entry
        hit = ceo_pick(note, list(sides.values()))
        if hit:
            note = hit.note
        mark = entity_mark(text)
        by_mark = sides.get(mark) if mark in sides else None
        by_ceo = hit.recs[0] if hit and len(hit.recs) == 1 else None
        if by_ceo and (by_mark is None or by_mark.reg_no == by_ceo.reg_no):
            return Resolution(by_ceo.name, note, by_ceo.reg_no, how="동명규칙", basis=f"대표명 일치 {hit.ceo}")
        if by_mark and not by_ceo:  # 동명이인(대표자명 여럿 일치)이어도 표시가 있으면 표시대로
            return Resolution(by_mark.name, note, by_mark.reg_no, how="동명규칙")
        # 표시·대표자명 없음 / 대표자명이 두 후보에 같음 / 표시와 대표자명이 서로 다른 곳 → 동명확인
        rec = sides[default]
        order = [rec] + [r for s, r in sides.items() if s != default]
        notice = ("동명확인: " + " / ".join(f"{client_label(r)} {r.reg_no}" for r in order)
                  + " → 괄호에 대표명 또는 주)/(개인)을 적어주세요")
        return Resolution(rec.name, note, rec.reg_no, ST_HCHECK, "동명규칙", notice=notice,
                          candidates=list(sides.values()))

    def resolve_full(self, text: str) -> Resolution:
        text = text or ""
        m = LEAD_DELIVERY_RE.match(text)
        if m and text[m.end():].strip():   # 맨 앞 '(택배)'/'택배' 표기는 떼고 해석, 표기는 비고 끝으로 (뒤에 붙은 표기는 지금처럼 비고)
            res = self.resolve_full(text[m.end():])
            res.note = " ".join(p for p in (res.note, m.group(0).strip()) if p) if not res.manual else res.note
            return res
        key, idx = self.norm.key(text)
        for n in range(len(key), 0, -1):
            k = key[:n]
            manual, alias, hom, cands = self.manual.get(k), self.alias.get(k), self.homonym.get(k), self.by_key.get(k)
            if not (manual or alias or hom or cands):
                continue
            note = NOTE_LEAD_RE.sub("", text[idx[n - 1] + 1:]).strip()  # '대성정밀(주) 급함', '대양상사(개인)'
            if manual:
                return Resolution(text.strip(), "", how="수동", manual=manual)
            if hom and not alias:
                return self._homonym(hom, text, note)
            if alias:
                kind, target = alias
                if kind == "reg":
                    rec = self.by_reg[target]
                    return Resolution(rec.name, note, rec.reg_no, how="별칭")
                hom_target = self.homonym.get(self.norm.key(target)[0])
                if hom_target:  # 별칭이 homonyms 이름을 가리키면 동명 규칙 (최근거래 규칙 아님)
                    return self._homonym(hom_target, text, note)
                return self._decide(self.by_name[target], note, "별칭")
            return self._decide(cands, note, "마스터")
        return Resolution(None, text.strip(), hold=ST_UNREG)

    def resolve_exact(self, text: str) -> tuple[str, str] | None:
        """정규화 이름 전체가 별칭 또는 마스터 등록명과 일치할 때만 (정식명, 사업자번호). 앞부분 일치·동명 규칙·
        보류(동명·미등록)·수동처리·번호 없는 등록은 None — 미등록 거래처 학습 줄 자동 연결용 (sheet_lines)."""
        key, _ = self.norm.key(text or "")
        if not key or key in self.manual:
            return None
        alias = self.alias.get(key)
        if alias:
            kind, target = alias
            if kind == "reg":
                rec = self.by_reg[target]
                return rec.name, rec.reg_no
            if self.homonym.get(self.norm.key(target)[0]):
                return None
            res = self._decide(self.by_name[target], "", "별칭")
        elif key in self.homonym or key not in self.by_key:
            return None
        else:
            res = self._decide(self.by_key[key], "", "마스터")
        return (res.name, res.reg_no) if res.reg_no and res.hold is None and res.name else None

    def resolve(self, text: str) -> tuple[str | None, str]:
        """(거래처명 또는 None, 일치 뒤 남은 글자 = client_note). 보류-동명이면 이름은 돌려줌."""
        res = self.resolve_full(text)
        return res.name, res.note


PROTECTED_ALERT = "[삼화AI] 시트 보호 범위에 막힘 — 서비스계정 편집 권한 확인(열 V~Z, O)"
_protect_alerted: set[str] = set()   # 보호 범위 문자를 보낸 시트 — 그 시트 쓰기가 한 번 성공하면 다시 알림 가능


def is_protected_error(exc: BaseException) -> bool:
    return "protected cell" in str(exc).lower()


def sheet_write_failed(label: str, exc: BaseException) -> None:
    """시트 쓰기 실패 기록. 보호 범위(서비스 계정 편집 권한 없음)면 ERROR + 4번 문자 (시트마다 한 번 — 매 바퀴 재시도라
    15초마다 문자 나가지 않게, 쓰기가 다시 성공하면 초기화)."""
    if not is_protected_error(exc):
        return
    logger.error("sheet={} 시트 보호 범위에 막혀 쓰기 실패 — 서비스계정 편집 권한 확인(열 V~Z, O). "
                 "이번 묶음은 버리고 다음 바퀴에 다시 씀: {}", label, str(exc)[:160])
    if label not in _protect_alerted:
        _protect_alerted.add(label)
        notifier.error(PROTECTED_ALERT, plain=True)


AI_FILL = {"red": 0x42 / 255, "green": 0x85 / 255, "blue": 0xF4 / 255}   # #4285f4 — 작성자 'AI' 칸 배경
CLEAR_AI = object()   # SheetWriter.clear_ai: 사람이 넣은 작성자 'AI'를 빈칸 + 원래 배경으로
PAINT = object()   # SheetWriter.paint: 값은 그대로, 배경만 칠하는 항목 (첫 바퀴 기존 'AI' 칸)


def author_blank_fill(rownum: int, shipped: bool) -> dict:
    """작성자 빈칸의 원래 배경 — apps_script/임가공.gs 와 같은 색: 짝수 줄 #f3f3f3, 홀수 줄 #d9d9d9, 출고완료 줄 #666666."""
    v = (0x66 if shipped else 0xF3 if rownum % 2 == 0 else 0xD9) / 255
    return {"red": v, "green": v, "blue": v}


def cell_value(value) -> dict:
    """values API RAW 쓰기와 같은 뜻의 updateCells userEnteredValue (글자는 해석 없이 글자 그대로, 빈 값은 지움)."""
    if value is None or value == "":
        return {}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, (int, float, Decimal)):
        return {"numberValue": float(value) if isinstance(value, Decimal) else value}
    return {"stringValue": str(value)}


def has_fill(fmt: dict | None) -> bool:
    """userEnteredFormat에 배경색이 있나 (흰색·없음 = 없음). 검정은 JSON에서 {}로 오므로 '있음'."""
    if not fmt:
        return False
    style = (fmt.get("backgroundColorStyle") or {})
    color = style.get("rgbColor") if "rgbColor" in style else fmt.get("backgroundColor")
    if color is None:
        return bool(style.get("themeColor"))
    return not all(color.get(k, 0) == 1 for k in ("red", "green", "blue"))


class SheetWriter:
    """시트 쓰기 모음 — 행 번호가 아니라 row_id로 묶어 두었다가, 쓰기 직전 시트를 다시 읽어
    현재 행 번호로 옮겨 쓴다.

    읽기(get_all_values)와 batch_update 사이(watcher → pricer 포함 수 초)에 사람이 위쪽 행을
    지우거나 끼워 넣으면, 읽을 때의 행 번호로 쓰는 값(상태·단가·산출근거·row_id)이 엉뚱한 행에
    떨어진다. 그래서:
    - row_id가 있는 행: 다시 읽은 시트에서 그 row_id가 있는 행으로 옮겨 씀. 없어졌으면(삭제) 버림.
    - row_id가 아직 없는/새로 부여하는 행: 같은 행 번호의 내용이 읽을 때와 똑같을 때만 씀.
    - expect_fp(hash_columns 지문)를 주면 다시 읽은 행의 지문이 같을 때만 씀
      (읽은 뒤 내용이 바뀌었으면 낡은 판단을 쓰지 않음 — 다음 바퀴가 다시 판단).
    - 같은 칸을 여러 번 add하면 마지막 값만 씀 — watcher·pricer가 한 writer를 같이 쓰면(agent.py run)
      watcher의 중간 상태('확정')는 pricer의 최종 상태(견적완료(사람확인) 등)에 덮여 시트에 안 써짐.
    - 작성자 칸에 ai_value('AI')를 쓰면 그 칸 배경을 #4285f4로 같이 칠함 (Apps Script onEdit는 API 쓰기에 안 돌아서).
      그런 칸이 있는 묶음은 values API 대신 spreadsheets.batchUpdate(updateCells) 한 번으로 값+배경을 함께 씀 —
      호출 수는 그대로 1회. 색을 되돌리는 쓰기는 clear_ai(사람이 넣은 'AI' 지우기)뿐 (사람 이름 칸 안 건드림).
      쓰기 직전 다시 읽은 줄의 출고완료가 TRUE면 'AI' 값만 쓰고 배경은 안 칠함 (스크립트가 A~I를 회색으로 칠한 줄).
    """

    def __init__(self, cols: dict, data_start_row: int, hash_columns: list[str], label: str = "",
                 check: dict | None = None, ai_value: str | None = "AI"):
        self.cols = cols
        self.ai_value = ai_value   # 작성자 칸에 이 값을 쓰면 배경 칠함 (None = 칠하지 않음)
        self.check = check   # 시트 설정 (header_check 등) — 주면 쓰기 직전 열 밀림(column_shift)이면 아무것도 안 씀
        self.data_start_row = data_start_row
        self.hash_columns = hash_columns
        self.label = label
        self.quote = False  # 임가공 '견적' 탭 writer → 확인 필요 문자 없음 (notifier.status_written check=False)
        self.width = max(cols.values())
        # (anchor_id, rownum, snapshot_row, col_name, value, expect_fp)
        self.items: list[tuple] = []
        self.new_ids: set[str] = set()  # 이번 바퀴에 새로 부여해 아직 시트에 없는 row_id
        self.unwritten_ids: set[str] = set()  # flush 뒤: 새로 부여했는데 시트에 못 쓴 row_id (실패·보류)

    def __len__(self) -> int:
        return len(self.items)

    def _pad(self, row: list[str]) -> list[str]:
        return list(row) + [""] * (self.width - len(row))

    def fp(self, row: list[str]) -> str:
        row = self._pad(row)
        return fingerprint([row[self.cols[c] - 1].strip() for c in self.hash_columns])

    def add(self, rownum: int, name: str, value, row: list[str], row_id: str | None = None,
            expect_fp: str | None = None) -> None:
        self.items.append((row_id, rownum, self._pad(row), name, value, expect_fp))

    def paint(self, rownum: int, row: list[str], row_id: str | None = None, expect_fp: str | None = None) -> None:
        """작성자 칸 배경만 칠함 (값은 안 씀) — 쓰기 직전 다시 읽은 그 칸이 여전히 ai_value일 때만."""
        if "author" in self.cols and self.ai_value:
            self.items.append((row_id, rownum, self._pad(row), "author", PAINT, expect_fp))

    def clear_ai(self, rownum: int, row: list[str], row_id: str | None = None) -> None:
        """사람이 넣은 작성자 'AI' → 빈칸 + 배경 원래대로. 쓰기 직전 다시 읽은 그 칸이 여전히 ai_value이고
        명세표번호가 비어 있을 때만 (그사이 사람 이름으로 바꿨으면 그대로 둠)."""
        self.items.append((row_id, rownum, self._pad(row), "author", CLEAR_AI, None))

    def shipped(self, row: list[str]) -> bool:
        """그 줄의 출고완료 칸이 TRUE인가 (shipped 열 없는 탭은 늘 False)."""
        return "shipped" in self.cols and self._pad(row)[self.cols["shipped"] - 1].strip().upper() == "TRUE"

    def mark_new_id(self, row_id: str) -> None:
        self.new_ids.add(row_id)

    def resolve(self, fresh: list[list[str]]) -> tuple[list[dict], int]:
        """다시 읽은 값으로 각 쓰기의 현재 행 번호를 찾음 → (batch_update 목록, 버린 건수)."""
        id_col = self.cols["row_id"] - 1
        where: dict[str, int] = {}
        for idx in range(self.data_start_row - 1, len(fresh)):
            rid = (fresh[idx][id_col] if id_col < len(fresh[idx]) else "").strip()
            if ROW_ID_RE.match(rid) and rid not in where:  # 중복이면 위쪽이 주인 (ensure_row_id와 같은 규칙)
                where[rid] = idx + 1
        updates: dict[tuple[int, str], dict] = {}  # (행, 열) → 쓰기. 같은 칸을 여러 번 add하면 마지막 값만
        self.landed_status: dict[int, tuple[str, str, list[str]]] = {}  # 행 → (row_id, 상태, 읽을 때 행) — 알림용
        dropped = 0
        self.landed_ids: set[str] = set()   # 이번 쓰기에 들어간 새 row_id
        paint_only: set[int] = set()   # PAINT 항목이 떨어진 행
        self.unpaint_rows: dict[int, dict] = {}   # CLEAR_AI가 떨어진 행 → 되돌릴 배경
        for row_id, rownum, snap_row, name, value, expect_fp in self.items:
            if row_id and row_id not in self.new_ids:
                target = where.get(row_id)
            else:  # 시트에 아직 row_id가 없는 행 → 같은 자리에 같은 내용이 있을 때만
                same = rownum <= len(fresh) and self._pad(fresh[rownum - 1])[:self.width] == snap_row[:self.width]
                target = rownum if same else None
            if target is not None and expect_fp is not None and self.fp(fresh[target - 1]) != expect_fp:
                target = None
            if target is None:
                dropped += 1
                logger.info("sheet={} row={} id={} {} 쓰기 보류 — 읽은 뒤 행이 삭제·이동·수정됨 (다음 바퀴에 재판정)",
                            self.label, rownum, row_id or "-", name)
                continue
            if target != rownum:
                logger.info("sheet={} id={} 행 이동 {}→{} ({} 쓰기를 새 위치로)",
                            self.label, row_id, rownum, target, name)
            if value is PAINT:   # 지금 그 칸이 여전히 AI이고 출고완료가 아닐 때만 (사람이 이름으로 바꿨으면 안 칠함)
                if (self._pad(fresh[target - 1])[self.cols[name] - 1].strip() == self.ai_value
                        and not self.shipped(fresh[target - 1])):
                    paint_only.add(target)
                continue
            if value is CLEAR_AI:
                now = self._pad(fresh[target - 1])
                if now[self.cols[name] - 1].strip() != self.ai_value or (
                        "statement_no" in self.cols and now[self.cols["statement_no"] - 1].strip()):
                    continue
                value = ""
                self.unpaint_rows[target] = author_blank_fill(target, self.shipped(now))
            if callable(value):   # 지금 칸 글 → 새 글 (봉투 표시처럼 다시 읽은 값에 덧붙이는 쓰기). None·같은 글이면 안 씀
                cur = self._pad(fresh[target - 1])[self.cols[name] - 1]
                value = value(cur)
                if value is None or value == cur:
                    continue
            if name == "status" and (target, name) in updates:
                # 같은 바퀴 앞선 쓰기(감시기·pricer — 사람 확인·수정 처리)가 이김: 견적완료 계열을 뒤에서 견적확인필요로 못 내림
                prev = split_status(str(updates[(target, name)]["values"][0][0]))[0]
                if prev in QUOTED_STATES and split_status(str(value))[0] == ST_CHECK:
                    logger.warning("sheet={} row={} id={} 상태 {} → {} 쓰기 무시 (같은 바퀴 앞선 {} 유지)",
                                   self.label, target, row_id or "-", prev, value, prev)
                    dropped += 1
                    continue
            updates.pop((target, name), None)
            updates[(target, name)] = {"range": rowcol_to_a1(target, self.cols[name]), "values": [[value]]}
            if name == "status" and row_id:
                self.landed_status[target] = (row_id, str(value), snap_row)
            if name == "row_id":
                self.landed_ids.add(str(value))
        # 배경 칠할 작성자 칸: 이번에 ai_value를 쓰는 칸 + 칠하기만 할 칸 (같은 칸에 다른 값을 쓰면 안 칠함)
        # 다시 읽은 줄의 출고완료가 TRUE면 값만 쓰고 안 칠함 (스크립트가 칠한 회색을 파랗게 덮지 않음)
        self.paint_rows: list[int] = []
        if self.ai_value and "author" in self.cols:
            for (target, name), u in updates.items():
                if (name == "author" and u["values"][0][0] == self.ai_value
                        and not self.shipped(fresh[target - 1])):
                    self.paint_rows.append(target)
            self.paint_rows += [t for t in sorted(paint_only)
                                if (t, "author") not in updates and t not in self.paint_rows]
        self.cell_writes = [(t, n, u["values"][0][0]) for (t, n), u in updates.items()]
        self.unpaint_rows = {t: c for t, c in self.unpaint_rows.items() if updates[(t, "author")]["values"] == [[""]]}
        return list(updates.values()), dropped

    def paint_body(self, sheet_id: int) -> dict:
        """resolve 결과(값 쓰기 + 칠할 작성자 칸) → spreadsheets.batchUpdate 본문 하나."""
        paint = set(self.paint_rows)
        author_col = self.cols.get("author")
        reqs = []

        def update_cells(row: int, col: int, cell: dict, fields: str) -> dict:
            return {"updateCells": {"rows": [{"values": [cell]}], "fields": fields,
                                    "start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": col - 1}}}

        for target, name, value in self.cell_writes:
            col = self.cols[name]
            if name == "author" and target in paint:
                reqs.append(update_cells(target, col, {"userEnteredValue": cell_value(value),
                                                       "userEnteredFormat": {"backgroundColor": AI_FILL}},
                                         "userEnteredValue,userEnteredFormat.backgroundColor"))
                paint.discard(target)
            elif name == "author" and target in self.unpaint_rows:
                reqs.append(update_cells(target, col, {"userEnteredValue": cell_value(value), "userEnteredFormat": {
                    "backgroundColor": self.unpaint_rows[target]}}, "userEnteredValue,userEnteredFormat.backgroundColor"))
            else:
                reqs.append(update_cells(target, col, {"userEnteredValue": cell_value(value)}, "userEnteredValue"))
        for target in sorted(paint):   # 값은 그대로, 배경만
            reqs.append(update_cells(target, author_col, {"userEnteredFormat": {"backgroundColor": AI_FILL}},
                                     "userEnteredFormat.backgroundColor"))
        return {"requests": reqs}

    def flush(self, ws, dry_run: bool = False) -> int:
        """쓰기 직전 다시 읽고 row_id 기준으로 옮겨 batch_update. 실제 쓴 건수 반환."""
        self.last_updates = []
        if not self.items or dry_run:
            return 0
        self.unwritten_ids = set(self.new_ids)   # 다시 읽기·쓰기가 실패하면 전부 못 쓴 것
        fresh = ws.get_all_values()
        bad = column_shift(fresh, self.check) if self.check else []
        if bad:   # 열 밀림 — 엉뚱한 칸에 쓰지 않음 (watcher가 바퀴마다 ERROR·문자)
            logger.error("sheet={} 쓰기 {}건 안 함 — 열 밀림 감지: {}", self.label or getattr(ws, "title", ""),
                         len(self.items), "; ".join(bad))
            return 0
        updates, _ = self.resolve(fresh)
        self.last_updates = updates   # 실제 쓴 셀 [{range, values}] — 보고용 (gyeongri 업로드 기록)
        if updates or self.paint_rows:
            # 잠금·트랜잭션 없음: 실패하면 예외만 위로 (호출한 쪽이 이 묶음을 버리고 다음 바퀴에 다시 판단·쓰기)
            label = self.label or getattr(ws, "title", "")
            try:
                if self.paint_rows or self.unpaint_rows:   # 작성자 칸 배경까지 → 값+배경을 batchUpdate 한 번으로
                    ws.spreadsheet.batch_update(self.paint_body(ws.id))
                else:
                    ws.batch_update(updates, value_input_option="RAW")
            except Exception as e:
                self.last_updates = []
                sheet_write_failed(label, e)
                raise
            _protect_alerted.discard(label)
            self.unwritten_ids = self.new_ids - self.landed_ids
            # 상태 칸을 쓴 직후 → 문자 알림 (확인 필요 상태면 10분 묶음 큐, 일일 요약용 기록)
            for row_id, status, snap_row in self.landed_status.values():
                notifier.status_written(row_id, status, *notifier.row_label(snap_row, self.cols),
                                        check=not self.quote)
        else:
            self.unwritten_ids = set(self.new_ids)   # 전부 보류됨
        return len(updates) + sum(1 for t in self.paint_rows if t not in self.written_ai_rows())

    def written_ai_rows(self) -> set[int]:
        return {t for t, n, _ in self.cell_writes if n == "author"}


def load_client_master(con: sqlite3.Connection, extra_names=(), aliases: dict[str, str] | None = None,
                       today: date | None = None, rules: dict | None = None) -> ClientMaster:
    """DB clients(경리나라 import) + skip_clients(월말일괄 — 마스터에 없을 수 있음) + 별칭표."""
    try:
        have = {r[1] for r in con.execute("PRAGMA table_info(clients)")}
        ceo = "ceo_name" if "ceo_name" in have else "NULL"  # 거래처 목록 import 전 DB
        rows = con.execute("SELECT name, COALESCE(reg_no, ''), COALESCE(n_statements, 0), last_date, "
                           f"{ceo} FROM clients").fetchall() if have else []
    except sqlite3.OperationalError:  # import 전이라 테이블 없음
        rows = []
    rules = rules or {}
    yaml_aliases = aliases or rules.get("aliases") or {}
    return ClientMaster(list(rows) + [(n, "", -1, None, None) for n in extra_names],
                        {**auto_aliases(con, rows), **yaml_aliases},
                        today, rules.get("homonyms"), rules.get("manual"), rules.get("normalize"))


def auto_aliases(con: sqlite3.Connection, rows) -> dict[str, str]:
    """경리나라에서 이름이 바뀐 거래처의 옛 이름 → 사업자번호 (client_name_aliases, gyeongri sync가 씀).
    yaml 별칭이 우선. 옛 이름이 지금 clients 의 어떤 이름과 같은 키면(다른 곳이 그 이름을 씀) 넣지 않음.
    사업자번호가 clients 에 없으면 넣지 않음 (yaml 별칭 경고 대상 아님)."""
    try:
        found = con.execute("SELECT alias, reg_no FROM client_name_aliases").fetchall()
    except sqlite3.OperationalError:  # 마이그레이션 전 DB
        return {}
    names = {compact_name(r[0] or "")[0] for r in rows}
    regs = {r[1] for r in rows if r[1]}
    return {a: reg for a, reg in found if reg in regs and compact_name(a)[0] not in names}


# Google Sheets API 할당량: 읽기·쓰기 각각 프로젝트당 300회/분, 사용자당 60회/분.
# 서비스 계정 하나로 도는 에이전트는 '사용자' 하나 → 실제 한도는 60회/분 (넘으면 HTTP 429).
SHEETS_LIMIT_PER_MIN = 60
SHEETS_TIMEOUT = 30   # 초 — gspread HTTP 요청 하나 (기본 None = 무한 대기: 끊긴 연결에서 바퀴가 영영 멈춤)


def sheets_client(credentials_file: str, timeout: float = SHEETS_TIMEOUT):
    """서비스 계정 gspread 클라이언트 — 읽기·쓰기 요청과 토큰 갱신 모두 timeout초 상한.
    넘으면 requests 예외 → 그 시트는 이번 바퀴 건너뜀 (읽기 연속 READ_FAIL_ALERT번이면 오류 문자)."""
    gc = gspread.service_account(filename=credentials_file)
    gc.set_timeout(timeout)
    session = getattr(gc.http_client, "session", None)
    if session is not None and hasattr(session, "_refresh_timeout"):
        session._refresh_timeout = timeout   # google-auth 토큰 갱신 (기본 120초)
    return gc


class ApiMeter:
    """gspread HTTP 요청 수 세기 (GET=읽기, 그 밖=쓰기). report()는 60초마다 지난 1분 호출 수를 로그로."""

    def __init__(self, window: float = 60.0, clock=time.monotonic):
        self.window = window
        self.clock = clock
        self.calls: list[tuple[float, str]] = []
        self.last_report: float | None = None

    def install(self, gc) -> None:
        http = getattr(gc, "http_client", None)
        if http is None or getattr(http, "_metered", False):
            return
        orig = http.request

        def request(method, *a, **kw):
            self.record("read" if str(method).upper() == "GET" else "write")
            return orig(method, *a, **kw)

        http.request = request
        http._metered = True

    def record(self, kind: str) -> None:
        self.calls.append((self.clock(), kind))

    def per_min(self) -> Counter:
        cut = self.clock() - self.window
        self.calls = [c for c in self.calls if c[0] > cut]
        return Counter(k for _, k in self.calls)

    def report(self, force: bool = False) -> Counter | None:
        now = self.clock()
        if self.last_report is None:
            self.last_report = now  # 첫 1분이 다 찬 뒤부터
            if not force:
                return None
        if not force and now - self.last_report < self.window:
            return None
        self.last_report = now
        c = self.per_min()
        worst = max(c["read"], c["write"])
        level = "WARNING" if worst >= SHEETS_LIMIT_PER_MIN * 0.8 else "INFO"
        logger.log(level, "sheets API 지난 1분 호출 읽기={} 쓰기={} (한도 사용자당 각 {}/분)", c["read"], c["write"],
                   SHEETS_LIMIT_PER_MIN)
        return c


class Watcher:
    def __init__(self, cfg: dict, dry_run: bool = False):
        self.cfg = cfg
        self.common = cfg["common"]
        self.dry_run = dry_run
        self.gc = sheets_client(self.common["credentials_file"])
        self.api = ApiMeter()
        self.api.install(self.gc)
        # True면 process_sheet가 시트 쓰기를 미뤄 두고(snapshots[key]['writer']) pricer가 같은 writer에 더한 뒤
        # flush_writes()로 한 번에 씀 → 중간 상태가 시트에 안 남고, 시트당 다시 읽기도 한 번 줄어듦
        self.defer_flush = False
        Path(settings.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(settings.DB_PATH)
        import schema
        schema.migrate(self.con)   # 시작 때 한 번 (agent.main 에서 이미 했으면 즉시 반환)
        # 시트별 마지막 바퀴 결과 (pricer 등 후속 단계가 사용)
        self.snapshots: dict[str, dict] = {}
        self.alias_path: Path | None = ALIASES_YAML  # 매 바퀴 다시 읽음 (고치면 재시작 없이 반영)
        self.post_quote = post_quote_states(self.common["status_values"])
        self._log_state: dict[tuple, tuple | None] = {}
        self._first_done: set[str] = set()  # 재시작 첫 바퀴(보호 모드)를 마친 시트

    def _log_on_change(self, ident: tuple, level: str | None, msg: str = "", *args) -> None:
        """같은 판정이면 매 바퀴 반복하지 않음 — ident(시트·묶음·종류)의 판정 문구가 바뀔 때만 로그.
        level=None이면 '해당 없음'으로 기억만 (다시 생기면 다시 찍힘)."""
        state = self.__dict__.setdefault("_log_state", {})
        sig = (level, msg.format(*args)) if level else None
        if state.get(ident) == sig:
            return
        state[ident] = sig
        if level:
            logger.log(level, msg, *args)

    # ------------------------------------------------------------------
    def run_once(self) -> None:
        for key, scfg in self.cfg["sheets"].items():
            try:
                self.process_sheet(key, scfg)
            except RestartGuardError:
                # 이번 바퀴 것은 아무것도 남기지 않음: DB 되돌림, 모든 시트의 쓰기 버림 → 위로 올려 중단
                self.con.rollback()
                for snap in self.snapshots.values():
                    snap.pop("writer", None)
                raise
            except Exception as e:
                logger.exception("sheet={} 처리 실패", key)
                self.read_failed(key, scfg, e)
            else:
                self.__dict__.setdefault("_fails", {})[key] = 0
        if self.dry_run:
            self.con.rollback()
        else:
            self.con.commit()

    def read_failed(self, key: str, scfg: dict, exc: Exception) -> None:
        """시트 처리(읽기) 연속 실패 수 — READ_FAIL_ALERT번째에 ERROR + 오류 문자 한 번 (성공하면 0으로)."""
        fails = self.__dict__.setdefault("_fails", {})
        fails[key] = fails.get(key, 0) + 1
        if fails[key] == READ_FAIL_ALERT:
            label = scfg.get("label") or SHEET_LABELS.get(key, key)
            msg = f"시트 읽기 {READ_FAIL_ALERT}회 연속 실패: {type(exc).__name__}: {str(exc)[:80]}"
            logger.error("sheet={} {}", label, msg)
            notifier.error(f"[{label}] {msg}")

    def loop(self, once: bool = False) -> None:
        interval = int(self.common.get("poll_interval_sec", 30))
        while True:
            started = time.monotonic()
            self.run_once()
            if once:
                return
            time.sleep(max(0.0, interval - (time.monotonic() - started)))

    # ------------------------------------------------------------------
    def process_sheet(self, key: str, scfg: dict) -> None:
        """시트 한 바퀴: (임가공이면) '견적' 탭을 먼저 견적 전용으로, 그다음 감시 월 탭.
        견적 탭을 먼저 도는 이유: 견적 행을 행ID째 당월 탭에 복사하면 당월 쪽 복사본이 새 행ID를 받고
        (견적 탭 원본이 DB 기록·견적을 그대로 가짐) 당월 행은 새 행으로 견적 — 즉시 학습된 견적 단가가 동일품으로 나옴."""
        label = scfg.get("label") or SHEET_LABELS.get(key, key)
        books = self.__dict__.setdefault("_books", {})
        sh = books.get(key)
        if sh is None:  # open_by_key = 메타데이터 읽기 1회 → 한 번만 열고, 탭 목록은 매 바퀴 worksheets()로 새로
            sh = books[key] = self.gc.open_by_key(scfg["spreadsheet_id"])
        try:
            tabs = sh.worksheets()
        except Exception:
            books.pop(key, None)
            raise
        self.__dict__.setdefault("_tabs", {})[key] = tabs   # 월말 결산(month_end) Q1 확인용 — 탭 목록 다시 안 읽음
        today = getattr(self, "today_fn", date.today)()
        quote_ids: set[str] = set()
        qname = str(scfg.get("quote_tab") or "").strip()   # 비우면(기본) 견적 탭 기능 꺼짐 — 경고·문자 없음
        if scfg.get("kind") == "job" and qname:
            qtabs = [ws for ws in tabs if ws.title.strip() == qname]
            if len(qtabs) > 1:
                self._log_on_change((key, "quote_tab"), "ERROR", "sheet={} '{}' 탭이 {}개 → 견적 탭 처리 안 함 "
                                    "(하나만 남기세요)", label, qname, len(qtabs))
                self.notify((key, "quote_tab"), f"[{label}] '{qname}' 탭이 {len(qtabs)}개 → 견적 탭 처리 안 함",
                            error=True)
            elif qtabs:
                self._log_on_change((key, "quote_tab"), "INFO", "sheet={} 견적 탭 '{}' 감시 (견적만)", label, qname)
                self.notify((key, "quote_tab"), None)
                quote_ids = self.process_tab(key, scfg, qtabs[0], label, today, quote=True)
            else:
                self._log_on_change((key, "quote_tab"), None)
        pick = pick_active_tab(tabs, self.common["month_tab_pattern"], scfg.get("ignore_tabs") or [], today)
        if pick.error:
            self._log_on_change((key, "tab"), "ERROR", "sheet={} {}", label, pick.error)
            self.notify((key, "tab"), f"[{label}] {pick.error}", error=True)
            return
        if pick.ws is None:
            msg = f"활성 월 탭 없음 ('{CURRENT_TAB}' 또는 'N월') → 이 시트 처리 중단"
            self._log_on_change((key, "tab"), "ERROR", "sheet={} {}", label, msg)
            self.notify((key, "tab"), f"[{label}] {msg}", error=True)
            return
        ws = pick.ws
        if pick.warning:
            self._log_on_change((key, "tab"), "WARNING", "sheet={} {}", label, pick.warning)
            self.notify((key, "tab"), f"[{label}] {pick.warning}")
        else:
            self._log_on_change((key, "tab"), "INFO", "sheet={} 감시 탭 '{}'", label, ws.title)
            self.notify((key, "tab"), None)
        self.process_tab(key, scfg, ws, label, today, reserved_ids=quote_ids)

    @staticmethod
    def cleanup_marks(writer: "SheetWriter", values: list[list[str]], scfg: dict, label: str) -> tuple[int, int]:
        """시작 첫 바퀴 1회: 산출근거·상태 칸에 같은 에이전트 표시가 쌓인 줄(옛 버그 — 묶음 표시 누적 등)을
        하나씩만 남기게 정리. 사람 글은 그대로. → (산출근거 줄 수, 상태 줄 수)."""
        cols = scfg["columns"]
        width = max(cols.values())
        n_basis = n_status = 0
        for idx in range(scfg["data_start_row"] - 1, len(values)):
            row = list(values[idx]) + [""] * (width - len(values[idx]))
            rid = row[cols["row_id"] - 1].strip() if "row_id" in cols else ""
            rid = rid if ROW_ID_RE.match(rid) else None
            fp = fingerprint([row[cols[c] - 1].strip() for c in scfg["hash_columns"]])
            for name in ("basis", "status"):
                if name not in cols:
                    continue
                cur = row[cols[name] - 1].strip()
                new = dedupe_marks(cur)
                if new != cur:
                    writer.add(idx + 1, name, new, row, row_id=rid, expect_fp=fp)
                    if name == "basis":
                        n_basis += 1
                    else:
                        n_status += 1
        if n_basis or n_status:
            logger.warning("sheet={} 시작 정리: 중복 표시 제거 산출근거 {}줄, 상태 {}줄", label, n_basis, n_status)
        else:
            logger.info("sheet={} 시작 정리: 중복 표시 없음", label)
        return n_basis, n_status

    @staticmethod
    def paint_existing_ai(writer: "SheetWriter", ws, values: list[list[str]], scfg: dict, label: str) -> int:
        """시작 첫 바퀴 1회: 작성자 칸이 이미 'AI'인데 배경이 없는 줄 → 같은 writer에 배경 칠하기만 더함
        (출고완료 TRUE 줄 제외 — 스크립트가 A~I를 회색으로 칠한 줄. 쓰기 직전에도 다시 확인). 해당 줄이 있을 때만 서식 읽기 1회. → 칠할 줄 수."""
        cols = scfg["columns"]
        ai = writer.ai_value
        if "author" not in cols or not ai:
            return 0
        width = max(cols.values())
        cands: dict[int, list[str]] = {}
        for idx in range(scfg["data_start_row"] - 1, len(values)):
            row = list(values[idx]) + [""] * (width - len(values[idx]))
            if row[cols["author"] - 1].strip() != ai:
                continue
            if "shipped" in cols and row[cols["shipped"] - 1].strip().upper() == "TRUE":
                continue
            cands[idx + 1] = row
        if not cands:
            return 0
        lo, hi = min(cands), max(cands)
        col = col_letter(cols["author"])
        title = str(ws.title).replace("'", "''")
        try:
            meta = ws.spreadsheet.fetch_sheet_metadata(params={
                "ranges": f"'{title}'!{col}{lo}:{col}{hi}",
                "fields": "sheets(data(startRow,rowData(values(userEnteredFormat(backgroundColor,backgroundColorStyle)))))"})
            data = (meta.get("sheets") or [{}])[0].get("data") or [{}]
        except Exception as e:   # 서식을 못 읽으면 이번엔 안 칠함 (값 쓰기와 상관없음)
            logger.warning("sheet={} 작성자 AI 칸 배경 확인 실패 — 기존 칸은 안 칠함: {}", label, str(e)[:160])
            return 0
        rows_fmt = data[0].get("rowData") or []
        start = data[0].get("startRow", lo - 1) + 1
        n = 0
        for rownum, row in sorted(cands.items()):
            i = rownum - start
            vals = (rows_fmt[i].get("values") or [{}]) if 0 <= i < len(rows_fmt) else [{}]
            if has_fill(vals[0].get("userEnteredFormat")):
                continue
            rid = row[cols["row_id"] - 1].strip() if "row_id" in cols else ""
            fp = fingerprint([row[cols[c] - 1].strip() for c in scfg["hash_columns"]])
            writer.paint(rownum, row, rid if ROW_ID_RE.match(rid) else None, expect_fp=fp)
            n += 1
        logger.info("sheet={} 시작 정리: 작성자 AI 칸 배경 칠함 {}줄 (이미 색 있음 {}줄)", label, n, len(cands) - n)
        return n

    def process_tab(self, key: str, scfg: dict, ws, label: str, today: date, quote: bool = False,
                    reserved_ids: set[str] = frozenset()) -> set[str]:
        """탭 하나 처리 → 이 탭의 행ID 집합. quote=True면 '견적' 탭 (견적만):
        스냅샷 키 '<시트>#견적'(pricer는 견적·즉시 학습, 발행기는 안 봄), 확정 대기 common.quote_tab_settle_sec(기본 15초),
        작업시작·작업완료·출고완료 칸 무시(기존건·발행 후보 없음), 월초 점검 없음. 행 날짜(없으면 처음 본 날)가
        QUOTE_FREEZE_DAYS(30일) 지난 행은 산출근거 앞에 '[견적만]'을 붙이고 더는 건드리지 않음.
        reserved_ids: 다른 탭(견적 탭)이 쓰는 행ID — 이 탭에 같은 ID가 있으면(복사) 새 ID 부여."""
        cols = scfg["columns"]
        snap_key = key + QUOTE_SUFFIX if quote else key
        if quote:
            label = f"{label}/{ws.title.strip()}"
        values = ws.get_all_values()
        bad = column_shift(values, scfg, known_states(self.common.get("status_values") or []))
        if bad:
            # 열이 밀림(시트 열을 옮겼는데 sheets.yaml을 안 고침 — 내용으로 판정) → 이 탭은 읽기·쓰기 전부 중단.
            # 지난 바퀴 스냅샷도 버림 (pricer·issuer가 옛 열 번호로 쓰지 않게)
            self.snapshots.pop(snap_key, None)
            msg = f"'{ws.title}' 탭 열 밀림 감지 → 이 탭 처리 중단 (sheets.yaml 열 번호 확인): " + "; ".join(bad)
            self._log_on_change((snap_key, "header"), "ERROR", "sheet={} {}", label, msg)
            self.notify((snap_key, "header"), f"[{label}] 열 밀림 감지 '{ws.title}' 탭 처리 중단: " + "; ".join(bad[:3]),
                        error=True)
            return set()
        self._log_on_change((snap_key, "header"), None)
        self.notify((snap_key, "header"), None)
        # 머리글 글자만 바뀜·체크박스/날짜 칸 모양 이상 → WARNING 1회 (내용이 같을 때 반복 없음) + 일일 요약 한 줄, 처리 계속
        changes = [c for c in header_changes(values, scfg) if c[0] != "?"]
        hints = header_problems(values, scfg) + column_hints(values, scfg, today)
        if hints:
            self._log_on_change((snap_key, "header_warn"), "WARNING", "sheet={} '{}' 탭 열 확인 (처리는 계속): {}",
                                label, ws.title, "; ".join(hints))
        else:
            self._log_on_change((snap_key, "header_warn"), None)
        if changes:
            notifier.summary_note("머리글 변경됨: " + ", ".join(f"{letter}열 '{got}'" for letter, _, _, got in changes))
        # 재시작 첫 바퀴(보호 모드): 지문이 DB와 같은 행은 상태·쓰기 없음 (RESTART_GUARD 설명)
        first = snap_key not in self.__dict__.setdefault("_first_done", set())
        gid = None if getattr(ws, "id", None) is None else str(ws.id)  # 탭 정체성 (이름이 같아도 다른 탭 구분)
        if not quote:
            self.month_start_check(key, label, ws.title, values, scfg, today)
        width = max(cols.values())
        # Y열 '명세표 품목' (임가공): 열 수 < 25인 탭은 Y 기능 전체를 건너뜀 (지금 방식으로 발행) — 로그 1줄 (바뀔 때만)
        item_col = item_text_available(ws, values, scfg)
        if scfg.get("kind") == "job" and "item_text" in cols:
            self._log_on_change((snap_key, "item_col"), None if item_col else "INFO",
                                "sheet={} '{}' 탭에 Y열(명세표 품목) 없음 (열 {}개) → 명세표 품목 기능 건너뜀, 지금 방식으로 발행",
                                label, ws.title, getattr(ws, "col_count", "?"))
        master = load_client_master(self.con, self.common.get("skip_clients") or [],
                                    rules=load_client_rules(getattr(self, "alias_path", None)))
        item_hash_cols = [c for c in scfg["hash_columns"] if c != "client"]
        item_cols = scfg.get("item_columns") or []
        # 견적완료 이후 변경 규칙은 임가공(job)만 — 파이프는 예전처럼 지문이 바뀌면 재견적
        watch_fields = [f for f in WATCH_FIELDS if f in cols] if scfg.get("kind") == "job" else []
        # 칸별 지난 값(rows.watch_vals) — 임가공은 D·E·F·H·Q, 호닝파이프는 품목 칸 (발행 후 변경 설명용)
        diff_fields = watch_fields or [c for c in item_hash_cols if c in cols]
        price_fields = [f for f in PRICE_FIELDS if f in watch_fields] if watch_fields else diff_fields
        trig_name = scfg.get("issue_trigger") or "work_end"  # 발행 트리거 칸 (임가공 inspection, 파이프 work_end)
        trig_label = TRIGGER_LABELS.get(trig_name, trig_name)
        legacy_cols = scfg.get("legacy_columns") or [trig_name, "work_end", "shipped"]
        pq_rules = dict(CHIDAE_DEFAULTS)
        if watch_fields:  # pricing 절은 매 바퀴 다시 읽음 (고치면 재시작 없이 반영 — pricer_job과 같음)
            try:
                pricing = load_config().get("pricing") or {}
            except Exception:
                pricing = self.cfg.get("pricing") or {}
            pq_rules.update({k: v for k, v in pricing.items() if k in CHIDAE_DEFAULTS})
        settle = timedelta(seconds=settle_seconds(self.common, quote))
        # 레이덱스 본인 거래처 키 (raydex_filter.enabled일 때만) — 표기 변환표까지 거친 비교 키
        rx = (self.cfg.get("raydex_filter") or {}) if isinstance(getattr(self, "cfg", None), dict) else {}
        rx_key = master.norm.key(str(rx.get("client") or ""))[0] if rx.get("enabled") else ""
        ai = self.common["author_ai_value"]
        skip_clients = SkipClients(self.common.get("skip_clients") or [], pipe=scfg.get("kind") == "pipe")
        now = datetime.now()
        # 발행 파일에 담긴 묶음: block_id → (파일명, removed_at, issued_at) — 산출근거 '[→ 파일]' 표시·발행후수정-확인 판정
        filed_map, human_map = {}, {}
        # 파일 묶음의 줄 구성은 파일에 담긴 row_id 집합뿐 (행 번호·시트 자리로 정하지 않음 — 2026-12-01 태영ENG)
        file_rows: dict[str, frozenset] = {}   # 파일 묶음 id → 담긴 row_id들
        file_home: dict[str, str] = {}         # row_id → 그 줄이 담긴 파일 묶음 id
        issued_y: dict[str, str] = {}          # row_id → 발행에 쓴 Y열 글 (발행 뒤 Y 변경 감지)
        for bid, fn, rm, hf, ha, iss, rids, ytexts in self.con.execute(
                "SELECT block_id, file_name, removed_at, human_flag_at, human_ack_at, issued_at, row_ids, item_texts"
                " FROM issue_file_blocks WHERE sheet=?", (key,)):
            try:
                issued_y.update({str(k): str(v) for k, v in (json.loads(ytexts) if ytexts else {}).items()})
            except (ValueError, TypeError, AttributeError):
                pass
            filed_map[bid] = (fn, rm, iss)
            human_map[bid] = (hf, ha)  # 사람처리-명세표중복확인 표시한 때 / 사람이 확인(상태 칸 비움)한 때
            try:
                ids = frozenset(str(r) for r in json.loads(rids or "[]"))
            except (ValueError, TypeError):
                ids = frozenset()
            if ids:   # 예전 기록(row_ids 없음)은 모름 → 그 묶음만 예전처럼 시트 자리로
                file_rows[bid] = ids
                for r in ids:
                    file_home.setdefault(r, bid)

        writer = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label, check=scfg,
                             ai_value=self.common.get("author_ai_value", "AI"))
        writer.quote = quote
        stamp = f"{now.month}/{now.day} {now:%H:%M}"  # 변경 표시 '[변경 11/27 14:05: …]'
        known = known_states(self.common["status_values"])
        counts = Counter()
        seen_ids: set[str] = set()
        snap_rows: list[dict] = []
        guard_rows: list[dict] = []  # 재시작 첫 바퀴: 판정이 끝난 행 (대량 재견적 판정)
        self.snapshots[snap_key] = {"ws": ws, "values": values, "rows": snap_rows, "label": label, "quote": quote,
                                    "item_col": item_col}
        if getattr(self, "defer_flush", False):
            self.snapshots[snap_key]["writer"] = writer  # pricer가 같은 writer에 더함 → flush_writes()

        def cell(row: list[str], name: str) -> str:
            return row[cols[name] - 1].strip()

        def ensure_row_id(rownum: int, row: list[str]) -> str:
            row_id = cell(row, "row_id")
            # 비었거나, 형식이 아니거나(다른 값이 들어 있음), 행 복사로 중복된 경우 새로 부여
            if not ROW_ID_RE.match(row_id) or row_id in seen_ids or row_id in reserved_ids:
                if row_id:
                    why = ("중복" if row_id in seen_ids else "견적 탭 행ID (복사된 행)" if row_id in reserved_ids
                           else "형식 아님")
                    logger.warning("sheet={} row={} 시트 id={!r} {} → 새로 부여", label, rownum, row_id, why)
                row_id = self.reuse_unwritten_id(key, ws.title, row, cols, scfg["hash_columns"],
                                                 seen_ids | set(reserved_ids)) or uuid.uuid4().hex[:8]
                writer.mark_new_id(row_id)
                writer.add(rownum, "row_id", row_id, row, row_id=row_id)
            seen_ids.add(row_id)
            return row_id

        # 사람이 넣은 작성자 'AI' 지우기 (임가공 당월 탭). 재시작 첫 바퀴(보호 모드)는 건너뛰고 다음 바퀴에
        ai_marked = {r[0] for r in self.con.execute(
            "SELECT row_id FROM rows WHERE sheet=? AND ai_stripped_at IS NOT NULL", (key,))}
        ai_guard = bool(scfg.get("author_ai_guard")) and not quote and not first

        def human_ai(row: list[str], row_id: str | None, owner: dict) -> bool:
            """작성자 'AI'인데 에이전트 발행 기록이 없음: 명세표번호 칸·발행 파일(담긴 줄/묶음)·DB 발행 상태 모두 없음.
            파일에 담긴 묶음은 기록 있음 — 자동 업로드 실패 뒤 사람이 올리고 AI로 마감하는 길을 막지 않게."""
            if not ai_guard or cell(row, "author") != ai or ("statement_no" in cols and cell(row, "statement_no")):
                return False
            rid = row_id or cell(row, "row_id")
            if rid in file_home or (owner["id"] or cell(owner["row"], "row_id")) in filed_map:
                return False
            got = self.con.execute("SELECT status, issued_at FROM rows WHERE row_id=?", (rid,)).fetchone()
            return not (got and (got[0] in ISSUED_STATES or got[1]))

        if first:
            self.cleanup_marks(writer, values, scfg, label)
            if not quote:
                self.paint_existing_ai(writer, ws, values, scfg, label)

        if not len(master):
            logger.warning("sheet={} 거래처 마스터 비어 있음 → 모든 묶음 보류-미등록 (agent.py import 필요)", label)

        def finish_block(blk: dict | None) -> None:
            """묶음 단위 상태 결정: 묶음 last_change(행들 중 최신) 기준으로 함께 입력중/확정.
            우선순위(제외 > 사람처리 > 보류 > 기존건 > 일반)는 행별 decide_status 그대로,
            그 뒤 보류 행이 하나라도 있으면 (제외·사람처리·명세표발행완료(AI) 행을 뺀) 묶음 전체를 보류로.
            보류 우선순위: 미등록 > 동명 > 화면이상.
            manual_clients 묶음: 해석·판정 없이 전체 사람처리, 산출근거에 '[수동처리: 사유]'.
            동명확인 묶음(homonyms 이름, 법인/개인 표시 없음): 확정 이후 단계(명세표발행완료(AI) 제외) → '동명확인'.
            pricer가 기본 쪽 번호로 단가만 적고 상태는 동명확인 그대로 (발행 대상 아님).
            동명확인이던 묶음에서 거래처 칸만 고쳐 확정되면(품목 칸 지문 그대로) 안정화 대기 없이 바로 확정."""
            if not blk or not blk["entries"]:
                return
            entries = blk["entries"]
            where = f"sheet={label} {rref(blk['rownum'], blk['id'])}"
            all_protected = all(e["protect"] for e in entries)  # 재시작 첫 바퀴 + 묶음 전체 지문 그대로
            if blk["client_log"]:
                self._log_on_change((key, blk["id"], "client"), blk.get("client_log_level", "INFO"),
                                    where + " " + blk["client_log"][0],
                                    *blk["client_log"][1:])
            else:
                self._log_on_change((key, blk["id"], "client"), None)
            # 작성자 잠금 (묶음 단위): 묶음 안 어느 행이든(메모 행 포함) 사람 작성자가 있으면 묶음 전체 사람처리.
            # 2번째 줄 이후 작성자가 비어 있어도 마찬가지 — 기존건·명세표발행대기·명세표발행완료(AI) 판정도 사람 것으로 봄.
            filled = [(n, a) for n, a in blk["authors"] if a]
            human = next((a for _, a in filled if a != ai), None)
            if len({a for _, a in filled}) > 1:
                self._log_on_change((key, blk["id"], "authors"), "WARNING",
                                    "{} client={} 묶음 안 작성자가 섞임 ({}) → 묶음 전체 사람처리", where,
                                    entries[0]["client_log"], ", ".join(f"{n}행 {a}" for n, a in filled))
            else:
                self._log_on_change((key, blk["id"], "authors"), None)
            if human:
                for e in entries:
                    if e["author"] != human:
                        e["author"] = human
                        self.con.execute("UPDATE rows SET author=? WHERE row_id=?", (human, e["row_id"]))
            block_last = max(e["last_change"] for e in entries)
            filed = filed_map.get(blk["id"])  # (파일명, removed_at, issued_at) | None
            # 견적완료 이후 변경 (임가공): 견적완료·명세표발행대기·발행완료 행의 D·E·F·H·Q 변경은 산출근거 끝에 '[변경 …]'.
            # 그 행의 변경은 그 행으로 끝 — 묶음 재견적 안 함. 파일에 아직 안 담긴 명세표발행대기(담기 유예 중)는
            # 명세표발행대기 전 상태(rows.pre_pending)로 보고 견적완료 이후 변경 규칙(큰 변경 재견적 등)을 그대로 적용
            for e in entries:
                e["pq"] = None
                e["pq_status"] = ((e["pre_pending"] or ST_QUOTED) if e["status"] == ST_PENDING and not filed
                                  else None)
                e["final"] = watch_fields and self.post_quote_final(
                    e["status"], cell(e["row"], "basis") if "basis" in cols else "", pq_rules)
                if e["final"] and not e["unknown_status"] and not e["protect"] and not blk.get("frozen"):
                    e["pq"] = self.post_quote_change(e, cols, cell(e["row"], "unit_price") if "unit_price" in cols
                                                     else "", pq_rules, stamp)
                if e["pq"]:
                    logger.info("sheet={} {} client={} 견적 이후 변경 ({}) {} → {}", label,
                                rref(e["rownum"], e["row_id"]),
                                e["client_log"], e["status"], ", ".join(e["pq"]["changes"]),
                                "견적확인필요 (사람 단가 유지: " + ", ".join(e["pq"]["reasons"]) + ")"
                                if e["pq"]["recheck"] else
                                "재견적 (" + e["pq"]["requote"]["note"] + ")" if e["pq"]["requote"]
                                else "단가·상태 유지, 산출근거에 표시")
                    if e["pq"]["recheck"]:
                        self.sync_quote_fp(e["row_id"], e["fp"])
                    if e["pq"]["requote"]:  # pricer가 확정 때 읽어 AI 프롬프트·산출근거에 씀
                        self.con.execute("UPDATE rows SET requote=? WHERE row_id=?",
                                         (json.dumps(e["pq"]["requote"], ensure_ascii=False), e["row_id"]))
            # 파일 담기 유예 중(명세표발행대기, 파일 전) 단가 칸(D·E·F·H·Q)이 바뀜 → 유예를 처음부터 다시 셈
            if not filed and any(e["status"] == ST_PENDING and not e["protect"] and e["watch_diff"]
                                 and any(f in e["watch_diff"] for f in price_fields) for e in entries):
                self.con.execute("UPDATE rows SET pending_at=? WHERE block_id=? AND status=?",
                                 (now_iso(), blk["id"], ST_PENDING))
                logger.info("{} client={} 명세표발행대기(파일 담기 유예 중) 단가 칸 변경 → 유예 다시 셈", where,
                            entries[0]["client_log"])
            # 묶음 안 한 행이라도 바뀌었거나, 알던 묶음에 새 행이 붙으면 묶음 전체가 '변경'
            news = [e["is_new"] for e in entries]
            block_changed = any(e["changed"] and not e["pq"] for e in entries) or (any(news) and not all(news))
            # 보류-화면이상이던 행의 상태 칸을 사람이 비웠으면 → 묶음 안 보류-화면이상 모두 풀고 재평가
            screen_cleared = any(e["db_status"] == ST_SCREEN and not e["status"] for e in entries)
            if screen_cleared:
                logger.info("{} client={} 보류-화면이상 해제 → 묶음 재평가", where, entries[0]["client_log"])
            # 출고후-명세표확인을 사람이 '확인'(또는 비움) → 묶음 확인됨 (다시 표시 안 함), 그 전 상태로
            ship_acked_now = any(e["db_status"] == ST_SHIP and not e["status"] and not e["protect"] for e in entries)
            if ship_acked_now:
                stamp_ack = now_iso()
                for e in entries:
                    e["ship_ack"] = e["ship_ack"] or stamp_ack
                    self.con.execute("UPDATE rows SET ship_ack=COALESCE(ship_ack, ?) WHERE row_id=?",
                                     (stamp_ack, e["row_id"]))
                logger.info("{} client={} 출고후-명세표확인 → 사람 확인 → 정상 발행 흐름", where, entries[0]["client_log"])
            homonym = blk["hold"] == ST_HOMONYM
            hcheck = blk["hold"] == ST_HCHECK
            # 동명확인 → 거래처 칸만 고쳐 확정된 경우: 바뀐 건 이름뿐이니 안정화 대기 없이 재판정
            client_fix = (blk["hold"] is None and not blk["manual"] and not any(news)
                          and any(e["db_status"] == ST_HCHECK for e in entries)
                          and not any(e["items_changed"] for e in entries))
            if client_fix:
                logger.info("{} 거래처 수정 {!r} → {} {} (동명확인 해제)",
                            where, blk["client_text"], blk["client"], blk["reg_no"])
            for e in entries:
                if blk["manual"]:
                    e["new_status"] = None  # 사람처리
                    continue
                status = "" if screen_cleared and e["status"] == ST_SCREEN else e["status"]
                if e["status"] == ST_SHIP or (ship_acked_now and e["db_status"] == ST_SHIP):
                    status = e["pre_ship"] or ""   # 출고후-명세표확인 → 그 전 상태로 판정 (표시는 아래에서 다시)
                active = not e["protect"] and not e["unknown_status"] and not blk.get("frozen")
                if active and not human:
                    status = self.post_edit_step(e, status, filed, price_fields, cols, label,
                                                 file_rows.get(blk["id"]))
                post_file = status in (ST_POST_EDIT, *ISSUED_STATES) or (status == ST_PENDING and filed)
                row_changed = block_changed
                if post_file:
                    # 파일에 담긴 명세표발행대기·발행완료·발행후수정-확인: 재견적 없음 (변경은 post_edit_step이 표시)
                    row_changed = False
                elif e["final"]:  # 견적완료(·파일 전 명세표발행대기): 다른 행이 바뀌어도, 자기 칸이 바뀌어도 그대로
                    # 자동 견적 행의 큰 변경(requote)만 입력중 → 확정 → 재견적 (Q만 바뀌면 지문은 그대로여도)
                    row_changed = bool(e["pq"]["requote"]) if e["pq"] else e["changed"]
                row_changed = row_changed and not client_fix
                new_status = self.decide_status(
                    label, rref(e["rownum"], e["row_id"]), e["client_log"], e["author"], status, row_changed,
                    settle if client_fix else now - block_last, settle, ai, skip_clients, legacy=e["legacy"],
                    unregistered=blk["client"] is None or blk["hold"] == ST_UNREG, homonym=homonym,
                    filed=filed is not None)
                if hcheck and new_status and new_status not in (ST_TYPING, ST_SKIP, ST_LEGACY, ST_PENDING,
                                                                ST_POST_EDIT, *ISSUED_STATES) \
                        and not new_status.startswith(HOLD_PREFIX):
                    new_status = ST_HCHECK
                if e["pq"] and e["pq"]["recheck"] and (new_status in (*QUOTED_STATES, ST_CHECK)
                                                       or (new_status == ST_PENDING and not filed)):
                    new_status = ST_CHECK  # 사람 단가 유지 + 재확인 요청
                e["new_status"] = new_status
            # 파일에 담긴 명세표발행대기 묶음은 보류로 덮지 않음 (올린 파일과의 관계가 우선)
            keep = {None, ST_SKIP, ST_POST_EDIT, *ISSUED_STATES} | ({ST_PENDING} if filed else set())
            holds = [e["new_status"] for e in entries if (e["new_status"] or "").startswith(HOLD_PREFIX)]
            if holds:
                hold = next((h for h in (ST_UNREG, ST_HOMONYM, ST_SCREEN) if h in holds), holds[0])
                for e in entries:
                    if e["new_status"] not in keep:
                        e["new_status"] = hold
            if any(e["just_flipped"] for e in entries):
                why = self.issue_block_reason(blk, entries, human, ai, trig_label)
                if why:
                    logger.debug("{} client={} {} 체크 (발행 후보 아님: {})", where, entries[0]["client_log"], trig_label,
                                 why)
                else:
                    logger.info("{} client={} {} 체크 → 발행 후보", where, entries[0]["client_log"], trig_label)
            # 파일에 담긴 뒤 사람 작성자가 붙음 → 사람처리이되 상태 '사람처리-명세표중복확인' + 산출근거 주의 + WARNING.
            # 사람이 묶음 안 아무 행의 상태 칸을 비우면 확인한 것으로 보고 보통 사람처리 (다시 표시 안 함).
            caution = ""
            human_acked = False
            if filed and human and not blk["manual"] and not all_protected:
                flag_at, ack_at = human_map.get(blk["id"], (None, None))
                if not ack_at and flag_at and any(e["db_status"] == ST_HUMAN_CHECK and not e["status"]
                                                  for e in entries):
                    ack_at = now_iso()
                    self.con.execute("UPDATE issue_file_blocks SET human_ack_at=? WHERE block_id=?",
                                     (ack_at, blk["id"]))
                    logger.info("{} client={} 사람처리-명세표중복확인 해제 (상태 칸 비움) → 사람처리", where,
                                entries[0]["client_log"])
                if ack_at:
                    human_acked = True
                else:
                    if not flag_at:
                        self.con.execute("UPDATE issue_file_blocks SET human_flag_at=? WHERE block_id=?",
                                         (now_iso(), blk["id"]))
                        logger.warning("{} client={} 파일 {}에 담긴 뒤 작성자 변경({}) → 사람처리-명세표중복확인 "
                                       "(경리나라 중복 발행 확인 필요)", where, entries[0]["client_log"], filed[0], human)
                    human_map[blk["id"]] = (flag_at or now_iso(), None)
                    caution = f" [주의: 파일 {filed[0]}에 담긴 뒤 작성자 변경 → 경리나라 중복 발행 확인]"
                    for e in entries:
                        e["new_status"] = ST_HUMAN_CHECK
            # 검수완료(K) 묶음인데 단가가 안 끝난 줄 (임가공 inspection_check): 발행은 안 됨 → 그 줄 상태 끝에 안내 + 확인 문자(즉시)
            for e in entries:   # 봉투 안내('[택배 주소 없음 …]'·'[봉투 인쇄 실패]')는 발행완료/인쇄완료 그대로인 동안 유지
                keep = (e["status"] in ISSUED_STATES and e["new_status"] in ISSUED_STATES
                        and ENVELOPE_NOTE_RE.match(e.get("status_note") or ""))
                e["new_note"] = e["status_note"] if keep else ""
            need = self.inspection_pending(scfg, blk, entries, human, filed, quote)
            for e in need:
                e["new_note"] = INSPECTION_NOTE
            self._log_on_change((key, blk["id"], "inspection"), "WARNING" if need else None,
                                "{} client={} 검수완료(K) 체크됐지만 단가 확인 필요 {}줄 ({}) → 발행 보류, 상태 끝에 '[{}]'",
                                where, entries[0]["client_log"], len(need),
                                ", ".join(f"{e['rownum']}행 {e['new_status']}" for e in need), INSPECTION_NOTE)
            # Y열 품목명 조각 수 ≠ 품목 수 (K 켜진 발행 직전 묶음) → 발행 안 됨 (issuer ItemCountError), 그 줄 상태 끝 안내 + 문자
            mism = self.item_text_mismatch(scfg, blk, entries, human, filed, quote, item_col)
            for e in mism:
                e["new_note"] = ITEM_MISMATCH_NOTE
            self._log_on_change((key, blk["id"], "item_mismatch"), "WARNING" if mism else None,
                                "{} client={} Y열 품목명 조각 수 ≠ 품목 수 {}줄 ({}) → 발행 보류, 상태 끝에 '[{}]'",
                                where, entries[0]["client_log"], len(mism),
                                ", ".join(f"{e['rownum']}행 {e['item_text']!r}" for e in mism), ITEM_MISMATCH_NOTE)
            if self.ship_first(scfg, blk, entries, human, filed, quote):
                for e in entries:
                    if e["new_status"] is None:
                        continue
                    if e["new_status"] != ST_SHIP and not e["protect"]:
                        e["pre_ship"] = e["new_status"]
                        self.con.execute("UPDATE rows SET pre_ship=? WHERE row_id=?", (e["new_status"], e["row_id"]))
                    e["new_status"], e["new_note"] = ST_SHIP, SHIP_NOTE
                self._log_on_change((key, blk["id"], "ship"), "WARNING",
                                    "{} client={} 출고완료인데 명세표 기록 없음 → 자동 발행 안 함, {} (경리나라 확인 후 '확인')",
                                    where, entries[0]["client_log"], ST_SHIP)
            else:
                self._log_on_change((key, blk["id"], "ship"), None)
            file_mark = ""
            if filed:
                file_mark = f" [→ {filed[0]}" + (" 뺌(수정됨)]" if filed[1] else "]")

            tag_client = blk["client"] or blk["client_text"] or "?"
            note = blk["client_note"]
            if blk["client"] and note:  # '오성기계공구(택배)' 처럼 이미 괄호면 그대로
                tag_client += note if note.startswith("(") and note.endswith(")") else f"({note})"
            for pos, e in enumerate(entries, 1):
                rownum, row_id, row = e["rownum"], e["row_id"], e["row"]
                if blk.get("frozen"):
                    # 견적 탭 30일 지난 행: 산출근거 앞에 '[견적만]' 한 번 붙이고 상태·단가·DB 상태는 그대로 (pricer도 건너뜀)
                    basis = cell(row, "basis") if "basis" in cols else ""
                    if "basis" in cols and not basis.startswith(QUOTE_ONLY_TAG):
                        writer.add(rownum, "basis", f"{QUOTE_ONLY_TAG} {basis}".rstrip(), row, row_id=row_id,
                                   expect_fp=e["fp"])
                    counts["견적만"] += 1
                    snap_rows.append({"rownum": rownum, "row_id": row_id, "row": row, "fp": e["fp"],
                                      "status": e["status"], "author": e["author"], "legacy": e["legacy"],
                                      "work_end_flipped_at": None, "block_id": blk["id"],
                                      "client_resolved": blk["client"], "client_reg_no": blk["reg_no"],
                                      "client_note": e["client_note"], "block_date": blk["date"],
                                      "block_label": tag_client, "needs_quote": False, "unreg_quote": False,
                                      "block_tag": "", "protected": True, "frozen": True})
                    continue
                if first:
                    guard_rows.append(e)
                if e["protect"]:
                    # 재시작 첫 바퀴 + 지문 그대로: 판정만 기록(e['would'] — 대량 재견적 판정용), 시트·DB 상태는 그대로.
                    # pricer·issuer도 이 행은 건너뜀 → 다음 바퀴에 평소대로
                    e["would"] = e["new_status"]
                    counts["재시작보호"] += 1
                    snap_rows.append({"rownum": rownum, "row_id": row_id, "row": row, "fp": e["fp"],
                                      "status": e["status"], "author": e["author"], "legacy": e["legacy"],
                                      "work_end_flipped_at": e["flipped_at"], "block_id": blk["id"],
                                      "client_resolved": blk["client"], "client_reg_no": blk["reg_no"],
                                      "client_note": e["client_note"], "block_date": blk["date"],
                                      "block_label": tag_client, "needs_quote": False, "unreg_quote": False,
                                      "block_tag": "", "protected": True})
                    continue
                extra = f" {blk['basis']}" if blk["basis"] else ""  # '동명→최근거래 번호'
                if blk["manual"]:
                    tag = f"[수동처리: {blk['manual']}]"
                else:
                    tag = f"[{tag_client}{extra} {blk['date']} {pos}/{len(entries)}]"
                    if hcheck:
                        tag += f" [{blk['notice']}]"
                    tag += file_mark + caution
                    if (e.get("y_kept") and e.get("item_text")
                            and e["item_text"] != (e.get("y_agent") or "")):   # 재견적 때 사람이 쓴 Y를 그대로 둠
                        tag += f" {KEEP_MARK}"
                    if e["new_status"] == ST_POST_EDIT:  # 산출근거 맨 앞 — 사람이 '확인'하면 다음 바퀴에 빠짐
                        tag = f"[발행 후 변경: {e['post_edit_note'] or '내용 변경'} → 경리나라 수정 여부 확인] {tag}"
                if e["ai_mark"]:
                    tag += f" {AI_STRIP_MARK}"
                # 묶음 표시는 에이전트가 처리하는 행에만 — 사람처리·제외-월말일괄 행의 산출근거는 안 건드림
                # (manual_clients 묶음은 사람처리지만 사유를 적음)
                if "basis" in cols and (e["new_status"] not in (None, ST_SKIP) or blk["manual"]):
                    basis = cell(row, "basis")
                    rest = strip_block_tag(basis)
                    if e["pq"]:
                        rest = e["pq"]["body"](rest)
                    new_basis = with_block_tag(tag, rest, lead=envelope_lead(basis))
                    if new_basis != basis:  # 태그 n/m 갱신은 '변경'이 아님 — 지문(hash_columns)에 없는 칸
                        writer.add(rownum, "basis", new_basis, row, row_id=row_id, expect_fp=e["fp"])
                elif "basis" in cols and e["ai_stripped"]:   # 사람처리·제외 행: 표시 한 번만 앞에 (나머지 글 그대로)
                    basis = cell(row, "basis")
                    if AI_STRIP_MARK not in basis:
                        writer.add(rownum, "basis", f"{AI_STRIP_MARK} {basis}".rstrip(), row, row_id=row_id,
                                   expect_fp=e["fp"])
                elif "basis" in cols and human_acked:
                    # 사람이 확인한 사람처리-명세표중복확인: 에이전트 표시([주의: …] 포함)만 떼고 사람 글은 그대로
                    basis = cell(row, "basis")
                    rest = strip_block_tag(basis)
                    if rest != basis and "[주의:" in basis[:len(basis) - len(rest)]:
                        writer.add(rownum, "basis", rest, row, row_id=row_id, expect_fp=e["fp"])
                new_status = e["new_status"]
                if e["unknown_status"]:  # 모르는 글자: 상태 칸·DB 상태 그대로, 견적·발행 단계로도 안 넘어감
                    counts["모르는상태"] += 1
                    new_status = e["status_raw"]
                elif new_status is None:  # 사람 처리
                    counts["사람처리"] += 1
                    new_status = ""
                elif new_status == ST_SKIP:
                    counts["제외"] += 1
                else:
                    counts[new_status] += 1
                value = new_status if e["unknown_status"] else status_cell(new_status, e.get("new_note", ""))
                if value != e["status_raw"]:  # '확인'/'ok'는 비운 것으로 판정했어도 칸에는 남아 있음
                    writer.add(rownum, "status", value, row, row_id=row_id, expect_fp=e["fp"])
                if not e["unknown_status"]:
                    self.con.execute("UPDATE rows SET status=? WHERE row_id=?", (new_status, row_id))
                    if new_status not in (ST_POST_EDIT, ST_HUMAN_CHECK, ST_SHIP) and (e["pre_edit"] or e["post_edit_note"]):
                        # 발행후수정-확인이 아닌데 남은 '원래 상태·변경 설명' (사람이 상태 칸을 되돌린 경우 등) → 지움
                        self.con.execute("UPDATE rows SET pre_edit=NULL, post_edit_note=NULL WHERE row_id=?", (row_id,))
                    if new_status not in (ST_TYPING, ST_CONFIRMED) and not (e["pq"] and e["pq"]["requote"]):
                        # 재견적 전에 다른 길로 빠짐(사람처리·보류 등) → 묵은 재견적 메모 지움
                        self.con.execute("UPDATE rows SET requote=NULL WHERE row_id=? AND requote IS NOT NULL",
                                         (row_id,))
                if e["ai_stripped"]:   # 뒤 단계(pricer·issuer)는 작성자 빈칸으로 봄 (row 원본은 위 쓰기의 같은 줄 확인용)
                    row = list(row)
                    row[cols["author"] - 1] = ""
                snap_rows.append({"rownum": rownum, "row_id": row_id, "row": row, "fp": e["fp"], "status": new_status,
                                  "author": e["author"], "legacy": e["legacy"],
                                  "work_end_flipped_at": e["flipped_at"], "block_id": blk["id"],
                                  "client_resolved": blk["client"], "client_reg_no": blk["reg_no"],
                                  "client_note": e["client_note"],
                                  "block_date": blk["date"], "block_label": tag_client,
                                  "needs_quote": e["new_status"] == ST_HCHECK and e["status"] != ST_HCHECK,
                                  # 보류-미등록 가견적 (임가공): 묶음이 안정화된 뒤에만 — 입력 중엔 견적 안 함
                                  "unreg_quote": (e["new_status"] == ST_UNREG and not e["unknown_status"]
                                                  and now - block_last >= settle),
                                  # 견적확인필요였던 줄에 사람이 '확인'/비움 → pricer는 산출근거 모양과 상관없이
                                  # 적힌 단가로 견적완료(사람확인) (표시가 꼬여도 지난 견적 복원으로 되돌리지 않음)
                                  "human_ok": (e["db_status"] == ST_CHECK and not e["status"]
                                               and not e["unknown_status"]),
                                  # 보류-미등록 행에 사람이 '확인'/비움 → pricer가 적힌 단가로 미등록 거래처 학습
                                  "unreg_ok": (e["db_status"] == ST_UNREG and not e["status"]
                                               and not e["unknown_status"]),
                                  "client_text": blk.get("client_text") or "",  # 묶음 거래처 칸 원문
                                  "block_tag": tag})

        def open_block(rownum: int, row: list[str], client_text: str, date_text: str,
                       parent: dict | None = None) -> dict:
            """새 묶음. parent: 발행 파일 묶음 자리에 들어온 새 줄 — 거래처 칸이 비었으면 그 자리 묶음의 거래처 해석만
            빌림(별개 묶음: 따로 견적·나중에 따로 발행), 날짜는 자리 묶음 날짜."""
            if parent is not None and not client_text:
                b = {k: parent.get(k) for k in ("client", "reg_no", "hold", "basis", "notice", "manual",
                                                "client_text", "client_note")}
                b.update(rownum=rownum, row=row, authors=[], id=None, client_log=None, date=date_text, entries=[])
                return b
            res = master.resolve_full(client_text) if client_text else Resolution(None, "", hold=ST_UNREG)
            raydex = bool(rx_key) and not res.manual and (
                master.norm.key(res.name)[0] == rx_key if res.name and res.hold != ST_UNREG
                else master.norm.key(client_text)[0].startswith(rx_key))
            if raydex:  # 레이덱스 본인 → 거래 단절: 묶음 전체 사람처리 (manual_clients와 같은 길)
                res = Resolution(client_text.strip(), "", how="레이덱스", manual=RAYDEX_CUT_REASON)
            resolved = None if res.hold == ST_UNREG or res.manual else res.name
            b = {"rownum": rownum, "row": row, "client": resolved, "authors": [],
                 "id": None, "client_log": None, "date": date_text, "client_text": client_text,
                 "client_note": res.note, "entries": [], "reg_no": res.reg_no, "hold": res.hold,
                 "basis": res.basis, "notice": res.notice, "manual": res.manual}
            cands = " | ".join(f"{c.name} {c.reg_no or '-'} 최근{c.last_date or '-'}" for c in res.candidates)
            # 거래처 판정 로그는 finish_block에서 판정이 바뀔 때만 (매 폴링 반복 금지)
            if raydex:
                b["client_log"] = ("거래처 {!r} {} → 묶음 사람처리", client_text, RAYDEX_CUT_REASON)
                b["client_log_level"] = "WARNING"
            elif res.manual:
                b["client_log"] = ("거래처 {!r} 수동처리 ({}) → 묶음 사람처리", client_text, res.manual)
            elif res.hold == ST_HCHECK:
                b["client_log"] = ("거래처 {!r} {}", client_text, res.notice)
            elif client_text and res.hold == ST_UNREG:
                if res.candidates:
                    b["client_log"] = ("거래처 후보 여럿 {!r} → 보류-미등록 (후보: {})", client_text, cands)
                else:
                    b["client_log"] = ("거래처 미등록 {!r}", client_text)
            elif res.basis:
                b["client_log"] = ("거래처 {!r} → {} {} (후보: {})", client_text, res.name, res.basis, cands)
            return b

        def assign_block_id(b: dict) -> None:
            if b["id"] is None:
                b["id"] = ensure_row_id(b["rownum"], b["row"])
                b["frozen"] = quote and self.quote_frozen(b["date"], b["id"], today)

        # 묶음은 시트 자리(날짜 칸 있는 행 ~ 다음 날짜 행 전)로 정하되, 발행 파일에 담긴 묶음만은 row_id로:
        # 파일에 담긴 줄은 어디 있든 제 묶음, 그 묶음 자리에 들어온 파일 밖 줄은 새 일감(따로 묶음 — 보통 견적).
        # 판정(finish_block)은 탭을 다 읽은 뒤 묶음마다 — 파일 묶음 사이에 새 줄이 끼어도 묶음이 끊기지 않게.
        blocks: list[dict] = []
        by_id: dict[str, dict] = {}   # 묶음 id → 묶음 (id가 정해진 것만)
        block: dict | None = None     # 자리 묶음
        split: dict | None = None     # 파일 묶음 자리의 새 줄 묶음 (바로 이어지는 새 줄도 여기로)
        for idx in range(scfg["data_start_row"] - 1, len(values)):
            rownum = idx + 1
            row = values[idx] + [""] * (width - len(values[idx]))
            client_text = cell(row, "client")
            memo = bool(item_cols) and not any(cell(row, c) for c in item_cols)
            row_id = None
            if cell(row, "date"):  # 묶음 첫 행
                block = owner = open_block(rownum, row, client_text, cell(row, "date"))
                client_note = block["client_note"]
                split = None
                blocks.append(block)
                counts["묶음"] += 1
            elif block is None:
                continue  # 첫 묶음보다 위의 날짜 없는 행
            else:  # 이어지는 줄: 거래처 칸은 해석하지 않고 통째로 메모
                client_note = client_text
                owner = block
                if not memo:
                    assign_block_id(block)
                    row_id = ensure_row_id(rownum, row)
                    by_id.setdefault(block["id"], block)
                rid = row_id or cell(row, "row_id")
                bid = block["id"] or cell(block["row"], "row_id")
                home = by_id.get(file_home.get(rid, ""))
                if home is not None:
                    owner, split = home, None   # 파일에 담긴 줄 → 자리와 상관없이 제 파일 묶음
                elif bid in file_rows:
                    # 발행 파일 묶음 자리에 들어온, 파일에 없는 줄 → 그 묶음에 붙이지 않음 (새 일감)
                    if not memo and split is None:
                        split = open_block(rownum, row, client_text, block["date"], parent=block)
                        split["id"], split["frozen"] = row_id, bool(block.get("frozen"))
                        by_id[row_id] = split
                        blocks.append(split)
                        counts["묶음"] += 1
                        if client_text:
                            client_note = split["client_note"]
                        self._log_on_change((key, row_id, "split"), "INFO",
                                            "sheet={} {} 파일 {}에 담긴 묶음 {} 자리에 들어온 새 줄 (파일에 없음) → 새 묶음 "
                                            "(보통 견적, 나중에 따로 발행)", label, rref(rownum, row_id),
                                            filed_map[bid][0], bid)
                    owner = split   # 메모 줄은 새 줄 묶음이 없으면 어느 묶음에도 안 셈 (파일 묶음 작성자 잠금 밖)
            author = cell(row, "author")  # 묶음 작성자 잠금은 finish_block에서 (묶음 안 어느 행이든 사람 → 전체)
            ai_stripped = human_ai(row, row_id, owner or block)
            if ai_stripped:
                author = ""   # 이번 바퀴부터 빈칸으로 판정 (평소 흐름)
                rid = row_id or cell(row, "row_id")
                writer.clear_ai(rownum, row, rid if ROW_ID_RE.match(rid) else None)
                logger.info("sheet={} {} 작성자 AI인데 발행 기록 없음 → 사람 입력으로 보고 지움", label, rref(rownum, rid))
            if owner is not None:
                owner["authors"].append((rownum, author))  # 메모 행 포함 — 작성자 잠금은 묶음 단위

            if memo:
                # 메모 행: 건너뜀, 상태 비움
                if client_text:
                    counts["메모"] += 1
                if cell(row, "status"):
                    rid = cell(row, "row_id")
                    writer.add(rownum, "status", "", row, row_id=rid if ROW_ID_RE.match(rid) else None)
                continue

            assign_block_id(owner)
            by_id.setdefault(owner["id"], owner)
            if row_id is None:
                row_id = owner["id"] if owner["rownum"] == rownum else ensure_row_id(rownum, row)
            client = owner["client"]
            client_log = client or client_text

            counts["rows"] += 1
            fp = fingerprint([cell(row, c) for c in scfg["hash_columns"]])
            item_fp = fingerprint([cell(row, c) for c in item_hash_cols])  # 거래처 칸 뺀 지문
            status_raw = cell(row, "status")
            status, status_note = split_status(status_raw, known | set(LEGACY_STATUS_NAMES))
            unknown_status = False
            if status in LEGACY_STATUS_NAMES:  # 옛 이름 → 새 이름으로 판정, 칸은 이번 쓰기에 새 이름으로 바뀜
                status = LEGACY_STATUS_NAMES[status]
                self._log_on_change(("legacy_name", key, row_id), "INFO", "sheet={} {} 상태 옛 이름 {!r} → {!r}",
                                    label, rref(rownum, row_id), status_raw, status)
            if status.casefold() in HUMAN_OK_WORDS:
                status = ""  # 사람이 '확인'/'ok'라고 씀 = 상태 칸 비움
                self._log_on_change(("human_ok", key, row_id), "INFO", "sheet={} {} client={} 상태 칸 {!r} → "
                                    "상태 칸 비움과 같이 처리 (사람 확인)", label, rref(rownum, row_id), client_log,
                                    status_raw)
            elif status and status not in known:
                unknown_status = True  # 모르는 글자 → 상태 칸 그대로 두고 처리 보류
                self._log_on_change(("unknown_status", key, row_id), "WARNING",
                                    "sheet={} {} client={} 상태 칸에 모르는 값 {!r} → 건드리지 않음 "
                                    "(확인은 '확인' 입력 또는 비우기)", label, rref(rownum, row_id), client_log,
                                    status_raw)
            else:
                self._log_on_change(("human_ok", key, row_id), None)
            if not unknown_status:
                self._log_on_change(("unknown_status", key, row_id), None)

            # 견적 탭: 작업시작·작업완료·출고완료 칸은 보지 않음 (기존건·발행 후보 판정 없음)
            trig = bool_state(cell(row, trig_name)) if trig_name in cols and not quote else "FALSE"
            just_flipped = False
            shipped = bool_state(cell(row, "shipped")) if "shipped" in cols and not quote else "FALSE"
            # 처음 봤을 때 이 칸들 중 하나라도 TRUE → 기존건 (시트 설정 legacy_columns, 기본 트리거·작업완료·출고완료)
            legacy_hit = not quote and any(bool_state(cell(row, c)) == "TRUE" for c in legacy_cols if c in cols)
            pre_pending = pre_edit = post_edit_note = pre_ship = ship_ack = None

            # --- DB 갱신 ---
            rec = self.con.execute(
                "SELECT fingerprint, last_change, status, work_end_state, work_end_flipped_at, legacy, item_fp,"
                " watch_vals, trigger_col, pre_pending, pre_edit, post_edit_note, pre_ship, ship_ack,"
                " item_text_agent, item_text_seen, item_text_kept FROM rows WHERE row_id=?",
                (row_id,)).fetchone()
            y_agent = y_seen = None
            y_kept = 0
            if rec is None:
                changed = False  # 최초 발견은 '변경'으로 보지 않음
                items_changed = True
                last_change = now
                # 처음 봤을 때 이미 legacy_columns(임가공 K 검수완료 / 파이프 트리거·작업완료·출고완료) TRUE → 기존건
                legacy = legacy_hit
                flipped_at = None
                self.con.execute(
                    "INSERT INTO rows(row_id, sheet, tab, row_number, fingerprint, first_seen, last_change, status, author)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (row_id, key, ws.title, rownum, fp, now_iso(), now_iso(), status, author))
            else:
                (db_fp, db_last, db_status, prev_work_end, flipped_at, db_legacy, db_item_fp, db_watch, db_trig,
                 pre_pending, pre_edit, post_edit_note, pre_ship, ship_ack, y_agent, y_seen, y_kept) = rec
                # 정체성은 row_id, 변경 여부는 hash_columns 지문으로만 — 행 번호·묶음 위치·n/m은 보지 않음
                changed = db_fp != fp
                items_changed = db_item_fp != item_fp  # 예전 DB(값 없음)면 변경으로 봄
                if db_status == ST_DELETED:
                    logger.info("sheet={} {} client={} 삭제됨 → 다시 나타남 (복원)",
                                label, rref(rownum, row_id), client_log)
                    db_status = None
                    self.con.execute("UPDATE rows SET deleted_at=NULL WHERE row_id=?", (row_id,))
                last_change = now if changed else datetime.fromisoformat(db_last)
                if db_legacy or db_status == ST_LEGACY:
                    # 한 번 기존건이면 계속 (지문·작성자가 바뀌어도). 상태는 작성자에 따라 비어 있을 수
                    # 있으므로 rows.legacy로 판정; status 비교는 legacy 열 도입 전 DB 호환용
                    legacy = True
                elif prev_work_end is None:
                    # 이 규칙 이전에 발견된 행: 이전 상태를 모르므로 최초 발견처럼 판정 (이미 발행된 건 제외)
                    legacy = db_status not in ISSUED_STATES and legacy_hit
                else:
                    legacy = False
                    if (db_trig or "work_end") != trig_name:
                        # 트리거 칸이 바뀜(작업시작→검수완료 K): 지난 값은 다른 칸 것. 새 칸이 이미 TRUE면 전환으로 봄
                        # (2026-11-30 — 이미 K를 누른 묶음도 같은 규칙으로 발행). FALSE면 그 값을 새 기준으로
                        self._log_on_change(("trigger_col", key, row_id), "INFO",
                                            "sheet={} {} 발행 트리거 칸 {}→{} — 지금 {} {}", label,
                                            rref(rownum, row_id),
                                            db_trig or "work_end", trig_name, trig,
                                            "→ 전환으로 봄 (발행 후보)" if trig == "TRUE" else "을 기준으로")
                        prev_work_end = "FALSE"
                    if prev_work_end == "FALSE" and trig == "TRUE":
                        flipped_at = now_iso()
                        just_flipped = True  # 로그는 finish_block에서 — 묶음이 발행 조건을 만족할 때만 '발행 후보'
                    elif trig == "FALSE" and flipped_at and db_status not in ISSUED_STATES:
                        flipped_at = None  # 체크 해제 → 발행 후보에서 빠짐
                self.con.execute(
                    "UPDATE rows SET sheet=?, tab=?, row_number=?, fingerprint=?, last_change=?, author=? WHERE row_id=?",
                    (key, ws.title, rownum, fp, last_change.isoformat(timespec="seconds"), author, row_id))
            if legacy:
                flipped_at = None  # 기존건은 절대 발행 대상 아님
            # 견적완료 이후 변경 처리용: 지난 바퀴 값과 비교해 어느 칸이 바뀌었는지 (None = 예전 DB라 모름)
            watch_now = {f: cell(row, f) for f in diff_fields}
            try:
                watch_prev = json.loads(db_watch) if rec is not None and db_watch else None
            except ValueError:
                watch_prev = None
            # 지난 값에 없는 칸(새로 감시하게 된 칸)은 '변경'이 아님 — 칸을 늘려도 재시작 때 거짓 변경이 안 생김
            watch_diff = None if watch_prev is None else {
                f: (watch_prev[f], v) for f, v in watch_now.items() if f in watch_prev and watch_prev[f] != v}
            # 재시작 첫 바퀴 + 지문 그대로 → 보호 (상태·쓰기 없음). 감시 칸 기억도 다음 바퀴까지 그대로 둠
            protect = first and rec is not None and not changed
            if watch_diff and not changed and not protect and any(f in watch_diff for f in WATCH_NOTES):
                # Q(지문 밖) 변경도 '방금 바뀜' — 재견적으로 갈 때 안정화 대기를 지금부터 셈
                last_change = now
                self.con.execute("UPDATE rows SET last_change=? WHERE row_id=?",
                                 (last_change.isoformat(timespec="seconds"), row_id))
            watch_store = (db_watch if protect and db_watch else
                           json.dumps(watch_now, ensure_ascii=False) if diff_fields else None)
            self.con.execute(
                "UPDATE rows SET work_end_state=?, shipped_state=?, work_end_flipped_at=?, legacy=?,"
                " block_id=?, client_resolved=?, client_reg_no=?, client_note=?, item_fp=?, watch_vals=?,"
                " tab_gid=?, trigger_col=? WHERE row_id=?",
                (trig, shipped, flipped_at, int(legacy), owner["id"], client, owner["reg_no"], client_note,
                 item_fp, watch_store, gid, trig_name, row_id))
            y_now = cell(row, "item_text") if item_col else None
            if item_col and not protect:   # 지난 바퀴에 본 Y 글 (발행 뒤 변경 감지 — 같은 변경을 한 번만)
                self.con.execute("UPDATE rows SET item_text_seen=? WHERE row_id=?", (y_now, row_id))

            if (rec is not None and not protect and row_id not in file_home
                    and NEW_LINE_NOTE in (post_edit_note or "")):
                # '줄 추가(파일에 없음)'이 붙었는데 어느 발행 파일에도 없는 줄 = 발행된 묶음 판정이 옮겨붙은 새 줄
                # (2026-12-01 이전: 행 자리로 묶음을 정해 새 줄이 발행 묶음에 붙음) → 표시를 지우고 새 줄로 다시 판정
                old_bid = self.con.execute("SELECT block_id FROM rows WHERE row_id=?", (row_id,)).fetchone()
                if not (old_bid and old_bid[0] in filed_map and old_bid[0] not in file_rows):  # 예전 기록(row_ids 없음) 제외
                    logger.warning("sheet={} {} client={} 발행 파일에 없는 새 줄에 붙은 발행 표시 (DB {} / 원래 {} / {}) → "
                                   "표시 지우고 새 줄로 판정", label, rref(rownum, row_id), client_log, db_status,
                                   pre_edit or "-", post_edit_note or "-")
                    self.con.execute("UPDATE rows SET status=NULL, pre_edit=NULL, post_edit_note=NULL WHERE row_id=?",
                                     (row_id,))
                    db_status = pre_edit = post_edit_note = None
                    if status in (ST_POST_EDIT, *ISSUED_STATES):
                        status = ""

            if ai_stripped:
                self.con.execute("UPDATE rows SET ai_stripped_at=? WHERE row_id=?", (now_iso(), row_id))
                ai_marked.add(row_id)
            # 상태는 묶음이 끝날 때 함께 결정 (finish_block)
            owner["entries"].append({
                "rownum": rownum, "row_id": row_id, "row": row, "author": author, "status": status,
                "status_raw": status_raw, "unknown_status": unknown_status, "status_note": status_note,
                "trigger": trig, "just_flipped": just_flipped, "pre_pending": pre_pending, "pre_edit": pre_edit,
                "post_edit_note": post_edit_note, "pre_ship": pre_ship, "ship_ack": ship_ack, "shipped": shipped,
                "statement_no": cell(row, "statement_no") if "statement_no" in cols else "",
                "fp": fp, "changed": changed, "items_changed": items_changed, "is_new": rec is None, "db_status": db_status if rec else None, "last_change": last_change, "legacy": legacy,
                "flipped_at": flipped_at, "client_log": client_log, "client_note": client_note,
                "watch_diff": watch_diff, "protect": protect,
                "item_text": y_now, "y_agent": y_agent, "y_seen": y_seen, "y_kept": y_kept,
                "y_issued": issued_y.get(row_id), "cols": cols, "ai_stripped": ai_stripped, "ai_mark": row_id in ai_marked})
        for blk in blocks:
            finish_block(blk)
        snap_rows.sort(key=lambda r: r["rownum"])   # 파일 묶음 사이에 새 줄이 끼면 묶음 순서 ≠ 행 순서
        if first:
            self.restart_check(key, label, guard_rows)
        self.mark_deleted(key, label, ws.title, values, cols, scfg["data_start_row"], seen_ids, gid)

        self._first_done.add(snap_key)
        deferred = getattr(self, "defer_flush", False)
        written = 0
        if not deferred:
            try:
                written = writer.flush(ws, self.dry_run)
            finally:
                self.record_unwritten_ids(writer, label)

        extra = [f"{k}={v}" for k, v in counts.items()
                 if k not in ("rows", "묶음", "메모", ST_TYPING, ST_CONFIRMED, "제외", "사람처리")]
        logger.info(
            "sheet={} tab={} 묶음={} 품목={} 메모={} 입력중={} 확정={} 제외={} 사람처리={}{}{}",
            label, ws.title, counts["묶음"], counts["rows"], counts["메모"], counts[ST_TYPING], counts[ST_CONFIRMED],
            counts["제외"], counts["사람처리"],
            (" " + " ".join(extra)) if extra else "",
            f" (dry-run, 미기록 쓰기 {len(writer)}건)" if self.dry_run
            else f" 쓰기 대기={len(writer)} (pricer와 함께 씀)" if deferred
            else f" 쓰기={written}" + (f" (보류 {len(writer) - written})" if written != len(writer) else ""),
        )
        return seen_ids

    def quote_frozen(self, date_text: str, row_id: str, today: date) -> bool:
        """견적 탭 묶음이 QUOTE_FREEZE_DAYS를 넘었는지: 행 날짜 칸(issuer.block_date — 연도는 오늘 기준),
        날짜를 못 읽으면 DB에서 처음 본 날(first_seen). 둘 다 없으면(새 행) 아님."""
        from issuer.excel_upload import LineError, block_date

        try:
            day = block_date(date_text, "", today)
        except LineError:
            got = self.con.execute("SELECT first_seen FROM rows WHERE row_id=?", (row_id,)).fetchone()
            if not got or not got[0]:
                return False
            day = datetime.fromisoformat(got[0]).date()
        return (today - day).days > QUOTE_FREEZE_DAYS

    def restart_check(self, key, label, entries: list[dict]) -> None:
        """재시작 첫 바퀴 판정. 지문이 그대로인데 시트 상태 칸이 DB와 다른 행은 WARNING (이번 바퀴는 그대로 둠).
        견적을 가진 행(DB 상태 QUOTE_HELD) 중 다시 견적 단계(입력중/확정 — 다음 바퀴부터 재견적·AI 재호출 대상)로 갈
        행이 restart_requote_guard 비율(기본 20%)을 넘고 RESTART_GUARD_MIN행 이상이면 ERROR + RestartGuardError."""
        held = [e for e in entries if not e["is_new"] and e["db_status"] in QUOTE_HELD]
        back = []
        for e in held:
            st = e.get("would") if e["protect"] else e["new_status"]
            if st in (ST_TYPING, ST_CONFIRMED):
                why = "지문 변경" if e["changed"] else f"상태 칸 {e['status_raw'] or '빈칸'!r} (DB {e['db_status']})"
                back.append(f"{e['rownum']}행 {why}")
        mism = [e for e in entries if e["protect"] and not e["unknown_status"]
                and (e["status"] or "") != (e["db_status"] or "")]
        if mism:
            logger.warning("sheet={} 재시작 첫 바퀴: 지문 그대로인데 상태 칸이 DB와 다른 행 {}개 — 이번 바퀴는 손대지 않음 ({})",
                           label, len(mism), ", ".join(f"{e['rownum']}행 DB {e['db_status'] or '사람처리'}→시트 "
                                                       f"{e['status_raw'] or '빈칸'}" for e in mism[:15])
                           + (" …" if len(mism) > 15 else ""))
        n, total = len(back), len(held)
        logger.info("sheet={} 재시작 첫 바퀴 보호: 지문 그대로 {}행은 상태·쓰기 없음, 견적 가진 행 {}개 중 다시 견적 단계 {}개",
                    label, sum(1 for e in entries if e["protect"]), total, n)
        guard = self.common.get("restart_requote_guard", RESTART_GUARD)
        if guard and total and n >= RESTART_GUARD_MIN and n / total > float(guard):
            msg = (f"재시작 후 대량 재견적 감지: sheet={label} 견적 가진 행 {total}개 중 {n}개({n / total:.0%})가 다시 견적 "
                   f"단계로 감 (기준 {float(guard):.0%}) → 중단 (시트 쓰기·AI 호출 없음, DB 되돌림). "
                   f"원인(열 설정·시트 되돌리기·상태 칸 일괄 수정 등) 확인 후 다시 시작. 의도한 변경이면 sheets.yaml "
                   f"common.restart_requote_guard 조정. 행: " + ", ".join(back[:20]) + (" …" if n > 20 else ""))
            logger.error(msg)
            notifier.error(f"[{label}] " + msg)
            raise RestartGuardError(msg)

    def month_start_check(self, key, label, title, values, scfg, today: date) -> None:
        """월초 점검: 감시 탭에 오늘 달 날짜 행이 없고 지난달 행만 있으면 매 폴링 WARNING (알림은 상태가 바뀔 때)."""
        col = scfg["columns"]["date"] - 1
        months = {m for row in values[scfg["data_start_row"] - 1:]
                  if col < len(row) and (m := date_cell_month(row[col], today))}
        ident = (key, "month_start")
        if today.month not in months and prev_month(today.month) in months:
            msg = f"당월 탭 갱신 필요(탭 '{title}'에 {today.month}월 행 없음)"
            logger.warning("sheet={} {}", label, msg)
            self.notify(ident, f"[{label}] {msg}")
        else:
            self.notify(ident, None)

    def notify(self, ident: tuple, msg: str | None, error: bool = False) -> None:
        """알림은 같은 내용을 반복하지 않음 — ident의 문구가 바뀔 때만 notifier로 (None = 해소, 기억만).
        error=True면 오류 문자(즉시), 아니면 경고 기록만 (문자 없음)."""
        sent = self.__dict__.setdefault("_notified", {})
        if sent.get(ident) == msg:
            return
        sent[ident] = msg
        if msg:
            (notifier.error if error else notifier.notify)(msg)

    def flush_writes(self) -> int:
        """defer_flush 모드: 이번 바퀴 watcher+pricer 쓰기를 시트당 batch_update 한 번으로. 쓴 칸 수 반환."""
        total = 0
        for key, snap in self.snapshots.items():
            writer = snap.pop("writer", None)
            if writer is None:
                continue
            try:
                written = writer.flush(snap["ws"], self.dry_run)
            except Exception as e:
                self.record_unwritten_ids(writer, snap.get("label", key))
                # 이 묶음(이번 바퀴 쓰기)은 버림 — writer는 위에서 이미 꺼냈고 잠금·열린 트랜잭션 없음 (DB는 watcher·pricer가
                # 이미 commit). 다음 바퀴에 watcher·pricer가 시트를 다시 읽고 판단해 다시 씀.
                if is_protected_error(e):   # ERROR·문자는 SheetWriter.flush(sheet_write_failed)가 남김
                    logger.warning("sheet={} 쓰기 {}건 버림 (보호 범위) → 다음 바퀴에 다시", snap.get("label", key), len(writer))
                else:
                    logger.exception("sheet={} 쓰기 실패 — {}건 버림, 다음 바퀴에 다시", snap.get("label", key), len(writer))
                continue
            self.record_unwritten_ids(writer, snap.get("label", key))
            total += written
            if len(writer) and not self.dry_run:
                logger.info("sheet={} 쓰기={}{}", snap.get("label", key), written,
                            f" (요청 {len(writer)}, 같은 칸 덮어씀·보류 {len(writer) - written})"
                            if written != len(writer) else "")
        return total

    @staticmethod
    def ship_first(scfg: dict, blk: dict, entries: list[dict], human: str | None, filed, quote: bool) -> bool:
        """시트 설정 ship_first_check: 묶음에 출고완료 TRUE 줄 + 작성자 없음 + 우리 기록에 명세표 없음(파일·명세표번호 칸·발행 상태)
        + 사람 확인 전 → True. 제외-월말일괄·수동처리·기존건·발행후수정·사람처리-명세표중복확인 묶음은 아님."""
        if quote or not scfg.get("ship_first_check") or blk["manual"] or human or filed:
            return False
        if not any(e["shipped"] == "TRUE" for e in entries):
            return False
        if any(e["ship_ack"] or e["legacy"] or e["unknown_status"] or e["statement_no"] or e["author"]
               for e in entries):
            return False
        return not any(e["new_status"] in (ST_SKIP, ST_POST_EDIT, ST_HUMAN_CHECK, ST_LEGACY, *ISSUED_STATES)
                       for e in entries)

    @staticmethod
    def inspection_pending(scfg: dict, blk: dict, entries: list[dict], human: str | None, filed, quote: bool) -> list[dict]:
        """시트 설정 inspection_check: 묶음 모든 품목 줄 발행 트리거(K) TRUE + 에이전트가 전환을 봄 + 그 밖의 발행 조건
        (사람 작성자·수동처리·기존건·파일·제외·발행 이후 아님)은 맞는데 견적확인필요·보류·동명확인인 줄 → 그 줄들 ([] = 해당 없음).
        입력중·확정(견적 중)인 줄만 남았으면 기다림 (안내 없음)."""
        if quote or not scfg.get("inspection_check") or blk["manual"] or human or filed:
            return []
        if any(e["legacy"] or e["unknown_status"] or e["trigger"] != "TRUE" for e in entries):
            return []
        if not any(e["flipped_at"] for e in entries):
            return []
        if any(e["new_status"] in (None, ST_SKIP, ST_PENDING, ST_POST_EDIT, ST_HUMAN_CHECK, ST_LEGACY, *ISSUED_STATES)
               for e in entries):
            return []
        return [e for e in entries if e["new_status"] in (ST_CHECK, ST_HCHECK)
                or (e["new_status"] or "").startswith(HOLD_PREFIX)]

    @staticmethod
    def issue_block_reason(blk: dict, entries: list[dict], human: str | None, ai: str,
                           trig_label: str = "작업완료") -> str | None:
        """트리거 칸(임가공 검수완료(K)·파이프 작업완료) 체크된 묶음이 발행 후보가 아닌 이유
        (None = 후보: 견적만 끝나면 명세표발행대기로 감)."""
        if blk["manual"]:
            return "수동처리"
        if human:
            return f"사람처리 (작성자 {human})"
        if any(e["legacy"] for e in entries):
            return "기존건"
        for e in entries:
            st = e["new_status"]
            if e.get("unknown_status"):
                return f"상태 칸 모르는 값 {e['status_raw']!r}"
            if st in (ST_SKIP, ST_HCHECK, ST_PENDING, ST_POST_EDIT, *ISSUED_STATES) or (st or "").startswith(HOLD_PREFIX):
                return st
            if e["author"]:
                return f"작성자 {e['author']}"
        if not all(e["trigger"] == "TRUE" for e in entries):
            return f"다른 줄 {trig_label} 대기"
        return None

    def record_unwritten_ids(self, writer: "SheetWriter", label: str = "") -> None:
        """flush 뒤: 새 row_id 중 시트에 못 쓴 것은 rows.id_unwritten=1, 들어간 것은 표시 지움 → commit
        (watcher·pricer는 이미 commit — 이 표시만 따로 확정해야 재시작 뒤에도 같은 행에 같은 ID를 다시 씀)."""
        if self.dry_run or not writer.new_ids:
            return
        bad = sorted(writer.unwritten_ids)
        good = sorted(writer.new_ids - writer.unwritten_ids)
        try:
            if bad:
                self.con.executemany("UPDATE rows SET id_unwritten=1 WHERE row_id=?", [(r,) for r in bad])
            if good:
                self.con.executemany("UPDATE rows SET id_unwritten=NULL WHERE row_id=? AND id_unwritten IS NOT NULL",
                                     [(r,) for r in good])
            self.con.commit()
        except sqlite3.Error as e:
            logger.warning("sheet={} 행ID 미기록 표시 실패: {}", label, e)
            return
        if bad:
            logger.warning("sheet={} 새 행ID {}개를 시트에 못 씀 ({}) → 다음 바퀴에 같은 행에 같은 ID로 다시 씀",
                           label, len(bad), ", ".join(bad[:10]))

    def reuse_unwritten_id(self, key: str, tab: str, row: list[str], cols: dict, hash_columns, taken) -> str | None:
        """ID 없는 행: 지난 바퀴에 부여했지만 시트에 못 쓴 ID 중 내용(지문)이 같은 것 → 그 ID (없으면 None)."""
        fp = fingerprint([row[cols[c] - 1].strip() if cols[c] - 1 < len(row) else "" for c in hash_columns])
        for (rid,) in self.con.execute(
                "SELECT row_id FROM rows WHERE sheet=? AND tab=? AND id_unwritten=1 AND fingerprint=?"
                " AND COALESCE(status, '') != ? ORDER BY first_seen, row_id", (key, tab, fp, ST_DELETED)):
            if rid not in taken:
                logger.info("sheet={} tab={} 시트에 못 썼던 행ID {} 다시 씀 (같은 내용 — 새 행 아님)", key, tab, rid)
                return rid
        return None

    def forget_unwritten(self, row_ids: list[str]) -> None:
        """시트에 한 번도 못 쓴 ID → DB에서 지움 (rows·job_quotes·알림 기록)."""
        args = [(r,) for r in row_ids]
        for table in ("rows", "job_quotes", "notified", "status_events"):
            try:
                self.con.executemany(f"DELETE FROM {table} WHERE row_id=?", args)
            except sqlite3.OperationalError:   # 그 표가 없는 DB
                pass

    def mark_deleted(self, key, label, tab, values, cols, data_start_row, seen_ids, gid=None) -> None:
        """이 탭에서 row_id가 더 이상 보이지 않는 행 → DB status '삭제됨' (이후 처리 안 함).
        메모 행으로 바뀌었어도 V열에 row_id가 남아 있으면 삭제가 아님. 다시 나타나면 process_sheet가 복원.
        같은 이름의 다른 탭('당월'을 '12월'로 바꾸고 새 '당월'을 만든 경우)의 행은 건드리지 않음 — 탭 gid로 구분."""
        id_col = cols["row_id"] - 1
        present = set(seen_ids)
        for row in values[data_start_row - 1:]:
            rid = (row[id_col] if id_col < len(row) else "").strip()
            if ROW_ID_RE.match(rid):
                present.add(rid)
        found = [(rid, unw) for rid, unw in self.con.execute(
            "SELECT row_id, id_unwritten FROM rows WHERE sheet=? AND tab=? AND COALESCE(status, '') != ?"
            " AND (tab_gid IS NULL OR tab_gid = ?)",
            (key, tab, ST_DELETED, gid)) if rid not in present]
        never = [rid for rid, unw in found if unw]   # 시트에 한 번도 못 쓴 ID (내용이 바뀌었거나 행이 지워짐)
        gone = [rid for rid, unw in found if not unw]
        if never:
            self.forget_unwritten(never)
            logger.info("sheet={} tab={} 시트에 못 썼던 행ID {}개 → DB에서 지움 (되돌림, 삭제됨 아님): {}", label, tab,
                        len(never), ", ".join(never[:10]))
        if not gone:
            return
        self.con.executemany("UPDATE rows SET status=?, deleted_at=? WHERE row_id=?",
                             [(ST_DELETED, now_iso(), rid) for rid in gone])
        logger.info("sheet={} tab={} 시트에서 사라진 행 {}개 → 삭제됨 ({})", label, tab, len(gone),
                    ", ".join(gone[:10]) + (" …" if len(gone) > 10 else ""))

    @staticmethod
    def human_priced(status: str, basis: str) -> bool:
        """사람이 확정한 단가가 적힌 행: 견적완료(사람수정/사람확인), 또는 그 단가를 유지한 채 재확인 중인 견적확인필요."""
        return status in (ST_QUOTED_EDIT, ST_QUOTED_OK) or (
            status == ST_CHECK and bool(RECHECK_RE.match(strip_block_tag(basis))))

    def post_quote_final(self, status: str, basis: str, rules: dict) -> bool:
        """견적완료 이후 변경 규칙 대상 행: 견적완료(자동·사람확인·사람수정)·명세표발행대기·발행후수정-확인·발행완료.
        post_quote_recheck가 켜져 있으면 사람 단가 유지 + 재확인 중인 견적확인필요도."""
        return status in (*QUOTED_STATES, ST_PENDING, ST_POST_EDIT, *ISSUED_STATES) or (
            bool(rules.get("post_quote_recheck")) and self.human_priced(status, basis))

    def post_quote_change(self, e: dict, cols: dict, price: str, rules: dict, stamp: str) -> dict | None:
        """견적완료 이후 행(post_quote_final)의 D·E·F·H·Q 변경 → 산출근거 끝에 '[변경 11/27 14:05: H -0.3 추가]'.
        None = 해당 없음 (변경 없음, 또는 지문 변경이 이 칸들이 아님 — 거래처 칸 등 → 예전 규칙).
        dict: changes(바뀐 칸 설명), recheck(견적확인필요로), reasons(재확인 사유), body(산출근거 본문 → 새 본문).
        사람 단가 행은 E·F 변경, 또는 H 변경량 ÷ 구경 ≥ human_recheck_chidae_ratio(0.4%, 구경 모르면 0.2mm)일 때만
        재확인 — D·Q 변경·그 미만 H는 단가·상태 유지 + 표시만.
        자동 견적 행은 post_quote_recheck(기본 켜짐)이면 '큰 변경' = D·E·F·Q 변경, 또는 H 변경(post_quote_chidae_ratio 0(기본)이면
        크기와 상관없이, 0보다 크면 |치대|÷구경 ≥ ratio 또는 ≥ mm, 구경 모르면 nodia_mm). Q는 지문(hash_columns)
        밖이라 지문이 그대로여도 watch_vals 비교로 잡는다. 큰 변경이 생기면:
        - 자동 견적 행(견적완료, 사람 라벨 없음) → requote: 입력중→확정을 거쳐 pricer가 재견적
          (AI 프롬프트에 '연마량 -0.5 추가됨, 치대 반영', high면 새 단가로 견적완료, 아니면 견적확인필요)
        - 사람 단가 행 → '[사양 변경 — 단가 재확인] 사람 단가 N 유지' / '[연마량 -0.5 추가(구경 대비 0.8%) — 단가 재확인]'
          + 견적확인필요. 예전 DB(watch_vals 없음)라 어느 칸인지 모름 → '[내용 변경 — 단가 재확인]'
        (ratio > 0일 때) 기준 미만 H 변경, 파일에 담긴 명세표발행대기·발행완료 행은 표시만 (발행후수정-확인은 post_edit_step).
        파일에 아직 안 담긴 명세표발행대기(담기 유예 중)는 e['pq_status'](명세표발행대기 전 상태)로 판정."""
        diff = e["watch_diff"]
        basis = e["row"][cols["basis"] - 1] if "basis" in cols else ""
        on = bool(rules.get("post_quote_recheck"))
        status = e.get("pq_status") or e["status"]
        human = on and self.human_priced(status, basis)
        auto = on and status == ST_QUOTED and not HUMAN_BASIS_RE.match(strip_block_tag(basis))
        reasons, notes = [], []
        if diff is None:  # 예전 DB: 어느 칸인지 모름
            if not (e["changed"] and e["items_changed"]):
                return None
            changes = ["내용(칸 모름)"]
            if human:
                reasons.append("내용 변경")
        else:
            spec = [f for f in REQUOTE_SPEC if f in diff]   # D·E·F·Q
            stock = WATCH_STOCK in diff
            other = e["changed"] and not (spec or stock)  # 지문은 바뀌었는데 사양·연마량 칸이 아님 (거래처 칸 등)
            if not human and (not diff or other):
                return None  # 자동 견적 행 → 예전 규칙 (재견적)
            if not diff and not other:
                return None
            changes = [change_desc(re.sub(r"\d", "", rowcol_to_a1(1, cols[f])), *diff[f])
                       for f in WATCH_FIELDS if f in diff]
            if other:  # 사람 단가 행은 어떤 내용 변경에도 AI 재견적으로 돌리지 않음 → 단가 유지 + 재확인
                changes.append("사양 칸 밖(거래처 등) 변경")
                reasons.append("내용 변경")
            if human and any(f in HUMAN_RECHECK_SPEC for f in spec):  # D·Q만 바뀌면 사람 행은 표시만
                reasons.append("사양 변경")
            if auto and spec:
                notes.append("사양 변경됨(" + ", ".join(
                    change_desc(re.sub(r"\d", "", rowcol_to_a1(1, cols[f])), *diff[f]) for f in spec)
                    + "), 바뀐 사양 반영")
            if (human or auto) and stock:
                def get(name):
                    i = cols.get(name)
                    return e["row"][i - 1] if i and i - 1 < len(e["row"]) else ""

                spec_text = get("spec_qty") if parse_dias(get("spec_qty")) else get("main_msg")
                desc, need = (human_stock_change if human else stock_change)(*diff[WATCH_STOCK], spec_text, rules)
                if need and human:
                    reasons.append(desc)
                elif need:
                    notes.append(stock_note(*diff[WATCH_STOCK], desc))
        recheck = bool(reasons)
        requote = None
        if notes:
            requote = {"note": "; ".join(notes), "old_price": re.sub(r"[\s,]", "", price or ""),
                       "kind": "사양 변경 재견적" if any(n.startswith("사양") for n in notes) else "연마량 반영 재견적"}
        keep = f" 사람 단가 {_fmt_price(price)} 유지" if price else ""
        tag = f"[변경 {stamp}: {', '.join(changes)}]"

        def body(rest: str) -> str:
            m = RECHECK_RE.match(rest)
            if recheck:  # 재확인 중인 행에 또 사유가 생기면 사유를 이어 붙임
                tail = rest[m.end():] if m else rest
                why = ", ".join(([m.group(1)] if m else []) + reasons)
                rest = f"[{why} — 단가 재확인]{keep}" + (f" | {tail}" if tail else "")
            return append_change_tag(rest, tag)

        return {"recheck": recheck, "reasons": reasons, "changes": changes, "body": body, "requote": requote}

    @staticmethod
    def item_text_changed(e: dict) -> bool:
        """발행(파일에 담긴) 뒤 Y열 글이 바뀜: 발행에 쓴 글과 다르고, 지난 바퀴에 본 글과도 다름 (같은 변경은 한 번만)."""
        now, issued, seen = e.get("item_text"), e.get("y_issued"), e.get("y_seen")
        return now is not None and issued is not None and seen is not None and now != issued and now != seen

    @staticmethod
    def item_text_mismatch(scfg: dict, blk: dict, entries: list[dict], human, filed, quote: bool,
                           item_col: bool) -> list[dict]:
        """K(발행 트리거) 켜진 견적 끝난 묶음(파일 전) 중 Y 글의 ' + ' 조각 수가 그 행 품목 수와 다른 줄."""
        from issuer.excel_upload import job_line_count
        from item_text import split_y

        if not item_col or quote or human or filed or blk["manual"]:
            return []
        if any(e["legacy"] or e["unknown_status"] or e["trigger"] != "TRUE" for e in entries):
            return []
        if not any(e["flipped_at"] for e in entries):
            return []
        if any(e["new_status"] not in (*QUOTED_STATES, ST_PENDING) for e in entries):
            return []
        out = []
        for e in entries:
            if not e.get("item_text"):
                continue
            cols = e["cols"]
            row = e["row"]
            get = (lambda name, row=row: row[cols[name] - 1].strip() if name in cols and cols[name] - 1 < len(row)
                   else "")
            try:
                n = job_line_count(get)
            except Exception:  # noqa: BLE001 — 줄 수를 모르면 판정 안 함 (발행기가 따로 막음)
                continue
            if len(split_y(e["item_text"])) != n:
                out.append(e)
        return out

    def post_edit_step(self, e: dict, status: str, filed: tuple | None, price_fields: list[str], cols: dict,
                       label: str, file_ids: frozenset | None = None) -> str:
        """발행후수정-확인 판정 → 이번 바퀴에 판정할 상태.
        - 발행후수정-확인인데 사람이 상태 칸에 '확인'(또는 비움) → 원래 상태(rows.pre_edit; 없으면 파일 묶음이
          마감됐으면 명세표발행완료(AI), 아니면 명세표발행대기)로 돌아가고 변경 설명을 지움.
        - 파일에 담긴 명세표발행대기·명세표발행완료(AI)·발행후수정-확인 행의 단가 칸(D·E·F·H, 파이프는 품목 칸)·거래처 칸이
          바뀌었거나, 파일에 담긴 묶음에 줄이 새로 붙음 → 재견적 없이 발행후수정-확인 + 변경 설명(rows.post_edit_note)
          누적. 단가 칸은 D·E·F·H·Q (PRICE_FIELDS).
        - '줄 추가(파일에 없음)'은 파일에 담긴 row_id 집합(file_ids)에 없는 줄일 때만 — 행 번호·처음 본 줄인지로 정하지 않음.
          (process_tab은 파일 밖 줄을 파일 묶음에 넣지 않으므로 보통은 안 생김. file_ids 없음 = 예전 기록 → 처음 본 줄)"""
        rid = e["row_id"]
        if e["db_status"] == ST_POST_EDIT and status == "":
            back = e["pre_edit"] or (ST_ISSUED if filed and filed[2] else ST_PENDING)
            logger.info("sheet={} {} client={} 발행후수정-확인 → 사람 확인 (상태 칸 {!r}) → {}", label,
                        rref(e["rownum"], rid), e["client_log"], e["status_raw"], back)
            self.con.execute("UPDATE rows SET pre_edit=NULL, post_edit_note=NULL WHERE row_id=?", (rid,))
            e["pre_edit"] = e["post_edit_note"] = None
            status = back
        if status in ISSUED_STATES or status == ST_POST_EDIT or (status == ST_PENDING and filed):
            descs = []
            diff = e["watch_diff"]
            if diff:
                descs = [change_desc(re.sub(r"\d", "", rowcol_to_a1(1, cols[f])), *diff[f])
                         for f in price_fields if f in diff]
            if e["changed"] and not descs:
                descs = ["내용 변경" if diff is None else "거래처 칸 변경"]
            if self.item_text_changed(e):
                descs.append(Y_CHANGE_DESC)
        elif filed and (rid not in file_ids if file_ids else e["is_new"]):
            descs = [NEW_LINE_NOTE]
            status = ST_ISSUED if filed[2] else ST_PENDING
        else:
            return status
        if status == ST_POST_EDIT and not e["post_edit_note"] and e["status_raw"] != ST_POST_EDIT:
            # 옛 '명세표발행대기-수정됨'이 적힌 행 → 새 이름으로, 설명은 옛 상태라고만
            descs = descs or ["예전 '수정됨' 상태"]
        if not descs:
            return status
        if status != ST_POST_EDIT:
            logger.warning("sheet={} row={} client={} {} 뒤 변경({}) → 발행후수정-확인 (재견적 안 함, 경리나라 명세표 수정 여부 "
                           "확인 후 상태 칸에 '확인')", label, rref(e["rownum"], rid), e["client_log"],
                           "파일 " + filed[0] + "에 담긴" if filed and status == ST_PENDING else status, ", ".join(descs))
            e["pre_edit"] = e["pre_edit"] or status
        notes = [x for x in (e["post_edit_note"] or "").split(", ") if x] + descs
        e["post_edit_note"] = ", ".join(notes[-POST_EDIT_NOTE_KEEP:])
        self.con.execute("UPDATE rows SET pre_edit=?, post_edit_note=? WHERE row_id=?",
                         (e["pre_edit"], e["post_edit_note"], rid))
        return ST_POST_EDIT

    def sync_quote_fp(self, row_id: str, fp: str) -> None:
        """재확인 표시한 행: pricer job_quotes 지문을 지금 내용으로 → 사람이 '확인'/비우면 적힌 단가로 사람확인."""
        if self.con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_quotes'").fetchone():
            self.con.execute("UPDATE job_quotes SET fp=? WHERE row_id=?", (fp, row_id))

    def decide_status(self, label, rownum, client, author, status, changed, age, settle, ai, skip_clients,
                      legacy=False, unregistered=False, homonym=False, filed=False):
        """None = 사람이 처리(상태 비움).

        client는 묶음 첫 행에서 해석한 거래처명(미등록이면 원문). 우선순위:
        제외-월말일괄 > 사람처리 > 발행후수정-확인·명세표발행대기(파일에 담김) > 보류-미등록 > 보류-동명 > 기존건-확인필요
        > 일반 규칙.

        발행후수정-확인은 사람이 '확인'할 때까지 유지 (판정은 post_edit_step — 여기 오는 changed는 늘 False).
        파일에 담긴 명세표발행대기는 그대로 (수정되면 post_edit_step이 발행후수정-확인으로).
        아직 파일에 안 담긴 명세표발행대기(담기 유예 중)는 견적완료 이후 변경 규칙 — 큰 변경이면 입력중 → 재견적.

        월말 일괄 거래처(skip_clients)는 작성자·기존건·완료/출고 여부와 무관하게 항상 '제외-월말일괄'.
        그 외: 작성자가 사람 값이면 기존건이어도 사람처리가 우선. '기존건-확인필요'는 작성자 빈칸인 기존건에만.
        (작성자 AI인 기존건은 아래 일반 규칙 — 발행 후보 여부는 work_end_flipped_at으로 이미 막혀 있음)
        changed·age는 묶음 단위 값(묶음 안 어느 행이든 변경 / 묶음 최신 last_change 이후 경과).
        """
        if skip_clients(client) if callable(skip_clients) else \
                any(s and s in (norm_text(client) or "") for s in skip_clients):
            # 월말 결산(month_end)으로 등록된 행(삼화연마 말일자 명세표)은 발행 상태를 그대로 — 발행 뒤 변경은 위 판정 결과
            return status if status in (*ISSUED_STATES, ST_POST_EDIT) else ST_SKIP
        if author and author != ai:
            return None
        if status == ST_POST_EDIT or (status == ST_PENDING and filed):
            return status
        if unregistered:
            return ST_UNREG
        if homonym:
            return ST_HOMONYM
        if legacy and not author:
            return ST_LEGACY
        if status in ISSUED_STATES:
            if changed:
                logger.warning("sheet={} {} client={} 발행후수정", label, rownum, client)
            return status
        if status in self.post_quote and not changed:
            return status
        # 신규/입력중/확정, 또는 견적 이후 단계에서 내용이 바뀐 행 → 안정화 규칙
        return ST_TYPING if age < settle else ST_CONFIRMED


class SkipClients:
    """월말 일괄 거래처 판정 (common.skip_clients). 공백 무시 포함 일치. 호닝파이프 시트는 config/pipe_rules.yaml
    month_end 거래처(이름·별칭)까지 더하고, 이름 뒤 날짜·메모('대성연마 12/10')와 1글자 차이('연성기공')도 월말 거래처로 본다
    — 월말 결산(month_end)이 잡는 행과 개별 발행에서 빠지는 행이 같아야 하므로 같은 판정(pipe_rules.match_name)."""

    def __init__(self, names, pipe: bool = False):
        import pipe_rules
        self.names = [str(n) for n in names if str(n or "").strip()]
        self.keys = [pipe_rules.compact(n) for n in self.names]
        self.pipe = pipe
        self.by_name: dict[str, str] = {}
        if pipe:
            self.by_name = {n: n for n in self.names}
            try:
                for c in (pipe_rules.load().get("month_end") or {}).get("clients") or []:
                    for n in [c.get("name"), c.get("official"), *(c.get("aliases") or [])]:
                        if n:
                            self.by_name[str(n)] = str(n)
            except Exception as e:  # noqa: BLE001 — 규칙 파일 문제로 감시가 멈추면 안 됨 (skip_clients만으로)
                logger.warning("pipe_rules.yaml 월말 거래처 읽기 실패 — skip_clients만 사용: {}", e)

    def __call__(self, client) -> bool:
        import pipe_rules
        key = pipe_rules.compact(client)
        if any(k and k in key for k in self.keys):
            return True
        return bool(self.pipe and pipe_rules.match_name(client, self.by_name)[0])

    def __iter__(self):
        return iter(self.names)


def run(once: bool = False, dry_run: bool = False) -> None:
    w = Watcher(load_config(), dry_run=dry_run)
    w.loop(once=once)
