"""Install supported AI CLIs into ~/.local without sudo."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

from wizard_ui import Back

NAMES = {"claude": "Claude Code", "codex": "Codex CLI (GPT)", "agy": "Antigravity CLI (Gemini)"}
SCRIPTS = {"claude": "https://claude.ai/install.sh", "agy": "https://antigravity.google/cli/install.sh"}
NODE = "https://nodejs.org/dist/"
ARCH = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
TIMEOUT = 900


def _env(path):
    env = {k: v for k, v in os.environ.items() if k in ("HOME", "USER", "LANG", "TERM", "TMPDIR")}
    env.setdefault("HOME", str(Path.home()))
    env["PATH"] = path
    return env


def _tail(result):
    lines = [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]
    return lines[-3:]


def _run(command, path):
    result = subprocess.run(command, env=_env(path), stdin=subprocess.DEVNULL, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=TIMEOUT)
    for line in _tail(result):
        print("  " + line[:160])
    return result.returncode == 0


def _fetch(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def ensure_node(path, home=None):
    """Use an existing node, or unpack the current LTS release into ~/.local/opt."""
    if shutil.which("node", path=path) and shutil.which("npm", path=path):
        return Path(shutil.which("npm", path=path)).parent
    home = Path(home or Path.home())
    arch = ARCH.get(platform.machine().lower())
    if not arch:
        raise ValueError("이 CPU에서는 Node.js를 자동으로 설치할 수 없어.")
    release = next(item["version"] for item in json.loads(_fetch(NODE + "index.json")) if item.get("lts"))
    name = f"node-{release}-linux-{arch}"
    print(f"Node.js {release} 내려받는 중…")
    sums = _fetch(f"{NODE}{release}/SHASUMS256.txt").decode()
    expected = next(line.split()[0] for line in sums.splitlines() if line.endswith(f" {name}.tar.xz"))
    blob = _fetch(f"{NODE}{release}/{name}.tar.xz")
    if hashlib.sha256(blob).hexdigest() != expected:
        raise ValueError("Node.js 파일 검증에 실패했어. 잠시 후 다시 시도해 줘.")
    opt = home / ".local" / "opt"
    opt.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=opt) as tmp:
        archive = Path(tmp) / "node.tar.xz"
        archive.write_bytes(blob)
        with tarfile.open(archive) as tar:
            try:
                tar.extractall(tmp, filter="data")
            except TypeError:
                tar.extractall(tmp)
        target = opt / name
        if not target.exists():
            (Path(tmp) / name).rename(target)
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for tool in ("node", "npm", "npx"):
        link = bindir / tool
        if not link.exists() and not link.is_symlink():
            link.symlink_to(target / "bin" / tool)
    return target / "bin"


def install(engine, path, home=None):
    print(f"{NAMES[engine]} 설치 중… 몇 분 걸릴 수 있어.")
    try:
        if engine in SCRIPTS:
            if not shutil.which("curl", path=path):
                raise ValueError("curl이 없어. sudo apt install curl 로 먼저 설치해 줘.")
            ok = _run(["bash", "-c", f"set -o pipefail; curl -fsSL {SCRIPTS[engine]} | bash"], path)
        else:
            node = ensure_node(path, home)
            prefix = Path(home or Path.home()) / ".local"
            ok = _run([str(node / "npm"), "install", "-g", "--prefix", str(prefix), "@openai/codex"],
                      f"{node}:{path}")
    except (OSError, ValueError, StopIteration, subprocess.TimeoutExpired) as exc:
        print(f"{NAMES[engine]} 설치 실패: {exc if isinstance(exc, ValueError) else '네트워크나 권한을 확인해 줘.'}")
        return False
    if ok and shutil.which(engine, path=path):
        print(f"✓ {NAMES[engine]} 설치 완료")
        return True
    print(f"{NAMES[engine]} 설치를 확인하지 못했어. 위 메시지를 확인해 줘.")
    return False


def offer(path, home=None):
    """Offer missing CLIs. Require at least one CLI before AI selection."""
    while True:
        missing = [engine for engine in NAMES if not shutil.which(engine, path=path)]
        if not missing:
            return
        none = len(missing) == len(NAMES)
        print("설치된 AI가 없어. 쓸 AI를 골라 설치해 줘." if none else "추가로 설치할 AI가 있으면 골라 줘.")
        numbers = {}
        for i, engine in enumerate(missing, 1):
            numbers[str(i)] = engine
            print(f"  {i}. {NAMES[engine]}")
        hint = "필수" if none else "Enter · 건너뛰기"
        answer = input(f"설치할 AI 번호 (여러 개는 쉼표로 구분) [{hint}] › ").strip()
        if answer.lower() == "b":
            raise Back
        if not answer:
            if none:
                print("AI를 하나 이상 설치해야 다음 단계로 갈 수 있어.")
                continue
            return
        parts = [part.strip() for part in answer.split(",")]
        if not all(part in numbers for part in parts) or len(parts) != len(set(parts)):
            print("목록에 있는 번호를 중복 없이 입력해 줘.")
            continue
        for part in parts:
            install(numbers[part], path, home)
