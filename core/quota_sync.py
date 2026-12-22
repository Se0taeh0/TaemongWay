"""Non-AI quota sync helper: builds DATA/quota/<provider>-<account>.json safely."""
import contextlib, datetime, json, os, re, shutil, sqlite3, subprocess, tempfile, time
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')


def _next_kst_midnight(now_dt):
    nxt = (now_dt + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def _parse_reset_ts(tail):
    if not tail:
        return None
    m_iso = re.search(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))', tail)
    if m_iso:
        try:
            dt = datetime.datetime.fromisoformat(m_iso.group(1).replace('Z', '+00:00'))
            return dt.timestamp()
        except ValueError:
            pass
    m_kst = re.search(r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s*KST', tail, re.I)
    if m_kst:
        try:
            dt = datetime.datetime.strptime(m_kst.group(1), '%Y-%m-%d %H:%M').replace(tzinfo=KST)
            return dt.timestamp()
        except ValueError:
            pass
    return None


def _sanitized_env(extra_path=''):
    base_path = f"{Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:/bin"
    if extra_path:
        base_path = f'{extra_path}:{base_path}'
    env = {'HOME': str(Path.home()), 'PATH': base_path, 'LANG': 'C.UTF-8'}
    for k in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def parse_agy_usage(text, now_ts=None):
    now = float(now_ts) if now_ts is not None else None
    windows = {}
    for ln in (text or '').splitlines():
        low = ln.lower()
        if 'gemini models' not in low or 'remaining' not in low:
            continue
        m = re.search(r'(\d+(?:\.\d+)?)%(.*)', ln, re.I)
        if not m:
            continue
        pct = float(m.group(1))
        if not 0.0 <= pct <= 100.0:
            continue
        reset = _parse_reset_ts(m.group(2))
        if now is not None and reset is not None and reset <= now:
            reset = None
        if 'five hour' in low:
            windows['five_hour'] = {'remaining_pct': pct, 'reset_at': reset}
        elif 'weekly' in low:
            windows['weekly'] = {'remaining_pct': pct, 'reset_at': reset}
    return windows


def parse_codex_rate_limits(text, now_ts=None):
    now = time.time() if now_ts is None else float(now_ts)
    latest = None
    latest_ts = None
    for ln in (text or '').splitlines():
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if obj.get('type') != 'event_msg' or not isinstance(obj.get('payload'), dict):
            continue
        pl = obj['payload']
        if pl.get('type') != 'token_count' or not isinstance(pl.get('rate_limits'), dict):
            continue
        rl = pl['rate_limits']
        wins = {}
        for key in ('primary', 'secondary'):
            item = rl.get(key)
            if not isinstance(item, dict) or item.get('used_percent') is None:
                continue
            try:
                used = float(item['used_percent'])
            except (TypeError, ValueError):
                continue
            rem = round(max(0.0, min(100.0, 100.0 - used)), 1)
            raw_r = item.get('resets_at')
            reset = float(raw_r) if raw_r is not None else None
            if reset is not None and reset <= now:
                continue
            mins = item.get('window_minutes')
            wname = 'five_hour' if mins == 300 or key == 'primary' else ('weekly' if mins == 10080 or key == 'secondary' else key)
            wins[wname] = {'remaining_pct': rem, 'reset_at': reset}
        if wins:
            latest = wins
            latest_ts = obj.get('timestamp')
    return latest, latest_ts


def read_codex_session_quota(sessions_dir, now_ts=None):
    base = Path(sessions_dir)
    if not base.is_dir():
        return None, None
    dated = []
    for p in base.rglob('*.jsonl'):
        try:
            dated.append((p.stat().st_mtime, p))
        except OSError:
            continue
    dated.sort(key=lambda x: x[0], reverse=True)
    for _, f in dated[:5]:
        try:
            sz = f.stat().st_size
            if sz > 131072:
                with f.open('rb') as fh:
                    fh.seek(sz - 131072)
                    tail = fh.read().decode(errors='replace')
                wins, ts = parse_codex_rate_limits(tail, now_ts)
                if wins:
                    return wins, ts
            wins, ts = parse_codex_rate_limits(f.read_text(errors='replace'), now_ts)
            if wins:
                return wins, ts
        except OSError:
            continue
    return None, None


def parse_claude_quota_limits(text, now_ts=None):
    now = time.time() if now_ts is None else float(now_ts)
    windows = {}
    for ln in (text or '').splitlines():
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        ql = obj.get('quotaLimits')
        if not isinstance(ql, dict):
            continue
        raw_r = ql.get('resetsAt')
        reset = float(raw_r) if raw_r is not None else None
        if reset is not None and reset <= now:
            continue
        pct = None
        if ql.get('status') == 'rejected':
            pct = 0.0
        elif ql.get('utilization') is not None:
            try:
                pct = round(max(0.0, min(100.0, 100.0 * (1.0 - float(ql['utilization'])))), 1)
            except (TypeError, ValueError):
                pct = None
        if pct is None:
            continue
        rlt = str(ql.get('rateLimitType') or '')
        if 'five' in rlt:
            wname = 'five_hour'
        elif 'seven' in rlt or 'week' in rlt:
            wname = 'weekly'
        else:
            wname = 'five_hour'
        windows[wname] = {'remaining_pct': pct, 'reset_at': reset}
    return windows


def read_claude_session_quota(claude_dir, now_ts=None):
    base = Path(claude_dir)
    if base.is_symlink() or not base.is_dir():
        return None
    dated = []
    for p in base.rglob('*.jsonl'):
        try:
            if p.is_symlink():
                continue
            dated.append((p.stat().st_mtime, p))
        except OSError:
            continue
    dated.sort(key=lambda x: x[0], reverse=True)
    for _, f in dated[:5]:
        try:
            sz = f.stat().st_size
            if sz > 131072:
                with f.open('rb') as fh:
                    fh.seek(sz - 131072)
                    tail = fh.read().decode(errors='replace')
                wins = parse_claude_quota_limits(tail, now_ts)
                if wins:
                    return wins
            wins = parse_claude_quota_limits(f.read_text(errors='replace'), now_ts)
            if wins:
                return wins
        except OSError:
            continue
    return None


def parse_claude_usage(text, now_ts=None):
    """Parse `claude -p /usage` lines such as
    'Current session: 7% used · 27m of 5h · resets Dec 17, 8:50pm (Asia/Seoul)'."""
    now = time.time() if now_ts is None else float(now_ts)
    windows = {}
    for ln in (text or '').splitlines():
        m = re.match(r'\s*Current (session|week \(all models\)):\s*(\d+(?:\.\d+)?)% used(.*)', ln, re.I)
        if not m or not 0.0 <= float(m.group(2)) <= 100.0:
            continue
        reset = None
        r = re.search(r'resets (?:([A-Za-z]{3})[a-z]* (\d{1,2}),? (?:at )?)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*\(([^)]+)\)', m.group(3), re.I)
        if r:
            try:
                here = datetime.datetime.fromtimestamp(now, ZoneInfo(r.group(6)))
                hour = int(r.group(3)) % 12 + (12 if r.group(5).lower() == 'pm' else 0)
                dt = here.replace(hour=hour, minute=int(r.group(4) or 0), second=0, microsecond=0)
                if r.group(1):
                    month = 'jan feb mar apr may jun jul aug sep oct nov dec'.split().index(r.group(1).lower()) + 1
                    dt = dt.replace(month=month, day=int(r.group(2)))
                    if dt < here - datetime.timedelta(days=180):
                        dt = dt.replace(year=dt.year + 1)
                elif dt <= here:
                    dt += datetime.timedelta(days=1)
                reset = dt.timestamp() if dt.timestamp() > now else None
            except (ValueError, KeyError, OSError):
                reset = None
        name = 'five_hour' if m.group(1).lower() == 'session' else 'weekly'
        windows[name] = {'remaining_pct': round(100.0 - float(m.group(2)), 1), 'reset_at': reset}
    return windows


def _atomic_write(path, payload):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.q_', suffix='.tmp')
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def sync(data_dir, conf, acc, run_fn=None):
    data_dir = Path(data_dir)
    qdir = data_dir / 'quota'
    now_dt = datetime.datetime.now(KST)
    now_ts = time.time()
    today = str(now_dt.date())
    enabled = conf.get('quota_providers') or []
    cmds = conf.get('quota_commands') or {}
    budgets = conf.get('daily_budget_tokens') or {}
    fn = run_fn or subprocess.run
    updated = {}
    with contextlib.closing(sqlite3.connect(data_dir / 'state.db', timeout=5)) as db:
        rows = db.execute(
            'select model, coalesce(sum(coalesce(inputs,0)+coalesce(outputs,0)),0) from usage where day=? and account=? group by model',
            (today, acc),
        ).fetchall()
    for provider in enabled:
        if provider not in ('claude', 'codex', 'gemini', 'agy'):
            continue
        if provider in ('claude', 'codex') and acc not in ('A', 'B'):
            continue
        slot = acc if acc in ('A', 'B') else 'default'
        pct = reset_at = src = windows = None
        cmd = cmds.get(provider)
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) and '.hermes' not in x for x in cmd):
            try:
                p = fn(cmd, input='', capture_output=True, text=True, timeout=10, env=_sanitized_env())
                if p.returncode == 0 and p.stdout.strip():
                    d = json.loads(p.stdout.strip().splitlines()[-1])
                    pct = float(d['remaining_pct'])
                    raw_r = d.get('reset_at')
                    reset_at = float(raw_r) if raw_r is not None else None
                    if isinstance(d.get('windows'), dict):
                        windows = d['windows']
                    src = 'command'
            except Exception:
                pct = None
        elif provider == 'agy':
            try:
                agy_env = _sanitized_env()
                agy_bin = shutil.which('agy', path=agy_env['PATH']) or 'agy'
                p = fn([agy_bin, 'usage'], input='', capture_output=True, text=True, timeout=15, env=agy_env)
                if p.returncode == 0 and p.stdout.strip():
                    windows = parse_agy_usage(p.stdout, now_ts)
                    if windows:
                        first_min = min(windows.values(), key=lambda w: w['remaining_pct'])
                        pct = first_min['remaining_pct']
                        reset_at = first_min['reset_at']
                        src = 'agy_cli'
                    else:
                        windows = None
            except Exception:
                pct = None
        elif provider == 'codex':
            c_dirs = conf.get('codex_session_dirs') if isinstance(conf.get('codex_session_dirs'), dict) else {}
            s_dir = Path(c_dirs[acc]) if acc in c_dirs else (data_dir / 'login' / acc / 'codex' / 'sessions')
            windows, _ = read_codex_session_quota(s_dir, now_ts)
            if windows:
                first_min = min(windows.values(), key=lambda w: w['remaining_pct'])
                pct = first_min['remaining_pct']
                reset_at = first_min['reset_at']
                src = 'codex_session'
        elif provider == 'claude':
            cl_dirs = conf.get('claude_session_dirs') if isinstance(conf.get('claude_session_dirs'), dict) else {}
            s_dir = Path(cl_dirs[acc]) if acc in cl_dirs else (data_dir / 'login' / acc / 'projects')
            login = data_dir / 'login' / acc
            if (login / '.credentials.json').is_file():
                try:
                    cl_env = dict(_sanitized_env(), CLAUDE_CONFIG_DIR=str(login))
                    cl_bin = shutil.which('claude', path=cl_env['PATH']) or 'claude'
                    p = fn([cl_bin, '-p', '/usage', '--output-format', 'text', '--no-session-persistence'],
                           input='', capture_output=True, text=True, timeout=20, env=cl_env, cwd=str(data_dir))
                    if p.returncode == 0:
                        windows = parse_claude_usage(p.stdout, now_ts) or None
                except Exception:
                    windows = None
            live = bool(windows)
            if not windows:
                windows = read_claude_session_quota(s_dir, now_ts)
            if windows:
                first_min = min(windows.values(), key=lambda w: w['remaining_pct'])
                pct = first_min['remaining_pct']
                reset_at = first_min['reset_at']
                src = 'claude_cli' if live else 'claude_session'
        if pct is None and isinstance(budgets.get(provider), int) and budgets[provider] > 0:
            used = sum(tot for m, tot in rows if str(m).startswith(provider + ':'))
            pct = round(max(0.0, 100.0 * (1.0 - used / budgets[provider])), 1)
            reset_at = _next_kst_midnight(now_dt)
            src = 'local_budget'
        if pct is not None and 0.0 <= pct <= 100.0 and (reset_at is None or reset_at > now_ts):
            try:
                ttl = max(600, int(conf.get('quota_ttl_s') or 600))
            except (TypeError, ValueError):
                ttl = 600
            payload = {
                'provider': provider,
                'account': slot,
                'remaining_pct': pct,
                'as_of': now_ts,
                'expires_at': now_ts + ttl,
                'reset_at': reset_at,
                'source': src,
            }
            if windows:
                payload['windows'] = windows
            _atomic_write(qdir / f'{provider}-{slot}.json', payload)
            updated[provider] = payload
    return updated


if __name__ == '__main__':
    base = Path(__file__).resolve().parent.parent
    data = (base / os.environ.get('RELAY_DATA', 'data')).resolve()
    conf = json.loads((data / 'routes.json').read_text())
    acc = os.getenv('RELAY_ACCOUNT_LABEL', 'default')
    print(json.dumps(sync(data, conf, acc), ensure_ascii=False))
