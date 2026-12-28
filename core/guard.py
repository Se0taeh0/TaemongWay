"""Positive grammar only. Unknown commands never reach the approver."""
import os, sys, socket, json, re


_SENSITIVE_NAMES = frozenset({
    'routes.json', 'routes.claude-backup.json',
    'relay.env', 'dashboard.env', 'telethon.env',
    'telethon_readonly.session',
    'state.db', 'state.db-wal', 'state.db-shm',
    'history.sqlite3', 'history.sqlite3-wal', 'history.sqlite3-shm',
    'poll.lock', 'approval.sock', 'bridge.sock', 'browser.sock', 'taemong-browser.sock',
    'rollback.log', '.credentials.json', 'auth.json', 'vault_index.json', 'vault.enc', 'vault.key',
    'login.keyring', 'browser.json',
})
_SENSITIVE_DOT_DIRS = frozenset({'.ssh', '.gnupg', '.aws', '.config', '.hermes'})
_OWNER_SECRET_DIRS = frozenset({'.ssh', '.gnupg', '.aws', '.hermes', 'keyrings'})
_OWNER_SYSTEM_BLOCKED = ('/etc/shadow', '/etc/gshadow')
_SENSITIVE_DATA_CHILDREN = frozenset({'login', 'quota', 'relay.log', 'cron', 'inbox', 'development', 'assets', 'browser-profile'})

_BASH_DENY_SUBSTRS = (
    '.hermes', '.ssh', '.gnupg', '.aws',
    'relay.env', 'dashboard.env', 'telethon.env', 'telethon_readonly.session',
    'state.db', 'history.sqlite3',
    'approval.sock', 'bridge.sock', 'browser.sock', 'taemong-browser.sock',
    'vault_index.json', 'vault.enc', 'vault.key', 'vault_store',
    'browser.json', 'browser-profile', 'secret-tool', 'taemong-vault',
    'keyrings', 'login.keyring', 'org.freedesktop.secrets', 'import keyring', 'gi.repository', 'Secret.',
    'data/login', 'data/quota', 'data/relay.log', 'data/cron', 'data/assets', 'data/inbox',
    '.credentials.json',
    'TELEGRAM_BOT_TOKEN', 'DASHBOARD_TOKEN',
    'GMAIL_REFRESH_TOKEN', 'GMAIL_ACCESS_TOKEN', 'GMAIL_CLIENT_SECRET',
    'NOTION_TOKEN', 'GEMINI_API_KEY',
    'id_rsa', 'id_ed25519',
)

_BASH_DENY_PATTERNS = (
    re.compile(r'(?:^|[\s/])routes(?:\S*\.json|[*?\[]\S*|\*)'),
    re.compile(r'(?:^|[\s/])(?:\S*\.env|\.env\S*)(?:\s|$|[;|&)`])'),
    re.compile(r'(?:^|[\s/])\S*\.(?:sock|sqlite\S*|db(?:-[\w-]+|\.\S*)?|pem|key)(?:\s|$|[;|&)`])'),
    re.compile(r'(?:^|[\s/])data/(?!work/)[^\s]*[*?\[]'),
)

_BASH_DESTRUCTIVE_RE = re.compile(
    r'(?:^|[;&|\n`]|\$\()\s*(?:'
    r'rm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*[fF]|-[a-zA-Z]*[fF][a-zA-Z]*[rR]|-r\s+-f|-f\s+-r)\s+(?:--\S+\s+)*/(?:\s|$|[;&|)])|'
    r'mkfs\b|'
    r'dd\s+if=|'
    r'systemctl\s+(?:--user\s+)?(?:stop|disable|mask|restart)\s+(?:--\s+)?taemong-'
    r')'
)

_MAIN_LONG_SLEEP_RE = re.compile(r'(?:^|[;&|\n`(\s])sleep\s+([0-9]+)(?:\.[0-9]+)?([smh]?)(?=$|[;&|\n`)\s])', re.I)
_MAIN_EXT_AGENT_RE = re.compile(r'(?:^|[;&|\n`(\s])(?:codex\s+exec\b|agy\s+(?:--print|--stream-json|-p)\b|claude\s+-p\b)')


def _has_long_sleep(cmd):
    for m in _MAIN_LONG_SLEEP_RE.finditer(cmd):
        val = int(m.group(1))
        unit = (m.group(2) or 's').lower()
        sec = val * (3600 if unit == 'h' else 60 if unit == 'm' else 1)
        if sec >= 25:
            return sec
    return 0


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate')
    return obj


def _prompt(sock_path, room, payload, *, allow_always=True):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(615)
        client.connect(sock_path)
        msg = [room, payload] if allow_always else [room, payload, False]
        client.sendall(json.dumps(msg).encode() + b'\n')
        return client.recv(2) == b'1'


def _is_owner_secret_target(target):
    s = str(target)
    for prefix in _OWNER_SYSTEM_BLOCKED:
        if s == prefix or s.startswith(prefix + '/'):
            return True
    if any(p in _OWNER_SECRET_DIRS for p in target.parts):
        return True
    name = target.name
    if name in _SENSITIVE_NAMES:
        return True
    if name.endswith(('.env', '.pem', '.key', '.sock')):
        return True
    if name.startswith(('id_rsa', 'id_ed25519')):
        return True
    if '.sqlite' in name or re.search(r'\.db(?:$|[._-])', name):
        return True
    tparts = target.parts
    for i, part in enumerate(tparts):
        if part == 'data' and i + 1 < len(tparts) and tparts[i + 1] in _SENSITIVE_DATA_CHILDREN:
            return True
    return False


def _is_sensitive_target(target, rel_parts):
    if any(p.startswith('.') for p in rel_parts):
        return True
    if any(p in _SENSITIVE_DOT_DIRS for p in target.parts):
        return True
    if 'keyrings' in target.parts:
        return True
    name = target.name
    if name in _SENSITIVE_NAMES:
        return True
    if name.endswith(('.env', '.pem', '.key', '.sock')):
        return True
    if name.startswith(('id_rsa', 'id_ed25519')):
        return True
    if '.sqlite' in name or re.search(r'\.db(?:$|[._-])', name):
        return True
    tparts = target.parts
    for i, part in enumerate(tparts):
        if part == 'data' and i + 1 < len(tparts) and tparts[i + 1] in _SENSITIVE_DATA_CHILDREN:
            return True
    return False


_BASH_SAFE_HEADS = frozenset({
    'pwd', '/usr/bin/pwd', 'ls', 'whoami', 'date', 'uname', 'wc', 'head', 'tail', 'cat',
    'grep', 'rg', 'find', 'tree', 'stat', 'file', 'du', 'df', 'free', 'uptime', 'which',
    'ps', 'echo', 'printf', 'sort', 'uniq', 'cut', 'tr', 'diff', 'cmp', 'md5sum', 'sha256sum',
    'mkdir', 'touch', 'python3', 'python', 'pytest', 'node', 'npm', 'npx', 'jq',
    'cp', 'mv', 'zip', 'unzip', 'tar', 'gzip', 'gunzip', 'sed', 'awk', 'basename', 'dirname',
    'libreoffice', 'soffice', 'pdftoppm', 'pdftotext', 'pdfunite', 'qpdf', 'pandoc', 'ffmpeg', 'ffprobe',
})
_BASH_SAFE_GIT_SUBS = frozenset({'status', 'diff', 'log', 'branch', 'show', 'rev-parse', 'ls-files'})
_BASH_RISKY_METACHARS = re.compile(r'[`><;\n\r]|\$\(')

def _is_safe_readonly_bash(cmd):
    if _BASH_RISKY_METACHARS.search(cmd):
        return False
    parts = [p.strip() for p in re.split(r'\s*(?:&&|\|\||\|)\s*', cmd.strip()) if p.strip()]
    if not parts:
        return False
    for seg in parts:
        toks = seg.split()
        if not toks:
            return False
        head = toks[0]
        if head == 'ls' and any(t == '--recursive' or (t.startswith('-') and not t.startswith('--') and 'R' in t) for t in toks[1:]):
            return False
        if head == 'git':
            if len(toks) < 2 or toks[1] not in _BASH_SAFE_GIT_SUBS:
                return False
            continue
        if head not in _BASH_SAFE_HEADS:
            return False
    return True


def _check_file_tool(data, sock_path, room, root_arg, *, owner_mode=False, readonly_roots=()):
    from pathlib import Path
    if not re.fullmatch(r'-?[0-9]+:[0-9]+', room):
        return False
    root = Path(root_arg).resolve(strict=True)
    base = Path(__file__).resolve().parent.parent
    tool = data['tool_name']
    args = data['tool_input']
    if tool not in ('Read', 'Write', 'Edit', 'Glob', 'Grep'):
        return False
    raw_path = args.get('path', '.') if tool in ('Glob', 'Grep') else args['file_path']
    if not isinstance(raw_path, str) or not raw_path:
        return False

    # Zone 0: Secrets are unconditionally blocked in every mode.
    if tool == 'Glob':
        pat = args['pattern']
        if not isinstance(pat, str) or any(x in pat for x in ('.hermes', '.ssh', '.gnupg', '.aws', '.env')):
            return False
        if not owner_mode and ('..' in pat or pat.startswith(('/', '~')) or '.config' in pat):
            return False

    if owner_mode:
        raw_p = Path(raw_path).expanduser()
        cand = raw_p if raw_p.is_absolute() else (root / raw_p)
        target = cand.resolve()
        if _is_owner_secret_target(target) or (cand != target and _is_owner_secret_target(cand)):
            return False
        if tool in ('Glob', 'Grep') and target == (base / 'data').resolve():
            return False
        return True

    if raw_path.startswith('~'):
        return False
    raw_p = Path(raw_path)
    cand = raw_p if raw_p.is_absolute() else (root / raw_p)
    target = cand.resolve()
    if _is_owner_secret_target(target) or (cand != target and _is_owner_secret_target(cand)):
        return False

    # Reject symlink escapes originating inside current room workspace.
    if not raw_p.is_absolute():
        norm = Path(os.path.normpath(str(cand)))
        if norm.is_relative_to(root) and not target.is_relative_to(root):
            return False

    scope_pat = re.compile(re.escape(room) + r':(?:owner-[0-9]+|shared)')
    in_work_parent = len(root.parts) >= 2 and root.parent.name == 'work' and bool(scope_pat.fullmatch(root.name))
    work_base = root.parent if in_work_parent else (base / 'data' / 'work').resolve()

    # Zone 1: Current workspace root (room workspace or legacy root).
    if target.is_relative_to(root):
        rel_parts = target.relative_to(root).parts
        if _is_sensitive_target(target, rel_parts):
            return False
        tparts = target.parts
        for i in range(len(tparts) - 1):
            if tparts[i] == 'data' and tparts[i + 1] == 'work':
                if i + 2 >= len(tparts) or not scope_pat.fullmatch(tparts[i + 2]):
                    return False
        if tool in ('Glob', 'Grep') and (target == root or target.name == 'data' or ('data' in target.parts and 'work' not in target.parts)):
            return False
        in_room_work = (
            in_work_parent
            or ('work' in rel_parts and rel_parts.index('work') >= 1 and rel_parts[rel_parts.index('work') - 1] == 'data'
                and rel_parts.index('work') + 1 < len(rel_parts) and bool(scope_pat.fullmatch(rel_parts[rel_parts.index('work') + 1])))
        )
        if tool in ('Write', 'Edit'):
            if in_room_work or not target.is_relative_to(base):
                return True
            return _prompt(sock_path, room, f'{tool} {target}')
        return True

    # Zone 2: Configured read-only project roots (read/inspect allowed, write/edit denied).
    for ro_raw in readonly_roots:
        if not ro_raw:
            continue
        try:
            ro_root = Path(ro_raw).expanduser().resolve(strict=True)
        except OSError:
            continue
        if target.is_relative_to(ro_root):
            if _is_sensitive_target(target, target.relative_to(ro_root).parts):
                return False
            return tool in ('Read', 'Glob', 'Grep')

    # Zone 3: Another room's workspace under data/work -> owner approval (1-time or room-pair always-allow).
    if target.is_relative_to(work_base) and target != work_base:
        rel_work = target.relative_to(work_base).parts
        if rel_work and not scope_pat.fullmatch(rel_work[0]) and not _is_sensitive_target(target, rel_work[1:]):
            return _prompt(sock_path, room, f'다른방 {rel_work[0]} {tool} {target}', allow_always=True)

    # Zone 4: Owner HOME and everything else -> denied.
    return False


def check():
    raw = sys.stdin.buffer.read(65537)
    if len(raw) > 65536:
        return False
    data = json.loads(raw, object_pairs_hook=unique)
    argv = list(sys.argv[1:])
    owner_mode = False
    readonly_roots = []
    while argv:
        if argv[0] == '--owner':
            owner_mode = True
            argv = argv[1:]
        elif argv[0] == '--readonly-roots' and len(argv) >= 2:
            readonly_roots.extend(p for p in argv[1].split(os.pathsep) if p)
            argv = argv[2:]
        else:
            break
    if len(argv) == 3:
        return _check_file_tool(data, argv[0], argv[1], argv[2], owner_mode=owner_mode, readonly_roots=readonly_roots)

    if data.get('tool_name', 'Bash') != 'Bash' or len(argv) != 2:
        return False
    sock_path, room = argv
    tool_in = data.get('tool_input')
    if not isinstance(tool_in, dict):
        return False
    if tool_in.get('run_in_background'):
        return 'run_in_background is not supported in headless relay mode (it hangs the turn after your final reply). For long jobs, launch detached (e.g. nohup ... >/tmp/job.log 2>&1 </dev/null &) and reply immediately.'
    cmd = tool_in['command']
    if type(cmd) is not str or not cmd.strip() or not re.fullmatch(r'-?[0-9]+:[0-9]+', room):
        return False
    dequoted = re.sub(r"""['"\\]""", '', cmd)
    for variant in (cmd, dequoted):
        if any(x in variant for x in _BASH_DENY_SUBSTRS):
            return False
        if any(pat.search(variant) for pat in _BASH_DENY_PATTERNS):
            return False
        if _BASH_DESTRUCTIVE_RE.search(variant):
            return False
    if os.environ.get('TAEMONG_BG_SUBAGENT') != '1':
        if _MAIN_EXT_AGENT_RE.search(cmd):
            return '메인 대화창 Bash에서 외부 AI(codex/agy/claude)를 직접 실행하지 마라. 지금 바로 Bash를 멈추고 {"relay_tool":"bg_spawn","name":"작업 제목","content":"구체적인 경로·기준·지시"} (복수 작업은 tasks 배열) JSON 1줄만 출력해 백그라운드 서브에이전트로 넘겨 대화창을 열어라.'
        if _has_long_sleep(cmd):
            return '메인 대화창에서 긴 대기(sleep 25초 이상)를 실행하면 사용자가 대화할 수 없다. 지금 바로 Bash를 멈추고 {"relay_tool":"bg_spawn","name":"작업 제목","content":"구체적인 경로·기준·지시"} JSON 1줄만 출력해 백그라운드 서브에이전트로 넘겨 대화창을 열어라.'
    if owner_mode or _is_safe_readonly_bash(cmd):
        return True
    return _prompt(sock_path, room, cmd)


if __name__ == '__main__':
    try:
        permitted = check()
    except BaseException:
        permitted = False
    if permitted is not True:
        reason = permitted if isinstance(permitted, str) else 'Taemong-gateway approval denied or unavailable. Do not retry.'
        print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',
              'permissionDecision': 'deny', 'permissionDecisionReason': reason}}))