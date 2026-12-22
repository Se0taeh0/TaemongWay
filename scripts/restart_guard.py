#!/usr/bin/env python3
"""Safe restart guard: coalesces overlapping restarts and waits for active work to finish."""
import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time


def _kv_clear_pending(db_path, clear_notify=False):
    if not os.path.isfile(db_path):
        return
    try:
        with sqlite3.connect(db_path, timeout=5) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("delete from kv where k='restart_pending'")
            if clear_notify:
                db.execute("delete from kv where k='restart_notify'")
    except Exception:
        pass


def _kv_refresh_notify(db_path):
    if not os.path.isfile(db_path):
        return
    try:
        with sqlite3.connect(db_path, timeout=5) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("select v from kv where k='restart_notify'").fetchone()
            if not row or not row[0]:
                return
            info = json.loads(row[0])
            if isinstance(info, dict):
                info['ts'] = time.time()
                db.execute(
                    "insert or replace into kv values('restart_notify', ?)",
                    (json.dumps(info),),
                )
    except Exception:
        pass


def _service_is_active(service):
    try:
        r = subprocess.run(
            ['systemctl', '--user', 'is-active', '--', service],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        # A bus error or transitional state must never bypass the drain.
        return not (r.returncode == 3 and r.stdout.strip() in (b'inactive', b'failed'))
    except Exception:
        return True


def _systemctl_restart(service):
    return subprocess.run(['systemctl', '--user', 'restart', '--', service]).returncode


def _is_forced(db_path):
    if not os.path.isfile(db_path):
        return False
    try:
        with sqlite3.connect(db_path, timeout=5) as db:
            row = db.execute("select v from kv where k='restart_pending'").fetchone()
            if not row or not row[0]:
                return False
            info = json.loads(row[0])
            return isinstance(info, dict) and bool(info.get('force'))
    except Exception:
        return False


def active_counts(db_path):
    if not os.path.isfile(db_path):
        return (0, 0, 0)
    now = time.time()
    ib = tk = rn = rq = 0
    try:
        with sqlite3.connect(db_path, timeout=5) as db:
            for name, sql, params in (
                ('inbound', "select count(*) from inbound where state in ('running','effect')", ()),
                ('tasks', "select count(*) from tasks where state in ('running','approval','approved','executing','stopping','delivery')", ()),
                ('runs', "select count(*) from runs where state in ('working','effect') and deadline>?", (now,)),
                ('reply_queue', "select count(*) from reply_queue where state='sending'", ()),
            ):
                try:
                    cnt = int(db.execute(sql, params).fetchone()[0])
                except sqlite3.OperationalError as exc:
                    if 'no such table' in str(exc).lower():
                        cnt = 0
                    else:
                        return None
                if name == 'inbound':
                    ib = cnt
                elif name == 'tasks':
                    tk = cnt
                elif name == 'runs':
                    rn = cnt
                else:
                    rq = cnt
    except Exception:
        return None
    return (ib + rq, tk, rn)


def schedule_state(db_path, lock_path, room='', wait_timeout=1800, force=False):
    now = time.time()
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    if os.path.isfile(db_path):
        with sqlite3.connect(db_path, timeout=5) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('create table if not exists kv(k text primary key, v text)')
            rooms = []
            row = db.execute("select v from kv where k='restart_notify'").fetchone()
            if row and row[0]:
                try:
                    prev = json.loads(row[0])
                    if isinstance(prev, dict) and now - float(prev.get('ts') or 0) <= 1800:
                        prev_rooms = prev.get('rooms')
                        if isinstance(prev_rooms, list):
                            for rm in prev_rooms:
                                if isinstance(rm, str) and rm and rm not in rooms:
                                    rooms.append(rm)
                        elif isinstance(prev.get('room'), str) and prev['room']:
                            rooms.append(prev['room'])
                except Exception:
                    pass
            if room and room not in rooms:
                rooms.append(room)
            if rooms:
                db.execute(
                    "insert or replace into kv values('restart_notify', ?)",
                    (json.dumps({'rooms': rooms, 'room': rooms[0], 'ts': now}),),
                )
            prev_force = False
            prow = db.execute("select v from kv where k='restart_pending'").fetchone()
            if prow and prow[0]:
                try:
                    prev_p = json.loads(prow[0])
                    if isinstance(prev_p, dict) and float(prev_p.get('deadline') or 0) > now:
                        prev_force = bool(prev_p.get('force'))
                except Exception:
                    pass
            pending = {
                'rooms': rooms,
                'ts': now,
                'deadline': now + int(wait_timeout) + 60,
                'force': bool(force) or prev_force,
            }
            db.execute(
                "insert or replace into kv values('restart_pending', ?)",
                (json.dumps(pending),),
            )
    held = False
    with open(lock_path, 'a+') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held = True
        else:
            fcntl.flock(f, fcntl.LOCK_UN)
    return 'held' if held else 'free'


def run_worker(
    db_path,
    lock_path,
    service='taemong-gateway.service',
    delay=2.0,
    wait_timeout=1800.0,
    force=False,
    poll_interval=0.5,
    is_active_fn=None,
    restart_fn=None,
):
    is_active = is_active_fn or _service_is_active
    do_restart = restart_fn or _systemctl_restart
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lock_f = open(lock_path, 'a+')
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_f.close()
        print('restart worker already running (coalesced)', flush=True)
        return 0

    restarted_ok = False
    try:
        if delay > 0:
            time.sleep(delay)
        if not force:
            deadline = time.monotonic() + float(wait_timeout)
            last_log = 0.0
            while True:
                if not is_active(service) or _is_forced(db_path):
                    break
                counts = active_counts(db_path)
                if counts is None:
                    now_m = time.monotonic()
                    if now_m >= deadline:
                        print(f'restart aborted after {wait_timeout}s: state db busy/unreadable', file=sys.stderr, flush=True)
                        return 1
                    time.sleep(poll_interval)
                    continue
                ib, tk, rn = counts
                if ib + tk + rn == 0:
                    break
                now_m = time.monotonic()
                if now_m >= deadline:
                    print(
                        f'restart proceeding after {wait_timeout}s: active work remains (inbound={ib}, tasks={tk}, runs={rn})',
                        file=sys.stderr,
                        flush=True,
                    )
                    break
                if now_m - last_log >= 15.0:
                    print(
                        f'waiting for active work before restarting {service}: inbound={ib} tasks={tk} runs={rn}',
                        file=sys.stderr,
                        flush=True,
                    )
                    last_log = now_m
                time.sleep(poll_interval)
        _kv_refresh_notify(db_path)
        rc = int(do_restart(service))
        if rc == 0:
            restarted_ok = True
        return rc
    finally:
        if not restarted_ok:
            _kv_clear_pending(db_path, clear_notify=True)
        try:
            fcntl.flock(lock_f, fcntl.LOCK_UN)
        except OSError:
            pass
        lock_f.close()


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    norm_argv = []
    i = 0
    while i < len(raw_argv):
        if raw_argv[i] == '--room' and i + 1 < len(raw_argv):
            norm_argv.append('--room=' + raw_argv[i + 1])
            i += 2
        else:
            norm_argv.append(raw_argv[i])
            i += 1
    ap = argparse.ArgumentParser()
    ap.add_argument('mode', choices=('schedule-state', 'worker', 'clear-pending'))
    ap.add_argument('--db', required=True)
    ap.add_argument('--lock', default='')
    ap.add_argument('--room', default='')
    ap.add_argument('--service', default='taemong-gateway.service')
    ap.add_argument('--delay', type=float, default=2.0)
    ap.add_argument('--wait-timeout', type=float, default=1800.0)
    ap.add_argument('--force', action='store_true')
    args = ap.parse_args(norm_argv)
    if args.mode == 'clear-pending':
        _kv_clear_pending(args.db)
        return 0
    if args.mode == 'schedule-state':
        print(schedule_state(args.db, args.lock, room=args.room, wait_timeout=args.wait_timeout, force=args.force))
        return 0
    return run_worker(
        args.db,
        args.lock,
        service=args.service,
        delay=args.delay,
        wait_timeout=args.wait_timeout,
        force=args.force,
    )


if __name__ == '__main__':
    raise SystemExit(main())
