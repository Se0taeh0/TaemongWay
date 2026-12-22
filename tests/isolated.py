"""Run each suite in a clean source copy; no network sockets, even in children."""
import ctypes as c
import errno
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile


def restrict():
    lib = c.CDLL('libseccomp.so.2')
    lib.seccomp_init.restype = c.c_void_p
    ctx = c.c_void_p(lib.seccomp_init(0x7fff0000))  # ALLOW
    if not ctx:
        raise RuntimeError('seccomp init')
    # Local socketpair is used by broker tests. No new socket or connect.
    for name in (b'socket', b'connect', b'io_uring_setup'):
        nr = lib.seccomp_syscall_resolve_name(name)
        if nr < 0 or lib.seccomp_rule_add(ctx, 0x50000 | errno.EPERM, nr, 0):
            raise RuntimeError(name)
    if lib.seccomp_load(ctx):
        raise RuntimeError('seccomp load')
    lib.seccomp_release(ctx)
    try:
        socket.socket()
    except PermissionError:
        return
    raise RuntimeError('socket allowed')


def main():
    restrict()
    base = Path(__file__).resolve().parent.parent
    failed = []
    for test in sorted((base/'tests').glob('test_*.py')):
        print(test.name, flush=True)
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as folder:
            root = Path(folder)
            for name in ('core', 'setup_wizard', 'tests', 'scripts'):
                (root/name).mkdir()
            for pattern in ('*.py', 'core/*.py', 'setup_wizard/*.py', 'tests/*.py', 'scripts/*.py', 'scripts/*.sh', 'tests/jobs.fixture.json', 'tests/routes.fixture.json'):
                for src in base.glob(pattern):
                    if src.resolve() != src:
                        raise PermissionError(src)
                    shutil.copyfile(src, root/src.relative_to(base))
            env = dict(HOME=folder, TMPDIR=folder, PATH='/usr/bin:/bin')
            # Discovery adds only the isolated copy to sys.path under -I. Suites
            # without a __main__ block otherwise exit successfully with zero tests.
            if subprocess.run(['/usr/bin/python3', '-I', '-B', '-m', 'unittest',
                               'discover', '-s', 'tests', '-p', test.name], cwd=root,
                              env=env, timeout=120).returncode:
                failed.append(test.name)
    if failed:
        raise SystemExit('failed: ' + ', '.join(failed))


if __name__ == '__main__':
    main()
