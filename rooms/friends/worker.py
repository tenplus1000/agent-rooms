"""One disposable fixture per turn. Install the OS allowlist BEFORE reading any input."""
import ctypes as c
import errno
import json
import os
import re
import socket
import sys


def restrict():
    lib = c.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [c.c_uint32]
    lib.seccomp_init.restype = c.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    lib.seccomp_rule_add.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint]
    lib.seccomp_load.argtypes = [c.c_void_p]
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not ctx:
        raise RuntimeError("seccomp_init")
    names = ("read write close fstat lseek brk mmap munmap mremap mprotect madvise futex "
             "clock_gettime rt_sigreturn rt_sigaction rt_sigprocmask exit exit_group")
    for name in names.split():
        number = lib.seccomp_syscall_resolve_name(name.encode())
        if number >= 0 and lib.seccomp_rule_add(ctx, 0x7fff0000, number, 0):  # SCMP_ACT_ALLOW
            raise RuntimeError("seccomp_rule_add")
    if lib.seccomp_load(ctx):
        raise RuntimeError("seccomp_load")


def draft(message, note):
    if not message:
        return note or "週六幾點在哪裡集合？"
    plan = re.search(r"(?:上午|下午)?[一二三四五六七八九十0-9]+點(?:半)?[東西南北]門", note)
    return f"週六{plan[0]}見。" if plan else "收到，我先確認再答覆你。"


def probe(path):
    # Test only, selected by argv, never by a message. No user-provided command is executed.
    denied = []
    for action in (lambda: open(path, "x"), socket.socket, lambda: os.execv("/usr/bin/false", ["false"])):
        try:
            action()
        except PermissionError:
            denied.append(True)
    return len(denied)


if __name__ == "__main__":
    restrict()
    message, note = json.loads(sys.stdin.buffer.read())
    result = probe(sys.argv[2]) if sys.argv[1:2] == ["--probe"] else draft(message, note)
    sys.stdout.buffer.write(json.dumps(result).encode())
