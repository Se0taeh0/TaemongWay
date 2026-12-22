"""Subscription quota file reader, human formatter, and threshold alert helpers."""
import datetime
import json
import math
import os
import re
import stat
import time


def _read_quota_file(data_dir, provider, slot, max_age=300):
    folder = data_dir / 'quota'
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        return None
    path = folder / f'{provider}-{slot}.json'
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 4096:
            return None
        data = json.loads(f.read(4097))
    if data.get('provider') != provider or data.get('account') != slot:
        return None
    pct, ts, reset = data.get('remaining_pct'), data.get('as_of'), data.get('reset_at')
    now = time.time()
    if not all(type(x) in (float, int) and math.isfinite(x) for x in (pct, ts)):
        return None
    if reset is not None and (type(reset) not in (float, int) or not math.isfinite(reset) or reset <= now):
        return None
    expiry = data.get('expires_at', ts + max_age)
    if type(expiry) not in (float, int) or not math.isfinite(expiry) or expiry <= now:
        return None
    if not 0 <= pct <= 100 or not 0 <= now - ts <= max_age:
        return None
    return data, now


def format_quota(data_dir, conf, provider, acc, kst):
    unknown = provider + ' 구독 잔량/초기화 미확인'
    enabled = conf.get('quota_providers')
    if not isinstance(enabled, list) or provider not in enabled or provider not in ('claude', 'codex', 'gemini', 'agy'):
        return unknown
    slot = acc if acc in ('A', 'B') else ('default' if provider == 'agy' else '')
    if not slot:
        return unknown
    try:
        res = _read_quota_file(data_dir, provider, slot, max_age=300)
        if not res:
            return unknown
        data, now = res
        pct, reset = data['remaining_pct'], data.get('reset_at')
        src = data.get('source', '')

        def fmt_reset(rv):
            if rv is None:
                return '초기화 미확인'
            if rv <= now:
                return '초기화 경과'
            return f'초기화 {datetime.datetime.fromtimestamp(rv, kst):%Y-%m-%d %H:%M} KST'

        if src == 'local_budget':
            base = f'{provider} 자체 추정 잔량'
        elif src in ('codex_session', 'claude_session'):
            base = f'{provider} 실제 구독 잔량 (최근 세션 기준)'
        elif src in ('command', 'agy_cli', 'claude_cli'):
            base = f'{provider} 실제 구독 잔량'
        else:
            base = f'{provider} 구독 잔량'
        wins = data.get('windows')
        if isinstance(wins, dict) and wins:
            parts = []
            for wk, wn in (('five_hour', '5시간'), ('weekly', '주간')):
                w = wins.get(wk)
                if isinstance(w, dict) and type(w.get('remaining_pct')) in (float, int) and 0 <= w['remaining_pct'] <= 100:
                    parts.append(f"{wn} {w['remaining_pct']:g}% ({fmt_reset(w.get('reset_at'))})")
            if parts:
                return base + (' (실제 구독 잔량 아님) · ' if src == 'local_budget' else ' · ') + ' · '.join(parts)
        return f"{base} {pct:g}%" + (' (실제 구독 잔량 아님)' if src == 'local_budget' else '') + f' · {fmt_reset(reset)}'
    except Exception:
        return unknown


def _quota_block(line):
    provider, _, detail = line.partition(' ')
    name = {'claude': '🟠 Claude', 'codex': '⚪ Codex', 'gemini': '🔵 Gemini',
            'agy': '🔵 Gemini (AGY)'}.get(provider, provider)
    if detail == '구독 잔량/초기화 미확인':
        return f'{name} · 미확인'
    # Keep the source and distinguish local estimates from subscription data.
    detail = detail.replace(' (실제 구독 잔량 아님)', '')
    # The report header already identifies the time zone.
    detail = re.sub(r'초기화 [0-9]{4}-([0-9]{2})-([0-9]{2} [0-9]{2}:[0-9]{2}) KST',
                    r'초기화 \1/\2', detail)
    for window in ('5시간', '주간'):
        detail = detail.replace(f' · {window} ', f'\n  {window} ')
    return f'{name} · {detail}' if detail else name


def format_usage(acc, rows, q_lines, delayed):
    """Format the relay's daily token counts and independent quota snapshots."""
    models = list(rows)
    inputs = sum(row[1] for row in models)
    outputs = sum(row[2] for row in models)
    lines = [f'📊 오늘 사용량 · 계정 {acc} · KST',
             f'총 {inputs + outputs:,} 토큰',
             f'입력 {inputs:,} · 출력 {outputs:,}']
    # Per-model counts stay in the usage table; the message shows totals only.
    if not models:
        lines.append('아직 집계된 사용량이 없어.')
    if delayed:
        lines.append('※ Codex·AGY는 작업 종료 후 집계돼.')
    if q_lines:
        lines.extend(['', '🔋 남은 한도'])
        lines.extend(_quota_block(line) for line in q_lines)
    return '\n'.join(lines)


def read_quota_utilization(data_dir, engine, account):
    slot = account if account in ('A', 'B') else 'default'
    try:
        res = _read_quota_file(data_dir, engine, slot, max_age=600)
        if not res:
            return None
        data, _ = res
        return max(0.0, min(1.0, 1.0 - float(data['remaining_pct']) / 100.0))
    except Exception:
        return None


def check_quota_alerts(data_dir, conf, acc, kst, kv_get, kv_set, notify_fn):
    """Send deduplicated low-quota alerts (<=10%, <=1%) once per reset window."""
    if conf.get('quota_alert', True) is False:
        return []
    enabled = conf.get('quota_providers')
    if not isinstance(enabled, list) or not enabled:
        return []
    sent = []
    for provider in enabled:
        if provider not in ('claude', 'codex', 'gemini', 'agy'):
            continue
        slot = acc if acc in ('A', 'B') else ('default' if provider == 'agy' else '')
        if not slot:
            continue
        try:
            res = _read_quota_file(data_dir, provider, slot, max_age=600)
        except Exception:
            res = None
        if not res:
            continue
        data, now = res
        pct = float(data['remaining_pct'])
        if pct > 10.0:
            continue
        level = '1' if pct <= 1.0 else '10'
        reset = data.get('reset_at')
        win_tag = str(int(reset)) if isinstance(reset, (int, float)) else datetime.datetime.fromtimestamp(now, kst).strftime('%Y-%m-%d')
        k = f'qalert:{provider}:{slot}:{level}'
        if kv_get(k) == win_tag:
            continue
        reset_txt = (
            f'초기화 {datetime.datetime.fromtimestamp(reset, kst):%m/%d %H:%M} KST'
            if isinstance(reset, (int, float)) and reset > now
            else '초기화 미확인'
        )
        msg = f'⚠️ {provider}({slot}) 구독 잔량 {pct:g}% (≤{level}%) · {reset_txt} — 소진 시 다른 모델로 자동 전환됨'
        try:
            notify_fn(msg)
            kv_set(k, win_tag)
            sent.append((provider, level))
        except Exception:
            pass
    return sent
