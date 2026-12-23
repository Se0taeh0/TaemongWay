"""Start a wizard-configured private relay, optionally through user systemd."""
try:
    import fcntl
except ImportError:
    fcntl = None
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

UNIT = "taemong-relay.service"
MANUAL = "프로젝트 폴더에서 python3 setup_wizard/wizard.py start 로 직접 실행할 수 있어."


def _check(root, *, idle=True):
    data = root / "data"
    for item in (data, data / "routes.json", data / "relay.env"):
        info = item.lstat()
        expected = stat.S_ISDIR if item == data else stat.S_ISREG
        if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("설정 소유자와 권한을 확인해 줘. data는 700, 설정 파일은 600이어야 해.")
    if idle and _polling(root):
        raise ValueError("이 폴더에서 이미 태몽이 실행 중이야.")


def _polling(root):
    data = root / "data"
    # The relay also acquires this lock itself before polling.
    try:
        fd = os.open(data / "poll.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def run(root: Path):
    """Run in the foreground without passing bot credentials on the command line."""
    root = root.resolve()
    _check(root)
    settings = {}
    for line in (root / "data/relay.env").read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key in ("RELAY_ACCOUNT_LABEL", "TELEGRAM_BOT_TOKEN"):
            settings[key] = value
    if (settings.get("RELAY_ACCOUNT_LABEL") not in ("A", "B")
            or not re.fullmatch(r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]{30,128}",
                                settings.get("TELEGRAM_BOT_TOKEN", ""))):
        raise ValueError("봇 인증 설정을 확인해 줘. python3 setup_wizard/wizard.py 로 다시 설정할 수 있어.")
    base_path = [
        f"{Path.home()}/.local/bin",
        f"{Path.home()}/.bun/bin",
        f"{Path.home()}/.npm-global/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    merged_path = ":".join(dict.fromkeys([*base_path, *(p for p in os.environ.get("PATH", "").split(":") if p)]))
    env = dict(os.environ, **settings, PATH=merged_path, RELAY_DATA="data", RELAY_SERVICE=UNIT)
    python = root / ".venv/bin/python3"
    if not os.access(python, os.X_OK):
        python = Path(sys.executable)
    os.chdir(root)
    os.execve(python, [str(python), "-I", "-B", str(root / "relay.py")], env)


def _ctl(*args, user=True):
    cmd = ["systemctl", "--user" if user else "--system", "--no-ask-password", *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=True).stdout.strip()


def _unit(root):
    path = str(root.resolve() / "setup_wizard/wizard.py")
    if any(ord(ch) < 32 for ch in path):
        raise ValueError("경로에 제어 문자가 있어서 자동 실행을 설정할 수 없어.")
    path = path.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f"""[Unit]
Description=TaemongWay
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
ExecStart=/usr/bin/python3 -E -s -B "{path}" start
UMask=0077
KillMode=mixed
TimeoutStopSec=180
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def _target():
    conf = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not conf.is_absolute():
        raise ValueError("XDG_CONFIG_HOME에 절대 경로가 필요해.")
    return conf / "systemd/user" / UNIT


def _prop(name, *, user=True):
    return _ctl("show", "--property=" + name, "--value", UNIT, user=user)


def _owned(root, *, loaded=True):
    target = _target()
    info = target.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > 16384
            or target.read_bytes() != _unit(root).encode()):
        raise ValueError("이 폴더의 마법사가 만든 서비스와 달라서 변경하지 않았어.")
    if loaded and (_prop("FragmentPath") != str(target.resolve()) or _prop("DropInPaths")):
        raise ValueError("서비스 경로나 추가 설정이 달라서 변경하지 않았어.")


def _socket_id(root):
    # relay.listen() binds this socket only after Telegram getMe succeeds.
    try:
        info = (root / "data/approval.sock").lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid():
        return info.st_ino, info.st_ctime_ns
    return None


def _wait_ready(root, previous):
    deadline = time.monotonic() + 20
    while True:
        state = _prop("ActiveState")
        sock = _socket_id(root)
        if state == "active" and sock and sock != previous and _polling(root):
            return
        if state in ("failed", "inactive") or time.monotonic() >= deadline:
            raise ValueError("봇 연결을 확인하지 못했어. 자동 시작 설정은 그대로야.")
        time.sleep(0.5)


def _install(root):
    _check(root, idle=False)
    target = _target()
    if _prop("LoadState", user=False) != "not-found":
        raise ValueError("시스템에 같은 이름의 서비스가 있어서 변경하지 않았어.")
    state = _prop("LoadState")
    if os.path.lexists(target):
        # A previous attempt may have failed between writing and enabling.
        _owned(root, loaded=state != "not-found")
    else:
        if state != "not-found":
            raise ValueError("같은 이름의 서비스가 있어서 변경하지 않았어.")
        _check(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_unit(root))
    _ctl("daemon-reload")
    _owned(root)
    previous = None
    if _prop("ActiveState") != "active":
        _check(root)
        previous = _socket_id(root)
        _ctl("start", UNIT)
    _wait_ready(root, previous)
    _owned(root)
    _ctl("enable", UNIT)
    _ctl("is-enabled", "--quiet", UNIT)


def status(root: Path):
    try:
        print("봇 프로세스", "실행 중" if _polling(root) else "실행 확인 안 됨")
        if not os.path.lexists(_target()):
            print("이 마법사로 등록된 사용자 서비스가 없어.")
            return
        _owned(root)
        print("사용자 서비스", _prop("ActiveState"))
        print("로그인 시 자동 시작", _prop("UnitFileState"))
    except ValueError as exc:
        print(exc)
    except (OSError, subprocess.SubprocessError):
        print("사용자 서비스 상태를 확인하지 못했어.")


def disable(root: Path):
    try:
        if not os.path.lexists(_target()):
            print("이 마법사로 등록된 사용자 서비스가 없어.")
            return
        _owned(root)
        if _prop("UnitFileState") == "disabled":
            print("자동 시작이 이미 꺼져 있어.")
            return
        if input("실행 중인 봇은 두고 로그인 시 자동 시작만 끌까? [y/N] › ").strip().lower() not in (
                "y", "yes", "네", "예"):
            print("설정을 유지했어.")
            return
        _owned(root)
        _ctl("disable", UNIT)
        if _prop("UnitFileState") != "disabled":
            raise ValueError("자동 시작 해제를 확인하지 못했어.")
        print("자동 시작을 껐어. 실행 중인 봇은 그대로야.")
    except ValueError as exc:
        print(exc)
    except (OSError, subprocess.SubprocessError):
        print("자동 시작 해제를 확인하지 못했어. 마법사 4번에서 상태를 확인해 줘.")


def offer(root: Path):
    print("\n1. 지금 실행 (터미널에서 Ctrl+C로 종료)")
    print("2. 지금 실행하고 사용자 로그인 때 자동 시작 (systemd)")
    print("   로그인 전 부팅 시 실행은 사용자 linger 설정에 따라 달라져.")
    print("3. 나중에 실행")
    while True:
        choice = input("실행 방법 [3] › ").strip() or "3"
        if choice in ("1", "2", "3"):
            break
        print("1, 2, 3 중에서 골라 줘.")
    if choice == "3":
        print(MANUAL)
    elif choice == "1":
        print("태몽을 시작할게. 봇과의 개인 채팅에 ‘안녕’을 보내고 답장이 오는지 확인해 줘.", flush=True)
        run(root)
    else:
        while True:
            try:
                _install(root)
            except ValueError as exc:
                print(exc)
            except (OSError, subprocess.SubprocessError):
                print("자동 실행 등록이나 시작을 확인하지 못했어.")
            else:
                print("봇 연결과 자동 시작을 확인했어. 봇과의 개인 채팅에 ‘안녕’을 보내고 답장이 오는지 확인해 줘.")
                print("그룹·토픽방에서 쓰려면 봇을 그룹 관리자로 초대한 뒤 @봇이름 으로 한 번만 부르면 자동 연결돼.")
                print("python3 setup_wizard/wizard.py 에서 4번은 상태 확인, 5번은 자동 시작 해제야.")
                return
            print("마법사 4번에서 상태를 확인할 수 있어. 실행 중인 봇은 중지하지 않아.")
            print(MANUAL)
            if input("자동 시작 설정을 다시 시도할까? [y/N] › ").strip().lower() not in (
                    "y", "yes", "네", "예"):
                return
