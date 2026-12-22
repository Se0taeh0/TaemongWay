"""Pure Telegram formatting, chunking, and Korean/English tokenization helpers."""
import html
import re


def md_to_html(t):
    """Claude/GPT 마크다운을 텔레그램 HTML로 변환."""
    parts = re.split(r'(```[\s\S]*?```)', t)
    out = []
    for p in parts:
        if p.startswith('```') and p.endswith('```'):
            body = re.sub(r'^```[^\n]*\n?', '', p)[:-3]
            out.append(f'<pre>{html.escape(body)}</pre>')
            continue
        for seg in re.split(r'(`[^`\n]+`)', p):
            if seg.startswith('`') and seg.endswith('`') and len(seg) >= 2:
                out.append(f'<code>{html.escape(seg[1:-1])}</code>')
                continue
            s = html.escape(seg)
            s = re.sub(r'\[([^\]]+)\]\(file://[^)\s]+\)', r'<code>\1</code>', s)
            s = re.sub(r'\[([^\]]+)\]\((https?://[^)\s]+)\)', r'<a href="\2">\1</a>', s)
            s = re.sub(r'(?m)^#{1,6}\s+(.+)$', lambda m: '<b>' + re.sub(r'\*\*(.+?)\*\*', r'\1', m.group(1)) + '</b>', s)
            s = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s)
            s = re.sub(r'(?<![*\w])\*([^*\n]+?)\*(?![*\w])', r'<i>\1</i>', s)
            s = re.sub(r'~~(.+?)~~', r'<s>\1</s>', s)
            out.append(s)
    return ''.join(out)


def chunks(t, n=3800):
    while t:
        if len(t) <= n and len(md_to_html(t)) <= 3950:
            yield t
            return
        lim = min(n - 6, len(t))
        while lim > 200:
            cut = t.rfind('\n', 0, lim)
            cut = cut if cut > lim // 2 else lim
            part = t[:cut]
            if len(md_to_html(part)) <= 3950:
                break
            lim = max(200, int(lim * 0.75))
        else:
            cut = min(lim, len(t))
            part = t[:cut]
        rest = t[cut:].lstrip('\n')
        fence = None
        for ln in part.splitlines():
            m = re.match(r'^```([^\s`]*)', ln.strip())
            if m:
                fence = None if fence is not None else (m.group(1) or '')
        if fence is not None:
            part += '\n```'
            rest = f'```{fence}\n' + rest
        yield part
        t = rest


_KO_STOP = {
    '에서', '으로', '하다', '하는', '있는', '없는', '이다', '입니다', '합니다', '그것', '이것', '그리고', '하지만', '때문에', '에게', '까지', '부터',
    '해서', '해줘', '해요', '했어', '하고', '하면', '하지', '할게', '알려', '려줘', '줘요', '확인', '다시', '그냥', '지금', '오늘', '이번', '하나',
    '정도', '같이', '부분', '내용', '경우', '때는', '대한', '위해', '통해', '에는', '에도', '이나',
}


def _ko_bigrams(text):
    for w in re.findall(r'[가-힣]{2,}', text):
        for i in range(len(w) - 1):
            yield w[i:i + 2]


def _bigrams(text):
    return set(_ko_bigrams(text)) - _KO_STOP


def terms(text):
    cf = text.casefold()
    base = set(re.findall(r'[^\W_]{2,}', cf)) - {'skill', 'the', 'and', '해주세요'}
    return base | _bigrams(cf)


def fts_text(text, cap=8000):
    cf = (text or '').casefold()
    words = re.findall(r'[^\W_]{2,}', cf)
    return ' '.join(dict.fromkeys([*words, *_ko_bigrams(cf)]))[:cap]


def compact_tool_output(text, cap=1800):
    if len(text) <= cap:
        return text
    head = int(cap * 0.6)
    tail = max(100, cap - head - 40)
    omitted = len(text) - head - tail
    return text[:head] + f'\n...[중략 {omitted}자]...\n' + text[-tail:]
