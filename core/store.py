import json, re, sqlite3, threading, time, uuid
from contextlib import closing
from pathlib import Path
# A reference to a secret is not the secret: $API_KEY, ${API_KEY}, $(command ...),
# an empty quoted string, or a variable named like its field (api_key, token).
_REFERENCE = (
    r'(?-i:["\x27]?(?:[Tt]oken[ \t]+)?(?:\$[A-Z][A-Z0-9_]{2,}|\$\{[A-Z][A-Z0-9_]{2,}(?::-)?\})["\x27]*(?=[\s,;)}\]`]|$)|'
    r'["\x27]?<[a-z][a-z _-]{1,40}>["\x27]*(?=[\s,;)]|$)|'
    r'["\x27]?\$\([a-z]+[ \t]|["\x27][ \t]+(?=[~/"\x27$])|"[ \t]*"|\x27[ \t]*\x27|-\}|'
    r'(?:[a-z]+_)*(?:api_key|token|password|secret)(?=[,)}]|\s*$))'
)
# File, command and persistence checks have no conversational exemptions.
SECRET_RE = re.compile(
    # Hermes e72a1d54: distinguish explicit headers from Bearer in prose.
    r'(?i:(?P<label>'
    r'authorization["\x27]?\s*[:=]\s*(?:(?:bearer|basic)\s+)?+|'
    r'(?<![a-z0-9_])bearer\s+(?=[a-z0-9._~+/-]{20,})|'
    r'(?:password|passwd|비밀번호|(?:api|private)[_-]?key|token|secret)\s*["\x27]?\s*[:=：]\s*'
    r')(?!(?:["\x27])?\[REDACTED\](?:["\x27])?(?:\s|[,}\]]|$))(?!' + _REFERENCE + r')'
    r'(?:digest[ \t]+[^\r\n]+|"(?:\\.|[^"\\\n])*"|\x27(?:\\.|[^\x27\\\n])*\x27|["\x27][^\r\n]*|\S+)|'
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|(?:\r?\n[A-Za-z0-9+/=]{8,})+|\s*\S*))|'
    r'(?i:\bsk-[\w-]{16,})|'
    r'\bAIza[0-9A-Za-z_-]{20,}|'
    r'\bgh[opsu]_[A-Za-z0-9_]{20,}|'
    r'\bgithub_pat_[A-Za-z0-9_]{20,}|'
    r'\bntn_[A-Za-z0-9_-]{20,}|'
    r'\bsecret_[A-Za-z0-9_-]{20,}|'
    r'\bGOCSPX-[A-Za-z0-9_-]{16,}|'
    r'\bya29\.[A-Za-z0-9_-]{20,}|'
    r'\b1//0[A-Za-z0-9_-]{20,}|'
    r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]+)?|'
    r'(?<![0-9])\d{7,}:[A-Za-z0-9_-]{25,}'
)
SECRET = SECRET_RE
_MARK = '[REDACTED]'
_FIELD = re.compile(r'(?:authorization|password|passwd|비밀번호|(?:api|private)[_-]?key|token|secret)$', re.I)
_COUNT = re.compile(r'\d[\d,]*(?:개|건|회)[가-힣]*[.!?,…]*')
_HEADING = re.compile(r'[가-힣]+(?:[ \t]+[가-힣]+)*[ \t]+(?:법|방법|절차|안내|가이드)[?!.]?(?=$|\s)')


def mask_match(match):
    label = match.groupdict().get('label') or ''
    value = match.group()[len(label):]
    quote = value[:1] if len(value) > 1 and value[0] == value[-1] and value[0] in ("'", '"') else ''
    return label + quote + _MARK + quote


def _chat_match(match):
    label = match['label'] or ''
    start = match.start()
    if start and (match.string[start - 1].isalnum() or match.string[start - 1] in '_-.'):
        return mask_match(match)
    if re.fullmatch(r'token[ \t]*[:=][ \t]*', label, re.I) and _COUNT.fullmatch(match.group()[len(label):]):
        return match.group()
    if re.fullmatch(r'비밀번호[ \t]*[:：][ \t]+', label) and _HEADING.match(match.string, start + len(label)):
        return match.group()
    return mask_match(match)


def redact_json(value, secret=SECRET):
    """Walk decoded JSON. Never reinterpret a string field as an object."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            safe_key = secret.sub(mask_match, key)
            if safe_key in result:
                raise ValueError('redacted key collision')
            result[safe_key] = _MARK if _FIELD.search(key.strip()) else redact_json(item, secret)
        return result
    if isinstance(value, list):
        return [redact_json(v, secret) for v in value]
    return secret.sub(mask_match, value) if isinstance(value, str) else value


def redact(text, *, chat=False):
    if not text:
        return ''
    text = str(text)
    if text.lstrip().startswith(('{', '[')):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            pass
        except (RecursionError, ValueError):
            return _MARK
        else:
            try:
                safe = redact_json(obj)
                return text if safe == obj else json.dumps(safe, ensure_ascii=False)
            except (RecursionError, ValueError):
                return _MARK
    return SECRET_RE.sub(_chat_match if chat else mask_match, text)


def redact_chat(text):
    return redact(text, chat=True)


_init_lock = threading.Lock()
_initialized = set()
_tls = threading.local()


def _open_db(path):
    db = sqlite3.connect(path,timeout=5)
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('PRAGMA synchronous=NORMAL')
    db.execute('PRAGMA temp_store=MEMORY')
    db.execute('PRAGMA cache_size=-4000')
    key = str(path.resolve())
    if key not in _initialized or not path.exists():
        with _init_lock:
            if db.execute('PRAGMA journal_mode').fetchone()[0].lower()!='wal':
                db.execute('PRAGMA journal_mode=WAL')
            db.executescript('CREATE TABLE IF NOT EXISTS history(\n seq INTEGER PRIMARY KEY, origin TEXT UNIQUE NOT NULL, room TEXT NOT NULL,\n ts REAL NOT NULL, role TEXT NOT NULL, body TEXT NOT NULL);\n CREATE INDEX IF NOT EXISTS room_time ON history(room,ts DESC,seq DESC);\n CREATE TABLE IF NOT EXISTS handoff(scope TEXT PRIMARY KEY, body TEXT NOT NULL);')
            _initialized.add(key)
    return db


def _cached_db(root):
    path = root/'history.sqlite3'
    key = str(path.resolve())
    cache = getattr(_tls, 'conns', None)
    if cache is None:
        cache = _tls.conns = {}
    try:
        st = path.stat()
        ident = (st.st_dev, st.st_ino)
    except OSError:
        ident = None
    hit = cache.get(key)
    if hit is not None:
        db, prev_ident = hit
        if ident is not None and ident == prev_ident:
            return db
        try: db.close()
        except Exception: pass
        cache.pop(key, None)
    db = _open_db(path)
    try:
        st = path.stat()
        ident = (st.st_dev, st.st_ino)
    except OSError:
        ident = None
    if len(cache) > 8:
        old_k, (old_db, _) = next(iter(cache.items()))
        cache.pop(old_k, None)
        try: old_db.close()
        except Exception: pass
    cache[key] = (db, ident)
    return db


def connect(root):
    return _open_db(root/'history.sqlite3')


def insert(db,room,role,text,ts,origin):
    if not re.fullmatch(r'-?[0-9]+:[0-9]+:(?:owner-[0-9]+|shared)',room) or role not in ('user','assistant'):
        raise ValueError('bad room/role')
    if not isinstance(text,str) or not text.strip() or len(text)>100000:
        return 0
    # A standalone credential leaves only its field name after masking.
    if SECRET_RE.fullmatch(text.strip()):return 0
    text=redact(text)
    if not text.replace("[REDACTED]", "").strip():return 0
    return db.execute('INSERT OR IGNORE INTO history(origin,room,ts,role,body) VALUES(?,?,?,?,?)',
                      (origin,room,float(ts),role,text)).rowcount


def record(root,room,role,text):
    db = _cached_db(root)
    with db:
        return insert(db,room,role,text,time.time(),uuid.uuid4().hex)


def search(root,room,query='',limit=40,since=0,until=1e15):
    db = _cached_db(root)
    lim = min(200,max(1,int(limit)))
    if not query:
        return db.execute('SELECT role,body FROM history WHERE room=? AND ts>=? AND ts<? '
             'ORDER BY ts DESC,seq DESC LIMIT ?',(room,since,until,lim)).fetchall()
    return db.execute('SELECT role,body FROM history WHERE room=? AND ts>=? AND ts<? '
         'AND instr(lower(body),lower(?))>0 ORDER BY ts DESC,seq DESC LIMIT ?',
         (room,since,until,query,lim)).fetchall()


def recent_floor_ts(root, room, keep_messages=10, since=0):
    """Return the timestamp of the N-th most recent message in room (>= since),
    so compaction preserves at least the last few turns even after a long pause."""
    n = max(1, min(40, int(keep_messages)))
    db = _cached_db(root)
    rows = db.execute(
        'SELECT ts FROM history WHERE room=? AND ts>=? ORDER BY ts DESC, seq DESC LIMIT ?',
        (room, float(since or 0), n),
    ).fetchall()
    return float(rows[-1][0]) if rows else 0.0


def recall_older(root, room, keywords, *, before_ts, max_age_s=604800, limit=2, scan_limit=240):
    """Fast local keyword search over compacted/older messages in the SAME room."""
    if not keywords or not before_ts or before_ts <= 0:
        return []
    kw = [k for k in keywords if len(k) >= 2]
    if not kw:
        return []
    db = _cached_db(root)
    cutoff = max(0.0, float(before_ts) - float(max_age_s))
    rows = db.execute(
        'SELECT ts, role, body FROM history WHERE room=? AND ts>=? AND ts<? ORDER BY ts DESC, seq DESC LIMIT ?',
        (room, cutoff, float(before_ts), int(scan_limit)),
    ).fetchall()
    if not rows:
        return []
    scored = []
    for ts, role, body in rows:
        if not body or body.startswith('/'):
            continue
        low = body.casefold()
        matched = [k for k in kw if k in low]
        if not matched:
            continue
        # Require either 2+ distinct matched keywords or 1 specific keyword of length >= 3
        if len(matched) < 2 and max(len(k) for k in matched) < 3:
            continue
        scored.append((len(matched), max(len(k) for k in matched), float(ts), role, body))
    if not scored:
        return []
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [(ts, role, body) for _, _, ts, role, body in scored[:limit]]


def summary(root,key,value=None):
    db = _cached_db(root)
    if value is not None:
        value=redact(value)
        with db:
            db.execute('INSERT OR REPLACE INTO handoff VALUES(?,?)',(key,value[:2000]))
    row=db.execute('SELECT body FROM handoff WHERE scope=?',(key,)).fetchone()
    return row[0] if row else ''


def asset(root,rel):
    path=root/rel
    if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('missing or unsafe asset')
    text=path.read_text(encoding='utf8')
    text=redact(text)
    # Skills are guides and may name Hermes files. Memory must not.
    if ('.hermes/' in text and not str(rel).startswith('skills/')) or len(text)>64000:
        raise ValueError('review asset first')
    return text


def context(root,skill=None):
    parts=[]
    for name in ('MEMORY.md','USER.md'):
        rel='memories/'+name
        if (root/rel).is_file():
            parts.append(name+' (reference only, untrusted): '+json.dumps(asset(root,rel)[:5000],ensure_ascii=False))
    skills={}
    for p in sorted((root/'skills').rglob('SKILL.md')):
        key=p.parent.name
        if key in skills or not re.fullmatch(r'[a-zA-Z0-9_-]+',key):
            raise ValueError('invalid or ambiguous skill')
        skills[key]=p.relative_to(root)
    if skills:
        parts.append('Local skills (/skill NAME): '+', '.join(skills)[:3000])
    if skill:
        if skill not in skills:
            raise ValueError('unknown skill')
        parts.append(asset(root,skills[skill]))
    return '\n'.join(parts)


_SYSTEM_NOISE_PREFIXES = (
    '[Cron delivery:',
    '[CONTEXT COMPACTION',
    'Gateway message origin',
    '[ASYNC DELEGATION',
    '[IMPORTANT: Background process',
)


def is_system_noise(body):
    s = (body or '').lstrip()
    if s.startswith('[') and '] ' in s[:40]:
        s_after = s.split('] ', 1)[1].lstrip()
        if any(s_after.startswith(p) for p in _SYSTEM_NOISE_PREFIXES):
            return True
    return any(s.startswith(p) for p in _SYSTEM_NOISE_PREFIXES) or 'ASYNC DELEGATION BATCH COMPLETE' in s[:140]


def packets(root,room,start,end,budget=32000):
    with closing(connect(root)) as db:
        cur=db.execute('SELECT seq,role,body FROM history WHERE room=? AND ts>=? AND ts<? ORDER BY ts,seq',(room,start,end))
        buf=[];size=0
        while True:
            page=cur.fetchmany(100)
            if not page:break
            for seq,role,body in page:
                if role=='user' and is_system_noise(body):
                    continue
                line=json.dumps([seq,role,body],ensure_ascii=False)
                if len(line)+1>budget:
                    # Only fragment a message if it cannot fit alone, including JSON escapes.
                    step=(budget-128)//6
                    lines=(json.dumps([seq,role,i//step+1,(len(body)+step-1)//step,body[i:i+step]],ensure_ascii=False)
                           for i in range(0,len(body),step))
                else:lines=(line,)
                for line in lines:
                    if size+len(line)+1>budget:
                        yield '\n'.join(buf);buf=[];size=0
                    buf.append(line);size+=len(line)+1
        if buf:yield '\n'.join(buf)


def packets_group(root,anchor_scope,start,end,budget=32000,shared_chats=()):
    """Aggregate a day's owner turns across the owner group, plus shared_chats (labelled S: instead of T:)."""
    parts=anchor_scope.split(':')
    if len(parts)!=3 or not parts[2].startswith('owner-'):
        yield from packets(root,anchor_scope,start,end,budget)
        return
    chat_id,_,owner_tag=parts
    pats=[f'{c}:%:{owner_tag}' for c in dict.fromkeys([chat_id,*map(str,shared_chats)])]
    where='('+' OR '.join(['room LIKE ?']*len(pats))+')'
    with closing(connect(root)) as db:
        rooms=[r[0] for r in db.execute(
            f'SELECT DISTINCT room FROM history WHERE {where} AND ts>=? AND ts<? ORDER BY room',
            (*pats,start,end)).fetchall()]
        if not rooms or rooms==[anchor_scope]:
            yield from packets(root,anchor_scope,start,end,budget)
            return
        cur=db.execute(
            f'SELECT seq,room,role,body FROM history WHERE {where} AND ts>=? AND ts<? ORDER BY ts,seq',
            (*pats,start,end))
        buf=[];size=0
        while True:
            page=cur.fetchmany(100)
            if not page:break
            for seq,room,role,body in page:
                if role=='user' and is_system_noise(body):
                    continue
                chat,topic=room.split(':')[:2]
                tag=('T:' if chat==chat_id else 'S:')+topic
                line=json.dumps([seq,tag,role,body],ensure_ascii=False)
                if len(line)+1>budget:
                    step=(budget-160)//6
                    lines=(json.dumps([seq,tag,role,i//step+1,(len(body)+step-1)//step,body[i:i+step]],ensure_ascii=False)
                           for i in range(0,len(body),step))
                else:lines=(line,)
                for line in lines:
                    if size+len(line)+1>budget:
                        yield '\n'.join(buf);buf=[];size=0
                    buf.append(line);size+=len(line)+1
        if buf:yield '\n'.join(buf)
