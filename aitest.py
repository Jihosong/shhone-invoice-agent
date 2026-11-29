"""`agent.py ai test` — Claude API 연결 확인 (키·네트워크·프록시·한도).

순서: 설정(키 앞뒤 몇 글자만·SDK·주소·프록시) → api.anthropic.com DNS·TCP 443 연결 시간 → 짧은 호출 1번
(운영과 같은 모델, max_tokens 16, 재시도 없음, timeout 기본 45초) → 응답 시간·모델·토큰·request id 또는 오류와 원인 추정
→ logs/ai_calls.jsonl 오늘 기록 요약. 호출은 ai_calls.jsonl 에 source=aitest 로 남는다 (운영 일일 상한에는 안 셈).
종료 코드 0 = 호출 성공, 1 = 실패.
"""
from __future__ import annotations

import json
import os
import socket
import time
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

API_HOST = "api.anthropic.com"


def mask_key(key: str) -> str:
    if not key:
        return "(없음 — .env ANTHROPIC_API_KEY)"
    return f"{key[:7]}…{key[-4:]} ({len(key)}자)" if len(key) > 14 else f"(짧음 {len(key)}자 — 잘못된 키?)"


def proxies() -> dict:
    """httpx가 trust_env로 쓰는 프록시 (환경 변수 + Windows 인터넷 설정 레지스트리)."""
    import urllib.request

    try:
        return dict(urllib.request.getproxies())
    except Exception:  # noqa: BLE001
        return {}


def tcp_check(host: str, port: int = 443, timeout: float = 10) -> str:
    t0 = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        return f"DNS 실패: {e}"
    t_dns = time.monotonic() - t0
    addr = infos[0][4]
    t1 = time.monotonic()
    try:
        with socket.create_connection(addr[:2], timeout=timeout):
            pass
    except OSError as e:
        return f"DNS {t_dns * 1000:.0f}ms → {addr[0]} / TCP {port} 연결 실패: {type(e).__name__}: {e}"
    return f"DNS {t_dns * 1000:.0f}ms → {addr[0]} / TCP {port} 연결 {(time.monotonic() - t1) * 1000:.0f}ms"


def diagnose(exc) -> str:
    """예외 → 원인 추정 한 줄."""
    import anthropic

    if isinstance(exc, anthropic.APITimeoutError):
        return "시간 초과 — 연결은 됐지만 응답이 없음: 네트워크 불안정·프록시/보안 프로그램이 응답을 붙잡음·API 지연"
    if isinstance(exc, anthropic.APIConnectionError):
        return "연결 실패 — DNS·방화벽·프록시·인터넷 끊김 (위 DNS/TCP 결과 참고)"
    if isinstance(exc, anthropic.APIStatusError):
        code, msg = exc.status_code, str(getattr(exc, "message", exc)).lower()
        if code == 401:
            return "인증 실패 — API 키가 틀렸거나 폐기됨 (.env ANTHROPIC_API_KEY)"
        if code == 403:
            return "권한 없음 — 키의 조직/워크스페이스가 이 모델을 못 씀"
        if code == 400 and ("credit" in msg or "billing" in msg or "balance" in msg):
            return "크레딧·결제 한도 — console.anthropic.com 결제·사용 한도 확인"
        if code == 404:
            return "모델 없음 — 모델 이름 확인"
        if code == 429:
            return "요청 한도(rate limit) 초과 — 잠시 뒤 다시, 계속되면 사용 한도 확인"
        if code == 529 or code >= 500:
            return "Anthropic 쪽 일시 장애·과부하 — 잠시 뒤 다시"
        return f"API 오류 {code}"
    return f"알 수 없는 오류 {type(exc).__name__}"


def today_calls(path: Path, day: date | None = None) -> list[str]:
    """ai_calls.jsonl 오늘 기록 요약 줄들."""
    day = day or date.today()
    if not path.exists():
        return [f"{path.name}: 없음"]
    recs = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if str(r.get("ts", "")).startswith(day.isoformat()):
                recs.append(r)
    if not recs:
        return [f"오늘({day}) 기록 없음"]
    by_src = Counter(r.get("source") for r in recs)
    errs = [r for r in recs if r.get("error")]
    cost = sum(float(r.get("cost_usd") or 0) for r in recs)
    out = [f"오늘({day}) {len(recs)}건 ({', '.join(f'{k} {v}' for k, v in by_src.items())}) · 오류 {len(errs)}건"
           f" · ${cost:.4f} · 첫 {recs[0].get('ts', '')[11:]} 마지막 {recs[-1].get('ts', '')[11:]}"]
    for r in recs[-5:]:
        what = r.get("error") or (f"{r.get('stop_reason')} 입력 {r.get('input_tokens')} 출력 {r.get('output_tokens')}")
        out.append(f"  {r.get('ts', '')[11:]} {r.get('source')} {r.get('tag') or ''} → {what}")
    return out


def main(timeout: float = 45.0, out=print) -> int:
    import anthropic

    import pricer_ai
    from config.settings import settings

    key = settings.ANTHROPIC_API_KEY or os.environ.get("ANTHROPIC_API_KEY", "")
    base = os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com (기본)"
    px = proxies()
    out(f"키: {mask_key(key)}")
    out(f"SDK anthropic {anthropic.__version__} · 주소 {base} · 모델 {pricer_ai.MODEL}")
    out(f"운영 설정: timeout {pricer_ai.API_TIMEOUT:g}초 · 재시도 {pricer_ai.API_RETRIES}회")
    out("프록시: " + (", ".join(f"{k}={v}" for k, v in px.items()) if px else "없음 (환경 변수·인터넷 설정)"))
    host = urlsplit(os.environ["ANTHROPIC_BASE_URL"]).hostname if os.environ.get("ANTHROPIC_BASE_URL") else API_HOST
    out(f"네트워크: {tcp_check(host or API_HOST)}")

    client = pricer_ai.make_client(api_key=key, timeout=timeout, max_retries=0)
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "source": "aitest", "model": pricer_ai.MODEL,
           "tag": "ai test", "client": ""}
    t0 = time.monotonic()
    ok = False
    try:
        resp = client.messages.create(model=pricer_ai.MODEL, max_tokens=16,
                                      messages=[{"role": "user", "content": "연결 확인입니다. ok 한 단어로만 답하세요."}])
        dt = time.monotonic() - t0
        text = next((b.text for b in resp.content if getattr(b, "type", "") == "text"), "").strip()
        u = resp.usage
        rid = getattr(resp, "_request_id", None)
        out(f"결과: 성공 {dt:.2f}초 · 응답 모델 {resp.model} · {resp.stop_reason} · 입력 {u.input_tokens} 출력 "
            f"{u.output_tokens} 토큰 · request_id {rid} · 답 {text[:40]!r}")
        rec.update(request_id=rid, stop_reason=resp.stop_reason, input_tokens=u.input_tokens,
                   output_tokens=u.output_tokens, cost_usd=round(pricer_ai.call_cost(u), 6), seconds=round(dt, 2))
        ok = True
    except Exception as e:  # noqa: BLE001
        dt = time.monotonic() - t0
        code = getattr(e, "status_code", None)
        rid = getattr(getattr(e, "response", None), "headers", {}).get("request-id") if code else None
        out(f"결과: 실패 {dt:.2f}초 · {type(e).__name__}" + (f" {code}" if code else "") + f": {str(e)[:200]}"
            + (f" · request_id {rid}" if rid else ""))
        out(f"원인 추정: {diagnose(e)}")
        rec.update(error=f"{type(e).__name__} {code or ''} {str(e)[:150]}".strip(), cost_usd=0.0, seconds=round(dt, 2))
    try:
        pricer_ai.log_call(rec, pricer_ai.CALL_LOG)
    except OSError:
        pass
    out("ai_calls.jsonl:")
    for line in today_calls(pricer_ai.CALL_LOG):
        out("  " + line)
    return 0 if ok else 1
