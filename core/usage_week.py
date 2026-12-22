"""Seven KST days of foreground Telegram usage. Persist aggregates only."""
from contextlib import contextmanager
from datetime import date, timedelta
import json


def init(db):
    db.execute('''CREATE TABLE IF NOT EXISTS usage_week(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), start TEXT, stop TEXT,
        baseline TEXT, report TEXT)''')
    db.execute('''CREATE TABLE IF NOT EXISTS usage_week_day(
        day TEXT PRIMARY KEY, requests INTEGER, tokens INTEGER, reads INTEGER,
        missing INTEGER, unknown_cache INTEGER)''')


def baseline(db, start):
    """Read only aggregate metadata. Never export message/session identifiers.

    Hermes keeps foreground totals per session, not per API call. Split totals
    over KST dates by assistant timestamps, preserving totals for full sessions.
    Count distinct inbound Telegram messages (exclude observations, summaries,
    synthetic rows and repeated history). No subagents or automatic tasks.
    """
    stop = start + timedelta(days=7)
    days = {str(start+timedelta(days=i)): [0, 0., 0.] for i in range(7)}
    # Date filtering is in SQL. Rows crossing an edge need the full denominator.
    sql = """
    WITH usage AS (
      SELECT u.session_id AS sid,
        date(min(u.first_seen),'unixepoch','+9 hours') AS first_day,
        date(max(u.last_seen),'unixepoch','+9 hours') AS last_day,
        sum(u.input_tokens+u.output_tokens+coalesce(u.cache_read_tokens,0)
            +coalesce(u.cache_write_tokens,0)) AS tokens,
        sum(coalesce(u.cache_read_tokens,0)) AS reads
      FROM session_model_usage u JOIN sessions s ON u.session_id=s.id
      WHERE s.source='telegram' AND u.task='' AND u.api_call_count>0
      GROUP BY u.session_id HAVING first_day < :stop AND last_day >= :start
    ), daily AS (
      SELECT sid,date(m.timestamp,'unixepoch','+9 hours') AS day,
        count(DISTINCT CASE WHEN m.role='assistant' THEN m.timestamp END) AS n
      FROM usage JOIN messages m ON sid=m.session_id
      WHERE m.role='assistant' AND day BETWEEN first_day AND last_day GROUP BY sid,day
    ), weighted AS (
      SELECT sid,day,n * 1.0/sum(n) OVER (PARTITION BY sid) AS weight FROM daily
    ), parts AS (
      SELECT coalesce(w.day,u.last_day) AS day, u.sid, u.tokens*coalesce(w.weight,1) AS tokens,
        u.reads*coalesce(w.weight,1) AS reads,
        u.first_day >= :start AND u.last_day < :stop AS whole
      FROM usage u LEFT JOIN weighted w USING(sid)
    ), requests AS (
      SELECT date(m.timestamp,'unixepoch','+9 hours') AS day,
        count(DISTINCT m.platform_message_id) AS n,
        count(DISTINCT CASE WHEN first_day>=:start AND last_day<:stop
                            THEN m.platform_message_id END) AS whole_n
      FROM usage u JOIN messages m ON m.session_id=u.sid
      WHERE m.role='user' AND coalesce(m.observed,0)=0 AND coalesce(m._compressed_summary,0)=0
        AND day>=:start AND day<:stop GROUP BY day
    ), totals AS (
      SELECT day,sum(tokens) AS tokens,sum(reads) AS reads,sum(whole*tokens) AS whole_tokens
      FROM parts WHERE day>=:start AND day<:stop GROUP BY day
    )
    SELECT day,coalesce(n,0),coalesce(tokens,0),coalesce(reads,0),
           coalesce(whole_n,0),coalesce(whole_tokens,0)
    FROM (SELECT day FROM totals UNION SELECT day FROM requests)
    LEFT JOIN totals USING(day) LEFT JOIN requests USING(day) ORDER BY day
    """
    whole_n, whole_tokens = 0, 0.
    for day, n, total, reads, wn, wt in db.execute(sql, dict(start=str(start), stop=str(stop))):
        days[day] = [n, total, reads]
        whole_n += wn
        whole_tokens += wt
    if not all(sum(row[i] for row in days.values()) > 0 for i in (0, 1)):
        raise ValueError('missing Hermes baseline')
    return dict(days=days, whole=[whole_n, round(whole_tokens)])


def configure(db, start, ref):
    init(db)
    db.execute('INSERT INTO usage_week VALUES(1,?,?,?,NULL) ON CONFLICT(singleton) DO NOTHING',
               (str(start), str(start+timedelta(days=7)), json.dumps(ref)))


class Sample:
    """A foreground request can include several engine rounds and one final reply."""
    def __init__(self):
        self.tokens = self.reads = self.calls = self.unknown = self.missing = 0

    @contextmanager
    def round(self, meter):
        before = self.calls
        meter.week_sample = self
        try:
            yield
        finally:
            meter.week_sample = None
            if before == self.calls:
                self.missing += 1

    def add(self, incoming, outgoing, usage):
        if not incoming and not outgoing:
            return
        self.calls += 1
        self.tokens += incoming + outgoing
        read = usage.get('cache_read_input_tokens', usage.get('cached_input_tokens'))
        if type(read) is int and 0 <= read <= incoming:
            self.reads += read
        else:
            self.unknown += 1

    def save(self, db, today):
        if not self.calls and not self.missing:
            return
        db.execute('''INSERT INTO usage_week_day
            SELECT ?,?,?,?,?,? FROM usage_week WHERE start<=? AND stop>? AND report IS NULL
            ON CONFLICT(day) DO UPDATE SET requests=requests+excluded.requests,
              tokens=tokens+excluded.tokens, reads=reads+excluded.reads,
              missing=missing+excluded.missing, unknown_cache=unknown_cache+excluded.unknown_cache''',
            (today, int(self.calls>0), self.tokens, self.reads, self.missing, self.unknown, today, today))


def _metric(label, old, new):
    change = ''
    if old:
        diff = (new/old-1)*100
        change = f' ({abs(diff):.1f}% {"감소" if diff<0 else "증가"})' if abs(diff)>=.05 else ' (변화 없음)'
    return f'{label} {old:,.0f} → {new:,.0f}{change}'


def render(db, today, *, finalize=False):
    plan = db.execute('SELECT start,stop,baseline,report FROM usage_week').fetchone()
    if not plan:
        return ''
    start, stop, raw, done = plan
    if done:
        return done
    base = json.loads(raw)
    days = base['days']
    end = date.fromisoformat(stop)-timedelta(days=1)
    heading = f'📈 요청당 토큰 비교 · {start}~{end:%m-%d} KST'
    bn, bt, br = map(sum, zip(*days.values()))
    reference = f'헤르메스 {min(days)[5:]}~{max(days)[5:]} · 요청당 약 {bt/bn:,.0f} 토큰'
    if today < start:
        return heading+'\n'+reference+'\n측정 예정 · '+stop+' 집계'
    n, tokens, reads, missing, unknown = db.execute('''
        SELECT coalesce(sum(requests),0),coalesce(sum(tokens),0),coalesce(sum(reads),0),
               coalesce(sum(missing),0),coalesce(sum(unknown_cache),0)
        FROM usage_week_day WHERE day>=? AND day<?''', (start,stop)).fetchone()
    if today < stop:
        return (heading+'\n'+reference+f'\n측정 중 · {n:,}건 · '+(f'요청당 {tokens/n:,.0f} 토큰' if n else '집계 전')
                +f'\n{stop} 비교 예정')
    lines = [heading, f'이전 {min(days)}~{max(days)[5:]} 추정 {bn:,}건 → TaemongWay 실측 {n:,}건']
    if n:
        lines.extend([_metric('요청당',bt/bn,tokens/n), _metric('일평균',bt/7,tokens/7)])
        expected = bt / bn * n
        lines.append(f'동일 요청 수 기준 · 이전 추정 {expected:,.0f} → TaemongWay {tokens:,} 토큰')
        if missing:
            lines.append('미보고 호출이 있어 총 절감량은 확정할 수 없어.')
        else:
            delta = expected - tokens
            lines.append(f'추정 절감량 {delta:,.0f} 토큰' if delta >= 0 else f'추정 추가 사용량 {-delta:,.0f} 토큰')
        if not unknown:
            lines.append(_metric('캐시 읽기 제외 요청당',(bt-br)/bn,(tokens-reads)/n))
        else:
            lines.append(f'캐시 읽기 제외 요청당 {(bt-br)/bn:,.0f} → 최대 {(tokens-reads)/n:,.0f} (캐시 정보 누락 {unknown:,}회)')
        wn, wt = base['whole']
        if wn:
            lines.append(f'참고 · 기간 안에 끝난 헤르메스 세션만 계산하면 요청당 {wt/wn:,.0f} ({wn:,}건)')
        lines.append('기간 경계의 사용량은 응답 수로 배분한 추정치야. 작업 구성에 따라 달라져.')
    else:
        lines.append('측정된 요청이 없어 비교할 수 없어.')
    if missing:
        lines.append(f'사용량 미보고 모델 호출 {missing:,}회 제외')
    result = '\n'.join(lines)
    if finalize:
        db.execute('UPDATE usage_week SET report=? WHERE report IS NULL',(result,))
    return result
