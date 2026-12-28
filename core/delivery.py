"""Durable final text, with a checkpoint per Telegram message."""
import json
import re
import time

def init(db):
    db.execute("""create table if not exists media_out(
        uid integer,seq integer,chat integer,topic integer,name text,data blob,
        state text,due real,mid integer,primary key(uid,seq))""")
    db.execute("""create table if not exists reply_queue(
        uid integer primary key, scope text, chat integer, topic integer, reply integer,
        parts text, state text, attempts integer, due real, created real)""")

def prepare(r, chat, topic, reply, text):
    uid = getattr(r.meter, 'update', None)
    body = re.sub(r'(?m)^\s*MEDIA:\S+\s*$', '', text.replace('[[audio_as_voice]]','')).strip()
    body=r.redact_chat(body)
    if uid is None or not body:
        return None
    key = r.scope(f'{chat}:{topic or 0}')
    with r._db_lock, r.DB:
        r.DB.execute("insert into reply_queue values(?,?,?,?,?,?,'ready',0,0,?)",
                     (uid,key,chat,topic,reply,json.dumps(list(r.chunks(body))),time.time()))
    return uid

def discard(r, uid, recovered=False):
    with r._db_lock, r.DB:
        r.DB.execute('delete from reply_queue where uid=?',(uid,))
        if recovered:
            r.DB.execute("update inbound set state='done',finished=?,payload=null where id=? and state='unknown'",
                         (time.time(),uid))
            task = r.DB.execute("select room,n from tasks where uid=? and state='unknown'",(uid,)).fetchone()
            if task:
                r.control.event(task,'success')

def transmit(r, tg, uid, edit=None, recovered=False):
    with r._db_lock, r.DB:
        if not r.DB.execute("""update reply_queue set state='sending'
                             where uid=? and state in ('ready','retry')""",(uid,)).rowcount:
            raise RuntimeError('delivery already claimed')
        chat, topic, reply, raw, attempts = r.DB.execute(
            'select chat,topic,reply,parts,attempts from reply_queue where uid=?',(uid,)).fetchone()
    try:
        parts = json.loads(raw)
        if not isinstance(parts,list) or not parts or not all(isinstance(part,str) and part for part in parts):
            raise ValueError('invalid queued message')
        edited = edit and edit()
    except Exception:
        # An edit may already have reached Telegram. Never replay it blindly.
        with r._db_lock, r.DB:
            r.DB.execute("update reply_queue set state='unknown' where uid=?", (uid,))
        raise
    if edited:
        discard(r,uid,recovered)
        return
    while parts:
        job = r.control.current()
        if job and job.stop.is_set():
            discard(r,uid)
            raise r.control.Uncertain()
        try:
            result = r._send_chunk(tg,chat,topic,reply,parts[0])
        except Exception:
            with r._db_lock, r.DB:
                r.DB.execute("update reply_queue set state='unknown' where uid=?",(uid,))
            raise
        if not isinstance(result,dict):
            result = {}
        if result.get('ok') is not True:
            # Retry only explicit rejections.
            if result.get('ok') is False:
                parameters = result.get('parameters')
                try:
                    wait = int(parameters.get('retry_after',0)) if isinstance(parameters,dict) else 0
                except (TypeError, ValueError, OverflowError):
                    wait = 0
                delay = max(5 * 2**attempts, min(wait,86400))
                with r._db_lock, r.DB:
                    r.DB.execute("""update reply_queue set state=?,attempts=attempts+1,due=?
                                 where uid=?""",('retry' if attempts<3 else 'failed',time.time()+delay,uid))
            else:
                with r._db_lock, r.DB:
                    r.DB.execute("update reply_queue set state='unknown' where uid=?",(uid,))
            raise RuntimeError('text delivery failed')
        parts.pop(0)
        reply = None
        attempts = 0
        if not parts:
            discard(r,uid,recovered)
        else:
            with r._db_lock, r.DB:
                r.DB.execute("update reply_queue set parts=?,reply=null,attempts=0 where uid=?",(json.dumps(parts),uid))

def recover(r):
    r.DB.execute("update media_out set state='unknown',data=null where state='sending'")
    # Only called under the exclusive startup lock.
    r.DB.execute("update reply_queue set state='retry' where state='ready'")
    r.DB.execute("update reply_queue set state='unknown' where state='sending'")

def _defer(r, uid, seconds):
    # Give later rooms a turn even if the first batch stays blocked.
    with r._db_lock, r.DB:
        r.DB.execute("update reply_queue set due=? where uid=? and state='retry' and due<=?",
                     (time.time()+seconds, uid, time.time()))

def retry(r,tg):
    now = time.time()
    with r._db_lock:
        if not r.DB.execute('select 1 from reply_queue limit 1').fetchone():
            return
    with r._db_lock, r.DB:
        r.DB.execute("delete from reply_queue where created<? and state!='sending'",(now-86400,))
        rows = r.DB.execute("""select uid,scope,chat,topic from reply_queue
                              where state='retry' and due<=? order by due limit 8""",(now,)).fetchall()
    for uid,key,chat,topic in rows:
        if r._draining.is_set():
            break
        try:
            room = f'{chat}:{topic or 0}'
            if str(chat) not in r.ALLOWED_CHATS | {r.OWNER} or r.scope(room)!=key:
                _defer(r,uid,60)
                continue
            rlock = r.room_lock(room)
            if not rlock.acquire(blocking=False):
                _defer(r,uid,5)
                continue
            with r._inflight_cond:
                r._inflight += 1
            try:
                transmit(r,tg,uid,recovered=True)
            finally:
                rlock.release()
                with r._inflight_cond:
                    r._inflight = max(0, r._inflight - 1)
                    if r._inflight == 0:
                        r._inflight_cond.notify_all()
        except Exception as exc:
            r.log.warning('reply retry failed %s',type(exc).__name__)

def attach(r,uid,chat,topic,files):
    with r._db_lock,r.DB:
        r.DB.executemany("insert or ignore into media_out values(?,?,?,?,?,?,'ready',0,null)",
                         [(uid,i,chat,topic,p.name,data) for i,(p,data) in enumerate(files)])


def wait_for_media(r, uid, stop, *, timeout=65):
    """Report only confirmed sends as complete. Leave pending rows with the worker."""
    deadline = time.monotonic() + timeout
    while True:
        with r._db_lock:
            rows = r.DB.execute(
                'select name,state from media_out where uid=? order by seq', (uid,)
            ).fetchall()
        rejected = [name for name, state in rows if state == 'failed']
        if rows and all(state in ('done', 'failed', 'unknown') for _, state in rows):
            return rejected, any(state == 'unknown' for _, state in rows)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or r._draining.is_set() or stop.wait(min(0.5, remaining)):
            return rejected, True


def pump(r,tg):
    # Single consumer. Never acquire the model's room lock or hold DB across I/O.
    from pathlib import Path
    with r._db_lock,r.DB:
        row=r.DB.execute("""select uid,chat,topic from media_out where state='ready'
            and due<=? order by rowid limit 1""",(time.time(),)).fetchone()
        if not row:return False
        uid,chat,topic=row
        batch=[]
        for seq,name,data in r.DB.execute("select seq,name,data from media_out where uid=? and state='ready' order by seq limit 10",(uid,)):
            photo=Path(name).suffix.lower() in ('.jpg','.jpeg','.png','.webp') and len(data or b'')<=9_500_000
            if batch and not photo:break
            batch.append((seq,Path(name),data))
            if not photo:break
        r.DB.executemany("update media_out set state='sending' where uid=? and seq=?",[(uid,i) for i,_,_ in batch])
    def settle(items,state,ids=(),delay=0):
        with r._db_lock,r.DB:
            for j,(i,_,_) in enumerate(items):
                r.DB.execute("update media_out set state=?,data=case when ?='ready' then data end,mid=?,due=? where uid=? and seq=?",
                             (state,state,ids[j] if ids else None,time.time()+delay,uid,i))
            if delay:r.DB.execute("update media_out set due=? where chat=? and state='ready'",(time.time()+delay,chat))
    def send(items):
        try:
            if len(items)>1:
                resp=tg.album(chat,topic,[(p,b) for _,p,b in items])
            else:
                _,p,data=items[0]
                resp=r._upload_artifact(tg,p,chat,topic,data)
            if resp.get('ok'):
                result=resp['result']
                ids=[v['message_id'] for v in (result if isinstance(result,list) else [result])]
                if len(ids)!=len(items):raise ValueError()
                settle(items,'done',ids);return
            if resp.get('error_code')==429:
                settle(items,'ready',delay=max(1,float(resp['parameters']['retry_after'])));return
            if len(items)>1 and resp.get('error_code')==400:
                settle(items,'ready')
                # A rejected album is safe to split; timeouts are not.
                for i,p,data in items:
                    with r._db_lock,r.DB:
                        if r._draining.is_set() or not r.DB.execute("update media_out set state='sending' where uid=? and seq=? and state='ready' and due<=?",(uid,i,time.time())).rowcount:break
                    send([(i,p,data)])
                return
            settle(items,'failed')
            r.log.warning('media send failed chat=%s code=%s desc=%s files=%s',
                          chat, resp.get('error_code'), str(resp.get('description') or '')[:120],
                          ','.join(p.name for _, p, _ in items))
        except Exception as exc:
            settle(items,'unknown');r.log.warning('media uncertain %s',type(exc).__name__)
    send(batch)
    return True


def media_worker(r,tg):
    while not r._draining.is_set():
        try:
            if pump(r,tg):continue
        except Exception as exc:r.log.warning('media worker %s',type(exc).__name__)
        r._draining.wait(.5)


def worker(r,tg):
    while not r._draining.is_set():
        try:
            retry(r,tg)
            if (
                not r._draining.is_set()
                and not getattr(r, '_is_restart_pending', lambda: False)()
                and not getattr(r, '_restart_lock_held', lambda: False)()
            ):
                if r.kv_get('restart_notify'):
                    r._notify_restart(tg)
                if r.kv_get('interrupted_notify'):
                    r._notify_interrupted(tg)
        except Exception as exc:
            r.log.warning('reply queue %s',type(exc).__name__)
        r._draining.wait(10)
