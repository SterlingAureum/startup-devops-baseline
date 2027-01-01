"""Deny network sockets in the Linux test process and its descendants."""
import ctypes as c
import errno
import socket


def offline():
    seccomp = c.CDLL("libseccomp.so.2")
    seccomp.seccomp_init.argtypes = [c.c_uint32]
    seccomp.seccomp_init.restype = c.c_void_p
    seccomp.seccomp_syscall_resolve_name.argtypes = [c.c_char_p]
    seccomp.seccomp_rule_add.argtypes = [c.c_void_p, c.c_uint32, c.c_int, c.c_uint]
    seccomp.seccomp_load.argtypes = [c.c_void_p]
    seccomp.seccomp_release.argtypes = [c.c_void_p]
    seccomp.seccomp_release.restype = None
    allow = 0x7fff0000
    deny = 0x00050000 | errno.EPERM
    ctx = seccomp.seccomp_init(allow)
    if not ctx:
        raise RuntimeError("Cannot initialize the offline test filter")
    try:
        for name in [b"socket", b"connect", b"sendto", b"sendmsg", b"sendmmsg", b"io_uring_setup"]:
            number = seccomp.seccomp_syscall_resolve_name(name)
            if number < 0 or seccomp.seccomp_rule_add(ctx, deny, number, 0):
                raise RuntimeError("Cannot set offline rule for " + name.decode())
        if seccomp.seccomp_load(ctx):
            raise RuntimeError("Cannot apply offline test filter")
    finally:
        seccomp.seccomp_release(ctx)
    try:
        with socket.socket():
            raise RuntimeError("Test process is not offline")
    except PermissionError as exc:
        if exc.errno != errno.EPERM:
            raise
