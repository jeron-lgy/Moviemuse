"""Create FFmpeg inside a private Windows job, without a spawn/assign race.

The worker alone owns the non-inheritable job handle. Windows closes it even on
TerminateProcess or os._exit. Never look up or terminate a process by saved PID.
"""

from __future__ import annotations

import ctypes as c
import msvcrt
import os
import shutil
import subprocess
import _winapi
from contextlib import ExitStack
from ctypes import wintypes as w


class _Limits(c.Structure):
    _fields_ = [
        ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
        ("min_ws", c.c_size_t), ("max_ws", c.c_size_t), ("active", w.DWORD),
        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
        ("io_counters", c.c_uint64 * 6), ("memory_limits_and_peaks", c.c_size_t * 4),
    ]


class _StartupInfoEx(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("geometry", w.DWORD * 7), ("flags", w.DWORD), ("show", w.WORD),
        ("reserved_size", w.WORD), ("reserved_data", w.LPVOID),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE), ("attributes", w.LPVOID),
    ]


class _ProcessInfo(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


_kernel = c.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *args):
    fn = getattr(_kernel, name)
    fn.argtypes, fn.restype = args, result
    return fn


_create_job = _api("CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
_set_limits = _api("SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
_init = _api("InitializeProcThreadAttributeList", w.BOOL, w.LPVOID, w.DWORD, w.DWORD, c.POINTER(c.c_size_t))
_update = _api("UpdateProcThreadAttribute", w.BOOL, w.LPVOID, w.DWORD, c.c_size_t,
               w.LPVOID, c.c_size_t, w.LPVOID, w.LPVOID)
_delete = _api("DeleteProcThreadAttributeList", None, w.LPVOID)
_create = _api("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID, w.BOOL,
               w.DWORD, w.LPVOID, w.LPCWSTR, c.POINTER(_StartupInfoEx), c.POINTER(_ProcessInfo))

_JOB_LIST = 0x0002000D
_HANDLE_LIST = 0x00020002
_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_STARTUPINFO_PRESENT = 0x80000


def _check(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


class WindowsEncoder:
    """The small Popen interface used by the shared encoder and cancellation path."""

    def __init__(self, command: list[str]):
        # Use the executable checked by Worker readiness. CreateProcessW with
        # lpApplicationName=None searches System32 before the configured PATH.
        configured = os.getenv("FFMPEG_BIN") or command[0]
        executable = shutil.which(configured)
        if not executable:
            raise FileNotFoundError("找不到已配置的 FFmpeg")
        executable = os.path.abspath(executable)
        command = [executable, *command[1:]]
        self.args = command
        with ExitStack() as cleanup, ExitStack() as startup:
            job = subprocess.Handle(_check(_create_job(None, None)))
            cleanup.callback(job.Close)
            limits = _Limits(flags=_KILL_ON_JOB_CLOSE)
            _check(_set_limits(job, 9, c.byref(limits), c.sizeof(limits)))  # JobObjectExtendedLimitInformation

            read_fd, write_fd = os.pipe()
            startup.callback(os.close, write_fd)
            self.stderr = cleanup.enter_context(os.fdopen(read_fd, "rb"))
            null = startup.enter_context(open(os.devnull, "r+b"))
            handles = (w.HANDLE * 2)(msvcrt.get_osfhandle(null.fileno()), msvcrt.get_osfhandle(write_fd))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            jobs = (w.HANDLE * 1)(int(job))
            size = c.c_size_t()
            _init(None, 2, 0, c.byref(size))
            attributes = c.create_string_buffer(size.value)
            _check(_init(attributes, 2, 0, c.byref(size)))
            startup.callback(_delete, attributes)
            for key, values in ((_HANDLE_LIST, handles), (_JOB_LIST, jobs)):
                _check(_update(attributes, 0, key, values, c.sizeof(values), None, None))

            info = _StartupInfoEx(cb=c.sizeof(_StartupInfoEx), flags=subprocess.STARTF_USESTDHANDLES,
                                  stdin=handles[0], stdout=handles[0], stderr=handles[1],
                                  attributes=c.addressof(attributes))
            child = _ProcessInfo()
            flags = subprocess.CREATE_NO_WINDOW | _EXTENDED_STARTUPINFO_PRESENT
            cmdline = c.create_unicode_buffer(subprocess.list2cmdline(command))
            _check(_create(executable, cmdline, None, None, True, flags, None, None, c.byref(info), c.byref(child)))
            _winapi.CloseHandle(child.thread)
            self.pid = child.pid
            self._process = subprocess.Handle(child.process)
            self._job = job
            cleanup.pop_all()

    def poll(self):
        if _winapi.WaitForSingleObject(self._process, 0) == _winapi.WAIT_OBJECT_0:
            return _winapi.GetExitCodeProcess(self._process)
        return None

    def wait(self, timeout=None):
        ms = _winapi.INFINITE if timeout is None else max(0, int(timeout * 1000))
        if _winapi.WaitForSingleObject(self._process, ms) == _winapi.WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return _winapi.GetExitCodeProcess(self._process)

    def terminate(self):
        try:
            _winapi.TerminateProcess(self._process, 1)
        except PermissionError:
            if self.poll() is None:
                raise

    kill = terminate
