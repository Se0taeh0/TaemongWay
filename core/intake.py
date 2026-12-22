"""Persist inbound updates. Only getUpdates owns the polling cursor."""
import json

def enqueue(r, batch, bridge=False):
    if not batch:
        if bridge:
            return False
        with r._db_lock:
            row = r.DB.execute("select v from kv where k='offset'").fetchone()
        floor = int(row[0]) if row else 0
        return 0 if floor > 2**32 else floor
    db = r.DB
    added = False
    with r._db_lock, db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("select v from kv where k='offset'").fetchone()
        floor = int(row[0]) if row else 0
        # Legacy bridge timestamps exceed Telegram's 32-bit update ID range.
        if floor > 2**32:
            floor = 0
        cursor = floor
        for update in batch:
            uid = update['update_id']
            if type(uid) is not int:
                raise ValueError('bad update')
            if not bridge:
                if uid < floor:
                    continue
                cursor = max(cursor, uid + 1)
            if db.execute("select 1 from retired where kind='inbound' and name='' and number=?", (uid,)).fetchone():
                continue
            if db.execute("insert or ignore into inbound(id,payload,cb,state) values(?,?,?,'queued')",
                          (uid, json.dumps(update), bool(update.get('callback_query')))).rowcount:
                r.control.intake(update)
                added = True
        if not bridge and (cursor != floor or row is None):
            db.execute("insert or replace into kv values('offset',?)", (str(cursor),))
    if added:
        with r._queue_cond:
            r._queue_gen = getattr(r, '_queue_gen', 0) + 1
            r._queue_cond.notify_all()
    return added if bridge else cursor
