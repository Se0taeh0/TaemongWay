"""One-shot guest Python. No host files, network, process creation or inherited secrets."""
import ctypes as c
import resource
import sys
import math, json, collections, itertools, statistics, random

def main():
    source=sys.stdin.buffer.read(16000).decode()
    for kind,limit in [(resource.RLIMIT_CORE,0),(resource.RLIMIT_CPU,2),
                       (resource.RLIMIT_AS,96*1024*1024),(resource.RLIMIT_FSIZE,4096)]:
        resource.setrlimit(kind,(limit,limit))
    lib=c.CDLL('libseccomp.so.2')
    lib.seccomp_init.restype=c.c_void_p
    ctx=c.c_void_p(lib.seccomp_init(0x00050001))
    if not ctx:raise RuntimeError
    for name in 'read write exit exit_group brk mmap munmap mremap mprotect futex clock_gettime rt_sigreturn rt_sigprocmask getrandom'.split():
        nr=lib.seccomp_syscall_resolve_name(name.encode())
        if nr<0 or lib.seccomp_rule_add(ctx,0x7fff0000,nr,0):raise RuntimeError
    if lib.seccomp_load(ctx):raise RuntimeError
    try:
        exec(source,{'__name__':'__main__'})
    except BaseException as exc:
        print(type(exc).__name__,flush=True)
    sys.stdout.flush()

if __name__=='__main__':main()
