"""Windows jobs for subprocess trees; imported only on Windows."""

import ctypes as c
from ctypes import wintypes as w

_kernel = c.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *args):
    fn = getattr(_kernel, name)
    fn.restype, fn.argtypes = result, args
    return fn


class _Limits(c.Structure):
    _fields_ = [(name, typ) for name, typ in (
        ("process_time", c.c_int64), ("job_time", c.c_int64), ("flags", w.DWORD),
        ("working_min", c.c_size_t), ("working_max", c.c_size_t), ("processes", w.DWORD),
        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
    )]


class _Extended(c.Structure):
    _fields_ = [("limits", _Limits), ("io", c.c_uint64 * 6), ("memory", c.c_size_t * 4)]


class _Thread(c.Structure):
    _fields_ = [(name, w.DWORD) for name in ("size", "usage", "tid", "pid", "base", "delta", "flags")]


_create = _api("CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
_configure = _api("SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
_assign = _api("AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
_kill = _api("TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
_close = _api("CloseHandle", w.BOOL, w.HANDLE)
_snapshot = _api("CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD)
_first = _api("Thread32First", w.BOOL, w.HANDLE, c.POINTER(_Thread))
_next = _api("Thread32Next", w.BOOL, w.HANDLE, c.POINTER(_Thread))
_open = _api("OpenThread", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
_owner = _api("GetProcessIdOfThread", w.DWORD, w.HANDLE)
_resume = _api("ResumeThread", w.DWORD, w.HANDLE)


def _resume_child(pid):
    # Popen closes the primary thread handle. The suspended child has not run user code.
    snapshot = _snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snapshot == c.c_void_p(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        entry = _Thread(c.sizeof(_Thread))
        found = _first(snapshot, c.byref(entry))
        while found and entry.pid != pid:
            entry.size = c.sizeof(_Thread)
            found = _next(snapshot, c.byref(entry))
        if not found:
            raise OSError("Suspended process thread not found")
        thread = _open(0x0802, False, entry.tid)  # QUERY_LIMITED_INFORMATION | SUSPEND_RESUME
        if not thread:
            raise c.WinError(c.get_last_error())
        try:
            if _owner(thread) != pid or _resume(thread) != 1:
                raise OSError("Could not resume supervised process")
        finally:
            _close(thread)
    finally:
        _close(snapshot)


def assign(child, suspended):
    job = _create(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    try:
        limits = _Extended()
        limits.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _configure(job, 9, c.byref(limits), c.sizeof(limits)) or not _assign(job, int(child._handle)):
            raise c.WinError(c.get_last_error())
        if suspended:
            _resume_child(child.pid)
        return job
    except BaseException:
        _close(job)
        raise


def terminate(job):
    try:
        _kill(job, 1)
    finally:
        _close(job)  # KILL_ON_JOB_CLOSE is also the fallback.
