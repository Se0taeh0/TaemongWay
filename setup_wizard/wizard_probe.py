"""Optional, user-confirmed check of each selected engine and a private Telegram round trip."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time


class _PendingUpdates(Exception):
    """Cannot reach the confirmation without consuming unrelated updates."""


def routes(cfg):
    """Default first, then the first configured model for each other engine."""
    seen = set()
    for route in [cfg["default"], *cfg.get("choices", [])]:
        if route["engine"] not in seen:
            seen.add(route["engine"])
            yield dict(route, ephemeral=True, _fast_chat=True)


def _receive(api, token, owner, mid, marker):
    # The setup wizard holds poll.lock. Never advance over unrelated updates.
    deadline = time.monotonic() + 60
    allowed = ["message", "edited_message", "callback_query"]
    while (remaining := int(deadline - time.monotonic())) > 0:
        batch = api(token, "getUpdates", timeout=min(remaining, 8), allowed_updates=allowed)
        if not isinstance(batch, list):
            raise ValueError("Invalid update batch")
        for index, update in enumerate(batch):
            if not isinstance(update, dict):
                continue
            query = update.get("callback_query") or {}
            msg = query.get("message") or {}
            if (query.get("data") == marker and query.get("from", {}).get("id") == owner
                    and query.get("from", {}).get("is_bot") is not True
                    and msg.get("chat", {}).get("id") == owner
                    and msg.get("chat", {}).get("type") == "private"
                    and msg.get("message_id") == mid):
                if api(token, "answerCallbackQuery", callback_query_id=query["id"], text="확인했어!") is not True:
                    raise ValueError("Callback acknowledgement failed")
                if index == 0:
                    api(token, "getUpdates", offset=update["update_id"] + 1, timeout=0,
                        limit=1, allowed_updates=allowed)
                return True
        if len(batch) >= 100:
            raise _PendingUpdates
        if batch:
            time.sleep(1)
    return False


def probe(relay, api, token):
    owner = int(relay.OWNER)
    failure = 0
    for route in routes(relay.CONF):
        challenge = secrets.token_hex(5)
        try:
            answer = relay.engine_fn(route["engine"])(
                f"{owner}:0", f"Reply with only {challenge}", route, "Do not use tools.")
            if answer.strip().lower() != challenge:
                failure = failure or 2
        except Exception:
            failure = 1
    if failure:
        return failure
    marker = "probe_" + secrets.token_hex(16)
    try:
        result = api(token, "sendMessage", chat_id=owner,
                     text="태몽 연결 테스트 · 1분 안에 아래 버튼을 눌러 줘.",
                     reply_markup={"inline_keyboard": [[{"text": "수신 확인", "callback_data": marker}]]})
        mid = result["message_id"]
        if result["chat"]["id"] != owner or mid <= 0:
            return 3
    except Exception:
        return 3
    try:
        return 0 if _receive(api, token, owner, mid, marker) else 4
    except _PendingUpdates:
        return 5
    except Exception:
        return 6


def run(root):
    env = dict(os.environ, RELAY_ACCOUNT_LABEL="A", RELAY_DATA="data")
    env.pop("TELEGRAM_BOT_TOKEN", None)
    python = root / ".venv/bin/python3"
    if not os.access(python, os.X_OK):
        python = Path(sys.executable)
    try:
        result = subprocess.run([str(python), "-I", "-B", str(root / "setup_wizard/wizard_probe.py")],
                                cwd=root, input=b"confirmed\n", stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, timeout=360)
    except OSError:
        print("테스트 프로그램을 시작하지 못했어. Python 실행 경로와 권한을 확인해 줘.")
        return False
    except subprocess.TimeoutExpired:
        print("6분 안에 응답을 확인하지 못했어. 재시도 전 텔레그램을 확인해 줘.")
        return False
    print({0: "✓ 엔진별 AI 응답과 텔레그램 개인 채팅 버튼 응답을 확인했어.",
           2: "AI가 확인 코드와 다르게 답했어. 텔레그램에는 전송하지 않았어.",
           4: "메시지를 보냈지만 1분 안에 수신 확인을 받지 못했어. 다시 테스트하면 새 메시지의 버튼을 눌러 줘.",
           5: "대기 중인 메시지가 많아 수신 확인을 멈췄어. 봇에서 대기 메시지를 처리한 뒤 다시 테스트해 줘.",
           6: "메시지는 보냈지만 버튼 응답을 확인하지 못했어. 인터넷 연결과 같은 봇을 쓰는 다른 프로그램을 확인해 줘.",
           3: "AI 응답은 확인했지만 전송 여부는 불확실해. 봇의 개인 채팅을 확인해 줘."
           }.get(result.returncode, "AI 응답 확인 실패. 로그인 상태와 모델 이름을 확인해 줘."))
    return result.returncode == 0


if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parents[1] / d) for d in ('setup_wizard', 'core', '.')]
    if sys.stdin.isatty() or sys.stdin.buffer.readline(16) != b"confirmed\n":
        sys.exit("python3 setup_wizard/wizard.py 에서 테스트를 선택해 줘.")
    import relay
    import wizard_pair
    from wizard import read_token
    sys.exit(probe(relay, wizard_pair._api, read_token(relay.DATA)))
