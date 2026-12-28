"""Validate explicit model attachments within one room's workspace."""
import json
import re
import stat
import subprocess
from pathlib import Path
from urllib.parse import unquote
from store import mask_match, redact_json

_LINK = re.compile(r'(?m)^[ \t]*MEDIA:[ \t]*(\S[^\r\n]*?)[ \t]*$|!?\[[^\]\n]*\]\(sandbox:([^\n)]+)\)')
_TEXT = {
    '.txt', '.md', '.csv', '.tsv', '.json', '.jsonl', '.ipynb', '.yaml', '.yml', '.xml',
    '.html', '.css', '.scss', '.svg', '.py', '.js', '.ts', '.tsx', '.jsx', '.sql', '.sh',
    '.bat', '.ps1', '.c', '.cpp', '.h', '.hpp', '.java', '.go', '.rs', '.r', '.toml',
    '.ini', '.cfg', '.tex', '.bib', '.log',
}
_BINARY_DOCS = {
    '.pdf', '.docx', '.doc', '.xlsx', '.xls', '.pptx', '.ppt', '.hwp', '.hwpx',
    '.zip', '.tar', '.gz', '.tgz', '.7z', '.rar',
    '.parquet', '.npy', '.npz', '.onnx',
    '.mov', '.webm', '.mkv', '.bmp', '.flac',
}
_MEDIA = {'.ogg': ('audio/ogg', b''), '.mp3': ('audio/mpeg', b''),
          '.wav': ('audio/x-wav', b''), '.m4a': ('audio/x-m4a', b''),
          '.mp4': ('video/mp4', b''),
          '.gif': ('image/gif', b''),
          '.png': ('image/png', b'IEND\xaeB`\x82'),
           '.jpg': ('image/jpeg', b'\xff\xd9'),
           '.jpeg': ('image/jpeg', b'\xff\xd9'),
           '.webp': ('image/webp', b'')}
_SENSITIVE_NAMES = frozenset({
    'routes.json', 'routes.claude-backup.json', 'relay.env', 'dashboard.env',
    'telethon.env', 'telethon_readonly.session', 'state.db', 'history.sqlite3',
    '.credentials.json', 'auth.json', 'vault_index.json', 'vault.enc', 'vault.key', 'browser.json',
})
_SENSITIVE_DIRS = frozenset({'.ssh', '.gnupg', '.aws', '.config', '.hermes', '.codex', '.claude'})
_OWNER_SECRET_DIRS = frozenset({'.ssh', '.gnupg', '.aws', '.hermes', 'keyrings'})
_OWNER_SYSTEM_BLOCKED = ('/proc', '/sys', '/dev', '/etc/shadow', '/etc/gshadow')
_SENSITIVE_DATA_CHILDREN = frozenset({'login', 'quota', 'relay.log', 'cron', 'inbox', 'development', 'assets', 'browser-profile'})
MAX_ATTACHMENT_BYTES = 20_000_000
MAX_OWNER_ATTACHMENT_BYTES = 50_000_000


def normalize_file_links(text, *, allow_absolute=False):
    text = re.sub(r'(!?\[[^\]\n]*\])\((?:sandbox:)?file://(?:localhost)?(/[^)\n]+)\)',
                  r'\1(sandbox:\2)', text)
    if not allow_absolute:
        return text

    def replace(match):
        path = match[2].strip()
        suffix = Path(unquote(path)).suffix.lower()
        if suffix in _TEXT or suffix in _BINARY_DOCS or suffix in _MEDIA:
            return f'{match[1]}(sandbox:{path})'
        return match[0]

    return re.sub(r'(!?\[[^\]\n]*\])\((/[^)\n]+)\)', replace, text)


def mask_text(raw, suffix, secret):
    text = raw.decode('utf-8')
    if suffix not in ('.json', '.ipynb') and not secret.search(text):
        return raw
    if suffix in ('.json', '.ipynb'):
        try:
            obj = json.loads(text)
            safe = redact_json(obj, secret)
            if safe == obj:
                return raw
            masked = json.dumps(safe, ensure_ascii=False)
        except ValueError:
            masked = secret.sub(mask_match, text)
    else:
        masked = secret.sub(mask_match, text)
    data = masked.encode()
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise PermissionError('unsafe attachment')
    return data


def _is_owner_secret_path(path):
    """Minimal secret-only blacklist for owner attachments (no root/dotdir whitelist)."""
    s = str(path)
    for prefix in _OWNER_SYSTEM_BLOCKED:
        if s == prefix or s.startswith(prefix + '/'):
            return True
    name = path.name.lower()
    if name in _SENSITIVE_NAMES or name.endswith(('.env', '.pem', '.key', '.sock')) or '.sqlite' in name:
        return True
    if name.startswith(('id_rsa', 'id_ed25519')) or re.search(r'\.db(?:$|[._-])', name):
        return True
    if any(p in _OWNER_SECRET_DIRS for p in path.parts):
        return True
    parts = path.parts
    for i, part in enumerate(parts):
        if part == 'data' and i + 1 < len(parts) and parts[i + 1] in _SENSITIVE_DATA_CHILDREN:
            return True
    return False


def _is_sensitive_path(path, root):
    name = path.name.lower()
    if name in _SENSITIVE_NAMES or name.endswith(('.env', '.pem', '.key', '.sock')) or '.sqlite' in name:
        return True
    if name.startswith(('id_rsa', 'id_ed25519')) or re.search(r'\.db(?:$|[._-])', name):
        return True
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return True
    if any(p.startswith('.') for p in rel_parts):
        return True
    if any(p in _SENSITIVE_DIRS or p == 'keyrings' for p in path.parts):
        return True
    parts = path.parts
    for i, part in enumerate(parts):
        if part == 'data' and i + 1 < len(parts) and parts[i + 1] in _SENSITIVE_DATA_CHILDREN:
            return True
    return False


def _check(path, root, secret, *, snapshot=False, extra_roots=(), owner_mode=False):
    if any(c in path.name for c in ('\r','\n','"','\\')) or '..' in path.parts:
        raise PermissionError('unsafe attachment')
    roots = [Path(root)] + [Path(r) for r in extra_roots if r is not None]
    if owner_mode:
        if not path.is_absolute():
            for cand_root in roots:
                cand = cand_root / path
                if cand.exists():
                    path = cand
                    break
            else:
                path = Path(root) / path
        if not path.exists():
            raise FileNotFoundError(str(path))
        real = path.resolve(strict=True)
        if _is_owner_secret_path(real) or (path != real and _is_owner_secret_path(path)):
            raise PermissionError('보안 경로 차단')
        info = real.stat()
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError('일반 파일이 아님')
        if info.st_size <= 0:
            raise ValueError('빈 파일')
        if info.st_size > MAX_OWNER_ATTACHMENT_BYTES:
            raise ValueError('50MB 초과')
        if secret.search(real.name):
            raise PermissionError('sensitive attachment')
        if not snapshot:
            return str(real)
        raw = real.read_bytes()
        suffix = real.suffix.lower()
        if info.st_size <= 10_000_000 and b'\0' not in raw[:8192]:
            try:
                raw.decode('utf-8')
            except UnicodeDecodeError:
                return raw
            return mask_text(raw, suffix, secret)
        return raw
    chosen_root = None
    if not path.is_absolute():
        for cand_root in roots:
            cand = cand_root / path
            if cand.exists():
                path = cand
                chosen_root = cand_root
                break
        if chosen_root is None:
            path = Path(root) / path
            chosen_root = Path(root)
    else:
        for cand_root in roots:
            try:
                if path.is_relative_to(cand_root) or path.resolve().is_relative_to(cand_root.resolve()):
                    chosen_root = cand_root
                    break
            except OSError:
                continue
    if chosen_root is None:
        raise PermissionError('허용되지 않은 경로')
    if not path.exists():
        raise FileNotFoundError(str(path))
    real = path.resolve(strict=True)
    if (not path.is_relative_to(chosen_root)
            or real != path
            or _is_sensitive_path(path, chosen_root)):
        raise PermissionError('unsafe attachment')
    info = path.stat()
    suffix = path.suffix.lower()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or not 0 < info.st_size <= MAX_ATTACHMENT_BYTES
            or suffix not in (_TEXT | _BINARY_DOCS | _MEDIA.keys())):
        raise PermissionError('unsafe attachment')
    raw = path.read_bytes()
    if suffix in _MEDIA:
        mime, tail = _MEDIA[suffix]
        actual = subprocess.run(['/usr/bin/file', '-b', '--mime-type', '-'], input=raw,
                                capture_output=True, check=True, timeout=4).stdout.strip()
        if (actual != mime.encode() or (tail and not raw.endswith(tail))
                or (suffix == '.webp' and int.from_bytes(raw[4:8], 'little') + 8 != len(raw))):
            raise PermissionError('unsafe attachment')
        content = raw.decode('utf-8', 'replace')
    elif suffix in _BINARY_DOCS:
        content = ''
    else:
        content = raw.decode('utf-8')
        if '\0' in content:
            raise PermissionError('unsafe attachment')
        if snapshot:
            raw = mask_text(raw, suffix, secret)
    if (suffix in _MEDIA and secret.search(content)) or secret.search(path.name):
        raise PermissionError('sensitive attachment')
    return raw if snapshot else str(path)


def prepare(text, root, secret, *, extra_roots=()):
    paths = []

    def replace(match):
        name = match[1] or unquote(match[2])
        try:
            path = _check(Path(name), Path(root), secret, extra_roots=extra_roots)
        except PermissionError as exc:
            if str(exc) == 'sensitive attachment':
                raise
            raise PermissionError('unsafe attachment') from None
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            raise PermissionError('unsafe attachment') from None
        if path not in paths:
            paths.append(path)
        if len(paths) > 5:
            raise PermissionError('unsafe attachment')
        return ''

    clean = re.sub(r'[ \t]*\n(?:[ \t]*\n){2,}', '\n\n', _LINK.sub(replace, text)).strip()
    if re.search(r'(?m)^\s*MEDIA:|\]\(sandbox:', clean):
        raise PermissionError('unsafe attachment')
    return clean, paths


def prepare_partial(text, root, secret, *, extra_roots=(), owner_mode=False, failures=None):
    paths=[]
    def failure(reason):
        if failures is not None:
            failures.append(reason)
        return f'(첨부 처리 실패: {reason})'

    def replace(match):
        try:
            source = Path(match[1] or unquote(match[2]))
            path=_check(source,Path(root),secret,extra_roots=extra_roots,owner_mode=owner_mode)
        except FileNotFoundError:
            return failure('파일 없음')
        except (PermissionError, ValueError) as exc:
            reason = str(exc) or '허용되지 않는 파일'
            return failure(reason)
        except (OSError,RuntimeError,subprocess.SubprocessError):
            return failure('파일 읽기 오류')
        if path not in paths:paths.append(path)
        return ''
    replaced = _LINK.sub(replace, text)
    if paths:
        cleaned_lines = []
        orig_lines = text.splitlines()
        new_lines = replaced.splitlines()
        if len(orig_lines) == len(new_lines):
            for ol, nl in zip(orig_lines, new_lines):
                if ol != nl:
                    # Clean dangling separator/colon artifacts left solely by stripped links.
                    nl = re.sub(r'[ \t]*(?:[·|/,][ \t]*)+$', '', nl)
                    nl = re.sub(r'([:：])[ \t]*(?:[·|/,][ \t]*)+$', r'\1', nl)
                    if re.match(r'^[ \t]*[-*•·|/,]+[ \t]*$', nl):
                        nl = ''
                    elif re.match(r'^[ \t]*[-*•][ \t]*(?:첨부|파일|이미지|영상|사진|결과|비교|시트|추천본|새[ \t]*그림|원본[^\n:：]{0,20})[ \t]*[:：][ \t]*$', nl):
                        nl = ''
                cleaned_lines.append(nl)
            replaced = '\n'.join(cleaned_lines)
        else:
            replaced = re.sub(r'(?m)^[ \t]*[-*•·|/,]+[ \t]*$', '', replaced)
    clean = re.sub(r'[ \t]*\n(?:[ \t]*\n){2,}', '\n\n', replaced).strip()
    if re.search(r'(?m)^\s*MEDIA:|\]\(sandbox:',clean):raise PermissionError('unsafe attachment')
    return clean,paths


def delivery_paths(explicit, artifacts):
    """Apply one per-reply limit, giving requested files priority."""
    return list(dict.fromkeys(str(path) for path in [*explicit, *artifacts]))[:5]
