#!/usr/bin/env python3
"""Standalone, zero-dependency web dashboard for Taemong-gateway.

Strictly read-only against SQLite state/history DBs (?mode=ro) so it never
contends with or blocks the running relay service. Defaults to 127.0.0.1:8787.
"""
from __future__ import annotations

import argparse
import datetime
import hmac
import http.cookies
import ipaddress
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_BASE_DIR = str(pathlib.Path(__file__).resolve().parent)
_CORE_DIR = os.path.join(_BASE_DIR, 'core')
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
from store import SECRET_RE, redact  # noqa: E402

KST = datetime.timezone(datetime.timedelta(hours=9))


def _is_loopback_host(host: str) -> bool:
    h = (host or '').strip().strip('[]')
    if not h:
        return False
    if h.lower() in ('localhost', '127.0.0.1', '::1'):
        return True
    try:
        return bool(ipaddress.ip_address(h).is_loopback)
    except ValueError:
        return False


def validate_config(host: str, allow_control: bool, token: str) -> None:
    tok = (token or '').strip()
    if (allow_control or not _is_loopback_host(host)) and not tok:
        raise SystemExit(
            'Refusing to start dashboard without DASHBOARD_TOKEN (--token) '
            'when --allow-control is enabled or --host is non-loopback.'
        )
    if tok and ('\r' in tok or '\n' in tok or ';' in tok):
        raise SystemExit('Invalid characters in DASHBOARD_TOKEN')


def _parse_host_header(raw_host: str) -> tuple[str, int | None] | None:
    s = (raw_host or '').strip()
    if not s or any(ch.isspace() for ch in s) or '@' in s or '/' in s or '\\' in s:
        return None
    try:
        u = urllib.parse.urlsplit(f'http://{s}')
        port = u.port
    except ValueError:
        return None
    if u.path or u.query or u.fragment or u.username is not None or u.password is not None:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    host = (u.hostname or '').strip('[]').lower()
    if not host:
        return None
    return host, port


def _ro_connect(path: pathlib.Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    try:
        con = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _safe_query(con: sqlite3.Connection | None, sql: str, params=()) -> list[sqlite3.Row]:
    if con is None:
        return []
    try:
        return con.execute(sql, params).fetchall()
    except sqlite3.Error:
        return []


def _load_json(path: pathlib.Path, default):
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


class DashboardData:
    def __init__(
        self,
        base_dir: pathlib.Path,
        data_dir: pathlib.Path | None = None,
        service_name: str | None = None,
        allow_control: bool = False,
    ):
        self.base_dir = pathlib.Path(base_dir).resolve()
        if data_dir is None:
            env_data = os.environ.get('RELAY_DATA', 'data')
            data_dir = pathlib.Path(env_data) if os.path.isabs(env_data) else self.base_dir / env_data
        self.data_dir = pathlib.Path(data_dir).resolve()
        self.service_name = service_name or os.environ.get('RELAY_SERVICE', 'taemong-gateway.service')
        self.allow_control = bool(allow_control)

    @property
    def state_db(self) -> pathlib.Path:
        return self.data_dir / 'state.db'

    @property
    def history_db(self) -> pathlib.Path:
        return self.data_dir / 'history.sqlite3'

    def routes(self) -> dict:
        data = _load_json(self.data_dir / 'routes.json', {})
        return data if isinstance(data, dict) else {}

    def jobs_config(self) -> list[dict]:
        data = _load_json(self.base_dir / 'jobs.json', {})
        jobs = data.get('jobs') if isinstance(data, dict) else []
        return jobs if isinstance(jobs, list) else []

    def room_label(self, raw_room: str, routes: dict | None = None) -> str:
        routes = routes if routes is not None else self.routes()
        if not raw_room:
            return '-'
        s = str(raw_room)
        if s.startswith('global:'):
            return 'Global (Owner)'
        parts = s.split(':')
        if len(parts) >= 2:
            chat, topic = parts[0], parts[1]
            guest = str(routes.get('guest_chat') or '')
            if guest and chat == guest:
                return f'Guest #{topic}'
            rooms_cfg = routes.get('rooms') if isinstance(routes.get('rooms'), dict) else {}
            rinfo = rooms_cfg.get(f'{chat}:{topic}') or rooms_cfg.get(topic)
            if isinstance(rinfo, dict) and rinfo.get('name'):
                return f"{rinfo['name']} (#{topic})"
            return f'Topic #{topic}'
        return s

    def service_status(self) -> dict:
        info = {
            'service': self.service_name,
            'active_state': 'unknown',
            'sub_state': '',
            'main_pid': 0,
            'memory_mb': None,
            'started_ts': None,
            'uptime_s': None,
            'control_enabled': self.allow_control,
        }
        try:
            env = dict(os.environ)
            uid = os.getuid()
            env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{uid}')
            env.setdefault('DBUS_SESSION_BUS_ADDRESS', f"unix:path={env['XDG_RUNTIME_DIR']}/bus")
            proc = subprocess.run(
                [
                    'systemctl', '--user', 'show', self.service_name,
                    '--property=ActiveState,SubState,MainPID,MemoryCurrent,ActiveEnterTimestampMonotonic',
                ],
                capture_output=True, text=True, timeout=3, env=env,
            )
            if proc.returncode == 0:
                props = {}
                for ln in proc.stdout.splitlines():
                    if '=' in ln:
                        k, v = ln.split('=', 1)
                        props[k.strip()] = v.strip()
                info['active_state'] = props.get('ActiveState', 'unknown')
                info['sub_state'] = props.get('SubState', '')
                try:
                    info['main_pid'] = int(props.get('MainPID', '0') or 0)
                except ValueError:
                    pass
                mem = props.get('MemoryCurrent', '')
                if mem.isdigit() and int(mem) < 2**60:
                    info['memory_mb'] = round(int(mem) / (1024 * 1024), 1)
                mono_us = props.get('ActiveEnterTimestampMonotonic', '')
                if mono_us.isdigit() and int(mono_us) > 0 and info['active_state'] == 'active':
                    uptime = max(0, int(time.monotonic() - int(mono_us) / 1_000_000))
                    info['uptime_s'] = uptime
                    info['started_ts'] = int(time.time() - uptime)
        except Exception:
            pass
        return info

    def quotas(self) -> list[dict]:
        qdir = self.data_dir / 'quota'
        items = []
        if qdir.is_dir():
            for p in sorted(qdir.glob('*.json')):
                obj = _load_json(p, None)
                if not isinstance(obj, dict):
                    continue
                windows = obj.get('windows') if isinstance(obj.get('windows'), dict) else {}
                items.append({
                    'file': p.name,
                    'provider': str(obj.get('provider') or p.stem.split('-')[0]),
                    'account': str(obj.get('account') or ''),
                    'remaining_pct': obj.get('remaining_pct'),
                    'reset_at': obj.get('reset_at'),
                    'as_of': obj.get('as_of'),
                    'source': str(obj.get('source') or ''),
                    'windows': windows,
                })
        return items

    def overview(self) -> dict:
        routes = self.routes()
        now = time.time()
        today = str(datetime.datetime.now(KST).date())
        svc = self.service_status()
        quotas = self.quotas()

        active_tasks = 0
        reply_queued = 0
        inbound_pending = 0
        today_calls = 0
        today_in = 0
        today_out = 0
        sessions_count = 0
        recent_errors = 0

        con = _ro_connect(self.state_db)
        try:
            rows = _safe_query(con, "select count(*) as c from tasks where state in ('running','approval','approved','executing','stopping','delivery')")
            if rows:
                active_tasks = int(rows[0]['c'] or 0)
            rows = _safe_query(con, "select count(*) as c from reply_queue where state in ('ready','retry','sending')")
            if rows:
                reply_queued = int(rows[0]['c'] or 0)
            rows = _safe_query(con, "select count(*) as c from inbound where state in ('queued','running','effect')")
            if rows:
                inbound_pending = int(rows[0]['c'] or 0)
            rows = _safe_query(con, 'select count(*) as c, sum(coalesce(inputs,0)) as i, sum(coalesce(outputs,0)) as o from usage where day=?', (today,))
            if rows:
                today_calls = int(rows[0]['c'] or 0)
                today_in = int(rows[0]['i'] or 0)
                today_out = int(rows[0]['o'] or 0)
            rows = _safe_query(con, 'select count(*) as c from sessions')
            if rows:
                sessions_count = int(rows[0]['c'] or 0)
            rows = _safe_query(con, "select count(*) as c from tasks where state in ('failed','unknown')")
            if rows:
                recent_errors = int(rows[0]['c'] or 0)
        finally:
            if con:
                con.close()

        return {
            'now': now,
            'today': today,
            'service': svc,
            'counts': {
                'active_tasks': active_tasks,
                'reply_queued': reply_queued,
                'inbound_pending': inbound_pending,
                'sessions': sessions_count,
                'today_calls': today_calls,
                'today_in': today_in,
                'today_out': today_out,
                'unknown_or_failed_tasks': recent_errors,
            },
            'default_route': routes.get('default') or {},
            'fast_chat_route': routes.get('fast_chat_route') or {},
            'quotas': quotas,
        }

    def rooms(self) -> dict:
        routes = self.routes()
        default_route = routes.get('default') if isinstance(routes.get('default'), dict) else {}
        rooms_cfg = routes.get('rooms') if isinstance(routes.get('rooms'), dict) else {}
        share_set = set(str(x) for x in (routes.get('share_rooms') or []))
        guest_chat = str(routes.get('guest_chat') or '')
        allowed_chats = [str(c) for c in (routes.get('allowed_chats') or [])]
        primary_chat = next((c for c in allowed_chats if c != guest_chat), allowed_chats[0] if allowed_chats else '')

        room_map: dict[str, dict] = {}

        def ensure(scope_key: str, topic: str = '', chat: str = ''):
            if scope_key not in room_map:
                raw_cfg = rooms_cfg.get(f'{chat}:{topic}') or rooms_cfg.get(topic)
                cfg_entry = raw_cfg if isinstance(raw_cfg, dict) else {}
                base_room = f'{chat}:{topic}' if chat and topic else scope_key
                room_map[scope_key] = {
                    'scope': scope_key,
                    'room': base_room,
                    'chat': chat,
                    'topic': topic,
                    'label': self.room_label(scope_key, routes),
                    'is_guest': bool(guest_chat and chat == guest_chat),
                    'shared': base_room in share_set or bool(
                        routes.get('share_all_topics') is True and chat in allowed_chats and chat != guest_chat
                        and topic.isdigit() and topic != '0'
                        and topic not in {str(t) for t in (routes.get('excluded_share_topics') or ())}),
                    'engine': cfg_entry.get('engine') or default_route.get('engine') or '',
                    'model': cfg_entry.get('model') or default_route.get('model') or '',
                    'mode': str(routes.get('default_mode') or 'research'),
                    'session_id': None,
                    'session_updated': None,
                    'last_task': None,
                    'task_count': 0,
                    'usage_calls': 0,
                    'usage_tokens': 0,
                }
            return room_map[scope_key]

        owner_id = str(routes.get('owner_id') or '')
        for cfg_key in rooms_cfg:
            kstr = str(cfg_key)
            if ':' in kstr:
                r_chat, r_topic = kstr.split(':', 1)
            else:
                r_chat, r_topic = primary_chat, kstr
            if r_chat:
                sc = f'{r_chat}:{r_topic}:owner-{owner_id}' if owner_id else f'{r_chat}:{r_topic}'
                ensure(sc, r_topic, r_chat)

        con = _ro_connect(self.state_db)
        try:
            for row in _safe_query(con, "select k, v from kv where k like 'model:%' or k like 'mode:%'"):
                k, v = row['k'], row['v']
                prefix, sc = k.split(':', 1)
                parts = sc.split(':')
                chat, topic = (parts[0], parts[1]) if len(parts) >= 2 else ('', '')
                entry = ensure(sc, topic, chat)
                if prefix == 'mode' and v:
                    entry['mode'] = str(v)
                elif prefix == 'model' and v:
                    try:
                        m = json.loads(v)
                        if isinstance(m, dict):
                            entry['engine'] = m.get('engine') or entry['engine']
                            entry['model'] = m.get('model') or entry['model']
                    except ValueError:
                        pass

            for row in _safe_query(con, 'select room, engine, session_id, updated from sessions'):
                sc = str(row['room'])
                parts = sc.split(':')
                chat, topic = (parts[0], parts[1]) if len(parts) >= 2 else ('', '')
                entry = ensure(sc, topic, chat)
                entry['session_id'] = str(row['session_id'] or '')[:20]
                entry['session_updated'] = row['updated']

            latest_journal_at: dict[str, float] = {}
            for jrow in _safe_query(
                con,
                'select j.room, j.at from journal j '
                'join ('
                '  select j2.room as room, max(j2.rowid) as max_rid '
                '  from journal j2 '
                '  join (select room, max(n) as max_n from tasks group by room) agg '
                '    on j2.room = agg.room and j2.n = agg.max_n '
                '  group by j2.room'
                ') lj on j.rowid = lj.max_rid',
            ):
                latest_journal_at[str(jrow['room'])] = jrow['at']

            seen_task_rooms: set[str] = set()
            for row in _safe_query(
                con,
                'select t.room, agg.cnt, t.n, t.state, t.mode '
                'from (select room, count(*) as cnt, max(n) as max_n from tasks group by room) agg '
                'join tasks t on t.room = agg.room and t.n = agg.max_n '
                'order by t.rowid desc',
            ):
                sc = str(row['room'])
                if sc in seen_task_rooms:
                    continue
                seen_task_rooms.add(sc)
                parts = sc.split(':')
                chat, topic = (parts[0], parts[1]) if len(parts) >= 2 else ('', '')
                entry = ensure(sc, topic, chat)
                entry['task_count'] = int(row['cnt'] or 0)
                entry['last_task'] = {
                    'n': row['n'],
                    'state': row['state'],
                    'mode': row['mode'],
                    'at': latest_journal_at.get(sc),
                }

            for row in _safe_query(con, 'select room, count(*) as c, sum(coalesce(inputs,0)+coalesce(outputs,0)) as tok from usage group by room'):
                raw = str(row['room'])
                parts = raw.split(':')
                chat, topic = (parts[0], parts[1]) if len(parts) >= 2 else ('', '')
                matched = next((v for v in room_map.values() if v['room'] == raw or v['scope'] == raw), None)
                if matched is None:
                    matched = ensure(raw, topic, chat)
                matched['usage_calls'] += int(row['c'] or 0)
                matched['usage_tokens'] += int(row['tok'] or 0)
        finally:
            if con:
                con.close()

        items = sorted(
            room_map.values(),
            key=lambda x: (
                0 if (x['last_task'] and x['last_task'].get('state') == 'running') else 1,
                -(x['last_task'].get('at') or 0) if x['last_task'] else 0,
                -x['usage_calls'],
                x['label'],
            ),
        )
        return {'rooms': items}

    def tasks(self, limit: int = 40, room_filter: str = '') -> dict:
        limit = max(1, min(int(limit), 200))
        routes = self.routes()
        items = []
        con = _ro_connect(self.state_db)
        try:
            if room_filter:
                rows = _safe_query(
                    con,
                    'select rowid, room, n, uid, state, mode from tasks where room=? order by rowid desc limit ?',
                    (room_filter, limit),
                )
            else:
                rows = _safe_query(
                    con,
                    'select rowid, room, n, uid, state, mode from tasks order by rowid desc limit ?',
                    (limit,),
                )
            keys = list(dict.fromkeys((r['room'], r['n']) for r in rows))
            events_by_key: dict[tuple[str, int], list[dict]] = {}
            if keys:
                placeholders = ','.join('(?,?)' for _ in keys)
                flat = [v for k in keys for v in k]
                for jr in _safe_query(
                    con,
                    f'select room, n, event, at from journal where (room, n) in (values {placeholders}) order by rowid asc',
                    tuple(flat),
                ):
                    events_by_key.setdefault((jr['room'], jr['n']), []).append({'event': jr['event'], 'at': jr['at']})

            for r in rows:
                events = events_by_key.get((r['room'], r['n']), [])
                started = next((e['at'] for e in events if e['event'] == 'running'), events[0]['at'] if events else None)
                ended = events[-1]['at'] if events else None
                dur = round(max(0.0, float(ended) - float(started)), 1) if (started and ended and r['state'] != 'running') else None
                items.append({
                    'room': r['room'],
                    'label': self.room_label(r['room'], routes),
                    'n': r['n'],
                    'state': r['state'],
                    'mode': r['mode'],
                    'started_at': started,
                    'updated_at': ended,
                    'duration_s': dur,
                    'events': events[-6:],
                })
        finally:
            if con:
                con.close()
        return {'tasks': items}

    def usage(self, days: int = 14) -> dict:
        days = max(1, min(int(days), 90))
        routes = self.routes()
        by_day: dict[str, dict] = {}
        by_model: list[dict] = []
        by_room: list[dict] = []

        con = _ro_connect(self.state_db)
        try:
            for r in _safe_query(
                con,
                'select day, model, count(*) as calls, sum(coalesce(inputs,0)) as inp, sum(coalesce(outputs,0)) as outp '
                'from usage group by day, model order by day desc limit ?',
                (days * 12,),
            ):
                d = str(r['day'])
                slot = by_day.setdefault(d, {'day': d, 'calls': 0, 'inputs': 0, 'outputs': 0, 'models': {}})
                c, i, o = int(r['calls'] or 0), int(r['inp'] or 0), int(r['outp'] or 0)
                slot['calls'] += c
                slot['inputs'] += i
                slot['outputs'] += o
                slot['models'][str(r['model'])] = {'calls': c, 'inputs': i, 'outputs': o}

            for r in _safe_query(
                con,
                'select model, count(*) as calls, sum(coalesce(inputs,0)) as inp, sum(coalesce(outputs,0)) as outp '
                'from usage group by model order by (sum(coalesce(inputs,0))+sum(coalesce(outputs,0))) desc, calls desc',
            ):
                by_model.append({
                    'model': str(r['model']),
                    'calls': int(r['calls'] or 0),
                    'inputs': int(r['inp'] or 0),
                    'outputs': int(r['outp'] or 0),
                })

            for r in _safe_query(
                con,
                'select room, count(*) as calls, sum(coalesce(inputs,0)) as inp, sum(coalesce(outputs,0)) as outp '
                'from usage group by room order by calls desc limit 20',
            ):
                by_room.append({
                    'room': str(r['room']),
                    'label': self.room_label(str(r['room']), routes),
                    'calls': int(r['calls'] or 0),
                    'inputs': int(r['inp'] or 0),
                    'outputs': int(r['outp'] or 0),
                })
        finally:
            if con:
                con.close()

        daily_list = [by_day[k] for k in sorted(by_day.keys())[-days:]]
        return {'daily': daily_list, 'by_model': by_model, 'by_room': by_room}

    def memory_and_history(self, scope: str = '', query: str = '', limit: int = 40) -> dict:
        limit = max(1, min(int(limit), 100))
        routes = self.routes()
        q = query.strip().casefold()

        # 1. Discover asset scopes + memories & skills
        scopes_set: set[str] = set()
        memories: list[dict] = []
        skills: list[dict] = []
        adir = self.data_dir / 'assets'
        if adir.is_dir() and not adir.is_symlink():
            adir_resolved = adir.resolve()
            for d in sorted(adir.iterdir()):
                if d.is_symlink() or not d.is_dir():
                    continue
                try:
                    if not d.resolve().is_relative_to(adir_resolved):
                        continue
                except OSError:
                    continue
                sc = d.name
                scopes_set.add(sc)
                if scope and sc != scope:
                    continue
                mdir = d / 'memories'
                if mdir.is_dir() and not mdir.is_symlink():
                    for f in sorted(mdir.glob('*.md')):
                        if f.is_symlink() or not f.is_file():
                            continue
                        try:
                            if not f.resolve().is_relative_to(adir_resolved):
                                continue
                            body = redact(f.read_text(encoding='utf-8', errors='replace'))
                            mtime = f.stat().st_mtime
                        except OSError:
                            continue
                        if q and q not in f.stem.casefold() and q not in body.casefold():
                            continue
                        memories.append({
                            'scope': sc,
                            'label': self.room_label(sc, routes),
                            'name': f.stem,
                            'body': body[:1500],
                            'updated_at': mtime,
                        })
                sdir = d / 'skills'
                if sdir.is_dir() and not sdir.is_symlink():
                    for f in sorted(sdir.rglob('SKILL.md')):
                        if f.is_symlink() or not f.is_file():
                            continue
                        cur = f.parent
                        has_sym = False
                        while cur != sdir and cur != adir and cur != cur.parent:
                            if cur.is_symlink():
                                has_sym = True
                                break
                            cur = cur.parent
                        if has_sym:
                            continue
                        try:
                            if not f.resolve().is_relative_to(adir_resolved):
                                continue
                            body = redact(f.read_text(encoding='utf-8', errors='replace'))
                            mtime = f.stat().st_mtime
                        except OSError:
                            continue
                        sname = f.parent.name
                        if q and q not in sname.casefold() and q not in body.casefold():
                            continue
                        skills.append({
                            'scope': sc,
                            'label': self.room_label(sc, routes),
                            'name': sname,
                            'body': body[:1500],
                            'updated_at': mtime,
                        })

        # 2. History search from history.sqlite3
        history_items: list[dict] = []
        hcon = _ro_connect(self.history_db)
        try:
            for r in _safe_query(hcon, 'select distinct room from history order by room'):
                scopes_set.add(str(r['room']))
            clauses = []
            params: list = []
            if scope:
                clauses.append('room=?')
                params.append(scope)
            if query.strip():
                clauses.append('body like ?')
                params.append(f'%{query.strip()}%')
            where = ('where ' + ' and '.join(clauses)) if clauses else ''
            params.append(limit)
            for r in _safe_query(hcon, f'select seq, room, ts, role, body from history {where} order by seq desc limit ?', tuple(params)):
                history_items.append({
                    'seq': r['seq'],
                    'room': r['room'],
                    'label': self.room_label(r['room'], routes),
                    'ts': r['ts'],
                    'role': r['role'],
                    'body': redact(str(r['body'] or ''))[:800],
                })
        finally:
            if hcon:
                hcon.close()

        # 3. Shared work handoffs from state.db
        shared_work: list[dict] = []
        scon = _ro_connect(self.state_db)
        try:
            clauses = []
            params = []
            if scope:
                clauses.append('room=?')
                params.append(scope)
            if query.strip():
                clauses.append('(req like ? or ans like ? or decisions like ?)')
                like = f'%{query.strip()}%'
                params.extend([like, like, like])
            where = ('where ' + ' and '.join(clauses)) if clauses else ''
            params.append(20)
            for r in _safe_query(scon, f'select room, ts, engine, model, req, ans, decisions from shared_work {where} order by ts desc limit ?', tuple(params)):
                shared_work.append({
                    'room': r['room'],
                    'label': self.room_label(r['room'], routes),
                    'ts': r['ts'],
                    'engine': r['engine'],
                    'model': r['model'],
                    'req': redact(str(r['req'] or ''))[:300],
                    'ans': redact(str(r['ans'] or ''))[:400],
                    'decisions': redact(str(r['decisions'] or ''))[:300],
                })
        finally:
            if scon:
                scon.close()

        scopes = sorted(
            [{'scope': s, 'label': self.room_label(s, routes)} for s in scopes_set],
            key=lambda x: x['label'],
        )
        return {
            'scopes': scopes,
            'memories': memories[:60],
            'skills': skills[:60],
            'history': history_items,
            'shared_work': shared_work,
        }

    def cron(self) -> dict:
        routes = self.routes()
        job_rooms = routes.get('job_rooms') if isinstance(routes.get('job_rooms'), dict) else {}
        runs_by_job: dict[str, dict] = {}
        con = _ro_connect(self.state_db)
        try:
            for r in _safe_query(con, 'select job, slot, state, attempts, deadline from runs order by slot desc'):
                jid = str(r['job'])
                if jid not in runs_by_job:
                    runs_by_job[jid] = {
                        'slot': r['slot'],
                        'state': r['state'],
                        'attempts': r['attempts'],
                        'deadline': r['deadline'],
                    }
        finally:
            if con:
                con.close()

        out = []
        for j in self.jobs_config():
            if not isinstance(j, dict):
                continue
            jid = str(j.get('id') or '')
            name = str(j.get('name') or jid)
            room = str(job_rooms.get(name) or '')
            out.append({
                'id': jid,
                'name': name,
                'expr': (j.get('schedule') or {}).get('expr', '') if isinstance(j.get('schedule'), dict) else '',
                'script': j.get('script'),
                'no_agent': bool(j.get('no_agent')),
                'model': j.get('model') or '',
                'room': room,
                'room_label': self.room_label(room, routes) if room else '-',
                'last_run': runs_by_job.get(jid),
            })
        return {'jobs': out}

    def logs(self, lines: int = 80) -> dict:
        lines = max(10, min(int(lines), 300))
        source = 'journalctl'
        output_lines: list[str] = []
        try:
            env = dict(os.environ)
            uid = os.getuid()
            env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{uid}')
            env.setdefault('DBUS_SESSION_BUS_ADDRESS', f"unix:path={env['XDG_RUNTIME_DIR']}/bus")
            proc = subprocess.run(
                ['journalctl', '--user', '-u', self.service_name, '--no-pager', '-n', str(lines)],
                capture_output=True, text=True, timeout=3, env=env,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                output_lines = redact(proc.stdout).splitlines()
        except Exception:
            pass

        if not output_lines:
            source = 'relay.log'
            log_path = self.data_dir / 'relay.log'
            if log_path.is_file() and not log_path.is_symlink():
                try:
                    max_tail_bytes = 524288
                    sz = log_path.stat().st_size
                    if sz <= max_tail_bytes:
                        tail_text = log_path.read_text(encoding='utf-8', errors='replace')
                    else:
                        with log_path.open('rb') as fp:
                            fp.seek(sz - max_tail_bytes)
                            chunk = fp.read()
                        nl = chunk.find(b'\n')
                        if nl != -1:
                            chunk = chunk[nl + 1:]
                        tail_text = chunk.decode('utf-8', errors='replace')
                    output_lines = redact(tail_text).splitlines()[-lines:]
                except OSError:
                    pass
        return {'source': source, 'lines': output_lines}

    def trigger_restart(self) -> tuple[int, dict]:
        if not self.allow_control:
            return 403, {'ok': False, 'error': 'Control actions disabled (start dashboard with --allow-control)'}
        script = self.base_dir / 'scripts' / 'self_restart.sh'
        if not script.is_file():
            script = self.base_dir / 'ops' / 'self_restart.sh'
        if not script.is_file():
            return 404, {'ok': False, 'error': 'self_restart.sh not found'}
        try:
            env = dict(os.environ)
            uid = os.getuid()
            env.setdefault('XDG_RUNTIME_DIR', f'/run/user/{uid}')
            env.setdefault('DBUS_SESSION_BUS_ADDRESS', f"unix:path={env['XDG_RUNTIME_DIR']}/bus")
            env['RELAY_BASE'] = str(self.base_dir)
            env['RELAY_DATA_DIR'] = str(self.data_dir)
            env['RELAY_SERVICE'] = self.service_name
            proc = subprocess.run(
                ['bash', str(script), '--service', self.service_name, '--data-dir', str(self.data_dir)],
                capture_output=True, text=True, timeout=15, env=env,
            )
            return (200 if proc.returncode == 0 else 500), {
                'ok': proc.returncode == 0,
                'output': redact((proc.stdout or proc.stderr or '').strip()),
            }
        except Exception as exc:
            return 500, {'ok': False, 'error': type(exc).__name__}


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Taemong-gateway — Dashboard</title>
<style>
:root {
  --bg: #0b1020; --surface: #121a2f; --surface2: #18223d; --border: #253358;
  --text: #e6ecf8; --muted: #8ea0c6; --accent: #6366f1; --cyan: #22d3ee;
  --green: #10b981; --amber: #f59e0b; --red: #ef4444; --radius: 14px;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Pretendard", Roboto, sans-serif;
  background: radial-gradient(circle at top right, #172142 0%, var(--bg) 52%);
  color: var(--text); min-height: 100vh; line-height: 1.5;
}
header {
  display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap;
  padding: 16px 24px; border-bottom: 1px solid var(--border); background: rgba(11,16,32,.85);
  backdrop-filter: blur(10px); position: sticky; top: 0; z-index: 20;
}
.brand { display: flex; align-items: center; gap: 12px; }
.logo {
  width: 36px; height: 36px; border-radius: 10px;
  background: linear-gradient(135deg, var(--accent), var(--cyan));
  display: grid; place-items: center; font-weight: 800; color: #fff; font-size: 16px;
}
.brand h1 { font-size: 17px; font-weight: 700; letter-spacing: -.01em; }
.brand small { color: var(--muted); font-size: 12px; display: block; }
.header-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.pill {
  display: inline-flex; align-items: center; gap: 7px; padding: 6px 12px;
  border-radius: 999px; font-size: 12px; font-weight: 600; background: var(--surface2);
  border: 1px solid var(--border);
}
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
.dot.ok { background: var(--green); box-shadow: 0 0 8px var(--green); }
.dot.warn { background: var(--amber); animation: pulse 1.3s infinite; }
.dot.err { background: var(--red); }
@keyframes pulse { 0%,100%{opacity:1;transform:scale(1)} 50%{opacity:.45;transform:scale(1.25)} }
button, select, input {
  font: inherit; color: var(--text); background: var(--surface2);
  border: 1px solid var(--border); border-radius: 9px; padding: 7px 12px;
}
button { cursor: pointer; font-size: 13px; font-weight: 600; transition: .15s; }
button:hover { border-color: var(--accent); background: #202d52; }
button.danger { border-color: rgba(239,68,68,.5); color: #fca5a5; }
button.danger:hover { background: rgba(239,68,68,.18); border-color: var(--red); }
nav {
  display: flex; gap: 6px; padding: 12px 24px 0; overflow-x: auto;
  border-bottom: 1px solid var(--border); background: rgba(18,26,47,.45);
}
.tab {
  padding: 10px 16px; font-size: 13.5px; font-weight: 600; color: var(--muted);
  border: none; border-bottom: 2px solid transparent; border-radius: 0; background: transparent;
  white-space: nowrap;
}
.tab.active { color: #fff; border-bottom-color: var(--cyan); }
main { max-width: 1280px; margin: 0 auto; padding: 22px 24px 48px; }
.panel { display: none; }
.panel.active { display: block; }
.grid { display: grid; gap: 16px; }
.kpi-grid { grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); margin-bottom: 18px; }
.two-col { grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); }
.card {
  background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
  padding: 18px; box-shadow: 0 8px 24px rgba(0,0,0,.22);
}
.card h2 { font-size: 14px; font-weight: 700; color: var(--muted); margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center; }
.kpi-val { font-size: 28px; font-weight: 800; letter-spacing: -.02em; overflow-wrap: anywhere; }
.kpi-val.long { font-size: 20px; }
.kpi-sub { font-size: 12px; color: var(--muted); margin-top: 4px; }
.quota-item { margin-bottom: 14px; }
.quota-item:last-child { margin-bottom: 0; }
.quota-head { display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 6px; }
.bar-track { height: 10px; background: #0c1224; border-radius: 999px; overflow: hidden; border: 1px solid var(--border); }
.bar-fill { height: 100%; border-radius: 999px; transition: width .35s ease; }
.badge {
  display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700;
  text-transform: uppercase; letter-spacing: .03em;
}
.b-ok { background: rgba(16,185,129,.16); color: #6ee7b7; }
.b-run { background: rgba(34,211,238,.18); color: #67e8f9; }
.b-warn { background: rgba(245,158,11,.18); color: #fcd34d; }
.b-err { background: rgba(239,68,68,.18); color: #fca5a5; }
.b-mut { background: rgba(142,160,198,.15); color: var(--muted); }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid rgba(37,51,88,.65); vertical-align: top; }
th { color: var(--muted); font-size: 11.5px; text-transform: uppercase; letter-spacing: .04em; }
tr:last-child td { border-bottom: none; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
.toolbar { display: flex; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
.toolbar input { flex: 1; min-width: 220px; }
.item-list { display: flex; flex-direction: column; gap: 10px; max-height: 540px; overflow-y: auto; }
.msg-box {
  background: var(--surface2); border: 1px solid var(--border); border-radius: 10px; padding: 12px;
}
.msg-meta { display: flex; justify-content: space-between; gap: 8px; font-size: 11.5px; color: var(--muted); margin-bottom: 6px; }
.msg-body { font-size: 13px; white-space: pre-wrap; word-break: break-word; }
.log-box {
  background: #070b16; border: 1px solid var(--border); border-radius: 10px; padding: 14px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px;
  max-height: 480px; overflow: auto; white-space: pre-wrap; word-break: break-all; color: #cbd5e1;
}
.quota-grid { display: grid; gap: 14px; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); }
.quota-box {
  background: var(--surface2); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px;
}
.quota-title { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; font-size: 14px; }
.quota-win { margin-top: 10px; }
.quota-win:first-of-type { margin-top: 0; }
.empty { color: var(--muted); font-size: 13px; padding: 16px 0; text-align: center; }
#usageChart { overflow-x: auto; }
svg.chart { width: 100%; height: 220px; display: block; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="logo">TR</div>
    <div>
      <h1>Taemong-gateway</h1>
      <small id="subline">Loading status…</small>
    </div>
  </div>
  <div class="header-actions">
    <span class="pill"><span class="dot" id="svcDot"></span><span id="svcState">checking</span></span>
    <button id="autoBtn" title="5초 자동 갱신">자동갱신: ON</button>
    <button id="refreshBtn">새로고침</button>
    <button id="restartBtn" class="danger" style="display:none">안전 재시작</button>
  </div>
</header>

<nav>
  <button class="tab active" data-tab="overview">요약 &amp; 한도</button>
  <button class="tab" data-tab="rooms">채팅방 &amp; 작업</button>
  <button class="tab" data-tab="usage">사용량 차트</button>
  <button class="tab" data-tab="memory">기억 &amp; 대화 검색</button>
  <button class="tab" data-tab="cron">자동화 &amp; 로그</button>
</nav>

<main>
  <section id="tab-overview" class="panel active">
    <div class="grid kpi-grid" id="kpis"></div>
    <div class="card">
      <h2>AI 엔진 잔여 한도 (/usage) <span class="mono" id="quotaTime"></span></h2>
      <div id="quotaList"><div class="empty">동기화된 한도 정보가 없습니다.</div></div>
    </div>
  </section>

  <section id="tab-rooms" class="panel">
    <div class="card" style="margin-bottom:16px">
      <h2>채팅방 · 토픽 현황</h2>
      <div style="overflow-x:auto"><table id="roomsTable"></table></div>
    </div>
    <div class="card">
      <h2>최근 작업 타임라인</h2>
      <div style="overflow-x:auto"><table id="tasksTable"></table></div>
    </div>
  </section>

  <section id="tab-usage" class="panel">
    <div class="card" style="margin-bottom:16px">
      <h2>일별 토큰 사용량 (최근 14일) <span class="mono" id="chartLegend"></span></h2>
      <div id="usageChart"></div>
    </div>
    <div class="grid two-col">
      <div class="card"><h2>모델별 누적</h2><table id="modelUsageTable"></table></div>
      <div class="card"><h2>방별 누적</h2><table id="roomUsageTable"></table></div>
    </div>
  </section>

  <section id="tab-memory" class="panel">
    <div class="card" style="margin-bottom:16px">
      <h2>기억 · 스킬 · 과거 대화 검색</h2>
      <div class="toolbar">
        <select id="scopeSelect"><option value="">전체 방</option></select>
        <input id="searchInput" type="search" placeholder="키워드 검색 (예: 공모전, 재시작, 데이터베이스…)">
        <button id="searchBtn">검색</button>
      </div>
      <div class="grid two-col">
        <div>
          <h2 style="margin-top:4px">저장된 기억 &amp; 스킬</h2>
          <div class="item-list" id="memList"></div>
        </div>
        <div>
          <h2 style="margin-top:4px">대화 기록</h2>
          <div class="item-list" id="histList"></div>
        </div>
      </div>
    </div>
    <div class="card">
      <h2>방 간 공유 작업 인계</h2>
      <div class="item-list" id="sharedList"></div>
    </div>
  </section>

  <section id="tab-cron" class="panel">
    <div class="card" style="margin-bottom:16px">
      <h2>예약 작업 (Cron)</h2>
      <div style="overflow-x:auto"><table id="cronTable"></table></div>
    </div>
    <div class="card">
      <h2>최근 서비스 로그 <span class="mono" id="logSource"></span></h2>
      <div class="log-box" id="logBox">로딩 중…</div>
    </div>
  </section>
</main>

<div id="loginOverlay" style="display:none;position:fixed;inset:0;background:rgba(7,11,22,.88);backdrop-filter:blur(6px);z-index:50;align-items:center;justify-content:center;padding:20px">
  <form id="loginForm" class="card" style="max-width:380px;width:100%">
    <h2 style="font-size:16px;color:var(--text);margin-bottom:8px">대시보드 로그인</h2>
    <p class="kpi-sub" style="margin-bottom:14px">DASHBOARD_TOKEN을 입력해 주세요.</p>
    <input id="loginToken" type="password" autocomplete="current-password" placeholder="대시보드 토큰" required style="width:100%;margin-bottom:10px">
    <div id="loginErr" style="color:#fca5a5;font-size:12px;margin-bottom:10px;display:none"></div>
    <button type="submit" style="width:100%;background:var(--accent);border-color:var(--accent);color:#fff">로그인</button>
  </form>
</div>

<script>
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtNum = n => Number(n || 0).toLocaleString();
const fmtTok = n => Number(n || 0).toLocaleString('ko-KR');
const fmtTime = ts => {
  if (!ts) return '-';
  const d = new Date(Number(ts) * 1000);
  return d.toLocaleString('ko-KR', {month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false});
};
const fmtUptime = s => {
  if (s == null) return '-';
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h}시간 ${m}분` : `${m}분 ${s % 60}초`;
};
const fmtReset = ts => {
  if (!ts) return '';
  const diff = Math.max(0, Math.floor(ts - Date.now() / 1000));
  const d = Math.floor(diff / 86400), h = Math.floor((diff % 86400) / 3600), m = Math.floor((diff % 3600) / 60);
  if (d) return `${d}일 ${h}시간 후 리셋`;
  if (h) return `${h}시간 ${m}분 후 리셋`;
  return `${m}분 후 리셋`;
};
const badge = st => {
  const s = String(st || '-');
  const cls = s === 'success' || s === 'done' || s === 'active' ? 'b-ok'
    : s === 'running' ? 'b-run'
    : s === 'unknown' || s === 'retry' ? 'b-warn'
    : s === 'failed' ? 'b-err' : 'b-mut';
  return `<span class="badge ${cls}">${esc(s)}</span>`;
};

let activeTab = 'overview';
let autoRefresh = true;
let memToken = '';

function getToken() {
  try {
    return sessionStorage.getItem('dash_token') || memToken || '';
  } catch (_) {
    return memToken || '';
  }
}

function setToken(tok) {
  memToken = tok || '';
  try {
    if (tok) sessionStorage.setItem('dash_token', tok);
    else sessionStorage.removeItem('dash_token');
  } catch (_) {}
}

function showLogin() {
  const el = $('#loginOverlay');
  if (el && el.style.display !== 'flex') {
    el.style.display = 'flex';
    const inp = $('#loginToken');
    if (inp) setTimeout(() => inp.focus(), 20);
  }
}

function hideLogin() {
  const el = $('#loginOverlay');
  if (el) el.style.display = 'none';
  const err = $('#loginErr');
  if (err) err.style.display = 'none';
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) {
    showLogin();
    throw new Error('HTTP 401');
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function loadOverview() {
  const ov = await api('/api/overview');
  const svc = ov.service || {};
  const dot = $('#svcDot');
  dot.className = 'dot ' + (svc.active_state === 'active' ? (ov.counts.active_tasks ? 'warn' : 'ok') : 'err');
  $('#svcState').textContent = svc.active_state + (svc.sub_state ? ` (${svc.sub_state})` : '');
  $('#subline').textContent = `${svc.service} · 업타임 ${fmtUptime(svc.uptime_s)} · 메모리 ${svc.memory_mb != null ? svc.memory_mb + ' MB' : '-'}`;
  $('#restartBtn').style.display = svc.control_enabled ? 'inline-block' : 'none';

  const c = ov.counts;
  $('#kpis').innerHTML = [
    ['실행 중 작업', c.active_tasks, `대기 큐 ${c.reply_queued} · 수신 대기 ${c.inbound_pending}`],
    ['오늘 호출 수', fmtNum(c.today_calls), `기준일 ${ov.today}`],
    ['오늘 토큰 합계', fmtTok(c.today_in + c.today_out), `입력 ${fmtTok(c.today_in)} / 출력 ${fmtTok(c.today_out)}`],
    ['활성 세션', fmtNum(c.sessions), `기본 ${(ov.default_route.engine||'-')}:${ov.default_route.model||'-'}`],
  ].map(([t, v, s]) => `<div class="card"><h2>${esc(t)}</h2><div class="kpi-val${String(v).length > 9 ? ' long' : ''}">${esc(v)}</div><div class="kpi-sub">${esc(s)}</div></div>`).join('');

  const provName = p => ({agy:'AGY · Antigravity (Gemini)', codex:'CODEX · OpenAI GPT', claude:'CLAUDE · Claude Code'}[p] || p.toUpperCase());
  const winName = k => ({five_hour:'5시간 한도', weekly:'주간 한도'}[k] || k);
  const barRow = (label, pctRaw, resetAt) => {
    const pct = Math.max(0, Math.min(100, Number(pctRaw ?? 0)));
    const color = pct >= 50 ? 'var(--green)' : pct >= 20 ? 'var(--amber)' : 'var(--red)';
    return `<div class="quota-win">
      <div class="quota-head">
        <span>${esc(label)}</span>
        <span class="mono">${pct.toFixed(0)}% 남음${resetAt ? ' · ' + esc(fmtReset(resetAt)) : ''}</span>
      </div>
      <div class="bar-track"><div class="bar-fill" style="width:${pct}%;background:${color}"></div></div>
    </div>`;
  };

  if (ov.quotas && ov.quotas.length) {
    $('#quotaTime').textContent = '기준 ' + fmtTime(ov.quotas[0].as_of);
    $('#quotaList').innerHTML = `<div class="quota-grid">${ov.quotas.map(q => {
      const wins = q.windows && Object.keys(q.windows).length ? Object.entries(q.windows) : null;
      const rowsHtml = wins
        ? wins.sort(([a], [b]) => (a === 'five_hour' ? -1 : b === 'five_hour' ? 1 : a.localeCompare(b)))
              .map(([k, w]) => barRow(winName(k), w.remaining_pct, w.reset_at)).join('')
        : barRow('잔여 한도', q.remaining_pct, q.reset_at);
      return `<div class="quota-box">
        <div class="quota-title">
          <strong>${esc(provName(q.provider))}</strong>
          <span class="badge b-mut">${esc(q.account || 'default')}</span>
        </div>
        ${rowsHtml}
      </div>`;
    }).join('')}</div>`;
  } else {
    $('#quotaList').innerHTML = '<div class="empty">동기화된 한도 정보가 없습니다.</div>';
  }
}

async function loadRooms() {
  const [rm, tk] = await Promise.all([api('/api/rooms'), api('/api/tasks?limit=40')]);
  $('#roomsTable').innerHTML = `<thead><tr><th>방 이름</th><th>모델</th><th>모드</th><th>최근 작업</th><th>호출 / 토큰</th></tr></thead><tbody>${
    rm.rooms.map(r => `<tr>
      <td><strong>${esc(r.label)}</strong>${r.shared ? ' <span class="badge b-mut">공유</span>' : ''}${r.is_guest ? ' <span class="badge b-warn">손님방</span>' : ''}</td>
      <td class="mono">${esc(r.engine)}:${esc(r.model)}</td>
      <td>${badge(r.mode)}</td>
      <td>${r.last_task ? `#${r.last_task.n} ${badge(r.last_task.state)} <span class="mono">${fmtTime(r.last_task.at)}</span>` : '-'}</td>
      <td class="mono">${fmtNum(r.usage_calls)}회 / ${fmtTok(r.usage_tokens)}</td>
    </tr>`).join('')
  }</tbody>`;

  $('#tasksTable').innerHTML = `<thead><tr><th>방</th><th>#</th><th>상태</th><th>모드</th><th>소요</th><th>최근 시각</th></tr></thead><tbody>${
    tk.tasks.map(t => `<tr>
      <td>${esc(t.label)}</td><td class="mono">#${t.n}</td><td>${badge(t.state)}</td>
      <td class="mono">${esc(t.mode)}</td><td class="mono">${t.duration_s != null ? t.duration_s + 's' : '-'}</td>
      <td class="mono">${fmtTime(t.updated_at)}</td>
    </tr>`).join('')
  }</tbody>`;
}

async function loadUsage() {
  const u = await api('/api/usage?days=14');
  const days = u.daily || [];
  if (!days.length) {
    $('#usageChart').innerHTML = '<div class="empty">사용량 데이터가 없습니다.</div>';
  } else {
    const maxTok = Math.max(1, ...days.map(d => d.inputs + d.outputs));
    const H = 200, padL = 18, padB = 26, padT = 16;
    const W = Math.max(760, padL + 16 + days.length * (fmtTok(maxTok).length * 7 + 12));
    const bw = Math.max(16, Math.floor((W - padL - 16) / days.length) - 10);
    const step = (W - padL - 16) / days.length;
    const bars = days.map((d, i) => {
      const tot = d.inputs + d.outputs;
      const h = Math.max(3, Math.round((tot / maxTok) * (H - padB - padT)));
      const x = padL + i * step + (step - bw) / 2;
      const y = H - padB - h;
      return `<g>
        <rect x="${x.toFixed(1)}" y="${y}" width="${bw}" height="${h}" rx="5" fill="url(#gBar)">
          <title>${esc(d.day)}: ${fmtNum(d.calls)} calls, ${fmtTok(tot)} tokens</title>
        </rect>
        <text x="${(x + bw/2).toFixed(1)}" y="${y - 4}" text-anchor="middle" fill="#cbd5e1" font-size="10">${fmtTok(tot)}</text>
        <text x="${(x + bw/2).toFixed(1)}" y="${H - 8}" text-anchor="middle" fill="#8ea0c6" font-size="10">${esc(d.day.slice(5))}</text>
      </g>`;
    }).join('');
    $('#usageChart').innerHTML = `<svg class="chart" style="min-width:${W}px" viewBox="0 0 ${W} ${H}">
      <defs><linearGradient id="gBar" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#22d3ee"/><stop offset="100%" stop-color="#6366f1"/></linearGradient></defs>
      <line x1="${padL}" y1="${H-padB}" x2="${W-10}" y2="${H-padB}" stroke="#253358"/>
      ${bars}
    </svg>`;
  }
  $('#modelUsageTable').innerHTML = `<thead><tr><th>모델</th><th>호출</th><th>입력</th><th>출력</th></tr></thead><tbody>${
    (u.by_model || []).map(m => `<tr><td class="mono">${esc(m.model)}</td><td class="mono">${fmtNum(m.calls)}</td><td class="mono">${fmtTok(m.inputs)}</td><td class="mono">${fmtTok(m.outputs)}</td></tr>`).join('')
  }</tbody>`;
  $('#roomUsageTable').innerHTML = `<thead><tr><th>방</th><th>호출</th><th>합계 토큰</th></tr></thead><tbody>${
    (u.by_room || []).map(r => `<tr><td>${esc(r.label)}</td><td class="mono">${fmtNum(r.calls)}</td><td class="mono">${fmtTok(r.inputs + r.outputs)}</td></tr>`).join('')
  }</tbody>`;
}

async function loadMemory() {
  const sc = $('#scopeSelect').value;
  const q = $('#searchInput').value;
  const data = await api(`/api/memory?scope=${encodeURIComponent(sc)}&q=${encodeURIComponent(q)}`);
  const sel = $('#scopeSelect');
  if (sel.options.length <= 1 && data.scopes.length) {
    sel.innerHTML = '<option value="">전체 방</option>' + data.scopes.map(s => `<option value="${esc(s.scope)}">${esc(s.label)}</option>`).join('');
    sel.value = sc;
  }
  const assets = [
    ...data.memories.map(m => ({...m, kind:'MEMORY'})),
    ...data.skills.map(s => ({...s, kind:'SKILL'})),
  ];
  $('#memList').innerHTML = assets.length ? assets.map(a => `<div class="msg-box">
    <div class="msg-meta"><span>${badge(a.kind)} <strong>${esc(a.name)}</strong> · ${esc(a.label)}</span></div>
    <div class="msg-body">${esc(a.body)}</div>
  </div>`).join('') : '<div class="empty">일치하는 기억/스킬이 없습니다.</div>';

  $('#histList').innerHTML = data.history.length ? data.history.map(h => `<div class="msg-box">
    <div class="msg-meta"><span>${badge(h.role)} ${esc(h.label)}</span><span class="mono">${fmtTime(h.ts)}</span></div>
    <div class="msg-body">${esc(h.body)}</div>
  </div>`).join('') : '<div class="empty">일치하는 대화가 없습니다.</div>';

  $('#sharedList').innerHTML = data.shared_work.length ? data.shared_work.map(w => `<div class="msg-box">
    <div class="msg-meta"><span>${esc(w.label)} · <span class="mono">${esc(w.engine)}/${esc(w.model)}</span></span><span class="mono">${fmtTime(w.ts)}</span></div>
    <div class="msg-body"><strong>요청:</strong> ${esc(w.req)}\n<strong>결과:</strong> ${esc(w.ans)}</div>
  </div>`).join('') : '<div class="empty">공유 인계 기록이 없습니다.</div>';
}

async function loadCron() {
  const [cr, lg] = await Promise.all([api('/api/cron'), api('/api/logs?lines=80')]);
  $('#cronTable').innerHTML = `<thead><tr><th>이름</th><th>스케줄</th><th>방</th><th>스크립트/모델</th><th>최근 실행</th></tr></thead><tbody>${
    (cr.jobs || []).map(j => `<tr>
      <td><strong>${esc(j.name)}</strong></td>
      <td class="mono">${esc(j.expr)}</td>
      <td>${esc(j.room_label)}</td>
      <td class="mono">${esc(j.script || j.model || '-')}</td>
      <td>${j.last_run ? `${badge(j.last_run.state)} (시도 ${j.last_run.attempts})` : '<span class="badge b-mut">미실행</span>'}</td>
    </tr>`).join('')
  }</tbody>`;
  $('#logSource').textContent = lg.source;
  $('#logBox').textContent = (lg.lines || []).join('\n') || '(로그 없음)';
}

async function refreshActive() {
  try {
    if (activeTab === 'overview') await loadOverview();
    else if (activeTab === 'rooms') await loadRooms();
    else if (activeTab === 'usage') await loadUsage();
    else if (activeTab === 'memory') await loadMemory();
    else if (activeTab === 'cron') await loadCron();
  } catch (e) {
    $('#subline').textContent = '연결 오류: ' + e.message;
  }
}

document.querySelectorAll('.tab').forEach(btn => btn.addEventListener('click', () => {
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
  btn.classList.add('active');
  activeTab = btn.dataset.tab;
  $('#tab-' + activeTab).classList.add('active');
  refreshActive();
}));
$('#refreshBtn').addEventListener('click', refreshActive);
$('#autoBtn').addEventListener('click', () => {
  autoRefresh = !autoRefresh;
  $('#autoBtn').textContent = '자동갱신: ' + (autoRefresh ? 'ON' : 'OFF');
});
$('#searchBtn').addEventListener('click', loadMemory);
$('#scopeSelect').addEventListener('change', loadMemory);
$('#searchInput').addEventListener('keydown', e => { if (e.key === 'Enter') loadMemory(); });
$('#loginForm').addEventListener('submit', async e => {
  e.preventDefault();
  const tok = ($('#loginToken').value || '').trim();
  if (!tok) return;
  $('#loginErr').style.display = 'none';
  try {
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Dashboard-Token': tok},
      body: JSON.stringify({token: tok}),
    });
    if (!res.ok) {
      $('#loginErr').textContent = '토큰이 올바르지 않습니다.';
      $('#loginErr').style.display = 'block';
      return;
    }
    setToken(tok);
    $('#loginToken').value = '';
    hideLogin();
    refreshActive();
  } catch (err) {
    $('#loginErr').textContent = '로그인 오류: ' + err.message;
    $('#loginErr').style.display = 'block';
  }
});
$('#restartBtn').addEventListener('click', async () => {
  if (!confirm('진행 중인 작업이 끝난 뒤 태몽웨이를 안전하게 재시작할까요?')) return;
  let tok = getToken();
  if (!tok) {
    tok = (prompt('재시작을 위해 대시보드 토큰을 입력해 주세요:') || '').trim();
    if (!tok) return;
    setToken(tok);
  }
  const res = await fetch('/api/restart', {
    method: 'POST',
    headers: {'X-Dashboard-Token': tok},
  });
  if (res.status === 401) {
    setToken('');
    showLogin();
    return;
  }
  const payload = await res.json().catch(() => ({}));
  alert(payload.ok ? '재시작 예약 완료: ' + (payload.output || 'ok') : '실패: ' + (payload.error || payload.output || `HTTP ${res.status}`));
  refreshActive();
});

refreshActive();
setInterval(() => {
  const ovl = $('#loginOverlay');
  if (autoRefresh && activeTab !== 'memory' && (!ovl || ovl.style.display !== 'flex')) refreshActive();
}, 5000);
</script>
</body>
</html>
"""


def make_handler(
    data: DashboardData,
    auth_token: str = '',
    bound_host: str = '127.0.0.1',
    allowed_hosts: set[str] | list[str] | tuple[str, ...] | None = None,
):
    auth_token = (auth_token or '').strip()
    is_loopback = _is_loopback_host(bound_host)
    base_allowed: set[str] = set()
    if is_loopback:
        base_allowed.update({'127.0.0.1', 'localhost', '::1'})
    norm_bound = (bound_host or '').strip().strip('[]').lower()
    if norm_bound and norm_bound not in ('0.0.0.0', '::'):
        base_allowed.add(norm_bound)
    if allowed_hosts is not None:
        for h in allowed_hosts:
            nh = (h or '').strip().strip('[]').lower()
            if nh:
                base_allowed.add(nh)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _allowed_hosts(self) -> set[str]:
            hosts = set(base_allowed)
            extra = os.environ.get('DASHBOARD_ALLOWED_HOSTS', '')
            for item in extra.split(','):
                nh = item.strip().strip('[]').lower()
                if nh:
                    hosts.add(nh)
            return hosts

        def _check_host(self) -> bool:
            all_hosts = self.headers.get_all('Host') or []
            if len(all_hosts) != 1:
                return False
            parsed = _parse_host_header(all_hosts[0])
            if parsed is None:
                return False
            host, _ = parsed
            return host in self._allowed_hosts()

        def _check_csrf_headers(self) -> bool:
            sfs = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
            if sfs and sfs not in ('same-origin', 'none'):
                return False
            orig = (self.headers.get('Origin') or '').strip()
            if orig:
                if orig.lower() == 'null':
                    return False
                parsed_host = _parse_host_header(self.headers.get('Host', ''))
                if parsed_host is None:
                    return False
                req_host, req_port = parsed_host
                try:
                    u = urllib.parse.urlsplit(orig)
                    orig_port = u.port
                except ValueError:
                    return False
                if u.scheme not in ('http', 'https') or not u.netloc:
                    return False
                if u.path or u.query or u.fragment or u.username is not None or u.password is not None:
                    return False
                orig_host = (u.hostname or '').strip('[]').lower()
                default_port = 443 if u.scheme == 'https' else 80
                eff_orig_port = orig_port if orig_port is not None else default_port
                eff_req_port = req_port if req_port is not None else default_port
                if orig_host != req_host or eff_orig_port != eff_req_port:
                    return False
            return True

        def _send(self, code: int, body: bytes, content_type: str, extra_headers: dict | None = None):
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header(
                'Content-Security-Policy',
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:",
            )
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict, extra_headers: dict | None = None):
            raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self._send(code, raw, 'application/json; charset=utf-8', extra_headers)

        def _check_auth(self, qs: dict) -> bool:
            if 'token' in qs:
                return False
            if not auth_token:
                return True
            hdr = self.headers.get('Authorization', '')
            if hdr.startswith('Bearer ') and hmac.compare_digest(hdr[7:].strip(), auth_token):
                return True
            xhdr = self.headers.get('X-Dashboard-Token', '').strip()
            if xhdr and hmac.compare_digest(xhdr, auth_token):
                return True
            raw_cookie = self.headers.get('Cookie', '')
            if raw_cookie:
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(raw_cookie)
                    if 'dash_token' in jar and hmac.compare_digest(jar['dash_token'].value, auth_token):
                        return True
                except http.cookies.CookieError:
                    pass
            return False

        def do_GET(self):
            if not self._check_host():
                self._json(403, {'ok': False, 'error': 'Forbidden host'})
                return
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            path = parsed.path
            if not self._check_auth(qs):
                accept = (self.headers.get('Accept') or '').lower()
                if path in ('/', '/index.html') and 'token' not in qs and 'text/html' in accept:
                    self._send(401, HTML_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
                else:
                    self._json(401, {'ok': False, 'error': 'Unauthorized'})
                return
            if path in ('/', '/index.html'):
                self._send(200, HTML_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
                return
            if path == '/api/overview':
                self._json(200, data.overview())
                return
            if path == '/api/rooms':
                self._json(200, data.rooms())
                return
            if path == '/api/tasks':
                limit = int((qs.get('limit') or ['40'])[0]) if (qs.get('limit') or [''])[0].isdigit() else 40
                room = (qs.get('room') or [''])[0]
                self._json(200, data.tasks(limit=limit, room_filter=room))
                return
            if path == '/api/usage':
                days = int((qs.get('days') or ['14'])[0]) if (qs.get('days') or [''])[0].isdigit() else 14
                self._json(200, data.usage(days=days))
                return
            if path == '/api/memory':
                scope = (qs.get('scope') or [''])[0]
                q = (qs.get('q') or [''])[0]
                limit = int((qs.get('limit') or ['40'])[0]) if (qs.get('limit') or [''])[0].isdigit() else 40
                self._json(200, data.memory_and_history(scope=scope, query=q, limit=limit))
                return
            if path == '/api/cron':
                self._json(200, data.cron())
                return
            if path == '/api/logs':
                lines = int((qs.get('lines') or ['80'])[0]) if (qs.get('lines') or [''])[0].isdigit() else 80
                self._json(200, data.logs(lines=lines))
                return
            self._json(404, {'ok': False, 'error': 'Not found'})

        def do_POST(self):
            if not self._check_host():
                self._json(403, {'ok': False, 'error': 'Forbidden host'})
                return
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if parsed.path == '/api/login':
                if not self._check_csrf_headers():
                    self._json(403, {'ok': False, 'error': 'Forbidden origin'})
                    return
                if not auth_token:
                    self._json(403, {'ok': False, 'error': 'Token authentication not configured'})
                    return
                candidate = (self.headers.get('X-Dashboard-Token') or '').strip()
                if not candidate:
                    cl_raw = (self.headers.get('Content-Length') or '0').strip()
                    if not cl_raw.isdigit():
                        self._json(400, {'ok': False, 'error': 'Invalid Content-Length'})
                        return
                    cl = int(cl_raw)
                    if cl > 8192:
                        self._json(400, {'ok': False, 'error': 'Payload too large'})
                        return
                    if cl > 0:
                        raw_body = self.rfile.read(cl)
                        try:
                            obj = json.loads(raw_body.decode('utf-8'))
                        except (UnicodeDecodeError, ValueError):
                            self._json(400, {'ok': False, 'error': 'Invalid JSON'})
                            return
                        if isinstance(obj, dict) and isinstance(obj.get('token'), str):
                            candidate = obj['token'].strip()
                if not candidate or not hmac.compare_digest(candidate, auth_token):
                    self._json(401, {'ok': False, 'error': 'Unauthorized'})
                    return
                if '\r' in auth_token or '\n' in auth_token or ';' in auth_token:
                    self._json(500, {'ok': False, 'error': 'Invalid server token configuration'})
                    return
                self._json(
                    200,
                    {'ok': True},
                    {'Set-Cookie': f'dash_token={auth_token}; HttpOnly; SameSite=Strict; Path=/'},
                )
                return

            if parsed.path == '/api/restart':
                if not self._check_csrf_headers():
                    self._json(403, {'ok': False, 'error': 'Forbidden origin'})
                    return
                if 'token' in qs:
                    self._json(401, {'ok': False, 'error': 'Query token not allowed'})
                    return
                if not auth_token:
                    self._json(403, {'ok': False, 'error': 'Control actions require authentication token'})
                    return
                xhdr = (self.headers.get('X-Dashboard-Token') or '').strip()
                if not xhdr:
                    if self._check_auth(qs):
                        self._json(403, {'ok': False, 'error': 'X-Dashboard-Token header required'})
                    else:
                        self._json(401, {'ok': False, 'error': 'Unauthorized'})
                    return
                if not hmac.compare_digest(xhdr, auth_token):
                    self._json(401, {'ok': False, 'error': 'Unauthorized'})
                    return
                if not data.allow_control:
                    self._json(403, {'ok': False, 'error': 'Control actions disabled (start dashboard with --allow-control)'})
                    return
                code, payload = data.trigger_restart()
                self._json(code, payload)
                return

            if not self._check_auth(qs):
                self._json(401, {'ok': False, 'error': 'Unauthorized'})
                return
            self._json(404, {'ok': False, 'error': 'Not found'})

    return Handler


def main():
    ap = argparse.ArgumentParser(description='Taemong-gateway lightweight web dashboard')
    ap.add_argument('--host', default=os.environ.get('DASHBOARD_HOST', '127.0.0.1'))
    ap.add_argument('--port', type=int, default=int(os.environ.get('DASHBOARD_PORT', '8787')))
    ap.add_argument('--base-dir', default=str(pathlib.Path(__file__).resolve().parent))
    ap.add_argument('--data-dir', default=None)
    ap.add_argument('--service', default=os.environ.get('RELAY_SERVICE', 'taemong-gateway.service'))
    ap.add_argument('--token', default=os.environ.get('DASHBOARD_TOKEN', ''))
    ap.add_argument('--allow-control', action='store_true', help='Enable safe restart action')
    args = ap.parse_args()

    token = (args.token or '').strip()
    validate_config(args.host, args.allow_control, token)

    data = DashboardData(
        base_dir=pathlib.Path(args.base_dir),
        data_dir=pathlib.Path(args.data_dir) if args.data_dir else None,
        service_name=args.service,
        allow_control=args.allow_control,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(data, token, bound_host=args.host))
    print(f'Dashboard listening on http://{args.host}:{args.port} (data={data.data_dir}, control={data.allow_control})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
