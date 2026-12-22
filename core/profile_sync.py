"""Versioned, per-owner Markdown profiles. Caller serializes access with the DB lock."""
import hashlib
import os
import re
import stat
import tempfile
import time

from store import redact

_SCOPE = re.compile(r'(?:global|-?[0-9]+:[0-9]+):owner-[0-9]+')
_NAME = re.compile(r'[a-zA-Z0-9_-]{1,48}')
_ENTRY = re.compile(r'^<!-- relay:([a-zA-Z0-9_-]{1,48}) -->$', re.M)
_FILES = {'memory': 'MEMORY.md', 'user': 'USER.md'}
_MAX_BYTES = 512_000
_PRIVATE = re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?:학번|user_?id|로그인\s*아이디)\s*[:=：]|\b\d{8,}\b',re.I)


def supports(key):
    return bool(_SCOPE.fullmatch(key))


def validate(kind, name, body):
    if kind not in ('memory','user','skill') or not _NAME.fullmatch(name):
        raise ValueError('invalid profile key')
    value = redact(body).strip()
    if (not value or len(value) > (16000 if kind == 'skill' else 1800)
            or (kind != 'skill' and '.hermes/' in value) or '\0' in value or _ENTRY.search(value)
            or _PRIVATE.search(value)):
        raise ValueError('invalid profile value')
    return value


def put(db, key, kind, name, body):
    db.execute('insert into versions values(?,?,?,?,?) on conflict(room,kind,name,body) '
               'do update set ts=excluded.ts', (key,kind,name,validate(kind,name,body),time.time()))


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _directory(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if not path.exists() and not path.is_symlink():
        return False
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError('invalid profile directory')
    return True


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as fp:
        st = os.fstat(fp.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > _MAX_BYTES:
            raise ValueError('invalid profile file')
        return fp.read(_MAX_BYTES+1)


def _write(path, data, previous):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fp:
        tmp = fp.name
        try:
            fp.write(data)
            fp.flush()
            os.fsync(fp.fileno())
            if previous is None:
                os.link(tmp, path)
            elif _read(path) == previous:
                os.replace(tmp, path)
            else:
                raise ValueError('profile changed during sync')
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def _parse(kind, path, raw):
    text = raw.decode('utf8')
    if kind == 'skill':
        return {path.parent.name: text}
    markers = list(_ENTRY.finditer(text))
    if not markers:
        return {'note_'+_digest(s.encode())[:16]: s for s in text.split('§') if s.strip()}
    if text[:markers[0].start()].strip():
        raise ValueError('unexpected text before first entry')
    entries = {}
    for i, marker in enumerate(markers):
        name = marker[1]
        if name in entries:
            raise ValueError('duplicate profile key')
        end = markers[i+1].start() if i+1 < len(markers) else len(text)
        entries[name] = text[marker.end():end].strip()
    return entries


def sync(db, data, key, change=None):
    """Import local edits before applying an explicit change, then publish DB updates.

    Only previously generated files can be replaced. Manually added files are
    import-only. Missing entries never delete a version or promote a policy.
    """
    if not supports(key):
        raise ValueError('invalid owner scope')
    db.execute('create table if not exists profile_files(room text, path text, digest text, '
               'managed integer, primary key(room,path))')
    root = data/'profiles'/key
    previous = {p:(d,m) for p,d,m in db.execute('select path,digest,managed from profile_files where room=?',(key,))}
    paths = {root/f:k for k,f in _FILES.items()}
    skills = root/'skills'
    if _directory(root.parent) and _directory(root) and _directory(skills):
        for child in skills.iterdir():
            if _NAME.fullmatch(child.name) and _directory(child):
                paths[child/'SKILL.md'] = 'skill'
    snapshots = {}
    for path,kind in paths.items():
        raw = _read(path)
        if raw is None:
            continue
        rel = str(path.relative_to(root))
        digest = _digest(raw)
        old, managed = previous.get(rel,(None,0))
        if old != digest:
            rows = _parse(kind,path,raw)
            for name, value in rows.items():
                if kind=='memory' and name.startswith('policy_'):
                    continue
                clean = validate(kind,name,value)
                if clean != value.strip():
                    raise ValueError('unsafe profile edit')
                last = db.execute('select body from versions where room=? and kind=? and name=? '
                                  'order by ts desc,rowid desc limit 1',(key,kind,name)).fetchone()
                if not last or last[0]!=clean:
                    put(db,key,kind,name,clean)
            db.execute('insert or replace into profile_files values(?,?,?,?)',(key,rel,digest,managed))
        snapshots[path] = (raw, managed)
    if change:
        put(db,key,*change)
    outputs = {}
    rows = db.execute('select kind,name,body from versions where room=? order by ts desc,rowid desc',(key,))
    for kind,name,body in rows:
        if kind not in ('user','memory','skill') or not _NAME.fullmatch(name):
            continue
        path = skills/name/'SKILL.md' if kind=='skill' else root/_FILES[kind]
        entries = outputs.setdefault(path,{})
        if name not in entries:
            try:
                entries[name] = validate(kind,name,body)
            except ValueError:
                entries[name] = ''
    for path,entries in outputs.items():
        old,managed = snapshots.get(path,(None,True))
        if not managed:
            continue
        values = [(n,b) for n,b in entries.items() if b]
        if not values:
            continue
        if path.name=='SKILL.md':
            text = values[0][1]+'\n'
        else:
            text = '\n'.join(f'<!-- relay:{n} -->\n{b}\n' for n,b in values)
        raw = text.encode()
        if raw == old:
            continue
        if len(raw) > _MAX_BYTES:
            raise ValueError('profile file too large')
        for parent in (root.parent,root, *((skills,path.parent) if path.parent!=root else ())):
            _directory(parent, True)
        _write(path,raw,old)
        db.execute('insert or replace into profile_files values(?,?,?,1)',
                   (key,str(path.relative_to(root)),_digest(raw)))


def delete_entry(db, data, key, kind, name):
    """Remove a memory/user/skill entry from DB and managed profile markdown."""
    if kind not in ('memory', 'user', 'skill') or not _NAME.fullmatch(name):
        raise ValueError('invalid profile key')
    removed = db.execute(
        'delete from versions where room=? and kind=? and name=?',
        (key, kind, name),
    ).rowcount
    if supports(key) and kind in _FILES:
        db.execute('create table if not exists profile_files(room text, path text, digest text, '
                   'managed integer, primary key(room,path))')
        root = data / 'profiles' / key
        path = root / _FILES[kind]
        rel = str(path.relative_to(root))
        row = db.execute('select digest, managed from profile_files where room=? and path=?', (key, rel)).fetchone()
        raw = _read(path)
        if raw is not None and row and row[1]:
            entries = {}
            for n, b in db.execute(
                'select name, body from versions where room=? and kind=? order by ts desc, rowid desc',
                (key, kind),
            ):
                if n not in entries and _NAME.fullmatch(n):
                    try:
                        entries[n] = validate(kind, n, b)
                    except ValueError:
                        pass
            text = '\n'.join(f'<!-- relay:{n} -->\n{b}\n' for n, b in entries.items() if b)
            new_raw = text.encode()
            if new_raw != raw:
                _write(path, new_raw, raw)
                db.execute('insert or replace into profile_files values(?,?,?,1)', (key, rel, _digest(new_raw)))
    legacy = data / 'assets' / key / ('memories' if kind == 'memory' else 'skills') / f'{name}.md'
    try:
        if legacy.is_file() and not legacy.is_symlink():
            legacy.unlink()
            removed = max(removed, 1)
    except OSError:
        pass
    return removed > 0
