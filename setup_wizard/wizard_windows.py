"""Windows Tk client for a checkout inside a WSL distribution."""
import json
import os
from pathlib import Path, PureWindowsPath
from queue import Queue
import subprocess
import sys
from threading import Thread

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parents[1] / d) for d in ('setup_wizard', 'core', '.')]

from wizard_bridge import WizardBridge


def command(path):
    script = PureWindowsPath(path)
    share = script.drive.split(chr(92))
    if (len(share) != 4 or share[2].lower() not in ('wsl$', 'wsl.localhost')
            or not share[3] or share[3].startswith('-') or '..' in script.parts):
        raise ValueError('WSL')
    return ['wsl.exe', '--distribution', share[3], '--cd', '~', '--exec',
            '/usr/bin/python3', '-I', '-B', '/' + '/'.join(script.parts[1:]), '--worker']


class WindowsBridge:
    def __init__(self):
        self.events = Queue()
        self.replies = Queue()

    def new_session(self):
        return type(self)()

    def start(self):
        Thread(target=self.run, daemon=True).start()

    def answer(self, value):
        self.replies.put(value)
        return True

    def cancel(self):
        self.replies.put(None)

    def send(self, pipe):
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
            args = command(os.environ.get('TAEMONG_WSL_SCRIPT') or Path(__file__).absolute())
        except ValueError:
            self.events.put(('error', 'WSL 홈 폴더에 프로젝트를 설치하고 그 폴더에서 마법사를 열어 줘.'))
        else:
            try:
                with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
                    Thread(target=self.send, args=(proc.stdin,), daemon=True).start()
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
            except (OSError, ValueError, TypeError):
                pass
            self.events.put(('error', 'WSL과 Ubuntu의 Python 3 설치 상태를 확인해 줘.'))
        self.events.put(('done', 'error'))


def worker():
    bridge = WizardBridge()

    def receive():
        try:
            for line in os.fdopen(os.dup(0), "rb"):
                value = json.loads(line)
                if not isinstance(value, str) or not bridge.answer(value):
                    break
        finally:
            bridge.cancel()

    bridge.start()
    Thread(target=receive, daemon=True).start()
    while True:
        event = bridge.events.get()
        print(json.dumps(event), flush=True)
        if event[0] == 'done':
            return


if __name__ == '__main__':
    if sys.platform == 'win32':
        from wizard_gui import main
        main()
    elif sys.argv[1:] == ['--worker']:
        worker()
