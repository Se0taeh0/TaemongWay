import base64, concurrent.futures, http.client, json, os, re, socket, ssl, struct, threading, urllib.parse, uuid
from email.message import EmailMessage
from email.policy import SMTP

_SSL_CTX = ssl.create_default_context()
_ORIG_HTTPS_CONN = http.client.HTTPSConnection
_GMAIL_LOCK = threading.Lock()
_GMAIL_TOKEN_CACHE = {}


def _https_conn(host, timeout=20):
    if http.client.HTTPSConnection is _ORIG_HTTPS_CONN:
        return http.client.HTTPSConnection(host, timeout=timeout, context=_SSL_CTX)
    return http.client.HTTPSConnection(host, timeout=timeout)


def _blocked_domains(blocked_hosts=None):
    if blocked_hosts is None:
        raw = os.environ.get('RELAY_BLOCKED_DOMAINS', '')
        items = [x.strip().lower().lstrip('.') for x in raw.split(',') if x.strip()]
    elif isinstance(blocked_hosts, str):
        items = [x.strip().lower().lstrip('.') for x in blocked_hosts.split(',') if x.strip()]
    else:
        items = [str(x).strip().lower().lstrip('.') for x in blocked_hosts if str(x).strip()]
    return tuple(items)


def origin(url, blocked_hosts=None):
    if not re.fullmatch(r'https://[a-z0-9.-]+(?:/[A-Za-z0-9_./~-]*)?',url):
        raise ValueError('HTTPS required')
    host=urllib.parse.urlsplit(url).hostname
    if not re.fullmatch(r'(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}',host):
        raise ValueError('blocked host')
    for dom in _blocked_domains(blocked_hosts):
        if host == dom or host.endswith('.' + dom):
            raise ValueError('blocked host')
    return 'https://'+host


def prepare(op,arg,sites):
    if op=='gmail':
        to,subject,body=arg.split('|',2)
        if not re.fullmatch(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}',to) or not subject or not body:
            raise ValueError()
        m=EmailMessage(policy=SMTP);m['To']=to;m['Subject']=subject;m.set_content(body)
        return ('gmail.googleapis.com','/gmail/v1/users/me/messages/send',
                {'raw':base64.urlsafe_b64encode(m.as_bytes()).decode()})
    if op=='notion':
        block,text=arg.split('|',1)
        if not text or len(text)>1800: raise ValueError()
        return ('api.notion.com','/v1/blocks/'+str(uuid.UUID(block))+'/children',
                {'children':[{'object':'block','type':'paragraph','paragraph':{'rich_text':[
                    {'type':'text','text':{'content':text}}]}}]})
    if op not in ('open','click','vault') or not re.fullmatch('[a-z0-9_-]{1,48}',arg): raise ValueError()
    return (op,arg,origin(sites[arg]))


class Rejected(Exception):pass


def _refresh_gmail(failed_tok=None):
    with _GMAIL_LOCK:
        env_access=os.environ.get('GMAIL_ACCESS_TOKEN','')
        env_refresh=os.environ.get('GMAIL_REFRESH_TOKEN','')
        cache_key=(env_access,env_refresh)
        cur=_GMAIL_TOKEN_CACHE.get(cache_key) or env_access
        if failed_tok and cur and cur!=failed_tok:
            return cur
        creds={k:os.environ.get(k) for k in ('GMAIL_REFRESH_TOKEN','GMAIL_CLIENT_ID','GMAIL_CLIENT_SECRET')}
        if not all(creds.values()):return None
        body=urllib.parse.urlencode({'grant_type':'refresh_token','refresh_token':creds['GMAIL_REFRESH_TOKEN'],
                                     'client_id':creds['GMAIL_CLIENT_ID'],'client_secret':creds['GMAIL_CLIENT_SECRET']}).encode()
        conn=_https_conn('oauth2.googleapis.com',timeout=15)
        try:
            conn.request('POST','/token',body,{'Content-Type':'application/x-www-form-urlencoded'})
            res=conn.getresponse()
            if res.status!=200:return None
            tok=json.loads(res.read(65536)).get('access_token')
            if not isinstance(tok,str) or not tok:return None
            if len(_GMAIL_TOKEN_CACHE)>=32 and cache_key not in _GMAIL_TOKEN_CACHE:
                _GMAIL_TOKEN_CACHE.pop(next(iter(_GMAIL_TOKEN_CACHE)))
            _GMAIL_TOKEN_CACHE[cache_key]=tok
            return tok
        finally:conn.close()


def api_call(host,method,path,payload=None,max_bytes=200000):
    gmail=host=='gmail.googleapis.com'
    if not gmail and host!='api.notion.com':raise ValueError()
    if gmail:
        cache_key=(os.environ.get('GMAIL_ACCESS_TOKEN',''),os.environ.get('GMAIL_REFRESH_TOKEN',''))
        with _GMAIL_LOCK:
            token=_GMAIL_TOKEN_CACHE.get(cache_key) or cache_key[0]
        if not token:
            token=_refresh_gmail()
            if not token:raise KeyError('GMAIL_ACCESS_TOKEN')
    else:
        token=os.environ['NOTION_TOKEN']
    body=json.dumps(payload).encode() if payload is not None else None
    for attempt in range(2):
        headers={'Authorization':'Bearer '+token}
        if body is not None:headers['Content-Type']='application/json'
        if not gmail:headers['Notion-Version']='2022-06-28'
        conn=_https_conn(host,timeout=20)
        try:
            conn.request(method,path,body,headers)
            res=conn.getresponse()
            if gmail and res.status==401 and attempt==0:
                new_tok=_refresh_gmail(token)
                if new_tok:
                    token=new_tok;continue
            if 400<=res.status<500 and res.status!=408:raise Rejected()
            if res.status!=200:return None
            raw_body=res.read(max_bytes+1)
            if len(raw_body)>max_bytes:raise ValueError('response too large')
            result=json.loads(raw_body)
            if not isinstance(result,dict) or 'error' in result:return None
            return result
        finally:conn.close()
    return None


def api(host,path,payload):
    gmail=host=='gmail.googleapis.com'
    result=api_call(host,'POST' if gmail else 'PATCH',path,payload)
    if result is None:return False
    if gmail:
        mid=result.get('id')
        return isinstance(mid,str) and bool(re.fullmatch('[a-zA-Z0-9_-]{1,256}',mid))
    rows=result.get('results')
    if result.get('object')!='list' or not isinstance(rows,list) or len(rows)!=1:return False
    block=rows[0]
    if not isinstance(block,dict) or block.get('object')!='block' or block.get('type')!='paragraph':return False
    try:
        return uuid.UUID(block['id']).int!=0 and not block.get('archived') and not block.get('in_trash')
    except (KeyError,ValueError,TypeError,AttributeError):return False


def _b64_text(data):
    if not isinstance(data,str) or not data:return ''
    pad=data+'='*(-len(data)%4)
    return base64.urlsafe_b64decode(pad.encode()).decode('utf-8','replace')


def _extract_gmail_body(payload):
    if not isinstance(payload,dict):return ''
    mime=payload.get('mimeType','')
    data=(payload.get('body') or {}).get('data')
    if mime=='text/plain' and data:return _b64_text(data)
    for part in payload.get('parts') or ():
        txt=_extract_gmail_body(part)
        if txt:return txt
    return _b64_text(data) if data else ''


def _fetch_gmail_meta(mid):
    meta=api_call('gmail.googleapis.com','GET',f'/gmail/v1/users/me/messages/{mid}?format=metadata&metadataHeaders=Subject&metadataHeaders=From&metadataHeaders=Date')
    if not meta:return None
    hdrs={h['name']:h['value'] for h in (meta.get('payload') or {}).get('headers') or [] if 'name' in h and 'value' in h}
    return {'id':mid,'subject':hdrs.get('Subject',''),'from':hdrs.get('From',''),'date':hdrs.get('Date',''),'snippet':meta.get('snippet','')[:200]}


def gmail_search(query,limit=5):
    q=urllib.parse.quote(str(query or ''),safe='')
    res=api_call('gmail.googleapis.com','GET',f'/gmail/v1/users/me/messages?q={q}&maxResults={min(10,max(1,int(limit)))}')
    if res is None:return []
    mids=[m.get('id','') for m in (res.get('messages') or []) if re.fullmatch(r'[a-zA-Z0-9_-]{1,128}',m.get('id',''))]
    if not mids:return []
    if len(mids)==1:
        item=_fetch_gmail_meta(mids[0])
        return [item] if item else []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(5,len(mids))) as pool:
        items=list(pool.map(_fetch_gmail_meta,mids))
    return [x for x in items if x]


def _collect_attachments(payload,out):
    if not isinstance(payload,dict):return
    fn=payload.get('filename')
    att_id=(payload.get('body') or {}).get('attachmentId')
    if fn:
        out.append({'filename':fn,'id':att_id or '','mime':payload.get('mimeType','')})
    for part in payload.get('parts') or ():
        _collect_attachments(part,out)


def gmail_read(msg_id):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}',str(msg_id)):raise ValueError('invalid message id')
    res=api_call('gmail.googleapis.com','GET',f'/gmail/v1/users/me/messages/{msg_id}?format=full',max_bytes=2*1024*1024)
    if not res:return None
    hdrs={h['name']:h['value'] for h in (res.get('payload') or {}).get('headers') or [] if 'name' in h and 'value' in h}
    items=[];_collect_attachments(res.get('payload'),items)
    body=_extract_gmail_body(res.get('payload')) or res.get('snippet','')
    return {'id':msg_id,'subject':hdrs.get('Subject',''),'from':hdrs.get('From',''),'date':hdrs.get('Date',''),
            'attachments':[x['filename'] for x in items[:10]],'attachment_items':items[:10],'body':body[:4000]}


def gmail_attachment(msg_id,att_id,dest_path,work_root):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}',str(msg_id)) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,512}',str(att_id)):
        raise ValueError('invalid attachment id')
    root=work_root.resolve();target=dest_path.resolve()
    if not target.is_relative_to(root) or target==root:raise PermissionError('unsafe destination')
    res=api_call('gmail.googleapis.com','GET',f'/gmail/v1/users/me/messages/{msg_id}/attachments/{att_id}',max_bytes=15*1024*1024)
    if not res or not isinstance(res.get('data'),str):return None
    raw_s=res['data']
    raw=base64.urlsafe_b64decode((raw_s+'='*(-len(raw_s)%4)).encode())
    if len(raw)>10*1024*1024:raise ValueError('attachment too large')
    target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    target.write_bytes(raw)
    return len(raw)


def _rich_text(rt):
    return ''.join(x.get('plain_text','') for x in (rt or []) if isinstance(x,dict))


def notion_search(query,limit=8):
    res=api_call('api.notion.com','POST','/v1/search',{'query':str(query or ''),'page_size':min(10,max(1,int(limit)))})
    if not res:return []
    items=[]
    for r in res.get('results') or []:
        if not isinstance(r,dict):continue
        title=''
        props=r.get('properties') if isinstance(r.get('properties'),dict) else {}
        for v in props.values():
            if isinstance(v,dict) and v.get('type')=='title':title=_rich_text(v.get('title'));break
        if not title and r.get('title'):title=_rich_text(r.get('title'))
        items.append({'id':r.get('id',''),'object':r.get('object',''),'title':title[:120],'url':r.get('url','')})
    return items


def notion_read(block_id):
    bid=str(uuid.UUID(str(block_id)))
    res=api_call('api.notion.com','GET',f'/v1/blocks/{bid}/children?page_size=50')
    if not res:return None
    lines=[]
    for b in res.get('results') or []:
        if not isinstance(b,dict):continue
        bt=b.get('type','')
        inner=b.get(bt) if isinstance(b.get(bt),dict) else {}
        txt=_rich_text(inner.get('rich_text'))
        if txt:lines.append(f'[{bt}] {txt}')
    return '\n'.join(lines)[:4000]


def notion_create(parent_id,title,text):
    pid=str(uuid.UUID(str(parent_id)))
    if not title or not text or len(text)>1800:raise ValueError()
    payload={'parent':{'page_id':pid},'properties':{'title':{'title':[{'text':{'content':title[:200]}}]}},
             'children':[{'object':'block','type':'paragraph','paragraph':{'rich_text':[{'type':'text','text':{'content':text}}]}}]}
    res=api_call('api.notion.com','POST','/v1/pages',payload)
    return bool(res and res.get('id'))


def notion_update(block_id,text):
    bid=str(uuid.UUID(str(block_id)))
    if not text or len(text)>1800:raise ValueError()
    res=api_call('api.notion.com','PATCH',f'/v1/blocks/{bid}',{'paragraph':{'rich_text':[{'type':'text','text':{'content':text}}]}})
    return bool(res and res.get('id'))


def _prop_val(v):
    if not isinstance(v,dict):return str(v)
    t=v.get('type','')
    if t in ('title','rich_text'):return _rich_text(v.get(t))
    if t in ('select','status'):return (v.get(t) or {}).get('name','')
    if t=='multi_select':return ', '.join(x.get('name','') for x in (v.get(t) or []) if isinstance(x,dict))
    if t=='number':return v.get('number')
    if t=='checkbox':return v.get('checkbox')
    if t=='date':return (v.get('date') or {}).get('start','')
    if t in ('url','email','phone_number'):return v.get(t,'')
    return ''


def _build_notion_props(props):
    if not isinstance(props,dict) or not props or len(props)>20:raise ValueError('invalid properties')
    out={}
    for k,v in props.items():
        if type(k) is not str or not k.strip():raise ValueError('invalid property key')
        if isinstance(v,dict):out[k]=v
        elif type(v) is bool:out[k]={'checkbox':v}
        elif isinstance(v,(int,float)):out[k]={'number':v}
        elif type(v) is str:
            out[k]={'title':[{'text':{'content':v[:200]}}]} if k.lower() in ('name','title','이름','제목') else {'rich_text':[{'text':{'content':v[:1000]}}]}
        else:raise ValueError('unsupported property value')
    return out


def notion_query_db(db_id,filter_obj=None,limit=10):
    bid=str(uuid.UUID(str(db_id)))
    body={'page_size':min(20,max(1,int(limit)))}
    if isinstance(filter_obj,dict) and filter_obj:body['filter']=filter_obj
    res=api_call('api.notion.com','POST',f'/v1/databases/{bid}/query',body)
    if not res:return []
    rows=[]
    for r in res.get('results') or []:
        if not isinstance(r,dict):continue
        props={k:_prop_val(v) for k,v in (r.get('properties') or {}).items()}
        rows.append({'id':r.get('id',''),'url':r.get('url',''),'properties':props})
    return rows


def notion_add_row(db_id,props):
    bid=str(uuid.UUID(str(db_id)))
    res=api_call('api.notion.com','POST','/v1/pages',{'parent':{'database_id':bid},'properties':_build_notion_props(props)})
    return res.get('id') if isinstance(res,dict) else None


def notion_update_page(page_id,props):
    pid=str(uuid.UUID(str(page_id)))
    res=api_call('api.notion.com','PATCH',f'/v1/pages/{pid}',{'properties':_build_notion_props(props)})
    return bool(res and res.get('id'))


def _ssh_target(host_cfg):
    if not isinstance(host_cfg,dict):raise ValueError('unknown ssh host')
    host,user=str(host_cfg.get('host','')),str(host_cfg.get('user',''))
    port=int(host_cfg.get('port',22))
    if not re.fullmatch(r'[a-zA-Z0-9._-]{1,128}',host) or not re.fullmatch(r'[a-zA-Z0-9._-]{1,64}',user) or not 1<=port<=65535:
        raise ValueError('invalid ssh host config')
    return host,user,port


def ssh_argv(host_cfg):
    host,user,port=_ssh_target(host_cfg)
    return ['ssh','-o','BatchMode=yes','-o','ConnectTimeout=10','-o','StrictHostKeyChecking=yes','-p',str(port),'--',f'{user}@{host}']


def ssh_run(host_cfg,cmd,run_fn=None,timeout=30):
    if type(cmd) is not str or not cmd.strip() or len(cmd)>1000 or '\0' in cmd:raise ValueError('invalid ssh command')
    argv=ssh_argv(host_cfg)+[cmd]
    import subprocess
    fn=run_fn or subprocess.run
    p=fn(argv,input='',capture_output=True,text=True,timeout=timeout)
    return p.returncode,(p.stdout or '')[:4000],(p.stderr or '')[:1000]


def ssh_copy(host_cfg,direction,remote_path,local_path,work_root,run_fn=None,timeout=60):
    host,user,port=_ssh_target(host_cfg)
    if direction not in ('get','put'):raise ValueError('invalid direction')
    if type(remote_path) is not str or not remote_path.strip() or len(remote_path)>500:
        raise ValueError('invalid remote path')
    if remote_path.startswith(('-', '~')) or any(c in remote_path for c in '\0\r\n:;&|`$()<>*?[]{}\'"\\') or '..' in remote_path.split('/'):
        raise ValueError('invalid remote path')
    if any(ch.isspace() for ch in remote_path):
        raise ValueError('invalid remote path')
    allowed_roots=host_cfg.get('allowed_paths')
    unrestricted=host_cfg.get('allow_unrestricted_paths') is True
    if not isinstance(allowed_roots,list) or not any(isinstance(p,str) and p.strip() for p in allowed_roots):
        if not unrestricted:
            raise PermissionError('allowed_paths required')
    else:
        if not any(remote_path==p or remote_path.startswith(p.rstrip('/')+'/') for p in allowed_roots if isinstance(p,str) and p.strip()):
            raise PermissionError('remote path outside whitelist')
    root=work_root.resolve();loc=local_path.resolve()
    if not loc.is_relative_to(root) or loc==root or '.hermes' in loc.parts:raise PermissionError('unsafe local path')
    if direction=='put' and not loc.is_file():raise FileNotFoundError(loc)
    loc.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    remote=f'{user}@{host}:{remote_path}'
    src,dst=(remote,str(loc)) if direction=='get' else (str(loc),remote)
    argv=['scp','-o','BatchMode=yes','-o','ConnectTimeout=10','-o','StrictHostKeyChecking=yes','-P',str(port),src,dst]
    import subprocess
    fn=run_fn or subprocess.run
    p=fn(argv,input='',capture_output=True,text=True,timeout=timeout)
    return p.returncode,(p.stderr or p.stdout or '')[:1000]


def peer(s):
    return struct.unpack('3i',s.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]


def _browser_raw(plan,conf):
    allow_same = conf.get('broker_allow_same_uid') is True
    uid=int(conf['broker_uid']) if 'broker_uid' in conf else (os.getuid() if allow_same else 0)
    if uid<=0 or (uid==os.getuid() and not allow_same):raise PermissionError()
    sock_path=str(conf.get('browser_sock') or os.environ.get('RELAY_BROWSER_SOCK') or '/run/taemong/browser.sock')
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(45);s.connect(sock_path)
        if peer(s)!=uid:raise PermissionError()
        s.sendall(json.dumps(plan).encode()+b'\n')
        s.shutdown(socket.SHUT_WR)
        return s.makefile('rb').read(2097152)


def browser(plan,conf):
    return _browser_raw(plan,conf)==b'1'


def browser_data(plan,conf):
    raw=_browser_raw(plan,conf)
    if raw in (b'1',b'0',b''):return raw==b'1'
    return json.loads(raw.decode())
