"""Dynamic model catalog discovery and unified reasoning effort resolution."""
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

PROVIDERS = (
    ('c', 'claude', 'Claude', ('claude',)),
    ('g', 'gemini', 'Gemini (AGY)', ('agy', 'gemini')),
    ('x', 'codex', 'Codex', ('codex',)),
)
PROVIDER_BY_CODE = {code: (pid, label, engines) for code, pid, label, engines in PROVIDERS}

REASONING_LEVELS = (
    ('default', '기본 (모델 기본값)'),
    ('low', 'Low (낮음)'),
    ('medium', 'Medium (보통)'),
    ('high', 'High (높음)'),
    ('xhigh', 'XHigh (매우 높음)'),
    ('max', 'Max (최대)'),
)
VALID_REASONING = ('low', 'medium', 'high', 'xhigh', 'max')
_REASONING_ALIASES = {
    'default': 'default',
    'auto': 'default',
    'off': 'default',
    'none': 'default',
    'reset': 'default',
    '기본': 'default',
    '기본값': 'default',
    '해제': 'default',
    'low': 'low',
    '낮음': 'low',
    'medium': 'medium',
    'med': 'medium',
    '보통': 'medium',
    '중간': 'medium',
    'high': 'high',
    '높음': 'high',
    'xhigh': 'xhigh',
    'extra': 'xhigh',
    '매우높음': 'xhigh',
    '최상': 'xhigh',
    'max': 'max',
    '최대': 'max',
}

_CLAMP_PREF = {
    'low': ('low', 'medium', 'high', 'xhigh', 'max'),
    'medium': ('medium', 'low', 'high', 'xhigh', 'max'),
    'high': ('high', 'medium', 'xhigh', 'max', 'low'),
    'xhigh': ('xhigh', 'high', 'max', 'medium', 'low'),
    'max': ('max', 'xhigh', 'high', 'medium', 'low'),
}

_AGY_SUFFIX_RE = re.compile(r'^(.*?)-(none|low|medium|high|xhigh|max)$')
_AGY_LABEL_SUFFIX_RE = re.compile(r'\s*\((?:None|Low|Medium|High|XHigh|Max)\)\s*$', re.I)
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')

# Built-in fallback AGY variant families so effort suffix resolution works even
# before `agy models` is fetched or in offline environments.
_DEFAULT_AGY_FAMILIES = {
    'gemini-4-neon': ('Gemini 4 Neon', ('low', 'medium', 'high', 'xhigh')),
    'gemini-4-carbon': ('Gemini 4 Carbon', ('low', 'medium', 'high')),
    'gemini-4-hydrogen': ('Gemini 4 Hydrogen', ('low', 'medium', 'high', 'xhigh')),
    'claude-opus-5-5': ('Claude Opus 5.5 (AGY)', ('low', 'medium', 'high')),
    'claude-sonnet-5-5': ('Claude Sonnet 5.5 (AGY)', ('low', 'medium', 'high')),
}

_cache_lock = threading.Lock()
_agy_cache = {'ts': 0.0, 'path': '', 'data': None}
_claude_cache = {'mtime': 0.0, 'path': '', 'data': None}
_codex_cache = {'mtime': 0.0, 'path': '', 'data': None}
_AGY_CACHE_TTL = 600.0
_AGY_FAIL_TTL = 30.0
_CLAUDE_BARE_ALIASES = {'opus', 'sonnet', 'haiku', 'fable'}


def normalize_reasoning(text):
    """Return normalized reasoning key ('default'|'low'|'medium'|'high'|'xhigh'|'max') or None."""
    raw = re.sub(r'\s+', '', str(text or '').strip().casefold())
    return _REASONING_ALIASES.get(raw)


def reasoning_label(val):
    key = val if val in VALID_REASONING else 'default'
    for k, lbl in REASONING_LEVELS:
        if k == key:
            return lbl
    return key


def provider_code_for_engine(engine):
    for code, _pid, _lbl, engines in PROVIDERS:
        if engine in engines:
            return code
    return ''


def agy_base_model(model):
    m = _AGY_SUFFIX_RE.match(str(model or ''))
    return m.group(1) if m else str(model or '')


def _pick_closest(eff, supported):
    if not eff or not supported:
        return ''
    sup_set = set(supported)
    if eff in sup_set:
        return eff
    for cand in _CLAMP_PREF.get(eff, (eff,)):
        if cand in sup_set:
            return cand
    return supported[0]


def _load_claude_catalog(home):
    cat_dir = Path(home) / '.claude' / 'cache' / 'model-catalog'
    if not cat_dir.is_dir():
        return []
    candidates = []
    for p in cat_dir.glob('*.json'):
        try:
            if p.is_symlink() or not p.is_file():
                continue
            st = p.stat()
            if st.st_size > 2_000_000:
                continue
            candidates.append((st.st_mtime, str(p), p))
        except OSError:
            continue
    if not candidates:
        return []
    mtime, path_str, newest = max(candidates)
    with _cache_lock:
        if _claude_cache['path'] == path_str and _claude_cache['mtime'] == mtime and _claude_cache['data'] is not None:
            return list(_claude_cache['data'])
    out = []
    try:
        raw = json.loads(newest.read_text(encoding='utf-8'))
        models = raw.get('catalog', {}).get('config', {}).get('models', [])
        for m in models:
            mid = str(m.get('id') or '').strip()
            if not mid:
                continue
            name = str(m.get('name') or mid).strip()
            billing = m.get('billing')
            if billing == 'usage_credits':
                name = f'{name} (크레딧)'
            rt = m.get('runtime') if isinstance(m.get('runtime'), dict) else {}
            effs = rt.get('effort_levels')
            if isinstance(effs, list) and effs:
                effs = tuple(str(x) for x in effs if str(x) in VALID_REASONING)
            else:
                effs = None
            out.append({
                'engine': 'claude',
                'model': mid,
                'label': name,
                'effort_levels': effs,
                'billing': billing,
            })
    except Exception:
        return []
    with _cache_lock:
        _claude_cache.update(mtime=mtime, path=path_str, data=tuple(out))
    return out


def _load_codex_catalog(home):
    path = Path(home) / '.codex' / 'models_cache.json'
    try:
        if path.is_symlink() or not path.is_file():
            return []
        st = path.stat()
        if st.st_size > 5_000_000:
            return []
        mtime = st.st_mtime
    except OSError:
        return []
    path_str = str(path)
    with _cache_lock:
        if _codex_cache['path'] == path_str and _codex_cache['mtime'] == mtime and _codex_cache['data'] is not None:
            return list(_codex_cache['data'])
    out = []
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        for m in raw.get('models', []):
            slug = str(m.get('slug') or '').strip()
            if not slug:
                continue
            vis = str(m.get('visibility') or 'list')
            name = str(m.get('display_name') or slug).strip()
            effs_raw = m.get('supported_reasoning_levels') or []
            effs = tuple(
                str(e.get('effort'))
                for e in effs_raw
                if isinstance(e, dict) and e.get('effort')
            ) or VALID_REASONING
            out.append({
                'engine': 'codex',
                'model': slug,
                'label': name,
                'visibility': vis,
                'effort_levels': effs,
            })
    except Exception:
        return []
    with _cache_lock:
        _codex_cache.update(mtime=mtime, path=path_str, data=tuple(out))
    return out


def _parse_agy_models_output(text):
    """Parse `agy models` stdout into deduplicated base model entries."""
    cleaned = _ANSI_RE.sub('', text or '')
    entries = []
    by_base = {}
    for raw_line in cleaned.splitlines():
        line = raw_line.split('\r')[-1].strip()
        if not line or line.startswith('Fetching '):
            continue
        m = re.match(r'^([a-zA-Z0-9._-]{2,64})(?:\t+|\s{2,})(.+)$', line)
        if not m:
            continue
        slug, label = m.group(1).strip(), m.group(2).strip()
        sm = _AGY_SUFFIX_RE.match(slug)
        if sm:
            base, suf = sm.group(1), sm.group(2)
            base_label = _AGY_LABEL_SUFFIX_RE.sub('', label).strip() or base
            if base.startswith('claude-') and '(AGY)' not in base_label:
                base_label = f'{base_label} (AGY)'
            rec = by_base.get(base)
            if rec is None:
                rec = {
                    'engine': 'agy',
                    'base': base,
                    'model': slug,
                    'label': base_label,
                    'variants': {},
                }
                by_base[base] = rec
                entries.append(rec)
            rec['variants'][suf] = slug
        else:
            if slug in by_base:
                continue
            rec = {
                'engine': 'agy',
                'base': slug,
                'model': slug,
                'label': label,
                'variants': {},
            }
            by_base[slug] = rec
            entries.append(rec)
    for rec in entries:
        variants = rec['variants']
        if variants:
            for pref in ('high', 'medium', 'low', 'xhigh', 'max'):
                if pref in variants:
                    rec['model'] = variants[pref]
                    break
    return entries


def _load_agy_catalog(path_env, env=None, force=False):
    agy_bin = shutil.which('agy', path=path_env) if path_env else shutil.which('agy')
    if not agy_bin:
        return []
    now = time.monotonic()
    with _cache_lock:
        if not force and _agy_cache['path'] == agy_bin and _agy_cache['data'] is not None:
            ttl = _AGY_CACHE_TTL if _agy_cache['data'] else _AGY_FAIL_TTL
            if (now - _agy_cache['ts']) < ttl:
                return [dict(x, variants=dict(x.get('variants') or {})) for x in _agy_cache['data']]
    try:
        run_env = dict(env) if env else dict(os.environ)
        if path_env:
            run_env['PATH'] = path_env
        p = subprocess.run([agy_bin, 'models'], capture_output=True, text=True, timeout=10, env=run_env)
        if p.returncode != 0:
            with _cache_lock:
                _agy_cache.update(ts=now, path=agy_bin, data=())
            return []
        parsed = _parse_agy_models_output(p.stdout)
    except Exception:
        with _cache_lock:
            _agy_cache.update(ts=now, path=agy_bin, data=())
        return []
    with _cache_lock:
        _agy_cache.update(ts=now, path=agy_bin, data=tuple(parsed))
    return [dict(x, variants=dict(x.get('variants') or {})) for x in parsed]


def _agy_variants_map(path_env=None, env=None):
    variants_map = {base: {s: f'{base}-{s}' for s in sufs} for base, (_lbl, sufs) in _DEFAULT_AGY_FAMILIES.items()}
    for item in _load_agy_catalog(path_env, env=env):
        if item.get('variants'):
            variants_map[item['base']] = dict(item['variants'])
    return variants_map


def _is_gemini_picker_model(base):
    b = str(base or '').casefold()
    return b.startswith('gemini-') and 'orchestrator' not in b


def list_provider_models(provider_code, conf, home=None, path_env=None, env=None):
    """Return all selectable models for provider ('c'|'g'|'x') as list of dicts."""
    home = Path(home) if home is not None else Path.home()
    choices = conf.get('choices') if isinstance(conf, dict) else []
    choices = choices if isinstance(choices, list) else []
    out = []
    seen = set()

    if provider_code == 'c':
        live_claude = _load_claude_catalog(home)
        for item in live_claude:
            key = ('claude', item['model'])
            if key not in seen:
                seen.add(key)
                out.append({'engine': 'claude', 'model': item['model'], 'label': item['label']})
        for c in choices:
            if isinstance(c, dict) and c.get('engine') == 'claude' and c.get('model'):
                mod = str(c['model'])
                if live_claude and mod in _CLAUDE_BARE_ALIASES:
                    continue
                if ('claude', mod) not in seen:
                    seen.add(('claude', mod))
                    out.append({'engine': 'claude', 'model': mod, 'label': mod})
        if not out:
            for mod, lbl in (('opus', 'Opus'), ('sonnet', 'Sonnet'), ('haiku', 'Haiku')):
                out.append({'engine': 'claude', 'model': mod, 'label': lbl})
        return out

    if provider_code == 'g':
        seen_bases = set()
        for item in _load_agy_catalog(path_env, env=env):
            base = item['base']
            if not _is_gemini_picker_model(base):
                continue
            if base not in seen_bases:
                seen_bases.add(base)
                seen.add(('agy', item['model']))
                out.append({
                    'engine': 'agy',
                    'model': item['model'],
                    'base': base,
                    'label': item['label'],
                    'variants': dict(item.get('variants') or {}),
                })
        for c in choices:
            if not isinstance(c, dict) or c.get('engine') not in ('agy', 'gemini') or not c.get('model'):
                continue
            eng = c['engine']
            mod = str(c['model'])
            if eng == 'agy':
                base = agy_base_model(mod)
                if not _is_gemini_picker_model(base) or base in seen_bases:
                    continue
                seen_bases.add(base)
                lbl = _DEFAULT_AGY_FAMILIES.get(base, (base, ()))[0]
                out.append({'engine': 'agy', 'model': mod, 'base': base, 'label': lbl})
            else:
                if ('gemini', mod) not in seen:
                    seen.add(('gemini', mod))
                    out.append({'engine': 'gemini', 'model': mod, 'label': f'{mod} (API)'})
        if not out:
            for base, (lbl, sufs) in _DEFAULT_AGY_FAMILIES.items():
                if not _is_gemini_picker_model(base):
                    continue
                pref = 'high' if 'high' in sufs else sufs[0]
                out.append({'engine': 'agy', 'model': f'{base}-{pref}', 'base': base, 'label': lbl})
        return out

    if provider_code == 'x':
        for item in _load_codex_catalog(home):
            if item.get('visibility') == 'hide':
                continue
            key = ('codex', item['model'])
            if key not in seen:
                seen.add(key)
                out.append({'engine': 'codex', 'model': item['model'], 'label': item['label']})
        for c in choices:
            if isinstance(c, dict) and c.get('engine') == 'codex' and c.get('model'):
                mod = str(c['model'])
                if ('codex', mod) not in seen:
                    seen.add(('codex', mod))
                    out.append({'engine': 'codex', 'model': mod, 'label': mod})
        if not out:
            out.append({'engine': 'codex', 'model': 'gpt-5', 'label': 'gpt-5'})
        return out

    return []


def resolve_claude_effort(model, eff, home=None):
    if eff not in VALID_REASONING:
        return ''
    home = Path(home) if home is not None else Path.home()
    for item in _load_claude_catalog(home):
        if item['model'] == model:
            effs = item.get('effort_levels')
            if effs is None:
                return ''
            return _pick_closest(eff, effs)
    return eff


def resolve_codex_effort(model, eff, home=None):
    if eff not in VALID_REASONING:
        return ''
    home = Path(home) if home is not None else Path.home()
    for item in _load_codex_catalog(home):
        if item['model'] == model:
            effs = [x for x in (item.get('effort_levels') or ()) if x in VALID_REASONING]
            return _pick_closest(eff, effs or VALID_REASONING)
    return eff


def resolve_agy_model(model, eff, path_env=None, env=None, variants_map=None):
    """Resolve AGY concrete model slug and CLI --effort flag from base/suffixed model + global effort."""
    mod = str(model or 'gemini-4-neon-high')
    base = agy_base_model(mod)
    vmap = variants_map if variants_map is not None else _agy_variants_map(path_env=path_env, env=env)
    variants = vmap.get(base)
    if variants:
        if eff in VALID_REASONING:
            picked = _pick_closest(eff, tuple(variants.keys()))
            if picked and picked in variants:
                return variants[picked], ''
        if mod in variants.values():
            return mod, ''
        for pref in ('high', 'medium', 'low', 'xhigh', 'max'):
            if pref in variants:
                return variants[pref], ''
        return next(iter(variants.values())), ''
    if eff in ('none', *VALID_REASONING) and not _AGY_SUFFIX_RE.match(mod):
        return mod, eff
    return mod, ''


def reset_caches():
    with _cache_lock:
        _agy_cache.update(ts=0.0, path='', data=None)
        _claude_cache.update(mtime=0.0, path='', data=None)
        _codex_cache.update(mtime=0.0, path='', data=None)
