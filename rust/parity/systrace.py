"""Runs a program under ptrace, lists its file-changing system calls inside one directory,
and can SIGKILL it right before the n-th of them. x86_64 Linux only."""

import ctypes
import os
import re
import signal

_libc = ctypes.CDLL(None, use_errno=True)
_libc.ptrace.restype = ctypes.c_long
_libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]

TRACEME, SYSCALL, SETOPTIONS, GET_SYSCALL_INFO = 0, 24, 0x4200, 0x420E
# TRACESYSGOOD | TRACEFORK | TRACEVFORK | TRACECLONE | EXITKILL
OPTIONS = 0x1 | 0x2 | 0x4 | 0x8 | 0x100000
WALL = 0x40000000
AT_FDCWD = -100


class Info(ctypes.Structure):
    _fields_ = [
        ("op", ctypes.c_uint8),
        ("pad", ctypes.c_uint8 * 3),
        ("arch", ctypes.c_uint32),
        ("ip", ctypes.c_uint64),
        ("sp", ctypes.c_uint64),
        ("nr", ctypes.c_uint64),
        ("args", ctypes.c_uint64 * 6),
    ]


def _ptrace(request, pid, address=None, data=None):
    return _libc.ptrace(request, pid, address, data)


def _string(tid, address):
    with open(f"/proc/{tid}/mem", "rb", 0) as memory:
        memory.seek(address)
        return memory.read(4096).split(b"\0")[0].decode("utf-8", "surrogateescape")


def _fd_path(tid, fd):
    try:
        return os.readlink(f"/proc/{tid}/fd/{fd}")
    except OSError:
        return ""


def _at(tid, dirfd, address):
    name = _string(tid, address)
    dirfd = ctypes.c_int32(dirfd & 0xFFFFFFFF).value
    if name.startswith("/") or dirfd == AT_FDCWD:
        return os.path.normpath(os.path.join(os.readlink(f"/proc/{tid}/cwd"), name))
    return os.path.join(_fd_path(tid, dirfd), name)


def _operation(tid, nr, a):
    """(verb, paths) for a call that changes something, else None."""
    if nr in (2, 257):
        path = _at(tid, AT_FDCWD, a[0]) if nr == 2 else _at(tid, a[0], a[1])
        flags = a[1] if nr == 2 else a[2]
        return ("create", [path]) if flags & os.O_CREAT else None
    if nr in (1, 18, 20):
        return "write", [_fd_path(tid, a[0])]
    if nr in (74, 75):
        return "fsync", [_fd_path(tid, a[0])]
    if nr == 91:
        return f"chmod {a[1]:o}", [_fd_path(tid, a[0])]
    if nr == 90:
        return f"chmod {a[1]:o}", [_at(tid, AT_FDCWD, a[0])]
    if nr in (268, 452):
        return f"chmod {a[2]:o}", [_at(tid, a[0], a[1])]
    if nr == 93:
        return f"chown {a[1]}:{a[2]}", [_fd_path(tid, a[0])]
    if nr in (82, 264, 316):
        if nr == 82:
            paths = [_at(tid, AT_FDCWD, a[0]), _at(tid, AT_FDCWD, a[1])]
        else:
            paths = [_at(tid, a[0], a[1]), _at(tid, a[2], a[3])]
        return ("rename", paths) if os.path.lexists(paths[0]) else None
    if nr in (84, 87, 263):
        path = _at(tid, a[0], a[1]) if nr == 263 else _at(tid, AT_FDCWD, a[0])
        # Removing something absent changes nothing (Go tries unlink, then rmdir).
        if not os.path.lexists(path):
            return None
        directory = nr == 84 or (nr == 263 and a[2] & 0x200)
        is_directory = os.path.isdir(path) and not os.path.islink(path)
        if bool(directory) != is_directory:
            return None
        return "remove", [path]
    return None


def _label(root, verb, paths):
    short = [re.sub(r"(restore-mover-)[0-9a-f]+(\.tmp)", r"\1*\2", p[len(root) :]) for p in paths]
    return " ".join([verb, *short])


def run(argv, root, kill_before=None):
    """Returns (operations, exit code or None if killed)."""
    root = os.path.realpath(root)
    main = os.fork()
    if main == 0:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)
        os.dup2(null, 2)
        _ptrace(TRACEME, 0)
        os.execv(argv[0], argv)  # noqa: S606 -- the program under test
    os.waitpid(main, 0)
    _ptrace(SETOPTIONS, main, None, OPTIONS)
    _ptrace(SYSCALL, main)
    operations, code, killed, seen = [], None, False, {main}
    while True:
        try:
            tid, status = os.waitpid(-1, WALL)
        except ChildProcessError:
            return operations, None if killed else code
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            if tid == main:
                code = os.waitstatus_to_exitcode(status)
            continue
        number, deliver = os.WSTOPSIG(status), 0
        if number == signal.SIGTRAP | 0x80:
            info = Info()
            _ptrace(GET_SYSCALL_INFO, tid, ctypes.sizeof(info), ctypes.byref(info))
            if info.op == 1 and not killed:
                found = _operation(tid, info.nr, list(info.args))
                if found and found[1][0].startswith(root):
                    if len(operations) + 1 == kill_before:
                        os.kill(main, signal.SIGKILL)
                        killed = True
                        continue
                    operations.append(_label(root, *found))
        elif number == signal.SIGSTOP and tid not in seen:
            seen.add(tid)
        elif number != signal.SIGTRAP:
            deliver = number
        _ptrace(SYSCALL, tid, None, deliver)
