"""Track restart notices separately from model replies."""
import json
import time
import re
import math

def notify(r,tg,interrupted=False):
    key = 'interrupted_notify' if interrupted else 'restart_notify'
    raw = r.kv_get(key)
    if not raw:
        return 0
    try:
        data = json.loads(raw)
        if interrupted:
            if not isinstance(data,list):
                return 0
            items = data
        else:
            if not isinstance(data,dict):
                return 0
            items = [{'room':room,'ts':data.get('ts',0)} for room in
                     (data.get('rooms') or [data.get('room')])]
        grouped = {}
        bad_rooms = set()
        for item in items:
            if not isinstance(item,dict) or not isinstance(item.get('room'),str):
                continue
            if not re.fullmatch(r'-?[0-9]{1,19}:[0-9]{1,19}',item['room']):
                bad_rooms.add(item['room'])
                continue
            try:
                age = time.time()-float(item.get('ts') or 0)
            except (ValueError, TypeError, OverflowError):
                continue
            if not math.isfinite(age) or age > (600 if interrupted else 1800):
                continue
            if interrupted and item.get('n') is None:
                continue
            grouped.setdefault(item['room'],[]).append(item)
    except (ValueError,TypeError,AttributeError):
        return 0
    pending = []
    handled_rooms = set()
    sent = 0
    for room,entries in grouped.items():
        try:
            chat,topic = map(int,room.split(':'))
            if str(chat) not in r.ALLOWED_CHATS | {r.OWNER}:
                handled_rooms.add(room)
                continue
            text = '✅ 서비스 재시작 완료'
            if interrupted:
                tags = ', '.join(dict.fromkeys('#'+str(e['n']) for e in entries))
                text = f'⚠️ 서비스 재시작/강제 중단으로 {tags} 작업이 중간에 끊겼어. 이어서 진행할지 알려줘.'
            result = tg.call('sendMessage',chat_id=chat,message_thread_id=topic or None,text=text,_to=8)
            if result.get('ok') is not True:
                pending.extend(entries)
                continue
            sent += 1
            handled_rooms.add(room)
            try:
                r.store.record(r.DATA,r.scope(room),'assistant',text.removeprefix('✅ ')+('.' if not interrupted else ''))
            except Exception as exc:
                r.log.warning('notice history %s',type(exc).__name__)
        except Exception as exc:
            pending.extend(entries)
            r.log.warning('notification failed %s',type(exc).__name__)
    value = ''
    if pending:
        if interrupted:
            value = json.dumps(pending)
        else:
            rooms = list(dict.fromkeys(e['room'] for e in pending))
            value = json.dumps(dict(data,rooms=rooms,room=rooms[0]))
    with r._db_lock,r.DB:
        if not r.DB.in_transaction:
            r.DB.execute('BEGIN IMMEDIATE')
        row = r.DB.execute('select v from kv where k=?',(key,)).fetchone()
        cur_raw = row[0] if row else None
        if cur_raw == raw:
            r.DB.execute('update kv set v=? where k=? and v=?',(value,key,raw))
        elif cur_raw:
            merged_val = value
            try:
                cur_data = json.loads(cur_raw)
            except (ValueError,TypeError):
                cur_data = None
            if not interrupted and isinstance(cur_data,dict):
                cur_rooms_raw = cur_data.get('rooms') or ([cur_data.get('room')] if cur_data.get('room') else [])
                pending_rooms = list(dict.fromkeys(e['room'] for e in pending))
                merged_rooms = []
                for rm in cur_rooms_raw:
                    if isinstance(rm,str) and rm and rm not in handled_rooms and rm not in bad_rooms and rm not in merged_rooms:
                        merged_rooms.append(rm)
                for rm in pending_rooms:
                    if rm not in merged_rooms:
                        merged_rooms.append(rm)
                if merged_rooms:
                    try:
                        cur_ts = float(cur_data.get('ts') or 0)
                    except (ValueError,TypeError,OverflowError):
                        cur_ts = 0.0
                    try:
                        raw_ts = float(data.get('ts') or 0)
                    except (ValueError,TypeError,OverflowError):
                        raw_ts = 0.0
                    latest_ts = max(
                        cur_ts if math.isfinite(cur_ts) else 0.0,
                        raw_ts if math.isfinite(raw_ts) else 0.0,
                    )
                    merged_val = json.dumps(dict(cur_data,rooms=merged_rooms,room=merged_rooms[0],ts=latest_ts))
                else:
                    merged_val = ''
            elif interrupted and isinstance(cur_data,list):
                handled_keys = {(e['room'],e.get('n')) for rm in handled_rooms for e in grouped.get(rm,())}
                pending_by_key = {}
                for e in pending:
                    ek = (e['room'],e.get('n'))
                    prev = pending_by_key.get(ek)
                    try:
                        ets = float(e.get('ts') or 0)
                    except (ValueError,TypeError,OverflowError):
                        ets = 0.0
                    try:
                        pts = float(prev.get('ts') or 0) if prev else -1.0
                    except (ValueError,TypeError,OverflowError):
                        pts = 0.0
                    if prev is None or (math.isfinite(ets) and ets >= pts):
                        pending_by_key[ek] = e
                merged_items = []
                seen_keys = set()
                for item in cur_data:
                    if not isinstance(item,dict) or not isinstance(item.get('room'),str):
                        continue
                    rm = item['room']
                    if not re.fullmatch(r'-?[0-9]{1,19}:[0-9]{1,19}',rm) or item.get('n') is None:
                        continue
                    try:
                        its = float(item.get('ts') or 0)
                    except (ValueError,TypeError,OverflowError):
                        continue
                    if not math.isfinite(its):
                        continue
                    ek = (rm,item.get('n'))
                    if ek in handled_keys or rm in bad_rooms:
                        continue
                    if ek in pending_by_key:
                        pe = pending_by_key[ek]
                        try:
                            pts = float(pe.get('ts') or 0)
                        except (ValueError,TypeError,OverflowError):
                            pts = 0.0
                        if math.isfinite(pts) and pts > its:
                            item = pe
                    seen_keys.add(ek)
                    merged_items.append(item)
                for ek,pe in pending_by_key.items():
                    if ek not in seen_keys:
                        merged_items.append(pe)
                merged_val = json.dumps(merged_items) if merged_items else ''
            r.DB.execute('update kv set v=? where k=?',(merged_val,key))
    return sent


def resume_read_only(r):
    """Replay one interrupted first turn only when it could not have changed files."""
    db = r.DB
    for marker,raw_val in db.execute("select k,v from kv where k glob 'readonly-turn:*'").fetchall():
        suffix = marker.partition(':')[2]
        if not re.fullmatch(r'-?[0-9]{1,19}',suffix) or not -(2**63) <= int(suffix) < 2**63:
            db.execute('delete from kv where k=?',(marker,))
            continue
        uid = int(suffix)
        row = db.execute("""select t.room,t.n,t.mode from tasks t join inbound i on i.id=t.uid
                          where i.id=? and t.state='running' and i.state='effect'
                          and i.tries=1 and i.payload is not null""",(uid,)).fetchone()
        if row:
            scope,n,mode = row
            current = db.execute('select v from kv where k=?',('mode:'+scope,)).fetchone()
            ctrl = getattr(r, 'control', None)
            def_m = ctrl.default_mode() if (ctrl is not None and callable(getattr(ctrl, 'default_mode', None))) else 'research'
            cur_mode = current[0] if current else (def_m if isinstance(def_m, str) else 'research')
            val_str = '' if raw_val is None else str(raw_val).strip()
            allow = False
            if cur_mode == mode:
                if val_str.startswith('{'):
                    try:
                        info = json.loads(val_str)
                    except (ValueError,TypeError):
                        info = None
                    if (isinstance(info,dict) and info.get('access') != 'develop'
                            and info.get('mode') == mode):
                        allow = True
                        if info.get('resume_pending'):
                            try:
                                payload = db.execute('select payload from inbound where id=?',(uid,)).fetchone()[0]
                                msg = json.loads(payload)['message']
                                room = r.control.owner(msg)
                                allow = bool(room and r.scope(room) == scope)
                            except (ValueError, KeyError, TypeError, AttributeError):
                                allow = False
                elif val_str == '1' and mode in ('chat','design','research'):
                    allow = True
            if allow:
                r.control.event((scope,n),'queued')
                db.execute("update inbound set state='queued' where id=?",(uid,))
        db.execute('delete from kv where k=?',(marker,))
