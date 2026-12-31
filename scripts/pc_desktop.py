#!/usr/bin/env python3
"""On-demand Windows PC desktop control CLI for TaemongWay.

Starts a temporary, loopback-only bridge in the logged-in Windows desktop
session ONLY when requested (`start`), auto-expires on idle timeout, and
stops cleanly on `stop`.

Optional environment variables:
  TAEMONG_PC_SSH_HOST   SSH host alias/target for the Windows PC (default: "pc")
  TAEMONG_PC_STATE_DIR  Windows directory for bridge script/state (default: %LOCALAPPDATA%\\Taemong)
  TAEMONG_PC_PYTHON     Windows python.exe path (default: auto-detected from PATH)
  TAEMONG_PC_PYTHONW    Windows pythonw.exe path (default: auto-detected from PATH)
  TAEMONG_PC_TASK_NAME  Temporary Windows Scheduled Task name (default: TaemongDesktopBridge)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.parse

HOST = os.environ.get("TAEMONG_PC_SSH_HOST", "pc").strip() or "pc"
CTRL_PATH = "/tmp/taemong-pc-desktop-ssh-%r@%h:%p"
BRIDGE_SRC = Path(__file__).resolve().with_name("pc_desktop_bridge.py")
TASK_NAME = os.environ.get("TAEMONG_PC_TASK_NAME", "TaemongDesktopBridge").strip() or "TaemongDesktopBridge"

_REMOTE_PATHS_CACHE: dict[str, str] | None = None


def _ps_quote(value: str) -> str:
    return value.replace("'", "''")


def _ssh_base() -> list[str]:
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={CTRL_PATH}",
        "-o", "ControlPersist=120",
        HOST,
    ]


def _ssh_ps(ps_code: str, timeout: int = 25) -> subprocess.CompletedProcess:
    full = "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n" + ps_code
    enc = base64.b64encode(full.encode("utf-16le")).decode("ascii")
    cmd = f"powershell -NoProfile -NonInteractive -EncodedCommand {enc}"
    return subprocess.run(_ssh_base() + [cmd], capture_output=True, timeout=timeout)


def _ssh_cmd(cmd: str, timeout: int = 25, stdin_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(_ssh_base() + [cmd], input=stdin_bytes, capture_output=True, timeout=timeout)


def _remote_paths() -> dict[str, str]:
    global _REMOTE_PATHS_CACHE
    if _REMOTE_PATHS_CACHE is not None:
        return _REMOTE_PATHS_CACHE

    win_dir = os.environ.get("TAEMONG_PC_STATE_DIR", "").strip()
    win_py = os.environ.get("TAEMONG_PC_PYTHON", "").strip()
    win_pyw = os.environ.get("TAEMONG_PC_PYTHONW", "").strip()

    if not (win_dir and win_py and win_pyw):
        ps = """
$stateDir = Join-Path $env:LOCALAPPDATA 'Taemong'
$pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
$pywCmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
if (-not $pywCmd -and $pyCmd) {
    $sib = Join-Path (Split-Path -Parent $pyCmd) 'pythonw.exe'
    if (Test-Path -LiteralPath $sib) { $pywCmd = $sib }
}
[PSCustomObject]@{
    dir = $stateDir
    py  = if ($pyCmd) { $pyCmd } else { 'python.exe' }
    pyw = if ($pywCmd) { $pywCmd } else { 'pythonw.exe' }
} | ConvertTo-Json -Compress
"""
        p = _ssh_ps(ps, timeout=15)
        if p.returncode != 0:
            err = p.stderr.decode("utf-8", "replace") or p.stderr.decode("cp949", "replace")
            raise RuntimeError(f"SSH connection failed: {err.strip()}")
        raw = p.stdout.decode("utf-8", "replace").strip()
        probed = json.loads(raw) if raw else {}
        win_dir = win_dir or str(probed.get("dir") or r"C:\Users\Public\Taemong")
        win_py = win_py or str(probed.get("py") or "python.exe")
        win_pyw = win_pyw or str(probed.get("pyw") or "pythonw.exe")

    win_dir = win_dir.rstrip("\\/")
    _REMOTE_PATHS_CACHE = {
        "dir": win_dir,
        "script": win_dir + r"\desktop_bridge.py",
        "state": win_dir + r"\desktop_bridge.json",
        "py": win_py,
        "pyw": win_pyw,
    }
    return _REMOTE_PATHS_CACHE


def _read_remote_state() -> dict | None:
    paths = _remote_paths()
    ps = f"""
if (Test-Path -LiteralPath '{_ps_quote(paths["state"])}') {{
    Get-Content -LiteralPath '{_ps_quote(paths["state"])}' -Raw -Encoding UTF8
}}
"""
    p = _ssh_ps(ps, timeout=15)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace") or p.stderr.decode("cp949", "replace")
        raise RuntimeError(f"SSH connection failed: {err.strip()}")
    raw = p.stdout.decode("utf-8", "replace").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _bridge_request(
    method: str,
    path: str,
    payload: dict | None = None,
    state: dict | None = None,
    timeout: int = 25,
    expect_binary: bool = False,
) -> tuple[int, dict, bytes]:
    st = state or _read_remote_state()
    if not st or not st.get("port") or not st.get("token"):
        raise RuntimeError("bridge_not_running: 먼저 'pc-desktop start'를 실행해 화면 조작을 켜야 합니다.")
    paths = _remote_paths()
    port = int(st["port"])
    token = str(st["token"])
    url = f"http://127.0.0.1:{port}{path}"

    # Use Python on the remote Windows host to call localhost cleanly
    # (zero cmd/PowerShell quoting issues, clean UTF-8 JSON & binary framing).
    req_spec = {
        "method": method,
        "url": url,
        "token": token,
        "payload": payload,
        "timeout": max(5, int(timeout) - 3),
    }
    remote_py = (
        "import base64,json,sys,urllib.request,urllib.error\n"
        "spec=json.loads(sys.stdin.read())\n"
        "data=None\n"
        "hdr={'X-Bridge-Token':spec['token']}\n"
        "if spec['payload'] is not None:\n"
        " data=json.dumps(spec['payload'],ensure_ascii=False).encode('utf-8')\n"
        " hdr['Content-Type']='application/json'\n"
        "req=urllib.request.Request(spec['url'],data=data,headers=hdr,method=spec['method'])\n"
        "try:\n"
        " with urllib.request.urlopen(req,timeout=spec['timeout']) as r:\n"
        "  body=r.read()\n"
        "  out={'code':r.status,'headers':dict(r.headers),'body_b64':base64.b64encode(body).decode('ascii')}\n"
        "except urllib.error.HTTPError as e:\n"
        " body=e.read()\n"
        " out={'code':e.code,'headers':dict(e.headers),'body_b64':base64.b64encode(body).decode('ascii')}\n"
        "except Exception as e:\n"
        " out={'code':0,'error':str(e)}\n"
        "sys.stdout.write(json.dumps(out))\n"
    )
    code_b64 = base64.b64encode(remote_py.encode("utf-8")).decode("ascii")
    cmd = f'"{paths["py"]}" -X utf8 -c "import base64;exec(base64.b64decode(\'{code_b64}\'))"'
    p = _ssh_cmd(cmd, timeout=timeout, stdin_bytes=json.dumps(req_spec, ensure_ascii=False).encode("utf-8"))
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace") or p.stderr.decode("cp949", "replace")
        raise RuntimeError(f"remote call failed: {err.strip()}")
    resp = json.loads(p.stdout.decode("utf-8", "replace"))
    code = int(resp.get("code", 0))
    if code == 0:
        raise RuntimeError(f"bridge_unreachable: {resp.get('error', 'connection refused')}")
    headers = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
    body = base64.b64decode(resp.get("body_b64", ""))
    return code, headers, body


def _json_call(method: str, path: str, payload: dict | None = None, state: dict | None = None, timeout: int = 25) -> dict:
    code, _, body = _bridge_request(method, path, payload=payload, state=state, timeout=timeout)
    data = json.loads(body.decode("utf-8", "replace")) if body else {}
    if code >= 400 or not data.get("ok", False):
        raise RuntimeError(json.dumps({"http": code, **data}, ensure_ascii=False))
    return data


def _deploy_bridge_if_needed() -> None:
    paths = _remote_paths()
    local_bytes = BRIDGE_SRC.read_bytes()
    local_sha = hashlib.sha256(local_bytes).hexdigest()
    ps = f"""
New-Item -ItemType Directory -Force -Path '{_ps_quote(paths["dir"])}' | Out-Null
if (Test-Path -LiteralPath '{_ps_quote(paths["script"])}') {{
    (Get-FileHash -LiteralPath '{_ps_quote(paths["script"])}' -Algorithm SHA256).Hash.ToLowerInvariant()
}}
"""
    p = _ssh_ps(ps, timeout=15)
    remote_sha = p.stdout.decode("utf-8", "replace").strip().lower()
    if remote_sha == local_sha:
        return
    dst_scp = paths["script"].replace("\\", "/")
    remote_arg = f'{HOST}:"{dst_scp}"' if any(ch.isspace() for ch in dst_scp) else f"{HOST}:{dst_scp}"
    scp = subprocess.run(
        ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", str(BRIDGE_SRC), remote_arg],
        capture_output=True,
        timeout=30,
    )
    if scp.returncode != 0:
        raise RuntimeError(f"scp failed: {scp.stderr.decode('utf-8', 'replace').strip()}")


def _launch_interactive_bridge(idle_timeout: int = 600) -> tuple[dict, dict]:
    paths = _remote_paths()
    _deploy_bridge_if_needed()

    # Launch windowless pythonw.exe in logged-in interactive Session 1 (battery-safe)
    idle_s = max(60, min(3600, int(idle_timeout)))
    win_state_q = _ps_quote(paths["state"])
    win_script_q = _ps_quote(paths["script"])
    win_dir_q = _ps_quote(paths["dir"])
    win_pyw_q = _ps_quote(paths["pyw"])
    task_q = _ps_quote(TASK_NAME)
    ps = f"""
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath '{win_state_q}') {{
    Remove-Item -LiteralPath '{win_state_q}' -Force -ErrorAction SilentlyContinue
}}
$arg = '"{win_script_q}" --idle-timeout {idle_s} --state-dir "{win_dir_q}"'
$action = New-ScheduledTaskAction -Execute '{win_pyw_q}' -Argument $arg
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Register-ScheduledTask -TaskName '{task_q}' -Action $action -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName '{task_q}'
Start-Sleep -Milliseconds 300
Unregister-ScheduledTask -TaskName '{task_q}' -Confirm:$false -ErrorAction SilentlyContinue
Write-Output 'LAUNCHED'
"""
    p = _ssh_ps(ps, timeout=20)
    if p.returncode != 0 or "LAUNCHED" not in p.stdout.decode("utf-8", "replace"):
        err = p.stderr.decode("cp949", "replace") or p.stdout.decode("utf-8", "replace")
        raise RuntimeError(f"failed to launch interactive task: {err.strip()}")

    deadline = time.monotonic() + 12.0
    last_err = ""
    while time.monotonic() < deadline:
        time.sleep(0.35)
        st = _read_remote_state()
        if not st:
            continue
        try:
            health = _json_call("GET", "/health", state=st, timeout=8)
            return st, health
        except Exception as exc:
            last_err = str(exc)
    raise RuntimeError(f"bridge did not become ready in time: {last_err}")


def cmd_start(args: argparse.Namespace) -> int:
    # 1. Check if already alive
    st = _read_remote_state()
    if st:
        try:
            health = _json_call("GET", "/health", state=st, timeout=10)
            print(json.dumps({"ok": True, "already_running": True, **health}, ensure_ascii=False, indent=2))
            return 0
        except Exception:
            pass

    _, health = _launch_interactive_bridge(idle_timeout=args.idle_timeout)
    print(json.dumps({"ok": True, "already_running": False, **health}, ensure_ascii=False, indent=2))
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    st = _read_remote_state()
    if not st:
        print(json.dumps({"ok": True, "running": False}, ensure_ascii=False, indent=2))
        return 0
    try:
        health = _json_call("GET", "/health", state=st, timeout=10)
        print(json.dumps({"ok": True, "running": True, **health}, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"ok": True, "running": False, "stale_state": True, "detail": str(exc)}, ensure_ascii=False, indent=2))
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    st = _read_remote_state()
    if not st:
        print(json.dumps({"ok": True, "stopped": True, "was_running": False}, ensure_ascii=False, indent=2))
        return 0
    stopped = False
    try:
        _json_call("POST", "/shutdown", payload={}, state=st, timeout=10)
        stopped = True
    except Exception:
        pass
    pid = st.get("pid")
    if not stopped and pid:
        paths = _remote_paths()
        _ssh_ps(
            f"Stop-Process -Id {int(pid)} -Force -ErrorAction SilentlyContinue; "
            f"Remove-Item -LiteralPath '{_ps_quote(paths['state'])}' -Force -ErrorAction SilentlyContinue",
            timeout=10,
        )
    print(json.dumps({"ok": True, "stopped": True, "was_running": True}, ensure_ascii=False, indent=2))
    return 0


def cmd_windows(_args: argparse.Namespace) -> int:
    res = _json_call("GET", "/windows")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_focus(args: argparse.Namespace) -> int:
    payload = {}
    if args.hwnd is not None:
        payload["hwnd"] = args.hwnd
    if args.process:
        payload["process"] = args.process
    if args.title:
        payload["title"] = args.title
    res = _json_call("POST", "/focus", payload=payload)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_screenshot(args: argparse.Namespace) -> int:
    q: dict[str, str] = {"mode": args.mode, "fmt": args.fmt, "quality": str(args.quality)}
    if args.grid:
        q["grid"] = "1"
    if args.focus:
        q["focus"] = "1"
    if args.max_width:
        q["max_width"] = str(args.max_width)
    if args.hwnd is not None:
        q["hwnd"] = str(args.hwnd)
    if args.process:
        q["process"] = args.process
    if args.title:
        q["title"] = args.title
    if args.region:
        parts = [int(v.strip()) for v in args.region.split(",")]
        if len(parts) != 4:
            raise ValueError("--region must be x,y,w,h")
        q["mode"] = "region"
        q["x"], q["y"], q["w"], q["h"] = map(str, parts)
    path = "/screenshot?" + urllib.parse.urlencode(q)
    code, headers, body = _bridge_request("GET", path, expect_binary=True, timeout=30)
    if code >= 400:
        raise RuntimeError(body.decode("utf-8", "replace"))
    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(body)
    meta = json.loads(headers.get("x-capture-meta", "{}"))
    print(json.dumps({"ok": True, "saved": str(out_path), "bytes": len(body), **meta}, ensure_ascii=False, indent=2))
    return 0


def cmd_ui_tree(args: argparse.Namespace) -> int:
    q: dict[str, str] = {"depth": str(args.depth), "limit": str(args.limit)}
    if args.hwnd is not None:
        q["hwnd"] = str(args.hwnd)
    if args.process:
        q["process"] = args.process
    if args.title:
        q["title"] = args.title
    res = _json_call("GET", "/ui-tree?" + urllib.parse.urlencode(q), timeout=25)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_click(args: argparse.Namespace) -> int:
    button = "right" if args.right else "middle" if args.middle else "left"
    clicks = 2 if args.double else args.clicks
    res = _json_call("POST", "/mouse", payload={
        "action": "click",
        "x": args.x,
        "y": args.y,
        "button": button,
        "clicks": clicks,
        "modifiers": args.modifier or [],
    })
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_move(args: argparse.Namespace) -> int:
    res = _json_call("POST", "/mouse", payload={"action": "move", "x": args.x, "y": args.y})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_drag(args: argparse.Namespace) -> int:
    res = _json_call("POST", "/mouse", payload={
        "action": "drag",
        "x1": args.x1, "y1": args.y1, "x2": args.x2, "y2": args.y2,
        "button": args.button, "duration": args.duration,
    })
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_scroll(args: argparse.Namespace) -> int:
    payload = {"action": "scroll", "clicks": args.amount, "horizontal": args.horizontal}
    if args.x is not None and args.y is not None:
        payload["x"] = args.x
        payload["y"] = args.y
    res = _json_call("POST", "/mouse", payload=payload)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_paste(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text(encoding="utf-8") if args.file else args.text
    res = _json_call("POST", "/keyboard", payload={
        "action": "paste",
        "text": text,
        "clear_first": args.clear,
        "submit": args.enter,
    })
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_type(args: argparse.Namespace) -> int:
    res = _json_call("POST", "/keyboard", payload={
        "action": "type",
        "text": args.text,
        "delay_ms": args.delay_ms,
    })
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_key(args: argparse.Namespace) -> int:
    res = _json_call("POST", "/keyboard", payload={"action": "key", "keys": args.keys})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_file_dialog(args: argparse.Namespace) -> int:
    res = _json_call("POST", "/file-dialog", payload={"path": args.path, "timeout": args.timeout})
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    src = Path(args.local_path).resolve(strict=True)
    if not src.is_file():
        raise FileNotFoundError(src)
    dst_win = args.remote_path.replace("/", "\\")
    parent = dst_win.rsplit("\\", 1)[0] if "\\" in dst_win else ""
    if parent:
        safe_parent = _ps_quote(parent)
        _ssh_ps(f"New-Item -ItemType Directory -Force -Path '{safe_parent}' | Out-Null", timeout=15)
    dst_scp = dst_win.replace("\\", "/")
    remote_arg = f'{HOST}:"{dst_scp}"' if any(ch.isspace() for ch in dst_scp) else f"{HOST}:{dst_scp}"
    p = subprocess.run(
        ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", str(src), remote_arg],
        capture_output=True,
        timeout=60,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip())
    print(json.dumps({"ok": True, "local": str(src), "remote": args.remote_path, "bytes": src.stat().st_size}, ensure_ascii=False, indent=2))
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    dst = Path(args.local_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_scp = args.remote_path.replace("\\", "/")
    remote_arg = f'{HOST}:"{src_scp}"' if any(ch.isspace() for ch in src_scp) else f"{HOST}:{src_scp}"
    p = subprocess.run(
        ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", remote_arg, str(dst)],
        capture_output=True,
        timeout=60,
    )
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace").strip())
    print(json.dumps({"ok": True, "remote": args.remote_path, "local": str(dst), "bytes": dst.stat().st_size}, ensure_ascii=False, indent=2))
    return 0


def _ensure_bridge_running(idle_timeout: int = 600) -> dict:
    st = _read_remote_state()
    if st:
        try:
            _json_call("GET", "/health", state=st, timeout=8)
            return st
        except Exception:
            pass
    st, _ = _launch_interactive_bridge(idle_timeout=idle_timeout)
    return st


def cmd_ego(args: argparse.Namespace) -> int:
    st = _ensure_bridge_running(idle_timeout=args.idle_timeout) if args.auto_start else None
    sub = args.ego_cmd
    script: str | None = None
    ego_args: list[str]
    if sub == "skill":
        ego_args = ["skill"]
    elif sub == "version":
        ego_args = ["--version"]
    elif sub == "nodejs":
        ego_args = ["nodejs"]
        if args.eval:
            script = args.eval
        elif args.file:
            script = Path(args.file).read_text(encoding="utf-8")
        elif not sys.stdin.isatty():
            script = sys.stdin.read()
        else:
            raise ValueError("provide JS via stdin, -e/--eval, or --file")
    else:
        raise ValueError(f"unknown ego command: {sub}")

    timeout = max(10, min(300, int(args.timeout)))
    code, _, body = _bridge_request(
        "POST",
        "/ego",
        payload={"args": ego_args, "script": script, "timeout": timeout},
        state=st,
        timeout=timeout + 15,
    )
    data = json.loads(body.decode("utf-8", "replace")) if body else {}
    if code >= 400:
        raise RuntimeError(json.dumps({"http": code, **data}, ensure_ascii=False))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        if data.get("stdout"):
            sys.stdout.write(data["stdout"])
        if data.get("stderr"):
            sys.stderr.write(data["stderr"])
    return int(data.get("returncode", 0 if data.get("ok") else 1))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pc-desktop", description="On-demand Windows PC desktop control CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("start", help="Start on-demand desktop bridge in Windows Session 1")
    p.add_argument("--idle-timeout", type=int, default=600)
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("status", help="Check bridge status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("stop", help="Stop desktop bridge")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("windows", help="List visible top-level windows")
    p.set_defaults(func=cmd_windows)

    p = sub.add_parser("focus", help="Focus and raise a window")
    p.add_argument("--hwnd", type=int)
    p.add_argument("--process")
    p.add_argument("--title")
    p.set_defaults(func=cmd_focus)

    p = sub.add_parser("screenshot", help="Capture screen or window image")
    p.add_argument("--out", required=True)
    p.add_argument("--mode", choices=["primary", "all", "window", "region"], default="primary")
    p.add_argument("--hwnd", type=int)
    p.add_argument("--process")
    p.add_argument("--title")
    p.add_argument("--region", help="x,y,w,h")
    p.add_argument("--fmt", choices=["jpg", "png"], default="jpg")
    p.add_argument("--quality", type=int, default=85)
    p.add_argument("--max-width", type=int, default=0)
    p.add_argument("--grid", action="store_true", help="Overlay 100px coordinate grid")
    p.add_argument("--focus", action="store_true", help="Focus target window before capture")
    p.set_defaults(func=cmd_screenshot)

    p = sub.add_parser("ui-tree", help="List interactive UI Automation controls of a window")
    p.add_argument("--hwnd", type=int)
    p.add_argument("--process")
    p.add_argument("--title")
    p.add_argument("--depth", type=int, default=6)
    p.add_argument("--limit", type=int, default=120)
    p.set_defaults(func=cmd_ui_tree)

    p = sub.add_parser("click", help="Click at screen coordinates")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.add_argument("--right", action="store_true")
    p.add_argument("--middle", action="store_true")
    p.add_argument("--double", action="store_true")
    p.add_argument("--clicks", type=int, default=1)
    p.add_argument("--modifier", action="append", help="Held modifier key (ctrl, shift, alt)")
    p.set_defaults(func=cmd_click)

    p = sub.add_parser("move", help="Move mouse cursor")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.set_defaults(func=cmd_move)

    p = sub.add_parser("drag", help="Drag from (x1,y1) to (x2,y2)")
    p.add_argument("x1", type=int)
    p.add_argument("y1", type=int)
    p.add_argument("x2", type=int)
    p.add_argument("y2", type=int)
    p.add_argument("--button", default="left")
    p.add_argument("--duration", type=float, default=0.25)
    p.set_defaults(func=cmd_drag)

    p = sub.add_parser("scroll", help="Scroll mouse wheel (positive=up, negative=down)")
    p.add_argument("amount", type=int)
    p.add_argument("--x", type=int)
    p.add_argument("--y", type=int)
    p.add_argument("--horizontal", action="store_true")
    p.set_defaults(func=cmd_scroll)

    p = sub.add_parser("paste", help="Paste text via Unicode clipboard (IME-safe, Korean-safe)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("text", nargs="?")
    g.add_argument("--file")
    p.add_argument("--clear", action="store_true", help="Send Ctrl+A before Ctrl+V")
    p.add_argument("--enter", action="store_true", help="Press Enter after pasting")
    p.set_defaults(func=cmd_paste)

    p = sub.add_parser("type", help="Type text directly via Unicode SendInput")
    p.add_argument("text")
    p.add_argument("--delay-ms", type=int, default=8)
    p.set_defaults(func=cmd_type)

    p = sub.add_parser("key", help="Send key or hotkey (e.g. enter, ctrl+l, alt+tab)")
    p.add_argument("keys")
    p.set_defaults(func=cmd_key)

    p = sub.add_parser("file-dialog", help="Fill and submit an open Windows file picker dialog")
    p.add_argument("path")
    p.add_argument("--timeout", type=float, default=5.0)
    p.set_defaults(func=cmd_file_dialog)

    p = sub.add_parser("upload", help="Copy a local server file to Windows PC")
    p.add_argument("local_path")
    p.add_argument("remote_path")
    p.set_defaults(func=cmd_upload)

    p = sub.add_parser("download", help="Copy a Windows PC file to the server")
    p.add_argument("remote_path")
    p.add_argument("local_path")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("ego", help="Run official ego-browser CLI non-elevated in Windows Session 1")
    p.add_argument("ego_cmd", choices=["skill", "nodejs", "version"])
    p.add_argument("-e", "--eval", help="Inline JavaScript for nodejs")
    p.add_argument("-f", "--file", help="Local .mjs/.js file for nodejs")
    p.add_argument("--timeout", type=int, default=120)
    p.add_argument("--idle-timeout", type=int, default=600)
    p.add_argument("--auto-start", action="store_true", help="Auto-start Session-1 bridge if not running")
    p.add_argument("--json", action="store_true", help="Print structured JSON result")
    p.set_defaults(func=cmd_ego)

    return ap


def main() -> int:
    ap = build_parser()
    args = ap.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
