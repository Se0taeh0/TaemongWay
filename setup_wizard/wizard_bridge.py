"""Drive the Linux setup wizard from a standalone GUI, without redirecting stdio."""
from contextlib import ExitStack, contextmanager
import getpass
import json
import os
from pathlib import Path
from queue import Queue
import sys
from threading import Event, Lock, Thread
from types import SimpleNamespace

# Only one graphical wizard may bind the CLI's module globals in this process.
_session = Lock()


@contextmanager
def _bindings(module, **values):
    absent = object()
    saved = {name: vars(module).get(name, absent) for name in values}
    vars(module).update(values)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is absent:
                vars(module).pop(name, None)
            else:
                setattr(module, name, value)


def _terminal():
    return all(stream and stream.isatty() for stream in (sys.stdin, sys.stdout))


class WizardBridge:
    """Single-use worker. Consume (kind, value) pairs from events on Tk's thread."""

    def __init__(self, root=None, path=None):
        self.root = Path(root) if root is not None else None
        self.path = path
        self.events = Queue()
        self._answers = Queue()
        self._cancelled = Event()
        self._lock = Lock()
        self._waiting = False
        self._worker = Thread(target=self._run, name="wizard", daemon=True)

    def new_session(self):
        return type(self)(self.root, self.path)

    def start(self):
        self._worker.start()

    def answer(self, value):
        """Accept exactly one answer to an outstanding prompt."""
        with self._lock:
            if not self._waiting or self._cancelled.is_set():
                return False
            self._waiting = False
            self._answers.put(value)
            return True

    def cancel(self):
        with self._lock:
            self._cancelled.set()
            if self._waiting:
                self._waiting = False
                self._answers.put(None)

    def _check(self):
        if self._cancelled.is_set():
            raise EOFError

    def _ask(self, prompt, kind="input"):
        with self._lock:
            self._check()
            self._waiting = True
            self.events.put((kind, prompt))
        reply = self._answers.get()
        self._check()
        return reply

    def _input(self, prompt):
        while True:
            value = self._ask(prompt)
            if not _terminal():
                if prompt.startswith("지금 로그인할까") and value.strip().lower() in {"y", "yes", "예", "네"}:
                    self._print("터미널에서 위 명령으로 로그인하고 재확인을 선택해 줘.")
                    continue
                if prompt.startswith("실행 방법") and value.strip() == "1":
                    self._print("터미널에서 python3 setup_wizard/wizard.py start 로 실행하거나 2번 또는 3번을 선택해 줘.")
                    continue
            return value

    def _print(self, *args, sep=" ", **kwargs):
        self._check()
        text = sep.join(map(str, args))
        if text and "Ctrl+C · 종료" not in text:
            self.events.put(("text", text))

    def _guided(self, cli):
        pair = cli.wizard_pair
        request = pair._request

        def checked_request(*args, **kwargs):
            self._check()
            return request(*args, **kwargs)

        with ExitStack() as stack:
            for module in (cli, cli.wizard_start, cli.wizard_ai, cli.wizard_install, pair, cli.wizard_probe):
                stack.enter_context(_bindings(module, input=self._input, print=self._print))
            stack.enter_context(_bindings(
                cli, heading=lambda s: self.events.put(("heading", s)),
                step=lambda n, s: self.events.put(("step", (n, s)))))
            masked = SimpleNamespace(getpass=lambda prompt: self._ask(prompt, "secret"),
                                     GetPassWarning=getpass.GetPassWarning)
            stack.enter_context(_bindings(pair, getpass=masked, _request=checked_request))
            self._check()
            self.events.put(("terminal", _terminal()))
            cli.wizard(self.root if self.root is not None else cli.ROOT,
                       self.path if self.path is not None else cli.PATH)

    def _run(self):
        if not _session.acquire(blocking=False):
            self.events.put(("error", "이미 다른 설정 창이 열려 있어."))
            self.events.put(("done", "error"))
            return
        status = "error"
        try:
            if os.name != "posix":
                raise ValueError("Linux 환경에서 설정 마법사를 실행해 줘.")
            import wizard
            old_mask = os.umask(0o077)
            try:
                self._guided(wizard)
            finally:
                os.umask(old_mask)
            status = "cancelled" if self._cancelled.is_set() else "ok"
        except (EOFError, KeyboardInterrupt):
            status = "cancelled"
        except (json.JSONDecodeError, UnicodeError, KeyError, TypeError):
            self.events.put(("error", "설정 파일 형식을 확인해 줘."))
        except ValueError as exc:
            self.events.put(("error", str(exc)))
        except OSError as exc:
            self.events.put(("error", exc.strerror or "설정 폴더와 실행 권한을 확인해 줘."))
        except Exception:
            # Never expose a traceback containing login or pairing data to the GUI.
            self.events.put(("error", "설정을 진행할 수 없어. 설치 환경을 확인해 줘."))
        finally:
            _session.release()
            self.events.put(("done", status))
