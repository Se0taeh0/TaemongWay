"""Flat, private, per-scope development directory. No model access."""
import os, stat, re, time, secrets, hashlib, ast, contextlib, difflib, json

tokens={}
LIMIT='공통 write 도구 수정만 /rollback 복구 가능 · 직접 편집(Write/Edit/Bash)·외부 작업은 복구 불가'
FILE_RE=re.compile(r'[a-zA-Z0-9_-]{1,60}\.(py|txt|md|json)')

class ConflictError(PermissionError):pass

@contextlib.contextmanager
def directory(r,key):
    flags=os.O_DIRECTORY|os.O_NOFOLLOW|os.O_RDONLY
    d=os.open(r.DATA,flags)
    try:
        for part in ('development',key):
            try:os.mkdir(part,0o700,dir_fd=d)
            except FileExistsError:pass
            nxt=os.open(part,flags,dir_fd=d);os.close(d);d=nxt
            s=os.fstat(d)
            if s.st_uid!=os.getuid() or s.st_mode&0o077:raise PermissionError()
        yield d
    finally:os.close(d)

def read(d,name):
    if not FILE_RE.fullmatch(name):raise PermissionError()
    try:s=os.stat(name,dir_fd=d,follow_symlinks=False)
    except FileNotFoundError:return None,'absent'
    if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_uid!=os.getuid() or s.st_mode&0o177 or s.st_size>16384:raise PermissionError()
    with os.fdopen(os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=d),'rb') as f:
        data=f.read(16385);t=os.fstat(f.fileno())
        if (t.st_dev,t.st_ino,t.st_ctime_ns)!=(s.st_dev,s.st_ino,s.st_ctime_ns) or len(data)!=s.st_size:raise PermissionError()
    if b'\0' in data:raise PermissionError()
    data.decode()
    return data,f'{s.st_dev}:{s.st_ino}:{s.st_ctime_ns}:'+hashlib.sha256(data).hexdigest()

def replace(d,name,expected,data):
    temp='.new-'+secrets.token_hex(16)
    with os.fdopen(os.open(temp,os.O_CREAT|os.O_WRONLY|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=d),'wb') as f:
        f.write(data or b'');f.flush();os.fsync(f.fileno())
    try:
        if read(d,name)[1]!=expected:raise PermissionError()
        if data is None:os.unlink(name,dir_fd=d)
        elif expected=='absent':os.link(temp,name,src_dir_fd=d,dst_dir_fd=d,follow_symlinks=False)
        else:os.replace(temp,name,src_dir_fd=d,dst_dir_fd=d)
    finally:
        try:os.unlink(temp,dir_fd=d)
        except FileNotFoundError:pass
    os.fsync(d)
    actual,stamp=read(d,name)
    if actual!=data:raise IOError()
    return stamp

def list_files(r,key):
    with directory(r,key) as d:
        out=[]
        for name in sorted(os.listdir(d)):
            if not FILE_RE.fullmatch(name):continue
            try:data,_=read(d,name)
            except (PermissionError,UnicodeDecodeError):continue
            if data is not None and not r.SECRET.search(data.decode()):
                out.append(f'{name} ({len(data)}B, {len(data.splitlines())}L)')
        return out

def inspect_file(r,key,name):
    with directory(r,key) as d:
        old,stamp=read(d,name)
        if old is None:raise PermissionError()
        text=old.decode()
        if r.SECRET.search(text):raise PermissionError()
        j=r.control.current() if hasattr(r,'control') else None
        if j is not None and hasattr(j,'stamps'):j.stamps[name]=stamp
        return text

def check_file(r,key,name):
    return check_text(name,inspect_file(r,key,name))

def check_text(name,text):
    if name.endswith('.py'):
        ast.parse(text);return 'Python 구문 확인 완료 · 실행 안 함'
    if name.endswith('.json'):
        json.loads(text);return 'JSON 구문 확인 완료 · 실행 안 함'
    raise PermissionError()

def write_file(r,j,tg,room,name,body):
    scope,n=j.key
    data=body.encode()
    if not data or len(data)>16384 or b'\0' in data or r.SECRET.search(body):raise PermissionError()
    with directory(r,scope) as d:
        old,stamp=read(d,name)
        if old==data or r.SECRET.search((old or b'').decode()):raise PermissionError()
        seen_stamp=getattr(j,'stamps',{}).get(name)
        if seen_stamp is not None and seen_stamp!=stamp:
            raise ConflictError(f'파일 버전 충돌: {name}이(가) 읽은 뒤 다른 수정으로 변경됨. inspect 후 재시도하세요.')
        with r._db_lock:
            seq=r.DB.execute('select coalesce(max(seq),0)+1 from change_log where room=? and n=?',(scope,n)).fetchone()[0]
            last_applied=r.DB.execute("select after,stage from change_log where room=? and name=? order by rowid desc limit 1",(scope,name)).fetchone()
        if seen_stamp is None and last_applied and last_applied[1]=='applied' and last_applied[0]!=stamp and stamp!='absent':
            raise ConflictError(f'파일 버전 충돌: {name}에 미추적 변경이 있어 inspect 후 재시도하세요.')
        a=(old or b'').splitlines(True);b=data.splitlines(True)
        changes=difflib.SequenceMatcher(None,a,b).get_opcodes()
        summary=('신규' if old is None else '수정')+' · '+', '.join(f'-{i+1},{k-i} +{x+1},{y-x}' for tag,i,k,x,y in changes if tag!='equal')[:700]+' (본문 생략)'
        head=f'#{n} {name} · {summary} ({len(data)}B, {len(b)}줄)\n{LIMIT}\n'
        budget=2900-len(head)
        snippet=body if len(body)<=budget else body[:max(0,budget-24)]+f'\n...(+{len(body)-max(0,budget-24)}자 생략)'
        if not r.confirm(tg,room,head+snippet):return None
        if stamp!=read(d,name)[1]:raise PermissionError()
        with r._db_lock,r.DB:
            r.DB.execute('insert into change_log values(?,?,?,?,?,?,?,?)',(scope,n,seq,name,old,None,summary,'prepared'))
            r.DB.execute('insert or replace into changes values(?,?,?,?,?,?,?)',(scope,n,name,old,None,summary,'prepared'))
        j.step('executing')
        after=replace(d,name,stamp,data)
        if hasattr(j,'stamps'):j.stamps[name]=after
        with r._db_lock,r.DB:
            r.DB.execute("update change_log set stage='applied',after=? where room=? and n=? and seq=?",(after,scope,n,seq))
            r.DB.execute("update changes set stage='applied',after=? where room=? and n=?",(after,scope,n))
        return summary

def _task_changes(r,key):
    with r._db_lock:
        rows=r.DB.execute('select seq,name,before,after,summary,stage from change_log where room=? and n=? order by seq',key).fetchall()
        if rows:return rows
        row=r.DB.execute('select name,before,after,summary,stage from changes where room=? and n=?',key).fetchone()
    return [(1,*row)] if row else []

def _plan_rollback(d,rows):
    latest_after={}
    earliest_before={}
    chain={}
    for seq,name,before,after,summary,stage in rows:
        if stage!='applied' or not after:return None,f'복구 가능 상태가 아님 ({name})'
        before_hash='absent' if before is None else hashlib.sha256(before).hexdigest()
        after_hash=after.rsplit(':',1)[-1]
        if name in chain and chain[name]!=before_hash:
            return None,f'{name} 변경 이력 연속성 불일치 · 자동 롤백 불가'
        chain[name]=after_hash
        if name not in earliest_before:earliest_before[name]=before
        latest_after[name]=after
    plan=[]
    for name,after in latest_after.items():
        cur_data,cur_stamp=read(d,name)
        if cur_stamp!=after and cur_stamp.rsplit(':',1)[-1]!=after.rsplit(':',1)[-1]:
            return None,f'{name}에 직접 편집·외부 변경이 있어 자동 롤백 불가 (수동 확인 필요)'
        plan.append((name,cur_stamp,cur_data,earliest_before[name]))
    return plan,''

def perform(r,j,tg,room,op,arg,send):
    scope,n=j.key
    if op in ('/diff','/rollback'):
        with directory(r,scope) as d:
            parts=arg.split()
            if not parts or not re.fullmatch(r'#?[0-9]{1,12}',parts[0]):raise ValueError()
            key=(scope,int(parts[0].lstrip('#')))
            rows=_task_changes(r,key)
            if not rows:raise ValueError()
            if op=='/diff':
                latest_after={name:after for _,name,_,after,_,stage in rows if stage=='applied'}
                lines=[]
                for _,name,_,_,summary,stage in rows:
                    tag=' [미추적 외부 변경 · 복구 불가]' if name in latest_after and read(d,name)[1]!=latest_after[name] else ''
                    lines.append((f'{stage} · {name} · {summary}' if len(rows)>1 else f'{stage} · {summary}')+tag)
                return send('\n'.join(lines)+f'\n{LIMIT}')
            plan,err=_plan_rollback(d,rows)
            if plan is None:
                j.end='failed'
                return send('⚠️ '+err)
            if len(parts)==1:
                token=secrets.token_hex(10);tokens[key]=(token,time.monotonic()+120)
                head=' / '.join(f'{name}: {summary}' for _,name,_,_,summary,_ in rows) if len(rows)>1 else rows[0][4]
                return send(f'{head}\n{LIMIT}\n/rollback {key[1]} confirm {token}')
            token,until=tokens.pop(key,('',0))
            if parts[1:]!=['confirm',token] or time.monotonic()>=until:raise PermissionError()
            plan,err=_plan_rollback(d,rows)
            if plan is None:raise PermissionError()
            j.step('executing')
            with r._db_lock,r.DB:
                r.DB.execute("update change_log set stage='restoring' where room=? and n=?",key)
                r.DB.execute("update changes set stage='restoring' where room=? and n=?",key)
            applied=[]
            try:
                for name,cur_stamp,cur_data,target_before in reversed(plan):
                    new_stamp=replace(d,name,cur_stamp,target_before)
                    applied.append((name,new_stamp,cur_data))
            except Exception:
                comp_ok=True
                for name,new_stamp,orig_data in reversed(applied):
                    try:
                        _,now_stamp=read(d,name)
                        replace(d,name,now_stamp,orig_data)
                    except Exception:
                        comp_ok=False
                with r._db_lock,r.DB:
                    st='applied' if comp_ok else 'unknown'
                    r.DB.execute("update change_log set stage=? where room=? and n=?",(st,*key))
                    r.DB.execute("update changes set stage=? where room=? and n=?",(st,*key))
                j.end='failed' if comp_ok else 'unknown'
                return send('⚠️ 복구 중 오류 발생 · 변경 취소됨 (원본 유지)' if comp_ok else '⚠️ 복구 중 오류 발생 · 상태 불명 확인 필요')
            with r._db_lock,r.DB:
                r.DB.execute("update change_log set stage='restored' where room=? and n=?",key)
                r.DB.execute("update changes set stage='restored' where room=? and n=?",key)
            return send(f'#{key[1]} 복구 완료 · {LIMIT}')
    name,sep,body=arg.partition(' ')
    if op!='/write':
        if sep:raise PermissionError()
        if op=='/check':return send(check_file(r,scope,name))
        text=inspect_file(r,scope,name)
        return send(f'{len(text.encode())} bytes · {len(text.splitlines())} lines')
    if not sep:raise PermissionError()
    summary=write_file(r,j,tg,room,name,body)
    if summary is not None:
        send(f'#{n} 저장 · {summary}\n{LIMIT}')
