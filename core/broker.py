"""Playwright browser broker + origin-locked password vault insertion.

Supports both separate-UID hardened mode and same-UID user-service mode
(`allow_same_uid=True`, owner-only 0600 Unix socket). Never exposes stored
passwords to the agent or logs.
"""
import base64
import ipaddress
import json
import os
import socket
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from adapters import origin, peer  # noqa: E402
import vault_store  # noqa: E402


def _page_parts(page_url):
    u = urllib.parse.urlsplit(page_url)
    if u.scheme != 'https' or u.port is not None or u.username is not None or u.password is not None or not u.hostname:
        raise PermissionError()
    return origin('https://' + u.hostname), u.path


def _bad_ip(ip):
    if getattr(ip, 'ipv4_mapped', None) is not None and _bad_ip(ip.ipv4_mapped):
        return True
    return not ip.is_global


def _sockets_blocked():
    try:
        with socket.socket():
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def _check_free_url(page_url, *, allow_port=False):
    u = urllib.parse.urlsplit(str(page_url or ''))
    if u.scheme != 'https' or (not allow_port and u.port is not None) or u.username is not None or u.password is not None or not u.hostname:
        raise PermissionError()
    h = u.hostname.lower().rstrip('.')
    if h in ('localhost', 'ip6-localhost') or h.endswith(('.local', '.internal')):
        raise PermissionError()
    try:
        ip = ipaddress.ip_address(h)
        if _bad_ip(ip):
            raise PermissionError()
    except ValueError:
        try:
            infos = socket.getaddrinfo(h, None)
            if not infos:
                raise PermissionError()
            for _, _, _, _, sa in infos:
                ip = ipaddress.ip_address(sa[0].split('%')[0])
                if _bad_ip(ip):
                    raise PermissionError()
        except OSError:
            if not _sockets_blocked():
                raise PermissionError()
        except RuntimeError as e:
            if 'network forbidden' not in str(e):
                raise
    port = u.port
    norm = f'https://{h}:{port}' if (allow_port and port and port != 443) else origin('https://' + u.hostname)
    return norm, u.path


class Viewer:
    def __init__(self, browser, sites, data_dir=None, persistent_ctx=None):
        self.browser = browser
        self.sites = sites
        self.data_dir = Path(data_dir) if data_dir else (Path(__file__).resolve().parent.parent / 'data')
        self._persistent_ctx = persistent_ctx
        self.ctx = persistent_ctx
        self.page = None
        self.key = None
        self._route_guarded = False
        if persistent_ctx is not None:
            self._attach_persistent_route_guard(persistent_ctx)

    def _attach_persistent_route_guard(self, ctx):
        if getattr(self, '_route_guarded', False):
            return
        def restrict_persistent(route):
            u = route.request.url
            if u.startswith(('data:', 'blob:', 'about:')):
                route.continue_()
                return
            try:
                pu = urllib.parse.urlsplit(u)
                if pu.scheme in ('http', 'https') and pu.hostname:
                    h = pu.hostname.lower().rstrip('.')
                    if h in ('localhost', 'ip6-localhost') or h.endswith(('.local', '.internal')):
                        route.abort()
                        return
                    try:
                        ip = ipaddress.ip_address(h)
                        if _bad_ip(ip):
                            route.abort()
                            return
                    except ValueError:
                        pass
            except Exception:
                route.abort()
                return
            route.continue_()
        try:
            ctx.route('**/*', restrict_persistent)
            self._route_guarded = True
        except Exception:
            pass

    def _adopt_active_page(self):
        if self.page is not None and not getattr(self.page, 'is_closed', lambda: False)():
            return self.page
        if self._persistent_ctx is not None:
            pages = [pg for pg in list(self._persistent_ctx.pages) if not getattr(pg, 'is_closed', lambda: False)()]
            if pages:
                self.page = pages[-1]
                return self.page
        return None

    def _mask_vault_fields(self, p):
        """Force any previously vault-filled password inputs back to type=password before read/screenshot."""
        for fr in [p, *(getattr(p, 'frames', []) or [])]:
            if fr is getattr(p, 'main_frame', None):
                continue
            try:
                fr.evaluate("""() => {
                    for (const el of document.querySelectorAll('[data-taemong-vault="1"]')) {
                        if (el.tagName === 'INPUT' && el.type !== 'password') {
                            el.type = 'password';
                        }
                    }
                }""")
            except Exception:
                pass

    def _ensure_open_page(self, key, url, expected, free):
        if self._persistent_ctx is not None:
            self.ctx = self._persistent_ctx
            self._attach_persistent_route_guard(self.ctx)
            if self.page is None or getattr(self.page, 'is_closed', lambda: False)():
                pages = [pg for pg in list(self.ctx.pages) if not getattr(pg, 'is_closed', lambda: False)()]
                self.page = pages[0] if pages else self.ctx.new_page()
            for extra_p in list(self.ctx.pages):
                if extra_p is not self.page:
                    try:
                        extra_p.close()
                    except Exception:
                        pass
            self.key = key
            self.page.set_default_timeout(15000)
            self.page.goto(url, wait_until='domcontentloaded')
            return
        if self.ctx:
            self.ctx.close()
        self.ctx = self.browser.new_context(no_viewport=True, locale='ko-KR', accept_downloads=False, service_workers='block')
        def restrict(route):
            u = route.request.url
            if free:
                try:
                    _check_free_url(u)
                    route.continue_()
                except Exception:
                    route.abort()
            elif u == expected or u.startswith(expected + '/'):
                route.continue_()
            else:
                route.abort()
        self.ctx.route('**/*', restrict)
        self.page = self.ctx.new_page()
        self.key = key
        self.page.set_default_timeout(10000)
        self.page.goto(url, wait_until='domcontentloaded')

    def act(self, op, key='', expected='', extra=None):
        if op == 'vault_list':
            return {'items': vault_store.list_items(self.data_dir)}
        if op == 'page_info':
            p = self._adopt_active_page()
            if not p:
                return {'url': '', 'title': ''}
            return {'url': str(getattr(p, 'url', '') or ''), 'title': str(p.title() or '')}
        if op == 'vault_fill':
            handle = str(extra or key or '').strip()
            try:
                item = vault_store.resolve_secret(self.data_dir, handle)
            except Exception as exc:
                return {'ok': False, 'reason': str(exc) or '금고 항목을 불러오지 못했습니다.'}
            p = self._adopt_active_page()
            if not p:
                return {'ok': False, 'reason': '열린 브라우저 페이지가 없습니다. 먼저 로그인 페이지를 열어주세요.'}
            allowed_origins = list(item.get('origins') or ([item['origin']] if item.get('origin') else []))
            try:
                p_origin, _ = _check_free_url(p.url, allow_port=True)
            except Exception:
                return {'ok': False, 'reason': '현재 페이지가 유효한 HTTPS 주소가 아닙니다.'}
            if p_origin not in allowed_origins:
                return {'ok': False, 'reason': f"주소 불일치 (현재: {p_origin}, 등록: {', '.join(allowed_origins)})"}
            if expected and expected != 'https://free.invalid' and expected not in allowed_origins:
                return {'ok': False, 'reason': '요청된 사이트 주소와 금고 등록 주소가 다릅니다.'}
            p.bring_to_front()
            otp_code = vault_store.totp_now(item.get('otp_secret') or '') if item.get('otp_secret') else ''
            main_fr = getattr(p, 'main_frame', None)
            frames = [p]
            for fr in getattr(p, 'frames', []) or []:
                if fr is p or fr is main_fr:
                    continue
                try:
                    fr_origin, _ = _check_free_url(getattr(fr, 'url', ''), allow_port=True)
                    if fr_origin in allowed_origins:
                        frames.append(fr)
                except Exception:
                    continue
            js_fill = """([allowed, user, pw, otp]) => {
                if (!allowed.includes(location.origin)) {
                    return {ok: false, reason: '페이지 주소가 변경되어 입력을 중단했습니다.'};
                }
                const vis = el => !!(el && el.offsetWidth > 0 && el.offsetHeight > 0 && !el.disabled && !el.readOnly);
                const isSearchOrNonUser = el => {
                    if (!el) return true;
                    const t = (el.type || '').toLowerCase();
                    if (t === 'search' || (el.getAttribute('role') || '').toLowerCase() === 'searchbox') return true;
                    if (el.closest && el.closest('header, nav, [role="search"], form[role="search"]')) return true;
                    const meta = [el.name, el.id, el.placeholder, el.getAttribute('aria-label'), el.autocomplete].join(' ');
                    return /(?:search|검색|query|keyword|\\bq\\b|captcha|보안문자|자동입력|otp|totp|2fa|mfa|one-time-code|인증번호|인증코드)/i.test(meta);
                };
                const setVal = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                const apply = (el, val) => {
                    el.focus();
                    setVal.call(el, val);
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                };
                const pwFields = Array.from(document.querySelectorAll('input[type="password"]')).filter(vis);
                if (pwFields.length === 1) {
                    const f = pwFields[0];
                    if ((f.autocomplete || '').toLowerCase() === 'new-password') {
                        return {ok: false, reason: '비밀번호 변경/회원가입 칸(new-password)에는 자동 입력하지 않습니다.'};
                    }
                    const scope = f.form || document;
                    const beforePw = el => Boolean(el.compareDocumentPosition(f) & Node.DOCUMENT_POSITION_FOLLOWING);
                    const explicitUsers = [
                        ...scope.querySelectorAll('input[autocomplete="username"]'),
                        ...scope.querySelectorAll('input[type="email"], input[type="tel"]'),
                        ...scope.querySelectorAll('input[name*="email" i], input[name*="user" i], input[name*="id" i], input[name*="login" i], input[name*="phone" i], input[name*="mobile" i], input[id*="email" i], input[id*="user" i], input[id*="id" i], input[id*="login" i], input[id*="phone" i]'),
                    ].filter(el => el !== f && vis(el) && !isSearchOrNonUser(el) && ['text', 'email', 'tel', ''].includes((el.type || '').toLowerCase()));
                    const genericBefore = Array.from(scope.querySelectorAll('input[type="text"], input:not([type])'))
                        .filter(el => el !== f && vis(el) && beforePw(el) && !isSearchOrNonUser(el) && ['text', ''].includes((el.type || '').toLowerCase()));
                    const u = explicitUsers[0] || genericBefore[genericBefore.length - 1] || null;
                    let filledUser = false;
                    if (u && user) {
                        apply(u, user);
                        filledUser = true;
                    }
                    f.dataset.taemongVault = '1';
                    apply(f, pw);
                    if (f.type === 'password' && f.value.length === pw.length) {
                        return {
                            ok: true,
                            stage: 'login',
                            message: filledUser
                                ? '아이디·비밀번호 입력 완료 (로그인 버튼은 확인 후 클릭)'
                                : '비밀번호 입력 완료 (로그인 버튼은 확인 후 클릭)',
                        };
                    }
                    return {ok: false, reason: '비밀번호 입력 검증에 실패했습니다.'};
                }
                if (pwFields.length > 1) {
                    return {ok: false, reason: '비밀번호 칸이 여러 개(회원가입/변경 화면)라 입력을 중단했습니다.'};
                }
                if (otp) {
                    const otpCandidates = [
                        ...document.querySelectorAll('input[autocomplete="one-time-code"]'),
                        ...document.querySelectorAll('input[name*="otp" i], input[name*="totp" i], input[name*="2fa" i], input[name*="code" i], input[id*="otp" i], input[id*="2fa" i], input[placeholder*="인증" i]'),
                    ].filter(el => vis(el) && ['text', 'tel', 'number', ''].includes((el.type || '').toLowerCase()));
                    if (otpCandidates.length === 1) {
                        apply(otpCandidates[0], otp);
                        return {ok: true, stage: 'otp', message: '2차 인증(OTP) 코드 입력 완료'};
                    }
                }
                if (user) {
                    const step1Candidates = [
                        ...document.querySelectorAll('input[autocomplete="username"]'),
                        ...document.querySelectorAll('input[type="email"], input[type="tel"]'),
                        ...document.querySelectorAll('input[name*="email" i], input[name*="user" i], input[name*="id" i], input[name*="login" i], input[name*="phone" i], input[name*="account" i], input[id*="email" i], input[id*="user" i], input[id*="id" i], input[id*="login" i], input[id*="phone" i], input[placeholder*="아이디" i], input[placeholder*="이메일" i], input[placeholder*="전화" i]'),
                    ].filter(el => vis(el) && !isSearchOrNonUser(el) && ['text', 'email', 'tel', ''].includes((el.type || '').toLowerCase()));
                    if (step1Candidates.length >= 1) {
                        apply(step1Candidates[0], user);
                        return {ok: true, stage: 'username_only', message: '1단계 아이디 입력 완료 (다음 버튼 클릭 후 비밀번호 화면에서 다시 금고 입력)'};
                    }
                }
                return {ok: false, reason: '화면에서 로그인 입력칸(아이디·비밀번호)을 찾지 못했습니다.'};
            }"""
            last_reason = '화면에서 로그인 입력칸(아이디·비밀번호)을 찾지 못했습니다.'
            for fr in frames:
                try:
                    res = fr.evaluate(js_fill, [allowed_origins, item['username'], item['password'], otp_code])
                except Exception:
                    continue
                if res is True:
                    return {'ok': True, 'stage': 'login', 'message': '아이디·비밀번호 입력 완료 (로그인 버튼은 확인 후 클릭)'}
                if isinstance(res, dict):
                    if res.get('ok'):
                        return res
                    if res.get('reason'):
                        last_reason = str(res['reason'])
            return {'ok': False, 'reason': last_reason}

        site = self.sites[key]
        free = key == '__free__' and site.get('allow_free') is True
        if free:
            if op == 'vault':
                raise PermissionError()
            if op in ('open', 'goto'):
                _check_free_url(extra)
                url = str(extra)
            else:
                url = getattr(getattr(self, 'page', None), 'url', '')
        else:
            url = site['url']
            if origin(url) != expected:
                raise PermissionError()
        if op == 'open':
            self._ensure_open_page(key, url, expected, free)
        p = self._adopt_active_page() if (free and self._persistent_ctx is not None) else self.page
        if p is None:
            raise PermissionError()
        if free and self._persistent_ctx is not None:
            self.key = key
        p_origin, p_path = _check_free_url(p.url) if free else _page_parts(p.url)
        if not free:
            if self.key != key or self.ctx.pages != [p] or p_origin != expected or p.evaluate('location.origin') != expected:
                raise PermissionError()
        elif self.key != key:
            raise PermissionError()
        p.bring_to_front()
        if op == 'open':
            return True
        if op == 'goto':
            if free:
                _check_free_url(extra)
            elif _page_parts(str(extra))[0] != expected:
                raise PermissionError()
            p.goto(str(extra), wait_until='domcontentloaded')
            return True if free else _page_parts(p.url)[0] == expected
        if op == 'read':
            self._mask_vault_fields(p)
            return (p.inner_text('body') or '')[:4000]
        if op == 'screenshot':
            self._mask_vault_fields(p)
            raw = p.screenshot(type='jpeg', quality=75)
            return {'image_b64': base64.b64encode(raw).decode()}
        if op == 'scroll':
            p.mouse.wheel(0, max(-5000, min(5000, int(extra or 600))))
            return True
        if op == 'click':
            p.locator(site['button']).click()
            return True if free else _page_parts(p.url)[0] == expected
        if op == 'click_sel':
            if not isinstance(extra, str) or not extra.strip():
                raise ValueError()
            loc = p.locator(extra).first
            try:
                is_reveal = loc.evaluate("""el => {
                    const hasPw = Array.from(document.querySelectorAll('input[type="password"]')).some(i => i.value && i.value.length > 0);
                    if (!hasPw) return false;
                    const txt = [el.getAttribute('aria-label'), el.getAttribute('title'), el.id, el.className, el.textContent].join(' ');
                    return /(?:show.?password|reveal.?password|toggle.?password|비밀번호\\s*(?:보기|표시))/i.test(txt);
                }""")
                if is_reveal:
                    raise PermissionError('password reveal blocked')
            except PermissionError:
                raise
            except Exception:
                pass
            loc.click()
            return True if free else _page_parts(p.url)[0] == expected
        if op == 'click_download':
            if not isinstance(extra, str) or not extra.strip():
                raise ValueError()
            dl_dir = self.data_dir / 'downloads'
            dl_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with p.expect_download(timeout=240000) as info:
                p.locator(extra).first.click()
            dl = info.value
            name = Path(dl.suggested_filename or 'download.bin').name
            target = dl_dir / name
            dl.save_as(str(target))
            return {'ok': True, 'path': str(target)}
        if op == 'type_sel':
            if not isinstance(extra, (list, tuple)) or len(extra) != 2:
                raise ValueError()
            sel, val = extra
            if not isinstance(sel, str) or not isinstance(val, str) or 'password' in sel.lower():
                raise PermissionError()
            loc = p.locator(sel).first
            if (loc.get_attribute('type') or '').strip().lower() == 'password':
                raise PermissionError()
            if 'password' in (loc.get_attribute('autocomplete') or '').strip().lower():
                raise PermissionError()
            loc.fill(val)
            return True
        if op != 'vault' or p_path != urllib.parse.urlsplit(url).path or len(p.frames) != 1:
            raise PermissionError()
        item = vault_store.resolve_secret(self.data_dir, key)
        if item['origin'] != expected or not item['password']:
            raise PermissionError()
        # Atomic origin, form and field check at the point of insertion. No submit.
        return p.evaluate("""([url,o,user,pw])=>{
            const u0=new URL(url), u1=new URL(location.href);
            if(u1.origin!==o || u1.pathname!==u0.pathname || location.origin!==o || top!==self)return false;
            const fields=document.querySelectorAll('input[type=password]');
            const f=fields[0], u=document.querySelector('input[autocomplete=username]');
            if(fields.length!==1||!f.form||!u||u.form!==f.form||f.autocomplete==='new-password'||
               !['text','email'].includes(u.type)||!u.offsetWidth||!f.offsetWidth||
               new URL(f.form.action).origin!==o||f.form.method!=='post')return false;
            const setVal=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set;
            for(const [el,val] of [[u,user],[f,pw]]){
                setVal.call(el,val);
                el.dispatchEvent(new Event('input',{bubbles:true}));
                el.dispatchEvent(new Event('change',{bubbles:true}));
            }
            return f.type==='password' && f.value===pw;
        }""", [url, expected, item['username'], item['password']]) is True


def serve(viewer, uid, *, allow_same_uid=False, sock_path=None):
    if uid == 0 or (uid == os.getuid() and not allow_same_uid):
        raise PermissionError()
    sp = Path(sock_path or os.environ.get('RELAY_BROWSER_SOCK') or '/run/taemong/browser.sock')
    sp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sp.is_socket() or sp.exists():
        sp.unlink()
    with socket.socket(socket.AF_UNIX) as server:
        old_umask = os.umask(0o177 if allow_same_uid else 0o117)
        try:
            server.bind(str(sp))
            server.listen(4)
        finally:
            os.umask(old_umask)
        server.settimeout(0.05)
        while True:
            try:
                conn = server.accept()[0]
            except socket.timeout:
                # Sync Playwright only runs route callbacks while it is pumping events;
                # without this, guarded requests hang and pages load forever while idle.
                try:
                    pg = viewer._adopt_active_page()
                    if pg is not None:
                        pg.wait_for_timeout(50)
                except Exception:
                    pass
                continue
            conn.settimeout(None)
            with conn as client:
                try:
                    if peer(client) != uid:
                        continue
                    client.settimeout(20)
                    req = json.loads(client.makefile('rb').readline(8192))
                    ok = viewer.act(*req)
                except Exception as exc:
                    import traceback, sys as _sys
                    print(f'broker act failed op={req[0] if isinstance(req, list) and req else "?"}: {type(exc).__name__}: {exc}', file=_sys.stderr, flush=True)
                    traceback.print_exc(limit=4, file=_sys.stderr)
                    ok = False
                try:
                    if isinstance(ok, dict):
                        client.sendall(json.dumps(ok, ensure_ascii=False).encode() + b'\n')
                    elif isinstance(ok, str):
                        client.sendall(json.dumps({'text': ok}, ensure_ascii=False).encode() + b'\n')
                    else:
                        client.sendall(b'1' if ok else b'0')
                except OSError:
                    pass


def _proxy_reachable(proxy_url):
    try:
        u = urllib.parse.urlsplit(proxy_url)
        host = u.hostname or '127.0.0.1'
        port = u.port or 1080
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


if __name__ == '__main__':
    from playwright.sync_api import sync_playwright
    base = Path(__file__).resolve().parent.parent
    conf_path = Path(os.environ.get('RELAY_BROWSER_CONF', str(base / 'data/browser.json')))
    cfg = json.loads(conf_path.read_text(encoding='utf-8'))
    os.environ.setdefault('DISPLAY', cfg.get('display', ':1'))
    data_dir = Path(cfg.get('data_dir') or (base / 'data'))
    profile_dir = Path(cfg.get('profile_dir') or (data_dir / 'browser-profile'))
    profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    allow_same = bool(cfg.get('allow_same_uid', False))
    relay_uid = int(cfg.get('relay_uid', os.getuid() if allow_same else 0))
    sock_path = cfg.get('sock_path') or os.environ.get('RELAY_BROWSER_SOCK')
    with sync_playwright() as pw:
        proxy_url = cfg.get('proxy', 'socks5://127.0.0.1:1080')
        launch_opts = dict(
            headless=bool(cfg.get('headless', False)),
            chromium_sandbox=bool(cfg.get('chromium_sandbox', False)),
            no_viewport=True,
            locale='ko-KR',
            accept_downloads=True,
            env={k: os.environ[k] for k in ('HOME', 'DISPLAY', 'XAUTHORITY', 'PATH', 'LANG', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR') if k in os.environ},
            args=['--start-maximized', '--lang=ko-KR', '--disable-background-networking',
                  '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'],
        )
        if cfg.get('executable_path'):
            launch_opts['executable_path'] = str(cfg['executable_path'])
        if proxy_url and _proxy_reachable(proxy_url):
            launch_opts['proxy'] = {'server': proxy_url, 'bypass': '<-loopback>'}
        if cfg.get('persistent', True):
            ctx = pw.chromium.launch_persistent_context(str(profile_dir), **launch_opts)
            viewer = Viewer(None, cfg.get('sites', {'__free__': {'allow_free': True}}), data_dir=data_dir, persistent_ctx=ctx)
        else:
            launch_opts.pop('no_viewport', None)
            launch_opts.pop('locale', None)
            launch_opts.pop('accept_downloads', None)
            browser = pw.chromium.launch(**launch_opts)
            viewer = Viewer(browser, cfg.get('sites', {'__free__': {'allow_free': True}}), data_dir=data_dir)
        serve(viewer, relay_uid, allow_same_uid=allow_same, sock_path=sock_path)
