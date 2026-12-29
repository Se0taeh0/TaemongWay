"""Interactive personal relay setup. No relay imports or live configuration at import time."""
import argparse
from contextlib import contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import warnings

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / d) for d in ('setup_wizard', 'core', '.')]
import wizard_ai
import wizard_install
import wizard_pair
import wizard_start
import wizard_probe
from wizard_ui import Back, heading, step

ROOT = Path(__file__).resolve().parent.parent
PATH = f"{Path.home()}/.local/bin:{Path.home()}/.bun/bin:/usr/local/bin:/usr/bin:/bin"
WELCOME = "Welcome to TaemongWay!"


def confirm(prompt):
    return input(prompt + " [y/N] › ").strip().lower() in {"y", "yes", "네", "예"}


def private_dir(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("본인 소유의 비공개 폴더(700)에서만 설정할 수 있어.")


@contextmanager
def exclusive(data):
    # The relay takes this same lock before polling Telegram.
    fd = os.open(data / "poll.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("이미 실행 중이야. 봇이나 다른 마법사를 먼저 종료해 줘.") from None
        yield


def existing(data):
    routes, env = data / "routes.json", data / "relay.env"
    if not any(os.path.lexists(p) for p in (routes, env)):
        if any(p.name not in {"login", "poll.lock"} for p in data.iterdir()):
            raise ValueError("기존 데이터가 있어. 새 설치 폴더를 사용해 줘.")
        return None
    for p in (routes, env):
        if not os.path.lexists(p):
            raise ValueError("설정 파일이 일부만 있어. 원본을 복구한 뒤 다시 실행해 줘.")
        s = p.lstat()
        if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_mode & 0o077:
            raise ValueError("본인 소유의 비공개 설정 파일(600)이 필요해.")
    cfg = json.loads(routes.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or cfg.get("wizard_version") != 1:
        raise ValueError("이 마법사로 만든 설정이 아니라서 변경하지 않았어.")
    return cfg


def environment(token):
    return f"RELAY_ACCOUNT_LABEL=A\nTELEGRAM_BOT_TOKEN={token}\n"


def serialize(config):
    return json.dumps(config, indent=2, ensure_ascii=False) + "\n"


def publish(data, files, *, replace=False):
    # Only a single file can be changed during an edit.
    if replace and len(files) != 1:
        raise ValueError("한 번에 한 항목만 변경할 수 있어.")
    with tempfile.TemporaryDirectory(dir=data) as temp:
        staged = []
        for name, text in files.items():
            path = Path(temp) / name
            path.write_text(text, encoding="utf-8")
            path.chmod(0o600)
            staged.append((path, data / name))
        if replace:
            os.replace(*staged[0])
            return
        created = []
        try:
            for src, dst in staged:
                os.link(src, dst)
                created.append((src, dst))
        except BaseException:
            for src, dst in created:
                if dst.samefile(src):
                    dst.unlink()
            raise


def read_token(data):
    raw = (data / "relay.env").read_text(encoding="utf-8")
    token = raw.partition("TELEGRAM_BOT_TOKEN=")[2].strip()
    if not token or raw != environment(token) or "\n" in token:
        raise ValueError("별도 환경 설정이 있어. 파일을 그대로 유지했어.")
    return token


def review():
    while True:
        answer = input("저장할까? [y · 저장 / b · 뒤로 / Enter · 취소] › ").strip().lower()
        if answer == "b":
            raise Back
        if answer in ("y", "yes", "네", "예"):
            return True
        if answer in ("", "n", "no", "아니"):
            print("설정 파일은 변경하지 않았어.")
            return False


def first_setup(data, path):
    stage = 1
    choices = []
    token = None
    while True:
        try:
            if stage == 1:
                step(1, "AI 선택과 로그인")
                current = {"default": selected, "choices": choices} if choices else None
                wizard_install.offer(path)
                selected, choices = wizard_ai.choose(data, path, current)
                stage = 2
            if stage == 2:
                step(2, "텔레그램 연결 · 개인 채팅 전용")
                if token:
                    answer = input("Enter · 연결 유지 / r · 다시 연결 / b · 뒤로 › ").strip().lower()
                    if answer == "b":
                        raise Back
                    if answer == "r":
                        token = None
                if not token:
                    owner, token = wizard_pair.pair()
                stage = 3
            step(3, "저장 전 확인")
            eng_names = {"codex": "Codex (ChatGPT)", "claude": "Claude Code", "agy": "Antigravity (Gemini)"}
            primary_name = eng_names.get(selected["engine"], selected["engine"])
            print(f"기본 AI        {primary_name} · 최신 추천 ({selected['model']})")
            extras = [eng_names.get(item["engine"], item["engine"]) for item in choices if item["engine"] != selected["engine"]]
            if extras:
                print("추가 전환 AI   " + ", ".join(extras) + " (대화 중 /model 로 전환)")
            print("텔레그램       본인 계정과의 1:1 개인 채팅 전용")
            print("※ 실제 사용 중에도 /model 명령으로 최신 모델이나 다른 AI로 언제든 바꿀 수 있어.")
            if not review():
                return False
            quota_provs = list(dict.fromkeys(
                item["engine"] for item in choices if item.get("engine") in ("claude", "codex", "agy")
            ))
            config = dict(wizard_version=1, owner_id=owner, allowed_chats=[], guest_chat=0,
                          default=selected, choices=choices,
                          stream_reply=True, keep_done_card=True, card_tools_only=True,
                          card_delay_s=1.5, auto_compact=True, compact_after_tokens=90000,
                          bash_max_output_chars=10000, max_mcp_output_tokens=8000,
                          agy_skip_permissions=True, daily_shared_rooms=True,
                          default_mode="auto", allow_external=True, tts_backend="edge",
                          default_human_chat=True, shared_room_default_work=True,
                          shared_readonly_roots=[],
                          quota_providers=quota_provs, quota_auto_sync=True,
                          max_task_tokens=1500000, retention_days=30,
                          share_all_topics=True, switch_history_chars=24000,
                          share_rooms=[], peer_rooms={},
                          browser_sites={"__free__": {"allow_free": True}}, limits={}, job_rooms={})
            publish(data, {"routes.json": serialize(config), "relay.env": environment(token)})
            return True
        except Back:
            stage -= 1
            if not stage:
                return False


def edit(data, path, cfg, action):
    if action == "1":
        wizard_install.offer(path)
        selected, choices = wizard_ai.choose(data, path, cfg)
        print(f"기본 AI  {selected['engine']} · {selected['model']}")
        print("대화방에서 /model로 지정한 모델이 있으면 그 설정이 우선해.")
        files = {"routes.json": serialize(dict(cfg, default=selected, choices=choices))}
    else:
        token = read_token(data)
        owner, new_token = wizard_pair.pair(expected_bot=token.split(":")[0])
        if owner != cfg["owner_id"]:
            raise ValueError("처음 연결한 텔레그램 계정으로 인증해 줘.")
        files = {"relay.env": environment(new_token)}
    if not review():
        return False
    publish(data, files, replace=True)
    return True


def test_connection(root, path, cfg):
    # Caller holds the setup lock. Keep management in sync after repairs.
    data = root / "data"
    while True:
        for route in wizard_probe.routes(cfg):
            print(f"연결 테스트 · {route['engine']} / {route['model']}")
        print("위 엔진마다 확인 코드를 한 번씩 요청해. 요금이 발생할 수 있어.")
        print("응답이 맞으면 본인 텔레그램으로 테스트 메시지 한 건을 보내. 1분 안에 수신 확인 버튼을 눌러 줘.")
        if not confirm("실제 연결을 테스트할까?"):
            print("테스트를 건너뛰었어. 나중에 설정 메뉴 6번에서 확인할 수 있어.")
            return cfg
        if wizard_probe.run(root):
            return cfg
        while True:
            print("1. 다시 테스트   2. AI 로그인·모델 변경   3. 같은 봇 다시 연결")
            action = input("번호 선택 · Enter로 테스트 종료 › ").strip().lower()
            if action in ("", "b"):
                print("연결 확인은 끝나지 않았어. 저장한 설정은 유지돼.")
                return cfg
            if action == "1":
                break
            if action not in ("2", "3"):
                continue
            if existing(data) != cfg:
                raise ValueError("설정이 변경됐어. 마법사를 다시 실행해 줘.")
            try:
                if edit(data, path, cfg, {"2": "1", "3": "2"}[action]):
                    cfg = existing(data)
                    print("✓ 변경 사항을 저장했어. 실행 중인 봇에는 재시작 후 반영돼.")
                    break
            except Back:
                continue
            except ValueError as exc:
                print(exc)


def manage(root, path, cfg):
    data = root / "data"
    while True:
        heading("태몽 설정")
        print("  1. AI 추가·변경     2. 같은 봇의 토큰 갱신    3. 실행 방법")
        print("  4. 연결 상태        5. 자동 실행 해제         6. 실제 연결 테스트")
        action = input("번호 선택 · Enter로 종료 › ").strip()
        if not action:
            return
        if action == "3":
            wizard_start.offer(root)
            return
        if action == "4":
            wizard_start.status(root)
            wizard_ai.status(data, path, cfg)
            print("✓ 봇 연결 확인" if wizard_pair.check(read_token(data)) else "봇 연결을 확인하지 못했어.")
        elif action == "5":
            wizard_start.disable(root)
        elif action in ("1", "2", "6"):
            try:
                with exclusive(data):
                    if existing(data) != cfg:
                        raise ValueError("설정이 변경됐어. 마법사를 다시 실행해 줘.")
                    if action == "6":
                        cfg = test_connection(root, path, cfg)
                        continue
                    if not edit(data, path, cfg, action):
                        return
            except Back:
                continue
            print("✓ 변경 사항을 저장했어.")
            wizard_start.offer(root)
            return


def wizard(root=ROOT, path=PATH):
    print(WELCOME, flush=True)
    print("b · 이전 단계    Ctrl+C · 종료")
    data = root / "data"
    private_dir(data)
    cfg = existing(data)
    if cfg is not None:
        return manage(root, path, cfg)
    with exclusive(data):
        if existing(data) is not None:
            raise ValueError("설정이 변경됐어. 마법사를 다시 실행해 줘.")
        private_dir(data / "login")
        private_dir(data / "login" / "A")
        if not first_setup(data, path):
            return
        print("✓ 설정 저장 완료. 다음부터는 python3 setup_wizard/wizard.py start 로 실행할 수 있어.")
        test_connection(root, path, existing(data))
    wizard_start.offer(root)


def main():
    parser = argparse.ArgumentParser(description="태몽 개인용 초기 설정 및 변경")
    parser.add_argument("action", nargs="?", choices=("start","gui"), help="gui로 설정 창 열기, start로 저장된 설정 실행")
    args = parser.parse_args()
    os.umask(0o077)
    warnings.simplefilter("error", getpass.GetPassWarning)
    try:
        if args.action == "start":
            wizard_start.run(ROOT)
        elif args.action == "gui":
            import wizard_gui
            wizard_gui.main()
        elif sys.stdin.isatty():
            wizard()
        else:
            sys.exit("대화형 터미널에서 python3 setup_wizard/wizard.py 를 실행해 줘.")
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        sys.exit("\n입력을 중단했어.")
    except (json.JSONDecodeError, UnicodeError, KeyError, TypeError):
        sys.exit("설정 형식을 확인해 줘. 기존 파일은 삭제하지 않았어.")
    except ValueError as exc:
        sys.exit(str(exc))
    except OSError as exc:
        sys.exit(f"설정 또는 실행 실패 · {exc.strerror}")


if __name__ == "__main__":
    main()
