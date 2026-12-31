"""Offline unit tests for on-demand Windows PC desktop control CLI and relay aliases."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "pc_desktop.py"


def _load_pc_desktop():
    spec = importlib.util.spec_from_file_location("pc_desktop", SCRIPT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PcDesktopTests(unittest.TestCase):
    def setUp(self):
        self.mod = _load_pc_desktop()
        self.mod._REMOTE_PATHS_CACHE = None

    def test_parser_subcommands(self):
        ap = self.mod.build_parser()
        args = ap.parse_args(["start", "--idle-timeout", "300"])
        self.assertEqual(args.cmd, "start")
        self.assertEqual(args.idle_timeout, 300)

        args = ap.parse_args(["screenshot", "--out", "/tmp/a.jpg", "--mode", "window", "--process", "chrome", "--grid"])
        self.assertEqual(args.cmd, "screenshot")
        self.assertTrue(args.grid)
        self.assertEqual(args.process, "chrome")

        args = ap.parse_args(["click", "100", "200", "--double", "--modifier", "ctrl"])
        self.assertEqual((args.x, args.y, args.double, args.modifier), (100, 200, True, ["ctrl"]))

        args = ap.parse_args(["ego", "nodejs", "-e", "console.log(1)", "--auto-start", "--json"])
        self.assertEqual((args.ego_cmd, args.eval, args.auto_start, args.json), ("nodejs", "console.log(1)", True, True))

    def test_remote_paths_from_env_without_ssh(self):
        env = {
            "TAEMONG_PC_STATE_DIR": r"C:\Temp\Taemong",
            "TAEMONG_PC_PYTHON": r"C:\Py\python.exe",
            "TAEMONG_PC_PYTHONW": r"C:\Py\pythonw.exe",
        }
        with patch.dict(os.environ, env, clear=False), patch.object(self.mod, "_ssh_ps") as mock_ps:
            paths = self.mod._remote_paths()
        mock_ps.assert_not_called()
        self.assertEqual(paths["dir"], r"C:\Temp\Taemong")
        self.assertEqual(paths["script"], r"C:\Temp\Taemong\desktop_bridge.py")
        self.assertEqual(paths["state"], r"C:\Temp\Taemong\desktop_bridge.json")
        self.assertEqual(paths["py"], r"C:\Py\python.exe")
        self.assertEqual(paths["pyw"], r"C:\Py\pythonw.exe")

    def test_remote_paths_probes_windows_host_when_env_unset(self):
        probed = json.dumps({
            "dir": r"C:\Users\Alice\AppData\Local\Taemong",
            "py": r"C:\Python312\python.exe",
            "pyw": r"C:\Python312\pythonw.exe",
        }).encode("utf-8")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=probed, stderr=b"")
        with patch.dict(os.environ, {"TAEMONG_PC_STATE_DIR": "", "TAEMONG_PC_PYTHON": "", "TAEMONG_PC_PYTHONW": ""}, clear=False), \
             patch.object(self.mod, "_ssh_ps", return_value=proc) as mock_ps:
            paths = self.mod._remote_paths()
            paths2 = self.mod._remote_paths()
        self.assertEqual(mock_ps.call_count, 1)
        self.assertEqual(paths, paths2)
        self.assertEqual(paths["script"], r"C:\Users\Alice\AppData\Local\Taemong\desktop_bridge.py")
        self.assertEqual(paths["pyw"], r"C:\Python312\pythonw.exe")

    def test_bridge_request_roundtrip(self):
        self.mod._REMOTE_PATHS_CACHE = {
            "dir": r"C:\Temp\Taemong",
            "script": r"C:\Temp\Taemong\desktop_bridge.py",
            "state": r"C:\Temp\Taemong\desktop_bridge.json",
            "py": "python.exe",
            "pyw": "pythonw.exe",
        }
        payload_bytes = json.dumps({"ok": True, "version": "1.0.0"}).encode("utf-8")
        resp = json.dumps({
            "code": 200,
            "headers": {"Content-Type": "application/json"},
            "body_b64": base64.b64encode(payload_bytes).decode("ascii"),
        }).encode("utf-8")
        proc = subprocess.CompletedProcess(args=["ssh"], returncode=0, stdout=resp, stderr=b"")
        with patch.object(self.mod, "_ssh_cmd", return_value=proc):
            data = self.mod._json_call("GET", "/health", state={"port": 54321, "token": "tok"})
        self.assertTrue(data["ok"])
        self.assertEqual(data["version"], "1.0.0")

    def test_relay_skill_aliases_include_pc_desktop_and_ego(self):
        src = (Path(__file__).resolve().parent.parent / "relay.py").read_text(encoding="utf-8")
        self.assertIn("'화면 조작':'pc-desktop-control'", src)
        self.assertIn("'에고라이트':'ego-lite-pc'", src)


if __name__ == "__main__":
    unittest.main()
