"""Remote Ubuntu server installer and SSH bridge for 24/7 TaemongWay setup.

Uses the system's built-in `ssh` client (Windows 10/11 OpenSSH or Linux/macOS ssh)
with stdlib only—no Paramiko or WSL required on Windows.
"""
import json
import os
from pathlib import Path
from queue import Queue
import re
import shlex
import shutil
import subprocess
import sys
from threading import Thread

REPO = os.environ.get('TAEMONG_REPO', 'https://github.com/Se0taeh0/TaemongWay.git')
REMOTE_PACKAGES = 'git curl ca-certificates xz-utils ffmpeg python3 python3-venv'
HIDE = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

_HOST_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')
_USER_RE = re.compile(r'^[a-zA-Z_][a-zA-Z0-9._-]{0,31}$')


def ssh_binary():
    """Return path to built-in ssh client, or raise ValueError."""
    found = shutil.which('ssh') or shutil.which('ssh.exe')
    if not found:
        raise ValueError('이 PC에서 SSH 프로그램을 찾지 못했어요. 윈도우 기본 OpenSSH를 켜거나 설치해 주세요.')
    return found


def validate_target(host, user='ubuntu', port=22, key_path=''):
    """Validate remote server connection parameters cleanly."""
    host = (host or '').strip()
    user = ('ubuntu' if user is None else str(user)).strip()
    key_path = (key_path or '').strip()
    if not host or not _HOST_RE.fullmatch(host) or host.startswith('-'):
        raise ValueError('서버 주소(IP 또는 도메인)를 정확히 입력해 주세요. 예: 123.45.67.89')
    if not user or not _USER_RE.fullmatch(user) or user.startswith('-'):
        raise ValueError('사용자 이름을 확인해 주세요. (우분투 기본값: ubuntu)')
    port_raw = '22' if port is None else str(port).strip()
    try:
        port_num = int(port_raw)
    except ValueError:
        raise ValueError('포트 번호는 숫자로 입력해 주세요. (기본값: 22)') from None
    if not (1 <= port_num <= 65535):
        raise ValueError('포트 번호는 1~65535 사이여야 해요.')
    if key_path:
        kp = Path(key_path).expanduser()
        if not kp.is_file():
            raise ValueError('선택한 접속 키 파일을 찾을 수 없어요. 경로를 다시 확인해 주세요.')
        key_path = str(kp)
    return {'host': host, 'user': user, 'port': port_num, 'key_path': key_path}


def ssh_args(target, *, batch=True, tty=False):
    """Build safe ssh argv list without shell interpolation."""
    t = validate_target(target.get('host'), target.get('user', 'ubuntu'),
                        target.get('port', 22), target.get('key_path', ''))
    args = [
        ssh_binary(),
        '-o', 'StrictHostKeyChecking=accept-new',
        '-o', 'ConnectTimeout=10',
        '-o', 'ServerAliveInterval=20',
        '-o', 'ServerAliveCountMax=3',
        '-p', str(t['port']),
    ]
    if batch:
        args += ['-o', 'BatchMode=yes']
    if tty:
        args.append('-tt')
    else:
        args.append('-T')
    if t['key_path']:
        args += ['-i', t['key_path']]
    args.append(f"{t['user']}@{t['host']}")
    return args


def _decode(raw):
    if not raw:
        return ''
    return raw.decode('utf-8', 'replace').strip()


def _fix_key_permissions(key_path):
    """Best-effort repair of overly open private key permissions (especially on Windows)."""
    if not key_path:
        return False
    p = Path(key_path).expanduser()
    if not p.is_file():
        return False
    try:
        if sys.platform == 'win32':
            user = os.environ.get('USERNAME') or ''
            if not user:
                return False
            kwargs = {'capture_output': True, 'timeout': 15}
            if HIDE:
                kwargs['creationflags'] = HIDE
            res = subprocess.run(
                ['icacls', str(p), '/inheritance:r', '/grant:r', f'{user}:R'],
                **kwargs,
            )
            return res.returncode == 0
        os.chmod(p, 0o600)
        return True
    except OSError:
        return False


def run_remote(target, script, *, timeout=600, batch=True):
    """Execute a bash script on the remote server via stdin."""
    args = ssh_args(target, batch=batch) + ['bash', '-s']
    kwargs = {'input': script.replace('\r', '').encode('utf-8'),
              'capture_output': True, 'timeout': timeout}
    if HIDE:
        kwargs['creationflags'] = HIDE
    for attempt in range(2):
        try:
            res = subprocess.run(args, **kwargs)
        except subprocess.TimeoutExpired:
            return 124, '서버 응답 시간이 초과됐어요. 주소와 방화벽(22번 포트)을 확인해 주세요.'
        except OSError as exc:
            return 1, f'SSH 실행 실패: {exc}'
        out = _decode(res.stdout + res.stderr)
        if (attempt == 0 and res.returncode != 0 and target.get('key_path')
                and 'unprotected private key' in out.lower()
                and _fix_key_permissions(target.get('key_path'))):
            continue
        return res.returncode, out
    return 1, 'SSH 실행 실패'


def probe_server(target):
    """Test SSH connectivity and inspect remote OS/Ubuntu compatibility."""
    script = r'''
set -e
OS="Linux"
if [ -r /etc/os-release ]; then
  . /etc/os-release
  OS="${PRETTY_NAME:-$NAME}"
fi
HAS_APT="no"
command -v apt-get >/dev/null 2>&1 && HAS_APT="yes"
HAS_PY="no"
command -v python3 >/dev/null 2>&1 && HAS_PY="yes"
echo "TAEMONG_PROBE_OK"
echo "OS=$OS"
echo "APT=$HAS_APT"
echo "PY=$HAS_PY"
echo "HOME=$HOME"
'''
    code, out = run_remote(target, script, timeout=20, batch=True)
    if code != 0 or 'TAEMONG_PROBE_OK' not in out:
        hint = _friendly_ssh_error(out, target.get('key_path'))
        return False, hint
    info = {}
    for line in out.splitlines():
        if '=' in line:
            k, _, v = line.partition('=')
            info[k.strip()] = v.strip()
    os_name = info.get('OS', 'Linux')
    if info.get('APT') != 'yes':
        return False, f'연결은 됐지만 우분투/데비안 서버가 아니에요 ({os_name}). 우분투 서버를 권장해요.'
    return True, f"연결 성공 · {os_name}"


def _friendly_ssh_error(raw, key_path=''):
    low = (raw or '').lower()
    if 'permission denied' in low:
        if not key_path:
            return '인증이 거부됐어요. 접속 키 파일(.key 또는 .pem)을 선택해 주세요.'
        return '접속 키 인증이 거부됐어요. 키 파일과 사용자 이름(우분투는 보통 ubuntu)을 확인해 주세요.'
    if 'unprotected private key' in low or 'permissions' in low:
        return '키 파일 권한이 너무 열려 있어요. 키 파일 속성에서 본인만 읽을 수 있게 설정해 주세요.'
    if 'timed out' in low or 'no route' in low or 'could not resolve' in low:
        return '서버에 닿지 않았어요. IP 주소와 방화벽(22번 포트)이 열려 있는지 확인해 주세요.'
    if 'connection refused' in low:
        return '서버가 연결을 거절했어요. SSH 포트(기본 22)가 맞는지 확인해 주세요.'
    tail = (raw or '').splitlines()[-2:]
    return '서버 연결 실패: ' + (' / '.join(tail) if tail else '연결 정보를 다시 확인해 주세요.')


def bootstrap_server(target, *, repo=REPO, on_step=None):
    """Install packages, clone/update TaemongWay, and enable 24/7 linger on remote Ubuntu."""
    def note(idx, msg):
        if on_step:
            on_step(idx, msg)

    note(1, '우분투 서버 연결 확인 중…')
    ok, msg = probe_server(target)
    if not ok:
        raise ValueError(msg)

    note(2, '서버에 기본 프로그램 설치 중… (처음엔 1~2분 걸려요)')
    pkg_script = f'''
set -e
NEED=""
for p in {REMOTE_PACKAGES}; do
  dpkg -s "$p" >/dev/null 2>&1 || NEED="$NEED $p"
done
if [ -n "$NEED" ]; then
  if [ "$(id -u)" -eq 0 ]; then
    apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y $NEED
  elif sudo -n true 2>/dev/null; then
    sudo apt-get update -y && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y $NEED
  else
    echo "NEED_SUDO_PACKAGES=$NEED" >&2
    exit 10
  fi
fi
echo "PKGS_OK"
'''
    code, out = run_remote(target, pkg_script, timeout=900)
    if code == 10:
        raise ValueError('서버에 기본 패키지를 깔려면 관리자 권한(sudo)이 필요해요. 우분투 기본 계정(ubuntu)으로 접속해 주세요.')
    if code != 0 or 'PKGS_OK' not in out:
        raise ValueError('서버 기본 프로그램 설치 실패\n\n' + out[-600:])

    note(3, 'TaemongWay 최신 코드 내려받는 중…')
    q_repo = shlex.quote(repo)
    clone_script = f'''
set -e
DIR="$HOME/TaemongWay"
UPDATED=0
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" pull --ff-only && UPDATED=1
else
  git clone --depth 1 {q_repo} "$DIR"
fi
grep -qs 'HOME/.local/bin' "$HOME/.bashrc" || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.bashrc"
if [ "$UPDATED" = "1" ] && systemctl --user is-active --quiet taemong-relay.service 2>/dev/null; then
  systemctl --user restart taemong-relay.service 2>/dev/null || true
fi
echo "REMOTE_SCRIPT=$DIR/setup_wizard/wizard_windows.py"
'''
    code, out = run_remote(target, clone_script, timeout=300)
    remote_script = next((l.split('=', 1)[1].strip() for l in out.splitlines() if l.startswith('REMOTE_SCRIPT=/')), '')
    if code != 0 or not remote_script:
        raise ValueError('TaemongWay 내려받기 실패\n\n' + out[-600:])

    note(4, '가상환경 및 음성·브라우저 패키지 설치 중… (1~3분 걸려요)')
    venv_script = '''
DIR="$HOME/TaemongWay"
[ -x "$DIR/.venv/bin/python3" ] || python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install --no-cache-dir --upgrade pip >/dev/null 2>&1 || true
"$DIR/.venv/bin/pip" install --no-cache-dir -r "$DIR/requirements-optional.txt" || true
echo "VENV_DONE"
'''
    run_remote(target, venv_script, timeout=1200)

    note(4, '웹 브라우저 엔진 설치 중… (약 1분 걸려요)')
    pw_script = '''
DIR="$HOME/TaemongWay"
if [ -x "$DIR/.venv/bin/playwright" ]; then
  "$DIR/.venv/bin/playwright" install chromium || true
  if [ "$(id -u)" -eq 0 ]; then
    "$DIR/.venv/bin/playwright" install-deps chromium >/dev/null 2>&1 || true
  elif sudo -n true 2>/dev/null; then
    sudo "$DIR/.venv/bin/playwright" install-deps chromium >/dev/null 2>&1 || true
  fi
fi
echo "PW_DONE"
'''
    run_remote(target, pw_script, timeout=600)

    note(4, '24시간 자동 실행 환경 마무리 중…')
    linger_script = '''
if command -v loginctl >/dev/null 2>&1; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo -n loginctl enable-linger "$USER" 2>/dev/null || true
fi
echo "LINGER_DONE"
'''
    run_remote(target, linger_script, timeout=20)
    return remote_script


class RemoteBridge:
    """Drive the remote Ubuntu server's setup wizard worker over SSH."""

    def __init__(self, target, remote_script):
        self.target = validate_target(target.get('host'), target.get('user', 'ubuntu'),
                                      target.get('port', 22), target.get('key_path', ''))
        self.remote_script = remote_script
        self.events = Queue()
        self.replies = Queue()

    @property
    def label(self):
        return f"24시간 서버 ({self.target['user']}@{self.target['host']})"

    def new_session(self):
        return RemoteBridge(self.target, self.remote_script)

    def start(self):
        Thread(target=self.run, daemon=True).start()

    def answer(self, value):
        self.replies.put(value)
        return True

    def cancel(self):
        self.replies.put(None)

    def _send(self, pipe):
        try:
            with pipe:
                while True:
                    value = self.replies.get()
                    if value is None:
                        return
                    pipe.write((json.dumps(value) + '\n').encode('ascii'))
                    pipe.flush()
        except (OSError, ValueError):
            pass

    def run(self):
        try:
            if not self.remote_script or not self.remote_script.startswith('/') or '..' in Path(self.remote_script).parts:
                raise ValueError('원격 마법사 경로가 올바르지 않아요.')
            remote_cmd = f"/usr/bin/python3 -I -B {shlex.quote(self.remote_script)} --worker"
            args = ssh_args(self.target, batch=True) + [remote_cmd]
            kwargs = {'stdin': subprocess.PIPE, 'stdout': subprocess.PIPE, 'stderr': subprocess.DEVNULL}
            if HIDE:
                kwargs['creationflags'] = HIDE
            with subprocess.Popen(args, **kwargs) as proc:
                Thread(target=self._send, args=(proc.stdin,), daemon=True).start()
                try:
                    for line in proc.stdout:
                        try:
                            item = json.loads(line)
                            if not isinstance(item, list) or len(item) != 2:
                                continue
                            kind, value = item
                        except (ValueError, TypeError):
                            continue
                        self.events.put((kind, value))
                        if kind == 'done':
                            return
                finally:
                    self.cancel()
        except ValueError as exc:
            self.events.put(('error', str(exc)))
        except (OSError, TypeError, json.JSONDecodeError):
            self.events.put(('error', '원격 서버와 연결이 끊어졌어요. 네트워크와 SSH 키를 확인해 주세요.'))
        self.events.put(('done', 'error'))
