"""Keyring + encrypted-fallback password vault for Taemong-gateway.

Passwords and optional TOTP seeds are stored in GNOME Keyring (`secret-tool`)
with a Fernet-encrypted local fallback (`data/vault.enc` + `data/vault.key`,
both 0600) so headless server reboots never lock out the vault.
`data/vault_index.json` (0600) stores non-secret metadata ONLY (handle, origins,
username, has_otp, note). All vault files and secret-tool are blocked from agent
access in `core/guard.py`.
"""
import base64
import contextlib
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.parse
from pathlib import Path
from zoneinfo import ZoneInfo

SERVICE_NAME = 'taemong-vault'
HANDLE_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,47}$')
KST = ZoneInfo('Asia/Seoul')
_OTP_ALGOS = {'SHA1': 'sha1', 'SHA256': 'sha256', 'SHA512': 'sha512'}


def _secret_tool_bin():
    return shutil.which('secret-tool') or '/usr/bin/secret-tool'


def _index_path(data_dir):
    return Path(data_dir) / 'vault_index.json'


def _enc_path(data_dir):
    return Path(data_dir) / 'vault.enc'


def _key_path(data_dir):
    return Path(data_dir) / 'vault.key'


def _lock_path(data_dir):
    return Path(data_dir) / '.vault.lock'


@contextlib.contextmanager
def _vault_lock(data_dir):
    base = Path(data_dir)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    lp = _lock_path(base)
    fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def validate_handle(handle):
    h = str(handle or '').strip().lower()
    if not HANDLE_RE.fullmatch(h):
        raise ValueError('별칭은 소문자·숫자·하이픈·밑줄 1~48자여야 합니다.')
    return h


def normalize_origin_url(url_or_origin):
    raw = str(url_or_origin or '').strip()
    u = urllib.parse.urlsplit(raw)
    if u.scheme.lower() != 'https' or not u.hostname or u.username is not None or u.password is not None:
        raise ValueError(f'HTTPS origin이 필요합니다: {raw!r}')
    host = u.hostname.lower().rstrip('.')
    try:
        port = u.port
    except ValueError as exc:
        raise ValueError(f'잘못된 포트: {raw!r}') from exc
    if port is None or port == 443:
        return f'https://{host}'
    return f'https://{host}:{port}'


def normalize_otp_secret(value):
    val = str(value or '').strip()
    if not val:
        return ''
    digits, period, algo = 6, 30, 'SHA1'
    if val.lower().startswith('otpauth://'):
        parsed = urllib.parse.urlparse(val)
        if parsed.netloc.lower() != 'totp':
            raise ValueError('otpauth://totp 형식만 지원합니다.')
        qs = {k.lower(): v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        val = qs.get('secret', '')
        digits = int(qs.get('digits', digits))
        period = int(qs.get('period', period))
        algo = qs.get('algorithm', algo).upper().replace('-', '')
        if digits not in (6, 7, 8) or period <= 0 or algo not in _OTP_ALGOS:
            raise ValueError('지원하지 않는 TOTP 옵션입니다.')
    seed = re.sub(r'[\s-]', '', val).upper().rstrip('=')
    if not seed or re.search(r'[^A-Z2-7]', seed):
        raise ValueError('OTP 키는 base32 또는 otpauth://totp URI여야 합니다.')
    if (digits, period, algo) == (6, 30, 'SHA1'):
        return seed
    return f'{seed}|{digits}|{period}|{algo}'


def totp_now(seed, *, at=None):
    if not seed:
        return ''
    digits, period, algo = 6, 30, 'sha1'
    raw_seed = str(seed)
    if '|' in raw_seed:
        raw_seed, d, p, a = raw_seed.split('|', 3)
        digits, period, algo = int(d), int(p), _OTP_ALGOS.get(a.upper(), 'sha1')
    key = base64.b32decode(raw_seed + '=' * (-len(raw_seed) % 8), casefold=True)
    counter = int((at if at is not None else time.time()) // period)
    digest = hmac.new(key, struct.pack('>Q', counter), getattr(hashlib, algo)).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def _atomic_write_bytes(path, data, mode=0o600):
    p = Path(path)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = p.with_name(p.name + '.tmp')
    fd = os.open(str(tmp), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    os.replace(tmp, p)


def _fernet_instance(data_dir, *, create=False):
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        return None
    kp = _key_path(data_dir)
    if kp.is_symlink():
        raise PermissionError('unsafe vault key')
    if kp.is_file():
        os.chmod(kp, 0o600)
        return Fernet(kp.read_bytes().strip())
    if not create:
        return None
    key = Fernet.generate_key()
    _atomic_write_bytes(kp, key + b'\n', mode=0o600)
    return Fernet(key)


def _load_enc_secrets(data_dir):
    ep = _enc_path(data_dir)
    if not ep.is_file():
        return {}
    if ep.is_symlink():
        raise PermissionError('unsafe vault enc')
    f = _fernet_instance(data_dir, create=False)
    if f is None:
        return {}
    try:
        raw = f.decrypt(ep.read_bytes())
        obj = json.loads(raw.decode('utf-8'))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _save_enc_secrets(data_dir, secrets_map):
    f = _fernet_instance(data_dir, create=True)
    if f is None:
        return False
    blob = f.encrypt(json.dumps(secrets_map, ensure_ascii=False).encode('utf-8'))
    _atomic_write_bytes(_enc_path(data_dir), blob, mode=0o600)
    return True


def load_index(data_dir):
    p = _index_path(data_dir)
    if not p.is_file():
        return {}
    if p.is_symlink():
        raise PermissionError('unsafe vault index')
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_index(data_dir, idx):
    payload = (json.dumps(idx, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    _atomic_write_bytes(_index_path(data_dir), payload, mode=0o600)


def _meta_origins(meta):
    out = []
    for raw in [meta.get('origin'), *(meta.get('origins') or [])]:
        if not raw:
            continue
        try:
            norm = normalize_origin_url(raw)
        except ValueError:
            continue
        if norm not in out:
            out.append(norm)
    return out


def list_items(data_dir):
    """Return non-secret vault metadata only (never passwords or OTP seeds)."""
    idx = load_index(data_dir)
    items = []
    for handle in sorted(idx):
        meta = idx.get(handle)
        if not isinstance(meta, dict):
            continue
        origins = _meta_origins(meta)
        items.append({
            'handle': handle,
            'origin': origins[0] if origins else str(meta.get('origin') or ''),
            'origins': origins,
            'username': str(meta.get('username') or ''),
            'has_otp': bool(meta.get('has_otp')),
            'note': str(meta.get('note') or ''),
        })
    return items


def add_item(data_dir, handle, origin_url, username, password, note='', *,
             extra_origins=None, otp_secret='', run_fn=None):
    """Store secrets in GNOME Keyring + Fernet fallback and metadata in vault_index.json."""
    h = validate_handle(handle)
    primary = normalize_origin_url(origin_url)
    origins = [primary]
    for ex in (extra_origins or ()):
        norm = normalize_origin_url(ex)
        if norm not in origins:
            origins.append(norm)
    user = str(username or '').strip()
    pw = str(password or '')
    otp = normalize_otp_secret(otp_secret) if otp_secret else ''
    if not user or not pw or '\0' in user or '\0' in pw:
        raise ValueError('아이디와 비밀번호가 필요합니다.')

    fn = run_fn or subprocess.run
    with _vault_lock(data_dir):
        keyring_ok = False
        keyring_err = ''
        try:
            res = fn(
                [_secret_tool_bin(), 'store', f'--label=Taemong Vault ({h})',
                 'service', SERVICE_NAME, 'handle', h],
                input=pw, capture_output=True, text=True, timeout=15,
            )
            keyring_ok = (res.returncode == 0)
            if not keyring_ok:
                keyring_err = (res.stderr or '').strip()[:120]
        except Exception as exc:
            keyring_err = str(exc)[:120]

        enc_map = _load_enc_secrets(data_dir)
        entry = {'password': pw}
        if otp:
            entry['otp_secret'] = otp
        enc_map[h] = entry
        enc_ok = _save_enc_secrets(data_dir, enc_map)
        if not keyring_ok and not enc_ok:
            raise RuntimeError(f'keyring & encrypted vault store failed: {keyring_err}')
        idx = load_index(data_dir)
        idx[h] = {
            'origin': primary,
            'origins': origins,
            'username': user,
            'has_otp': bool(otp),
            'keyring_synced': bool(keyring_ok),
            'note': str(note or '').strip()[:120],
            'updated': datetime.datetime.now(KST).isoformat(timespec='seconds'),
        }
        _save_index(data_dir, idx)
    return {'handle': h, 'origin': primary, 'origins': origins, 'username': user, 'has_otp': bool(otp)}


def add_origin(data_dir, handle, extra_origin):
    """Bind an additional allowed HTTPS origin to an existing vault handle."""
    h = validate_handle(handle)
    norm = normalize_origin_url(extra_origin)
    with _vault_lock(data_dir):
        idx = load_index(data_dir)
        meta = idx.get(h)
        if not isinstance(meta, dict):
            raise KeyError(f'미등록 별칭: {h}')
        origins = _meta_origins(meta)
        if norm not in origins:
            origins.append(norm)
        meta['origin'] = origins[0]
        meta['origins'] = origins
        meta['updated'] = datetime.datetime.now(KST).isoformat(timespec='seconds')
        idx[h] = meta
        _save_index(data_dir, idx)
    return origins


def remove_item(data_dir, handle, *, run_fn=None):
    h = validate_handle(handle)
    fn = run_fn or subprocess.run
    with _vault_lock(data_dir):
        try:
            fn(
                [_secret_tool_bin(), 'clear', 'service', SERVICE_NAME, 'handle', h],
                input='', capture_output=True, text=True, timeout=15,
            )
        except Exception:
            pass
        idx = load_index(data_dir)
        existed = h in idx
        idx.pop(h, None)
        _save_index(data_dir, idx)
        enc_map = _load_enc_secrets(data_dir)
        if h in enc_map:
            enc_map.pop(h, None)
            _save_enc_secrets(data_dir, enc_map)
    return existed


def lookup_password(handle, *, run_fn=None):
    """Broker-only keyring lookup. Never expose return value to LLM or logs."""
    h = validate_handle(handle)
    fn = run_fn or subprocess.run
    try:
        res = fn(
            [_secret_tool_bin(), 'lookup', 'service', SERVICE_NAME, 'handle', h],
            input='', capture_output=True, text=True, timeout=15,
        )
        if res.returncode == 0 and res.stdout:
            return res.stdout
    except Exception:
        pass
    return None


def resolve_secret(data_dir, handle, *, run_fn=None):
    """Resolve {origin, origins, username, password, otp_secret} for broker insertion.

    Checks systemd CREDENTIALS_DIRECTORY first, then GNOME Keyring, then Fernet
    encrypted fallback (`data/vault.enc`) so headless reboots never lock out.
    """
    h = validate_handle(handle)
    cred_dir = os.environ.get('CREDENTIALS_DIRECTORY')
    if cred_dir:
        cred = Path(cred_dir) / ('login-' + h)
        if cred.is_file() and not cred.is_symlink():
            item = json.loads(cred.read_text(encoding='utf-8'))
            if item.get('origin') and item.get('password'):
                org = normalize_origin_url(item['origin'])
                return {
                    'origin': org,
                    'origins': [org],
                    'username': str(item.get('username') or ''),
                    'password': str(item['password']),
                    'otp_secret': str(item.get('otp_secret') or ''),
                }
    idx = load_index(data_dir)
    meta = idx.get(h)
    origins = _meta_origins(meta) if isinstance(meta, dict) else []
    if not isinstance(meta, dict) or not origins:
        raise PermissionError('미등록 금고 별칭입니다.')
    keyring_synced = meta.get('keyring_synced', True)
    enc_entry = {}
    pw = None
    if not keyring_synced:
        enc_entry = _load_enc_secrets(data_dir).get(h) or {}
        pw = str(enc_entry.get('password') or '') or None
    if not pw:
        pw = lookup_password(h, run_fn=run_fn)
    if (not pw or meta.get('has_otp')) and not enc_entry:
        enc_entry = _load_enc_secrets(data_dir).get(h) or {}
    if not pw:
        pw = str(enc_entry.get('password') or '')
    if not pw:
        raise PermissionError('키링이 잠겨 있거나 비밀번호를 찾지 못했습니다.')
    return {
        'origin': origins[0],
        'origins': origins,
        'username': str(meta.get('username') or ''),
        'password': pw,
        'otp_secret': str(enc_entry.get('otp_secret') or ''),
    }


def _slugify_label(label, origin_url, used):
    low = str(label or '').strip().lower()
    base = re.sub(r'[^a-z0-9_-]+', '-', low).strip('-_')
    if not base:
        host = (urllib.parse.urlsplit(origin_url).hostname or 'site').lower()
        base = re.sub(r'[^a-z0-9_-]+', '-', host.split('.')[0]).strip('-_') or 'site'
    base = base[:42]
    cand = base
    n = 2
    while cand in used:
        cand = f'{base}-{n}'
        n += 1
    used.add(cand)
    return cand


def import_hermes_vault(data_dir, hermes_vault_dir=None, *, handle_map=None, run_fn=None):
    """Blindly transfer login items from Hermes vault into Taemong vault without printing secrets."""
    from cryptography.fernet import Fernet
    hv = Path(hermes_vault_dir) if hermes_vault_dir else (Path.home() / '.hermes/vault')
    kp = hv / 'vault.key'
    ep = hv / 'vault.json.enc'
    if not kp.is_file() or not ep.is_file():
        raise FileNotFoundError(f'헤르메스 금고 파일을 찾지 못했습니다: {hv}')
    raw = Fernet(kp.read_bytes().strip()).decrypt(ep.read_bytes())
    payload = json.loads(raw.decode('utf-8'))
    items = payload.get('items') if isinstance(payload, dict) else []
    batch_used = set()
    hmap = {str(k).strip().lower(): str(v).strip().lower() for k, v in (handle_map or {}).items()}
    imported = []
    skipped = []
    for it in items:
        if not isinstance(it, dict) or it.get('kind') != 'login':
            skipped.append({'label': str((it or {}).get('label') or '?'), 'reason': 'non-login'})
            continue
        label = str(it.get('label') or '').strip()
        origin_url = str(it.get('origin') or '').strip()
        user = str(it.get('identifier') or '').strip()
        sec = it.get('secret') or {}
        pw = str(sec.get('password') or '')
        otp = str(sec.get('otp_secret') or '')
        extra = [u for u in (it.get('allowed_origins') or []) if u and u != origin_url]
        if not origin_url or not user or not pw:
            skipped.append({'label': label or '?', 'reason': 'incomplete'})
            continue
        handle = hmap.get(label.lower()) or _slugify_label(label, origin_url, batch_used)
        batch_used.add(handle)
        info = add_item(
            data_dir, handle, origin_url, user, pw,
            note=label if label.lower() != handle else '',
            extra_origins=extra, otp_secret=otp, run_fn=run_fn,
        )
        imported.append(info)
    return {'imported': imported, 'skipped': skipped}
