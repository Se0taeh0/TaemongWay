"""Owner-managed per-room, per-target permission grants (humans and peer bots).

Replaces the legacy hardcoded guest_chat (LIB) jail with explicit owner grants
that work uniformly in any allowed group or topic.
"""
import json
import re

NONE = 0
CHAT = 1   # Conversation + web search only (isolated, ephemeral)
WORK = 2   # Room workspace file/tool access (no owner HOME or admin)
FULL = 3   # Full tool access in room (still never owner admin commands)

LEVEL_NAMES = {
    NONE: '권한 없음 (무시)',
    CHAT: '대화·검색',
    WORK: '방 폴더 작업',
    FULL: '전체 작업',
}

_TOKEN_TO_LEVEL = {
    'none': NONE, 'off': NONE, 'revoke': NONE, '0': NONE,
    '없음': NONE, '회수': NONE, '취소': NONE, '차단': NONE, '제거': NONE, '해제': NONE,
    'chat': CHAT, 'read': CHAT, 'search': CHAT, '1': CHAT,
    '대화': CHAT, '검색': CHAT, '대화검색': CHAT, '일반': CHAT, '읽기': CHAT, '읽기전용': CHAT,
    'work': WORK, 'dev': WORK, 'develop': WORK, '2': WORK,
    '작업': WORK, '폴더': WORK, '방폴더': WORK, '개발': WORK, '쓰기': WORK, '실행': WORK,
    'full': FULL, 'all': FULL, 'admin': FULL, '3': FULL,
    '전체': FULL, '모든': FULL, '관리자': FULL, '자율': FULL,
}

_GRANT_RE = re.compile(
    r'(대화(?:·?검색)?|검색|일반|읽기(?:전용)?|작업|방?폴더|개발|쓰기|실행|전체|모든|관리자|자율)'
    r'(?:자)?(?:권한)?(?:을|만|으로|로)?'
    r'(줘|주세요|주자|부여|부여해|부여해줘|허용|허용해|허용해줘|추가|추가해줘|변경|바꿔|회수|회수해|회수해줘|취소|취소해|빼|빼줘)'
)
_RESET = {
    '권한회수', '권한회수해', '권한회수해줘', '모든권한회수', '권한취소', '권한취소해',
    '권한없애줘', '권한다빼', '권한제거', '권한해제', '차단해', '무시해',
}
_STATUS = {'권한확인', '권한조회', '권한보여줘', '무슨권한이야', '내권한', '권한'}
_LIST = {'권한목록', '권한리스트', '누구권한있어', '허용목록'}


def describe(level):
    return LEVEL_NAMES.get(int(level or 0), LEVEL_NAMES[NONE])


def parse_level(token):
    if token is None:
        return None
    s = re.sub(r'[\s·]+', '', str(token).strip().lower())
    return _TOKEN_TO_LEVEL.get(s)


def parse(text):
    """Parse owner natural-language or slash grant directives.

    Returns tuple (op, level_or_none, explicit_target_or_none) or None:
      op in ('set', 'show', 'list', 'help')
    """
    raw = (text or '').strip()
    if not raw or '\n' in raw:
        return None
    parts = raw.split()
    head = parts[0].split('@')[0].lower()
    if head == '/grants':
        return ('list', None, None)
    if head == '/grant':
        args = parts[1:]
        if not args:
            return ('help', None, None)
        if len(args) == 1:
            lv = parse_level(args[0])
            if lv is not None:
                return ('set', lv, None)
            if args[0].lower() in ('status', 'show', '확인'):
                return ('show', None, None)
            if args[0].lower() in ('list', '목록'):
                return ('list', None, None)
            return ('help', None, None)
        if len(args) == 2:
            if re.fullmatch(r'[0-9]{1,20}', args[0]):
                lv = parse_level(args[1])
                if lv is not None:
                    return ('set', lv, int(args[0]))
            if re.fullmatch(r'[0-9]{1,20}', args[1]):
                lv = parse_level(args[0])
                if lv is not None:
                    return ('set', lv, int(args[1]))
        return ('help', None, None)

    if '?' in raw or '？' in raw:
        return None
    s = re.sub(r'^(?:태몽(?:아|이)?[ ,!]*)?', '', raw)
    s = re.sub(r' +', '', s).rstrip('.!')
    s = (s.replace('권한을', '권한').replace('부여해라', '부여해')
          .replace('회수해라', '회수해').replace('권한주라', '권한줘'))
    s = re.sub(
        r'^(?:이방에서만|이방에서|이방|이주제방에서)?(?:이사람|얘|이친구|이분|이손님|이사용자|이봇|저봇)?(?:한테|에게|은|는)?',
        '', s
    )
    if s in _LIST:
        return ('list', None, None)
    if s in {'권한줘', '권한부여해', '권한부여', '권한부여해줘'}:
        return ('help', None, None)
    if s in _RESET:
        return ('set', NONE, None)
    if s in _STATUS:
        return ('show', None, None)
    m = _GRANT_RE.fullmatch(s)
    if not m:
        return None
    action = m[2]
    if action.startswith(('회수', '취소', '빼')):
        return ('set', NONE, None)
    lv = parse_level(m[1])
    if lv is None:
        return None
    return ('set', lv, None)


def _store_key(room):
    return 'room-grants:' + str(room)


def _load_map(r, room):
    raw = r.kv_get(_store_key(room))
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def _save_map(r, room, mapping):
    r.kv_set(_store_key(room), json.dumps(mapping, ensure_ascii=False))


def _peer_default(r, room, uid):
    pr = (getattr(r, 'CONF', None) or {}).get('peer_rooms') or {}
    chat = str(room).split(':', 1)[0]
    uid_s = str(uid)
    for k in (str(room), chat):
        peers = pr.get(k)
        if isinstance(peers, dict) and uid_s in peers:
            return peers[uid_s]
    return None


def group_work(r, room):
    chat = str(room).partition(':')[0]
    if not re.fullmatch(r'-[0-9]+', chat):
        return False
    if (getattr(r, 'CONF', None) or {}).get('shared_room_default_work') is True:
        return True
    return r.kv_get('group-work:' + chat) == '1'


def get_level(r, room, uid, *, is_bot=False):
    """Return permission level (0..3) for uid in room."""
    if uid is None:
        return NONE
    uid_s = str(uid)
    if not is_bot and uid_s == str(getattr(r, 'OWNER', '')):
        return FULL
    chat = str(room).split(':', 1)[0]
    for candidate in (str(room), f'{chat}:0') if not str(room).endswith(':0') else (str(room),):
        entry = _load_map(r, candidate).get(uid_s)
        if isinstance(entry, dict) and isinstance(entry.get('level'), int):
            return max(NONE, min(FULL, entry['level']))
        if isinstance(entry, int):
            return max(NONE, min(FULL, entry))
    if group_work(r, room):
        return WORK
    if is_bot and _peer_default(r, room, uid_s):
        return CHAT
    if not is_bot and (getattr(r, 'CONF', None) or {}).get('default_human_chat') is True:
        return CHAT
    return NONE


def set_level(r, room, uid, level, *, label='', is_bot=False):
    """Persist permission level for uid in room."""
    lv = max(NONE, min(FULL, int(level)))
    uid_s = str(uid)
    mapping = _load_map(r, room)
    has_default = bool(group_work(r, room) or (is_bot and _peer_default(r, room, uid_s))
                       or (not is_bot and (getattr(r, 'CONF', None) or {}).get('default_human_chat') is True))
    if lv == NONE and not has_default:
        mapping.pop(uid_s, None)
    else:
        prev = mapping.get(uid_s) if isinstance(mapping.get(uid_s), dict) else {}
        mapping[uid_s] = {
            'level': lv,
            'label': label or prev.get('label') or uid_s,
            'is_bot': bool(is_bot or prev.get('is_bot')),
        }
    _save_map(r, room, mapping)
    if get_level(r, room, uid, is_bot=is_bot) != lv:
        raise RuntimeError('grant persistence failed')
    return lv


def list_grants(r, room):
    chat = str(room).split(':', 1)[0]
    merged = {}
    shared = group_work(r, room)
    pr = {} if shared else (getattr(r, 'CONF', None) or {}).get('peer_rooms') or {}
    for k in (chat, str(room)):
        peers = pr.get(k)
        if isinstance(peers, dict):
            for pid, pname in peers.items():
                merged[str(pid)] = {'level': CHAT, 'label': f'@{pname}', 'is_bot': True, 'source': '기본 설정'}
    for candidate in ([f'{chat}:0', str(room)] if not str(room).endswith(':0') else [str(room)]):
        for uid_s, entry in _load_map(r, candidate).items():
            if isinstance(entry, dict):
                lv = int(entry.get('level', 0))
                if lv == NONE and not shared:
                    merged.pop(uid_s, None)
                else:
                    merged[uid_s] = {
                        'level': lv,
                        'label': entry.get('label') or uid_s,
                        'is_bot': bool(entry.get('is_bot')),
                        'source': '방 전체' if candidate.endswith(':0') and not str(room).endswith(':0') else '이 방',
                    }
    if not merged and not shared:
        return '이 방에 부여된 권한이 없어.\n대상 메시지에 답장으로 "대화/작업/전체 권한 줘" 또는 `/grant 대화`를 써줘.'
    lines = ['🔐 이 방 권한 목록']
    if shared:
        lines.append('기본 권한 · 모든 참여자와 봇 · ' + describe(WORK))
    for uid_s, info in sorted(merged.items(), key=lambda kv: (-kv[1]['level'], kv[0])):
        kind = '🤖' if info['is_bot'] else '👤'
        lines.append(f"- {kind} {info['label']} ({uid_s}): {describe(info['level'])} [{info['source']}]")
    return '\n'.join(lines)


def _target_label(user):
    if not isinstance(user, dict):
        return ''
    if user.get('username'):
        return '@' + str(user['username'])
    name = ' '.join(x for x in (user.get('first_name'), user.get('last_name')) if x).strip()
    return name or str(user.get('id') or '')


def handle(r, msg, room):
    """Handle owner permission management messages in any allowed room.

    Returns a response string if this message was a grant/revoke/status command,
    or None to let normal message processing continue.
    """
    sender = msg.get('from') or {}
    uid = sender.get('id')
    if (type(uid) != int or uid <= 0 or sender.get('is_bot')
            or any(k in msg for k in ('sender_chat', 'forward_origin', 'forward_date',
                                      'via_bot', '_edited', 'edit_date', 'forward_from',
                                      'external_reply', 'quote'))):
        return None
    text = (msg.get('text') or '').strip()
    if not text:
        return None
    if getattr(r, 'BOT', None):
        text = re.sub(r'^@' + re.escape(r.BOT) + r'\s+', '', text, flags=re.I)
    request = parse(text)
    if not request:
        return None
    op, level, explicit_uid = request
    owner = str(uid) == str(r.OWNER)
    if not owner:
        if op == 'show':
            return '내 이 방 권한 · ' + describe(get_level(r, room, uid, is_bot=False))
        return '권한 변경은 소유자만 가능해.'
    if op == 'list':
        return list_grants(r, room)
    if op == 'help':
        return ('권한 사용법 (대상 메시지에 답장 또는 ID 지정):\n'
                '- `/grant 대화` (대화·웹검색만)\n'
                '- `/grant 작업` (이 방 작업 폴더 내 파일·도구)\n'
                '- `/grant 전체` (이 방 전체 도구, 관리자 명령 제외)\n'
                '- `/grant 회수` (권한 제거·무시)\n'
                '- `/grants` (현재 방 권한 목록)')
    target_id = explicit_uid
    target_is_bot = False
    target_lbl = ''
    if target_id is None:
        q = msg.get('reply_to_message') or {}
        user = q.get('from') or {}
        cand = user.get('id')
        same_chat = (q.get('chat') or {}).get('id', msg['chat']['id']) == msg['chat']['id']
        same_topic = q.get('message_thread_id', msg.get('message_thread_id')) == msg.get('message_thread_id')
        if (type(cand) != int or cand <= 0 or str(cand) == str(r.OWNER)
                or q.get('sender_chat') or q.get('forward_origin') or q.get('forward_date')
                or not same_chat or not same_topic):
            return '이 방에서 권한을 줄 사람이나 봇의 원본 메시지에 답장하거나 `/grant <ID> <대화|작업|전체|회수>`로 지정해줘.'
        target_id = cand
        target_is_bot = bool(user.get('is_bot'))
        target_lbl = _target_label(user)
    else:
        if str(target_id) == str(r.OWNER):
            return '소유자는 항상 전체 권한이야.'
        pr_name = _peer_default(r, room, target_id)
        if pr_name:
            target_is_bot = True
            target_lbl = '@' + str(pr_name)
    if op == 'show':
        cur = get_level(r, room, target_id, is_bot=target_is_bot)
        who = target_lbl or str(target_id)
        return f'{who}의 이 방 권한 · {describe(cur)}'
    set_level(r, room, target_id, level, label=target_lbl, is_bot=target_is_bot)
    who = target_lbl or str(target_id)
    return f'✅ {who}의 이 방 권한 · {describe(level)}'
