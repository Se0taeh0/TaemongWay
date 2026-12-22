"""Read-only status of the owner's machines, collected in parallel without a model call.

The machine list follows the PC's own ssh config, so adding or removing a Host there
is enough. Display names live in data/routes.json: "server_labels": {"host": "name"}.
A null label hides a host.
"""
import base64
import concurrent.futures
import os
import re
import subprocess

ASK = re.compile(r'(?:전체\s*)?서버\s*상태(?:\s*(?:보여|알려)\s*줘)?[?!.]?')
_PROBE = '''echo "UP $(cut -d' ' -f1 /proc/uptime)"
echo "LOAD $(cut -d' ' -f1 /proc/loadavg) $(nproc)"
awk '/^MemTotal/{t=$2}/^MemAvailable/{a=$2}END{print "MEM",t-a,t}' /proc/meminfo
for d in / /workspace; do [ -d "$d" ] && df -kP "$d" | awk -v d="$d" 'NR==2{print "DISK",d,$3,$2}'; done
command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=index,memory.used,memory.total,utilization.gpu --format=csv,noheader,nounits | sed 's/,//g;s/^/GPU /'
exit 0
'''
_PC_PROBE = '''$ProgressPreference='SilentlyContinue'
$o=Get-CimInstance Win32_OperatingSystem
"UP $([int]((Get-Date)-$o.LastBootUpTime).TotalSeconds)"
"MEM $($o.TotalVisibleMemorySize-$o.FreePhysicalMemory) $($o.TotalVisibleMemorySize)"
Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | % { "DISK $($_.DeviceID) $([int64](($_.Size-$_.FreeSpace)/1KB)) $([int64]($_.Size/1KB))" }
'''
_PC = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', 'pc']
_HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


def _run(argv, stdin='', timeout=20):
    """Return (exit code, stdout); 255 means the connection itself failed."""
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'SSH_AUTH_SOCK') if k in os.environ}
    try:
        p = subprocess.run(argv, input=stdin.encode(), capture_output=True, timeout=timeout, env=env)
    except (subprocess.TimeoutExpired, OSError):
        return 255, ''
    return p.returncode, p.stdout.decode('utf-8', 'replace')


def _hosts(config):
    found = []
    for line in config.splitlines():
        word, _, rest = line.strip().partition(' ')
        if word.lower() == 'host':
            found += [h for h in rest.split() if _HOST.fullmatch(h) and h not in found]
    return found


def _render(output):
    lines = []
    for row in output.splitlines():
        kind, *v = row.split()[:5] or ['']
        try:
            if kind == 'UP':
                lines.append(f'- 켜진 지 {float(v[0]) / 86400:.1f}일')
            elif kind == 'LOAD':
                lines.append(f'- CPU 부하 {float(v[0]):.1f} / {int(v[1])}코어')
            elif kind == 'MEM':
                lines.append(f'- 메모리 {int(v[0]) / 1048576:.0f} / {int(v[1]) / 1048576:.0f}GB')
            elif kind == 'DISK':
                used, total = int(v[1]), int(v[2])
                warn = ' ⚠️' if used / total >= .9 else ''
                lines.append(f'- 디스크 {v[0]} {used / total:.0%} 사용, {(total - used) / 1048576:.0f}GB 남음{warn}')
            elif kind == 'GPU':
                used, total, busy = map(int, v[1:4])
                free = ' · 비어 있음' if used < 1000 and busy < 5 else ''
                lines.append(f'- GPU {v[0]}: {used / 1024:.0f} / {total / 1024:.0f}GB, 사용률 {busy}%{free}')
        except (ValueError, IndexError, ZeroDivisionError):
            continue
    return lines


def _block(name, up, lines=()):
    return f'**{"🟢" if up else "🔴"} {name}**\n' + '\n'.join(lines or ['- 켜져 있음' if up else '- 응답 없음'])


def _remote(host, name, run):
    ssh = f'ssh -o BatchMode=yes -o ConnectTimeout=8 {host} '
    # Windows answers `ver`. Its bash would be WSL, whose numbers are not the machine's.
    code, _ = run([*_PC, ssh + 'ver'])
    if code == 0:
        return _block(name, True)
    if code != 255:
        code, out = run([*_PC, ssh + 'bash -s'], _PROBE)
    if code:
        return _block(name, False)
    return _block(name, True, _render(out))


def report(labels=None, run=_run):
    labels = labels or {}
    encoded = base64.b64encode(_PC_PROBE.encode('utf-16-le')).decode()
    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        here = pool.submit(run, ['bash', '-s'], _PROBE)
        pc = pool.submit(run, [*_PC, 'powershell -NoProfile -NonInteractive -EncodedCommand ' + encoded])
        code, config = run([*_PC, r'type .ssh\config'])
        hosts = [h for h in _hosts(config) if labels.get(h, h)] if code == 0 else []
        remote = list(pool.map(lambda h: _remote(h, labels.get(h, h), run), hosts))
        blocks = [_block(labels.get('local', '이 서버'), True, _render(here.result()[1]))]
        pc_code, pc_out = pc.result()
    if labels.get('pc', '내 PC'):
        blocks.append(_block(labels.get('pc', '내 PC'), pc_code != 255, _render(pc_out)))
    if code:
        blocks.append('PC에 연결이 안 돼서, PC를 거치는 서버들은 확인 못 했어.')
    return '\n\n'.join(blocks + remote)
