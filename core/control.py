"""Owner control lane. All journal calls serialized by relay._db_lock; no message bodies."""
import os, re, threading, subprocess, time, signal, json, uuid, selectors, codecs
from collections import Counter
import edits

STEER_ACK='📝 추가 지시를 접수했어요. 현재 작업이 끝나면 바로 이어서 반영할게요. (바로 멈추려면 /stop)'
LIVE_STEER_ACK='↪️ 현재 실행 방향에 바로 반영했어요.'
FAST={'/stop','/cancel','/steer','/status','/jobs','/bg'}
INSTANT_CMDS={'/model','/reasoning','/usage','/help','/grants','/share'}
_STATUS_CHECK_RE=re.compile(
    r'^(?:지금\s*)?(?:아직\s*)?(?:'
    r'하고\s*있(?:니|어|냐|나|나요|어요|습니까|는\s*거야|는\s*거니|는\s*중)'
    r'|뭐\s*(?:해|하니|하고\s*있|하는\s*거|함)'
    r'|진행\s*(?:중|되고\s*있|상황|어때)'
    r'|살아\s*있(?:니|어|냐|나|나요|어요)'
    r'|멈췄(?:니|어|냐|나|나요|어요|는\s*거)'
    r'|얼마나\s*(?:남았|걸려|걸리|됐)'
    r'|언제\s*(?:끝나|돼|되|나와|나오)'
    r'|어디까지\s*(?:했|됐|갔|진행)'
    r'|다\s*(?:됐|했|끝났)'
    r'|끝났(?:니|어|냐|나|나요|어요)'
    r'|계속\s*(?:돌고|하고|진행)'
    r'|돌아가고\s*있(?:니|어|냐|나)'
    r'|왜\s*(?:안\s*(?:와|오|나와|돼)|멈췄|이래|이러)'
    r'|상태(?:\s*어때)?|상황(?:\s*어때)?'
    r'|status|progress|ping|still\s+working\??'
    r')[가-힣a-zA-Z0-9\s?!.~…]*$',
    re.I,
)


def _is_status_check(text):
    s=(text or '').strip()
    return bool(s and len(s)<=40 and _STATUS_CHECK_RE.fullmatch(s))


def _fmt_elapsed(seconds):
    sec=max(0,int(seconds))
    m,s=divmod(sec,60)
    return f'{m}분 {s}초' if m else f'{s}초'
MODES={'대화':'chat','조사':'research','설계':'design','개발':'develop','검증':'verify','자율':'auto','자율실행':'auto'}
TOOLS={'chat':set(),'research':{'inspect'},'design':set(),'develop':{'inspect','write','check'},'verify':{'inspect','check'},'auto':{'inspect','write','check'}}
LIVE=('queued','running','approval','approved','executing','stopping','delivery')
LABEL=dict(queued='대기',running='실행',approval='승인대기',approved='승인됨',executing='실행중',stopping='중단요청',delivery='전송중',unknown='불명·복구필요',success='성공',failed='실패',cancelled='취소')
active={}
active_mids={}
local=threading.local()
managed=False

def init(relay):
    global r,db,lock
    r=relay;db=r.DB;lock=r._db_lock
    db.executescript('''
    create table if not exists tasks(room text,n integer,uid integer unique,state text,mode text,primary key(room,n));
    create table if not exists journal(room text,n integer,event text,at real);
    create index if not exists jroom on journal(room,n);
    create table if not exists controls(uid integer primary key,target integer);
    create table if not exists changes(room text,n integer,name text,before blob,after text,summary text,stage text,primary key(room,n));
    create table if not exists change_log(room text,n integer,seq integer,name text,before blob,after text,summary text,stage text,primary key(room,n,seq));
    ''')

def is_forwarded(msg):
    return bool(msg and any(msg.get(k) for k in ('forward_origin','forward_date','forward_from','forward_from_chat','forward_sender_name')))

def parse(msg):
    text=(msg.get('text') or msg.get('caption') or '').strip().split(None,1)
    return (text[0].split('@')[0] if text else '',text[1] if len(text)>1 else '')

def owner(msg):
    who=msg.get('from') or {}
    if str(who.get('id'))!=r.OWNER or who.get('is_bot') or msg.get('sender_chat') or not r.allowed(msg):return None
    chat=msg['chat']['id'];tid=(msg.get('message_thread_id') or 0) if msg.get('is_topic_message') else 0
    if type(chat)!=int or type(tid)!=int or tid<0:return None
    return f'{chat}:{tid}'

def event(key,state):
    db.execute('update tasks set state=? where room=? and n=?',(state,*key))
    db.execute('insert into journal values(?,?,?,?)',(*key,state,time.time()))

def register(room,uid):
    key=(r.scope(room),)
    n=db.execute('select coalesce(max(n),0)+1 from tasks where room=?',key).fetchone()[0]
    db.execute('insert into tasks values(?,?,?,"queued",null)',(*key,n,uid))
    event((*key,n),'queued');return (*key,n)

def target(room,op,arg):
    part=arg.split(None,1)
    if part and re.fullmatch('#?[0-9]{1,12}',part[0]):return int(part[0].lstrip('#'))
    if arg and op!='/steer':return 0
    rows=db.execute("select n,state from tasks where room=? and state in ('queued','running','approval','approved','executing','delivery','stopping') order by state='queued',n limit 2",(r.scope(room),)).fetchall()
    return rows[0][0] if rows and not (len(rows)>1 and rows[0][1]=='queued') else 0

def intake(u):
    is_edit=bool(u.get('edited_message') and not u.get('message'))
    msg=u.get('message') or u.get('edited_message') or {};uid=u['update_id']
    if not msg.get('chat') or not (room:=owner(msg)):return
    if is_forwarded(msg):
        register(room,uid)
        return
    op,arg=parse(msg)
    mid=msg.get('message_id')
    if is_edit and op not in FAST and mid is not None:
        sc=r.scope(room)
        # 1. If the original message is still queued, update its payload in place (no duplicate run).
        qrows=db.execute("select i.id,i.payload from inbound i join tasks t on t.uid=i.id where i.cb=0 and i.state='queued' and i.id!=? and t.room=? and t.state='queued' order by i.id desc",(uid,sc))
        for qid,qpay in qrows:
            if not qpay:continue
            try:qu=json.loads(qpay)
            except Exception:continue
            qmsg=qu.get('message') or qu.get('edited_message') or {}
            if qmsg.get('message_id')==mid and owner(qmsg)==room:
                qu['message']=msg
                qu.pop('edited_message',None)
                db.execute("update inbound set payload=? where id=?",(json.dumps(qu),qid))
                db.execute("update inbound set state='done',payload=null,finished=? where id=?",(time.time(),uid))
                return
        # 2. If the original message is currently running a text model turn, steer it live via fast lane.
        akey=active_mids.get((sc,mid))
        ajob=active.get(akey) if akey else None
        new_txt=(msg.get('text') or msg.get('caption') or '').strip()
        if (ajob and ajob.model and new_txt and not new_txt.startswith('/')
                and len(new_txt)<=2000 and r.redact_chat(new_txt)==new_txt):
            db.execute('update inbound set cb=2 where id=?',(uid,))
            db.execute('insert or replace into controls values(?,?)',(uid,akey[1]))
            return
    elif not is_edit and op not in FAST:
        sc=r.scope(room)
        new_txt=(msg.get('text') or msg.get('caption') or '').strip()
        has_media=any(msg.get(k) for k in ('photo','document','audio','voice','video'))
        if (new_txt and not new_txt.startswith('/') and not has_media
                and len(new_txt)<=2000 and r.redact_chat(new_txt)==new_txt):
            running=[k for k,j in list(active.items()) if k[0]==sc and j.model and not j.stop.is_set()]
            if running:
                target_n=max(k[1] for k in running)
                db.execute('update inbound set cb=2 where id=?',(uid,))
                db.execute('insert or replace into controls values(?,?)',(uid,target_n))
                return
    if op in FAST:
        db.execute('update inbound set cb=2 where id=?',(uid,))
        n=target(room,op,arg)
        if n and not db.execute('select 1 from tasks where room=? and n=?',(r.scope(room),n)).fetchone():n=0
        db.execute('insert or replace into controls values(?,?)',(uid,n))
        # Commit cancellation with the offset, before either consumer can run.
        if n and op in ('/stop','/cancel'):
            key=(r.scope(room),n)
            row=db.execute("select uid from tasks where room=? and n=? and state='queued'",key).fetchone()
            if row:
                event(key,'cancelled')
                db.execute("update inbound set state='done',payload=null,finished=? where id=?",(time.time(),row[0]))
    elif op in INSTANT_CMDS and not any(msg.get(k) for k in ('photo','document','audio','voice','video')):
        # Lightweight read-only/picker commands bypass busy chat workers on the cb=2 fast lane.
        db.execute('update inbound set cb=2 where id=?',(uid,))
    else:register(room,uid)

def recover():
    interrupted=[]
    for room,n,state,uid in db.execute("select room,n,state,uid from tasks where state not in ('success','failed','unknown','cancelled')").fetchall():
        if state=='queued' and db.execute("select 1 from inbound where id=? and state='queued'",(uid,)).fetchone():continue
        end='cancelled' if state in ('queued','approval','approved') else 'unknown'
        event((room,n),end)
        db.execute('update inbound set state=?,payload=null where id=?',('unknown' if end=='unknown' else 'done',uid))
        if db.execute("select 1 from reply_queue where uid=? and state='retry'",(uid,)).fetchone():
            continue
        if end=='unknown' and not room.endswith(':shared'):
            base_room=room.rsplit(':owner-',1)[0]
            interrupted.append({'room':base_room,'n':n,'ts':time.time()})
    if interrupted:
        try:
            row=db.execute("select v from kv where k='interrupted_notify'").fetchone()
            prev=json.loads(row[0]) if row and row[0] else []
            if not isinstance(prev,list):prev=[]
        except Exception:prev=[]
        merged=(prev+interrupted)[-20:]
        db.execute("insert or replace into kv values('interrupted_notify',?)",(json.dumps(merged),))
    # Never resume work targeted by an unprocessed stop across a crash.
    for uid,n,payload in db.execute("select c.uid,c.target,i.payload from controls c join inbound i on c.uid=i.id where i.state='queued'").fetchall():
        pobj=json.loads(payload)
        msg=pobj.get('message') or pobj.get('edited_message') or {}
        if parse(msg)[0] in ('/cancel','/stop') and (room:=owner(msg)):
            key=(r.scope(room),n)
            row=db.execute("select uid from tasks where room=? and n=? and state='queued'",key).fetchone()
            if row:
                event(key,'cancelled');db.execute("update inbound set state='done',payload=null where id=?",row)
    db.execute("update inbound set state='unknown',payload=null where cb=2 and state='queued'")
    db.execute('delete from controls')
    db.execute("update change_log set stage='unknown' where stage='restoring'")
    db.execute("update changes set stage='unknown' where stage='restoring'")
    edits.tokens.clear()

def report(scope,arg):
    counts=Counter(dict(db.execute('select state,count(*) from tasks where room=? group by state',(scope,))))
    lines=['대기 %d · 실행 %d · 승인대기 %d · 복구필요 %d'%(counts['queued'],sum(counts[s] for s in LIVE if s not in ('queued','approval')),counts['approval'],counts['unknown'])]
    for status,count in db.execute('select state,count(*) from reply_queue where scope=? group by state',(scope,)):
        label={'ready':'전송 대기','sending':'전송 중','retry':'재전송 대기','unknown':'전송 확인 필요','failed':'재전송 실패'}
        lines.append(f'답변 {label.get(status,status)} {count}건')
    sql='select n,state,mode from tasks where room=?';params=[scope]
    if arg.lstrip('#').isdigit() and len(arg)<14:sql+=' and n=?';params.append(int(arg.lstrip('#')))
    rows=db.execute(sql+" order by state in ('success','failed','cancelled'),n desc limit 18",params).fetchall()
    nums=[n for n,_,_ in rows]
    jmap={}
    if nums:
        ph=','.join('?'*len(nums))
        for jn,jev in db.execute(f'select n,event from journal where room=? and n in ({ph}) order by rowid desc',[scope,*nums]):
            arr=jmap.setdefault(jn,[])
            if len(arr)<10:arr.append(jev)
    for n,state,mode in rows:
        history=jmap.get(n,())
        lines.append(f'#{n} '+(mode+" " if mode else "")+ '→'.join(LABEL[e] for e in reversed(history)))
    if hasattr(r,'subagents'):
        bg_n=r.subagents.active_count(scope)
        if bg_n:
            lines.append(f'🔄 백그라운드 서브에이전트 {bg_n}개 실행 중 (/bg 로 확인)')
    return '\n'.join(lines)

def fast(room,op,arg,uid,*,tag='',_stopped_job=None):
    scope=r.scope(room)
    if op=='/bg':
        return r.subagents.handle_command(room,arg)
    if op=='/status':
        chat,tid=map(int,room.split(':'))
        rt=r.route_for(chat,tid)
        disp_mod=rt['model']
        if rt.get('engine')=='agy' and hasattr(r,'_resolve_agy'):
            disp_mod,_=r._resolve_agy(disp_mod,rt,room)
        eff=r.room_reasoning(room)
        eff_tag=f' · 추론 {eff}' if eff else ''
        sid=r.db_get_session(room,rt['engine']) or '없음'
        pending_tag=' · 재시작 대기 중' if getattr(r,'_is_restart_pending',lambda:False)() else ''
        head=f"방 {room} · 엔진 {rt['engine']}/{disp_mod}{eff_tag} · 세션 {sid} · 동시실행 {len(r.RUNNING)}/{r.MAX_PAR}{pending_tag}"
        with lock,db:return head+'\n'+report(scope,arg)
    with lock,db:
        if op=='/jobs':return report(scope,arg)
        is_stop=op in ('/stop','/cancel')
        if uid is not None:
            row=db.execute('select target from controls where uid=?',(uid,)).fetchone()
            n=row[0] if row else 0
        else:n=target(room,op,arg)
        key=(scope,n)
        row=db.execute('select state,uid from tasks where room=? and n=?',key).fetchone()
        if uid is not None and row and row[0]=='cancelled' and is_stop:return '⏹️ 취소했어요.'
        if not row or row[0] not in LIVE:return '멈출 작업 없음' if is_stop else '대상 없음 · /jobs 에서 번호 확인'
        job=active.get(key)
        if op=='/steer':
            arg=re.sub(r'^#?[0-9]+(?:\s+|$)','',arg).strip()
            if not job or not job.model or job.stop.is_set() or row[0]!='running' or (not tag and arg.startswith('#')) or not arg or len(arg)>2000 or r.redact_chat(arg)!=arg:return '수정 불가 · 실행 중인 텍스트 작업만 가능'
            job.pending_steers.append(f'{tag} {arg}' if tag else arg)
            return LIVE_STEER_ACK if getattr(job,'live_steer',False) else STEER_ACK
        if row[0]=='queued':
            event(key,'cancelled')
            db.execute("update inbound set state='done',payload=null,finished=? where id=?",(time.time(),row[1]))
            return '⏹️ 대기 중이던 작업을 취소했어요.'
        if not job:return '대상 없음'
        job.pending_steers.clear()
        event(key,'stopping');job.stop.set()
        if job.gate:job.gate.set()
        if _stopped_job is not None:_stopped_job.append(job)
        return '⏹️ 지금 하던 작업을 멈추고 있어요…'

class Halt(Exception):pass
class Uncertain(Exception):pass

class Job:
    def __init__(self,key):
        self.key=key;self.stop=threading.Event();self.pending_steers=[];self.model=False;self.live_steer=False
        self.gate=None;self.effect=False;self.end=None;self.token_exceeded=False;self.stamps={}
        self.started=time.monotonic()
        self.stop_mid=None;self.stop_finished_text=None;self.stop_notified=False
    def step(self,state):
        with lock,db:
            if self.stop.is_set():raise Halt()
            event(self.key,state)
            if state in ('executing','delivery'):self.effect=True
    def done(self,state):
        with lock,db:
            event(self.key,state);active.pop(self.key,None)
            mid=getattr(self,'msg_id',None)
            if mid is not None and active_mids.get((self.key[0],mid))==self.key:
                active_mids.pop((self.key[0],mid),None)

def current():return getattr(local,'job',None)

def run(cmd,**kw):
    on_chunk=kw.pop('on_chunk',None)
    j=current()
    if j and j.stop.is_set():raise Halt()
    if not j or not managed:return subprocess.run(cmd,**kw)
    return child(j,cmd,on_chunk=on_chunk,**kw)

def _feed_stdin(pipe,data):
    try:
        if data:pipe.write(data)
        pipe.flush()
    except OSError:pass
    finally:
        try:pipe.close()
        except OSError:pass

def child(j,cmd,*,input,capture_output,text,timeout,on_chunk=None,**kw):
    # Only this worker reaps/signals its own unreaped process-group leader.
    # Always use non-blocking pipe drain so a detached grandchild holding stdout/stderr FDs
    # can never hang the turn after the direct child exits (whether streaming or not).
    raw_in=input.encode() if isinstance(input,str) else (input or b'')
    p=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=False,start_new_session=True,**kw)
    writer=threading.Thread(target=_feed_stdin,args=(p.stdin,raw_in),daemon=True);writer.start()
    sel=selectors.DefaultSelector()
    sel.register(p.stdout,selectors.EVENT_READ,'out')
    sel.register(p.stderr,selectors.EVENT_READ,'err')
    bufs={'out':bytearray(),'err':bytearray()}
    dec=codecs.getincrementaldecoder('utf-8')('replace') if (text and on_chunk is not None) else None
    deadline=time.monotonic()+timeout
    exited_at=None
    try:
        while sel.get_map() and not j.stop.is_set() and time.monotonic()<deadline:
            got_data=False
            for key,_ in sel.select(timeout=.05 if exited_at is not None else .1):
                try:chunk=os.read(key.fd,65536)
                except OSError:chunk=b''
                if not chunk:sel.unregister(key.fileobj);continue
                got_data=True
                bufs[key.data].extend(chunk)
                if key.data=='out' and on_chunk is not None:
                    try:
                        piece=dec.decode(chunk) if dec is not None else chunk
                        if piece:on_chunk(piece)
                    except Exception:pass
            if p.poll() is not None:
                if exited_at is None:
                    exited_at=time.monotonic()
                elif not got_data and (time.monotonic()-exited_at)>=0.25:
                    break
        if (not sel.get_map() or p.poll() is not None) and not j.stop.is_set():
            if dec is not None and on_chunk is not None:
                try:
                    tail=dec.decode(b'',final=True)
                    if tail:on_chunk(tail)
                except Exception:pass
            rem=max(.05,deadline-time.monotonic())
            rc=p.wait(timeout=rem)
            if j.stop.is_set():raise Halt()
            out_v=bytes(bufs['out']).decode(errors='replace') if text else bytes(bufs['out'])
            err_v=bytes(bufs['err']).decode(errors='replace') if text else bytes(bufs['err'])
            return subprocess.CompletedProcess(cmd,rc,out_v,err_v)
        try:os.killpg(p.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        p.wait(timeout=2)
        if p.returncode==-signal.SIGKILL and j.stop.is_set():raise Halt()
        raise Uncertain()
    except Halt:raise
    except Exception:
        if p.returncode is None:
            try:os.killpg(p.pid,signal.SIGKILL);p.wait(timeout=2)
            except Exception:pass
        raise Uncertain()
    finally:
        sel.close()
        writer.join(.1)
        for stream in (p.stdin,p.stdout,p.stderr):
            try:stream.close()
            except Exception:pass

def explicit_mode(room):return r.kv_get('mode:'+r.scope(room))

def default_mode():
    return 'auto'

def mode(room):
    # 모드 기능 제거: 소유자/허용 방은 항상 'auto'.
    # 타인·타 봇 권한은 core/room_access.py의 대상별 권한(0..3)으로 제어한다.
    return 'auto'

def execute(tg,msg,room,j):
    op,arg=('','') if is_forwarded(msg) else parse(msg);chat,tid=map(int,room.split(':'))
    def send(text):
        if tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text=text,link_preview_options={'is_disabled':True}).get('ok') is not True:raise Uncertain()
    m=mode(room)
    with lock,db:db.execute('update tasks set mode=? where room=? and n=?',(m,*j.key))
    if j.stop.is_set():raise Halt()
    if op=='/mode':
        send('모드 기능은 없어졌어. 권한 관리는 /grant · /grants 를 써줘.');return
    media_kinds=[k for k in ('document','video','photo','voice','audio') if msg.get(k)]
    if len(media_kinds)>1 or (media_kinds and op.startswith('/')):raise PermissionError()
    if msg.get('voice') or msg.get('audio'):
        return r.original_handle(tg,msg)
    if op in ('/deploy','/shell','/bash','/exec','/push','/publish'):raise PermissionError()
    if op in ('/write','/check','/inspect','/diff','/rollback'):
        edits.perform(r,j,tg,room,op,arg,send);return
    if op in ('/gmail','/notion','/open','/click','/vault') and ((managed or getattr(r.meter,'update',None) is not None) and r.CONF.get('allow_external') is not True):raise PermissionError()
    r.original_handle(tg,msg)

def handle(tg,msg):
    forwarded=is_forwarded(msg)
    room=owner(msg);op,arg=('','') if forwarded else parse(msg);uid=getattr(r.meter,'update',None)
    if room and op not in FAST and uid is not None:
        with lock,db:
            crow=db.execute('select target from controls where uid=?',(uid,)).fetchone()
        if crow:
            if msg.get('_edited') and r._check_msg_dedup(room,msg,peek=True):
                with lock,db:
                    db.execute('delete from controls where uid=?',(uid,))
                return
            n=crow[0]
            new_txt=(msg.get('text') or msg.get('caption') or '').strip()
            if not msg.get('_edited') and _is_status_check(new_txt):
                with lock,db:
                    db.execute('delete from controls where uid=?',(uid,))
                    ajob=active.get((r.scope(room),n))
                r.effect()
                chat,tid=map(int,room.split(':'))
                if ajob and not ajob.stop.is_set():
                    elapsed=_fmt_elapsed(time.monotonic()-getattr(ajob,'started',time.monotonic()))
                    reply_txt=f'⏳ 지금 작업 진행 중이에요 ({elapsed} 경과 · 멈추려면 /stop)'
                else:
                    reply_txt='✅ 방금 작업이 마무리됐어요.'
                try:
                    tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text=reply_txt,_to=15)
                except Exception as exc:
                    r.log.warning('status check reply failed %s',type(exc).__name__)
                return
            tag='(수정된 메시지)' if msg.get('_edited') else '(추가 지시)'
            result=fast(room,'/steer',f'#{n} {new_txt}',uid,tag=tag)
            if result in (STEER_ACK,LIVE_STEER_ACK):
                r.effect()
                if msg.get('_edited'):
                    r._check_msg_dedup(room,msg)
                chat,tid=map(int,room.split(':'))
                try:
                    tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text=result,_to=15)
                except Exception as exc:
                    r.log.warning('steer ack failed %s',type(exc).__name__)
                return
            # Original task already finished/unsteerable before fast worker ran:
            # Never run a full model turn on the single cb=2 fast lane; re-queue to cb=0.
            with lock,db:
                db.execute('delete from controls where uid=?',(uid,))
                trow=db.execute('select state from tasks where uid=?',(uid,)).fetchone()
                if not trow:
                    register(room,uid)
                if not trow or trow[0]=='queued':
                    db.execute("update inbound set cb=0,state='queued',tries=0,ready=0 where id=?",(uid,))
            if hasattr(r,'_queue_cond'):
                with r._queue_cond:
                    r._queue_gen=getattr(r,'_queue_gen',0)+1
                    r._queue_cond.notify_all()
            return
    if op in FAST:
        if room:
            stopped_ref=[]
            r.effect();result=fast(room,op,arg,uid,_stopped_job=stopped_ref)
            chat,tid=map(int,room.split(':'))
            resp=None
            try:
                resp=tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text=result,_to=15)
            except Exception as exc:
                r.log.warning('fast cmd reply failed %s',type(exc).__name__)
            if stopped_ref:
                sj=stopped_ref[0]
                smid=(resp or {}).get('result',{}).get('message_id') if isinstance(resp,dict) else None
                done_txt=None
                with lock:
                    sj.stop_mid=smid
                    if smid is not None and sj.stop_finished_text and not sj.stop_notified:
                        sj.stop_notified=True
                        done_txt=sj.stop_finished_text
                if done_txt and smid is not None:
                    try:
                        tg.call('editMessageText',chat_id=chat,message_id=smid,text=done_txt,_to=10)
                    except Exception:
                        pass
        return
    if op in INSTANT_CMDS and room and not any(msg.get(k) for k in ('photo','document','audio','voice','video')):
        txt=(msg.get('text') or msg.get('caption') or '').strip()
        if r.SECRET.search(txt):
            chat,tid=map(int,room.split(':'))
            try:
                tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text='실패 · 정책 또는 입력 확인',_to=15)
            except Exception:
                pass
            return
        r.effect()
        r.command(tg,room,txt)
        return
    if not room:
        if str((msg.get('from') or {}).get('id'))==r.OWNER:
            chat_obj = msg.get('chat') or {}
            cid = chat_obj.get('id')
            if (cid is not None and str(cid) in r.allowed_chats_set()
                    and chat_obj.get('type') in ('group', 'supergroup')):
                txt = (msg.get('text') or msg.get('caption') or '').strip()
                if txt and not txt.startswith('/'):
                    tid = (msg.get('message_thread_id') or 0) if msg.get('is_topic_message') else 0
                    sender = msg.get('from') or {}
                    sp = ' '.join(x for x in (sender.get('first_name'), sender.get('last_name')) if x) or sender.get('username') or '소유자'
                    r.remember(f'{cid}:{tid}', sp, r.redact_chat(txt))
            return
        if op in ('/mode','/grant','/grants','/write','/rollback','/diff','/check','/inspect'):return
        return r.original_handle(tg,msg)
    with lock,db:
        if uid is None:key=register(room,None)
        else:
            key=db.execute("select room,n from tasks where uid=? and state='queued'",(uid,)).fetchone()
            if not key or key[0]!=r.scope(room):return
    with r.room_lock(room):
        with lock,db:
            if db.execute('select state from tasks where room=? and n=?',key).fetchone()!=('queued',):return
            j=Job(key);j.msg_id=msg.get('message_id');active[key]=local.job=j
            if j.msg_id is not None:active_mids[(key[0],j.msg_id)]=key
            event(key,'running')
            if uid is not None:db.execute("update inbound set state='effect' where id=?",(uid,))
        try:
            barrier=r.kv_get('erased:'+key[0])
            if uid is not None and barrier and uid<=int(barrier):raise Halt()
            if not op.startswith('/'):
                msg=dict(msg)
                for field in ('text','caption'):
                    if msg.get(field):msg[field]=r.redact_chat(msg[field])
            elif r.SECRET.search(msg.get('text') or msg.get('caption') or ''):
                raise PermissionError()
            execute(tg,msg,room,j)
            j.done(j.end or ('unknown' if j.effect and j.stop.is_set() else 'cancelled' if j.stop.is_set() else 'success'))
        except Halt:j.done('unknown' if j.effect else 'cancelled')
        except Exception as exc:
            unknown=j.effect or isinstance(exc,(Uncertain,subprocess.TimeoutExpired)) or j.end=='unknown'
            j.done('unknown' if unknown else 'failed')
            if unknown and uid is not None:raise
            chat,tid=map(int,room.split(':'))
            tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text=f'#{key[1]} '+('결과 불명 · 복구필요' if unknown else '실패 · 정책 또는 입력 확인'))
        finally:
            if j.stop.is_set():
                done_txt='⏹️ 작업을 멈췄어요.' if not j.effect else '⏹️ 작업을 멈췄어요. (직전 일부 단계는 이미 반영됐을 수 있어요.)'
                smid=None
                with lock:
                    j.stop_finished_text=done_txt
                    if j.stop_mid is not None and not j.stop_notified:
                        j.stop_notified=True
                        smid=j.stop_mid
                if smid is not None:
                    chat,tid=map(int,room.split(':'))
                    try:
                        eresp=tg.call('editMessageText',chat_id=chat,message_id=smid,text=done_txt,_to=10)
                        if not isinstance(eresp,dict) or eresp.get('ok') is not True:
                            tg.call('sendMessage',chat_id=chat,message_thread_id=tid or None,text=done_txt,_to=10)
                    except Exception:
                        pass
            local.job=None
