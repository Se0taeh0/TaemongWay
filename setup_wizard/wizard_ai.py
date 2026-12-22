"""Interactive CLI selection. Never echo status command output or run inference."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess

import model_catalog
from model_env import codex_env
from wizard_ui import Back

ENGINES = {
    "codex": ("Codex CLI", "gpt-5"),
    "claude": ("Claude Code", "sonnet"),
    "agy": ("Antigravity CLI", "gemini-4-hydrogen-low"),
}
STATUS = {"codex": ["login", "status"], "claude": ["auth", "status"], "agy": ["login", "--status"]}
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")


def _environment(data, path, engine):
    env = {"HOME": str(Path.home()), "PATH": path, "LANG": "C.UTF-8"}
    if engine == "codex":
        return codex_env(data, Path.home(), path, "A", "A")
    if engine == "claude":
        env["CLAUDE_CONFIG_DIR"] = str(data / "login" / "A")
        env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    else:
        for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
            if os.environ.get(key):
                env[key] = os.environ[key]
    return env


def signed_in(engine, env):
    try:
        result = subprocess.run([engine, *STATUS[engine]], env=env, input="",
                                text=True, capture_output=True, timeout=8)
        if result.returncode:
            return False
        if engine == "claude":
            info = json.loads(result.stdout)
            return isinstance(info, dict) and info.get("loggedIn") is True
        if engine == "agy":
            msg = (result.stdout + result.stderr).lower()
            return "signed in" in msg and "not signed in" not in msg
        return True
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False


def _login_command(engine, env):
    if engine == "claude":
        return "CLAUDE_CONFIG_DIR=" + shlex.quote(env["CLAUDE_CONFIG_DIR"]) + " claude auth login"
    if engine == "codex":
        prefix = "CODEX_HOME=" + shlex.quote(env["CODEX_HOME"]) if "CODEX_HOME" in env else "env -u CODEX_HOME"
        return prefix + " codex login"
    return "agy login"


def _models(engine, env):
    if engine == "codex" and "CODEX_HOME" not in env:
        entries = model_catalog._load_codex_catalog(Path(env["HOME"]))
    elif engine == "agy":
        entries = model_catalog._load_agy_catalog(env["PATH"], env=env, force=True)
        entries = [item for item in entries if model_catalog._is_gemini_picker_model(item["base"])]
    else:
        # The Claude runtime uses a separate login slot, not ~/.claude.
        return ["sonnet", "opus", "haiku"] if engine == "claude" else []
    return list(dict.fromkeys(item["model"] for item in entries
                              if item.get("visibility") != "hide" and MODEL.fullmatch(item["model"])))[:12]


def _pick_model(engine, current, env):
    models = _models(engine, env)
    previous = current.get("model") if current.get("engine") == engine else None
    if not isinstance(previous, str) or not MODEL.fullmatch(previous):
        previous = None
    default = previous or (models[0] if models else ENGINES[engine][1])
    print("최신 추천 버전을 그대로 쓰려면 바로 다음(Enter)을 눌러 줘. 요금제에 따라 비용이 들 수 있어.")
    if models:
        for i, name in enumerate(models, 1):
            tag = " (최신 추천)" if i == 1 else ""
            print(f"  {i}. {name}{tag}")
    else:
        print("모델 목록을 가져오지 못했어. 계정에서 지원하는 모델 이름을 확인해 줘.")
    while True:
        value = input(f"모델 번호 또는 이름 [Enter · {default}] › ").strip()
        if value.lower() == "b":
            raise Back
        if not value:
            return default
        if value.isdecimal():
            if len(value) <= 2 and 1 <= int(value) <= len(models):
                return models[int(value) - 1]
        elif MODEL.fullmatch(value):
            return value
        print("목록의 번호나 모델 이름을 입력해 줘.")


def _configured(config):
    default = config.get("default", config)
    result = {}
    for item in [default, *config.get("choices", [])]:
        if isinstance(item, dict) and item.get("engine") in ENGINES:
            result.setdefault(item["engine"], item)
    return result


def status(data, path, cfg):
    engines = _configured(cfg)
    ok = bool(engines)
    for engine in engines:
        if not shutil.which(engine, path=path):
            detail = "설치 경로를 찾지 못했어"
        elif not signed_in(engine, _environment(data, path, engine)):
            detail = "로그인 확인 필요"
        else:
            print(f"✓ {ENGINES[engine][0]} 로그인 확인")
            continue
        print(f"· {ENGINES[engine][0]} · {detail}")
        ok = False
    return ok


_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL_OUT_RE = re.compile(r"https://[^\s\"'<>]+")
_DEV_CODE_RE = re.compile(r"\b([A-Z0-9]{4,5}-[A-Z0-9]{4,5})\b")


def _gui_login(engine, env):
    """Run non-TTY friendly browser/device login so GUI & remote users never need a terminal."""
    import select
    import time

    login_env = dict(env)
    login_env["BROWSER"] = "echo"
    login_env["NO_COLOR"] = "1"
    if engine == "codex":
        cmd = ["codex", "login", "--device-auth"]
    elif engine == "claude":
        cmd = ["claude", "auth", "login"]
    else:
        cmd = ["agy", "login", "--no-browser"]

    print(f"{ENGINES[engine][0]} 간편 로그인을 시작하고 있어요…", flush=True)
    try:
        proc = subprocess.Popen(
            cmd, env=login_env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
    except OSError:
        print("CLI를 시작하지 못했어. 설치 경로를 확인해 줘.", flush=True)
        return

    shown_url = False
    shown_code = False
    need_paste = engine in ("agy", "claude")
    buf = ""
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + 180
    try:
        while proc.poll() is None and time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 1.0)
            if ready:
                raw = os.read(fd, 4096)
                if raw:
                    buf += raw.decode("utf-8", "replace")
                    parts = buf.split("\n")
                    buf = parts.pop()
                    chunks_to_scan = parts + ([buf] if buf.strip() else [])
                    for chunk in chunks_to_scan:
                        clean = _ANSI_RE.sub("", chunk).strip()
                        if not clean:
                            continue
                        for u in _URL_OUT_RE.findall(clean):
                            if not shown_url:
                                shown_url = True
                                print("아래 [브라우저에서 로그인 열기] 버튼을 눌러 로그인해 주세요.", flush=True)
                                print(u.rstrip(".,)"), flush=True)
                        m = _DEV_CODE_RE.search(clean)
                        if m and not shown_code:
                            shown_code = True
                            print("브라우저에 아래 일회용 코드를 붙여넣어 주세요.", flush=True)
                            print(m.group(1), flush=True)
                        if need_paste and shown_url and ("code" in clean.lower() or "코드" in clean or "paste" in clean.lower()):
                            buf = ""
                            pasted = input("브라우저에 표시된 인증 코드를 붙여넣어 주세요 (b · 뒤로) › ").strip()
                            if pasted.lower() == "b":
                                raise Back
                            if pasted and proc.stdin:
                                proc.stdin.write(pasted + "\n")
                                proc.stdin.flush()
                                need_paste = False
            if signed_in(engine, env):
                break
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.terminate()
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


def _authenticate(engine, env):
    while not signed_in(engine, env):
        print(f"{ENGINES[engine][0]} 로그인을 확인하지 못했어.")
        print("아래 [브라우저로 간편 로그인] 버튼을 누르면 터미널 없이 바로 로그인할 수 있어.")
        print("직접 터미널에서 로그인하려면 이 명령을 써 줘.")
        print(_login_command(engine, env))
        answer = input("지금 로그인할까? [y · 로그인 / Enter · 재확인 / b · 뒤로] › ").strip().lower()
        if answer == "b":
            raise Back
        if answer == "g":
            _gui_login(engine, env)
            continue
        if answer in {"y", "yes", "네", "예"}:
            # Inherit the interactive terminal directly. Never capture the login exchange.
            command = ["claude", "auth", "login"] if engine == "claude" else [engine, "login"]
            terminal_env = dict(env)
            for key in ("TERM", "COLORTERM", "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
                if os.environ.get(key):
                    terminal_env[key] = os.environ[key]
            try:
                result = subprocess.run(command, env=terminal_env)
                if result.returncode:
                    print(f"로그인 명령이 종료 코드 {result.returncode}로 끝났어. 로그인 상태를 다시 확인할게.")
            except OSError:
                print("CLI를 시작하지 못했어. 설치 경로를 확인해 줘.")
    print(f"✓ {ENGINES[engine][0]} 로그인 확인")


def choose(data, path, current=None):
    existing = _configured(current or {})
    installed = [name for name in ENGINES if shutil.which(name, path=path)]
    if not installed:
        raise ValueError("codex, claude, agy 중 하나를 ~/.local/bin 또는 /usr/local/bin에 설치해 줘.")
    print("사용할 AI를 모두 골라 줘. b를 입력하면 이전 단계로 돌아가.")
    if existing:
        print("선택하지 않은 AI는 목록에서 빠져. 로그인 정보는 유지돼.")
    numbers = {}
    for i, name in enumerate(installed, 1):
        numbers[str(i)] = name
        suffix = " · 사용 중" if name in existing else ""
        print(f"  {i}. {ENGINES[name][0]}{suffix}")
    defaults = [str(installed.index(e) + 1) for e in existing if e in installed]
    missing = [ENGINES[e][0] for e in existing if e not in installed]
    if missing:
        print("기존 AI를 찾지 못했어. 계속하면 목록에서 빠져. " + ", ".join(missing))
    default = ",".join(defaults) or "1"
    hint = "직접 선택" if missing else f"Enter · {default}"
    while True:
        try:
            return _choose_models(data, path, numbers, existing, missing, default, hint)
        except BackToList:
            print("AI 선택으로 돌아왔어.")


class BackToList(Exception):
    pass


def _choose_models(data, path, numbers, existing, missing, default, hint):
    while True:
        answer = input(f"AI 번호 (여러 개는 쉼표로 구분, 첫 번째가 기본) [{hint}] › ").strip()
        if answer.lower() == "b":
            raise Back
        parts = [part.strip() for part in (answer or ("" if missing else default)).split(",")]
        if all(part in numbers for part in parts) and len(parts) == len(set(parts)):
            break
        print("목록에 있는 번호를 중복 없이 입력해 줘.")
    try:
        choices = []
        for part in parts:
            engine = numbers[part]
            env = _environment(data, path, engine)
            _authenticate(engine, env)
            model = _pick_model(engine, existing.get(engine, {}), env)
            choices.append({"engine": engine, "model": model})
        return choices[0].copy(), choices
    except Back:
        raise BackToList from None
