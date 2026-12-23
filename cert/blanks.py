"""현장용 빈 양식을 드롭박스 빈성적서 폴더(config cert.blank_dir)에 최신으로 둠 — 에이전트 시작 때와 `cert blank` 때.

빈양식_<종류>_<버전>.pdf 10개 + 합본 빈양식_전체.pdf. 내용이 같으면 안 씀 (Dropbox 가 괜히 다시 올리지 않게),
옛 버전 파일은 이전버전\\ 으로 옮김. 열려 있는 등 못 쓰는 파일은 건너뛰고 errors 에 적음 — 다음 시작 때 다시.
"""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from cert import forms
from cert.watch import move

OLD_DIR = "이전버전"
ALL_NAME = "빈양식_전체.pdf"
_NAME = re.compile(r"빈양식_([A-Z]+)_v(\d+)(?:_\d+장)?\.pdf", re.IGNORECASE)


@dataclass
class Saved:
    files: list[Path] = field(default_factory=list)      # 폴더에 최신으로 있는 파일 (새로 쓴 것 + 그대로 둔 것)
    written: list[Path] = field(default_factory=list)
    moved: list[Path] = field(default_factory=list)      # 이전버전\ 안의 새 자리
    errors: list[str] = field(default_factory=list)


def blank_dir(cfg: dict | None) -> Path | None:
    """cert.blank_dir. 없으면 <Dropbox>\\00_AGENT\\성적서\\빈성적서, "" / false 면 끔(None)."""
    from issuer import handoff
    v = ((cfg or {}).get("cert") or {}).get("blank_dir")
    if v is None:
        return Path(handoff.DEFAULT_DIR) / "성적서" / "빈성적서"
    return Path(str(v).strip()) if v is not False and str(v).strip() else None


def file_name(kind: str, copies: int = 1) -> str:
    return f"빈양식_{kind}_{forms.versions(kind)[-1]}" + (f"_{copies}장" if copies > 1 else "") + ".pdf"


def save(folder: Path, kinds=tuple(forms.KINDS), copies: int = 1) -> Saved:
    """kinds 를 종류마다 한 파일로. 10종 전부·1장씩이면 합본도."""
    folder, out = Path(folder), Saved()
    folder.mkdir(parents=True, exist_ok=True)
    jobs = [(file_name(k, copies), [k]) for k in kinds]
    if copies == 1 and set(kinds) == set(forms.KINDS):
        jobs.append((ALL_NAME, list(forms.KINDS)))
    with tempfile.TemporaryDirectory(prefix="cert_blank_") as tmp:
        for name, ks in jobs:
            new, dst = forms.blank_pdf(Path(tmp) / name, ks, copies).read_bytes(), folder / name
            try:
                if not (dst.is_file() and dst.read_bytes() == new):
                    dst.write_bytes(new)
                    out.written.append(dst)
                out.files.append(dst)
            except OSError as e:
                out.errors.append(f"{name} 저장 실패 ({type(e).__name__})")
    for p in sorted(folder.glob("빈양식_*.pdf")):
        m = _NAME.fullmatch(p.name)
        kind = m and m[1].upper()
        if kind not in kinds or int(m[2]) >= int(forms.versions(kind)[-1][1:]):
            continue
        try:
            out.moved.append(move(p, folder / OLD_DIR))
        except OSError as e:
            out.errors.append(f"{p.name} 옮기기 실패 ({type(e).__name__})")
    return out


def at_start(cfg: dict) -> Saved | None:
    """에이전트 시작 때 한 번 (cert.enabled 와 상관없음). 실패해도 경고만 — 에이전트는 계속."""
    folder = blank_dir(cfg)
    if folder is None:
        return None
    try:
        if not folder.parent.is_dir():       # 드롭박스 없는 PC 에 엉뚱한 폴더를 만들지 않음
            logger.warning("성적서 빈 양식 저장 안 함 — 폴더 없음: {}", folder.parent)
            return None
        s = save(folder)
    except Exception:  # noqa: BLE001
        logger.exception("성적서 빈 양식 저장 실패 {}", folder)
        return None
    if s.written or s.moved:
        logger.info("성적서 빈 양식 {}: 새로 저장 {}개, 이전버전으로 {}개", folder, len(s.written), len(s.moved))
    for e in s.errors:
        logger.warning("성적서 빈 양식 {} — 다음 시작 때 다시", e)
    return s
