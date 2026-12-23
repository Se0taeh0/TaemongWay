"""Interactive Telegram pairing for an idle, dedicated relay bot."""
import getpass
import hmac
from http.client import HTTPException, HTTPSConnection
import json
import re
import secrets
import time
import warnings

from wizard_ui import Back

_TOKEN = re.compile(r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]{30,128}")
_LAST_USERNAME = ""


def last_username():
    return _LAST_USERNAME


class _Offline(ValueError):
    pass


def _answer(value):
    reply = value.strip().lower()
    if reply == "b":
        raise Back()
    return reply


def _retry(prompt):
    if _answer(input(prompt + " [Y/n · b 뒤로] › ")) not in ("", "y", "yes", "예", "네"):
        raise ValueError("봇 연결을 취소했어.")


def _request(token, method, **params):
    while True:
        try:
            return _api(token, method, **params)
        except _Offline:
            _retry("텔레그램 연결에 실패했어. 같은 토큰으로 다시 시도할까?")


def check(token):
    """Check getMe once, without prompts or credential output."""
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return False
    try:
        bot = _api(token, "getMe")
    except (ValueError, OSError, HTTPException):
        return False
    return (isinstance(bot, dict) and bot.get("is_bot") is True
            and str(bot.get("id")) == token.partition(":")[0])


class _InvalidToken(ValueError):
    pass


def _api(token, method, **params):
    # Never redirect a URL containing a bot token or expose Telegram's raw errors.
    conn = HTTPSConnection("api.telegram.org", timeout=params.get("timeout", 0) + 8)
    try:
        conn.request("POST", f"/bot{token}/{method}", json.dumps(params).encode(),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status in (401, 404):
            raise _InvalidToken("봇 토큰을 확인해 줘.")
        if response.status == 409:
            raise ValueError("다른 프로그램이 이 봇을 사용 중이야. 전용 봇으로 다시 시도해 줘.")
        if response.status == 429:
            raise ValueError("텔레그램 요청이 너무 많아. 잠시 후 다시 시도해 줘.")
        if response.status != 200:
            raise ValueError("텔레그램 요청이 실패했어. 잠시 후 다시 시도해 줘.")
        try:
            body = json.loads(response.read())
        except ValueError:
            raise ValueError("텔레그램 응답을 확인할 수 없어.") from None
        if not isinstance(body, dict) or body.get("ok") is not True or "result" not in body:
            raise ValueError("텔레그램 응답을 확인할 수 없어.")
        return body["result"]
    except (OSError, HTTPException):
        raise _Offline("텔레그램 연결에 실패했어. 인터넷 연결을 확인해 줘.") from None
    finally:
        conn.close()


def _identify(expected_bot):
    while True:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                token = getpass.getpass("@BotFather 봇 토큰 (입력 숨김) › ").strip()
            except getpass.GetPassWarning:
                raise ValueError("입력을 숨길 수 있는 터미널에서 다시 시도해 줘.") from None
        _answer(token)
        if not _TOKEN.fullmatch(token):
            print("토큰 형식이 맞지 않아. @BotFather에서 받은 전체 값을 입력해 줘.")
            continue
        try:
            bot = _request(token, "getMe")
        except _InvalidToken:
            print("텔레그램이 토큰을 거부했어. 토큰을 다시 확인해 줘.")
            continue
        if (not isinstance(bot, dict) or bot.get("is_bot") is not True
                or not re.fullmatch(r"[a-zA-Z0-9_]{1,64}", str(bot.get("username", "")))):
            raise ValueError("봇 사용자명을 확인할 수 없어.")
        if expected_bot is not None and str(bot.get("id")) != str(expected_bot):
            raise ValueError("기존 봇과 다른 봇이야. 같은 봇의 새 토큰으로 다시 시도해 줘.")
        global _LAST_USERNAME
        _LAST_USERNAME = str(bot["username"])
        print(f"✓ 봇 확인  https://t.me/{bot['username']}")
        webhook = _request(token, "getWebhookInfo")
        if not isinstance(webhook, dict) or webhook.get("url") != "":
            raise ValueError("이미 다른 서비스의 웹훅이 연결된 봇이야. @BotFather에서 새 전용 봇을 만들거나 웹훅을 해제한 뒤 다시 시도해 줘.")
        return token


def _owner(update, code):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    uid = sender.get("id")
    if (chat.get("type") != "private" or type(uid) is not int or uid <= 0
            or uid != chat.get("id") or sender.get("is_bot") is not False
            or message.get("forward_origin") or message.get("via_bot")):
        return None
    text = message.get("text")
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    # Support 1-click Telegram deep link (/start <CODE>) as well as plain code paste.
    m = re.match(r"^/start(?:@[A-Za-z0-9_]+)?\s+(\S+)$", cleaned, re.I)
    candidate = (m.group(1) if m else cleaned).upper()
    if hmac.compare_digest(candidate.encode(), code.encode()):
        return uid
    return None


def pair(expected_bot=None):
    """Return (owner_id, token) only after one successful private pairing."""
    global _LAST_USERNAME
    _LAST_USERNAME = ""
    print("전용 봇이 없다면 https://t.me/BotFather 에서 /newbot 으로 만들고 토큰을 복사해 줘.")
    token = _identify(expected_bot)
    print("인증 중 봇의 대기 메시지를 받아 확인해. 인증 전까지의 메시지는 다른 앱에서 받을 수 없어.")
    if _answer(input("이 봇으로 인증할까? [y/N] › ")) not in ("y", "yes", "네", "예"):
        raise ValueError("봇 연결을 취소했어.")
    while True:
        result = _poll(token, _LAST_USERNAME)
        if result:
            return result
        _retry("인증 시간이 지났어. 새 코드로 다시 시도할까?")


def _poll(token, username=""):
    code = secrets.token_hex(8).upper()
    if username:
        print("아래 링크를 눌러 텔레그램에서 [시작]만 누르면 3분 안에 자동으로 인증돼.")
        print(f"https://t.me/{username}?start={code}")
        print("직접 입력하려면 아래 일회용 코드를 봇에게 1:1로 보내도 돼. (다른 사람과 공유 금지)")
    else:
        print("위 링크에서 시작을 누르고 3분 안에 아래 일회용 코드를 봇에게 1:1로 보내 줘.")
        print("본인 계정으로만 인증하고, 코드는 다른 사람에게 공유하지 마.")
    print(code, flush=True)
    deadline = time.monotonic() + 180
    offset = 0
    while (remaining := int(deadline - time.monotonic())) > 0:
        updates = _request(token, "getUpdates", offset=offset, timeout=min(remaining, 10),
                           allowed_updates=["message"])
        if time.monotonic() >= deadline:
            break
        if not isinstance(updates, list):
            raise ValueError("텔레그램 메시지를 확인할 수 없어.")
        for update in updates:
            if not isinstance(update, dict) or type(update.get("update_id")) is not int:
                raise ValueError("텔레그램 메시지를 확인할 수 없어.")
            offset = update["update_id"] + 1
            owner = _owner(update, code)
            if owner:
                # Acknowledge up to the code only. Later messages remain queued.
                _request(token, "getUpdates", offset=offset, timeout=0, limit=1,
                         allowed_updates=["message"])
                print("✓ 개인 채팅 인증 완료")
                return owner, token
    return None
