"""Windows Job Object with KILL_ON_JOB_CLOSE, so child processes (Tesseract, etc.) die
with this process. ctypes, used only when os.name == 'nt'; a no-op everywhere else.

Detached servers started by torch.ps1 (kiwix-serve, RAG, llamafile) must outlive the
script that started them and are not put in this job; their pidfiles are stopped with
a stale-PID process-name check instead.
"""
from __future__ import annotations

import os
from typing import Any

# JobObjectExtendedLimitInformation / JOBOBJECT_BASIC_LIMIT_INFORMATION.LimitFlags
JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

# Held open so the job stays alive until this process exits (then KILL_ON_JOB_CLOSE fires).
_JOB: Any = None


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.argtypes = []
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


class JOBOBJECT_BASIC_LIMIT_INFORMATION(object):
    """Filled in only on Windows; built with ctypes.Structure inside _structs()."""


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(object):
    pass


def _structs():
    import ctypes
    # DWORD must be c_uint32: ctypes.wintypes.DWORD is c_ulong, which is 8 bytes on
    # Linux LP64, so the struct would be 152 bytes here and 144 on Windows (LLP64).

    class BASIC(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class IO(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class EXT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BASIC),
            ("IoInfo", IO),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    return BASIC, EXT


def _attach(k32) -> Any:
    import ctypes

    _, EXT = _structs()
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError("CreateJobObjectW failed")
    info = EXT()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                       ctypes.byref(info), ctypes.sizeof(info)):
        k32.CloseHandle(job)
        raise OSError("SetInformationJobObject failed")
    if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        k32.CloseHandle(job)
        raise OSError("AssignProcessToJobObject failed")
    return job


def attach(*, k32: Any = None, platform: str | None = None) -> Any:
    """Assign this process to a KILL_ON_JOB_CLOSE job (children inherit). No-op off Windows.

    Returns the job handle, or None if this is not Windows or the job could not be created.
    The handle is kept in this module so it is not closed before the process exits.
    """
    global _JOB
    platform = platform or os.name
    if platform != "nt":
        return None
    if _JOB is not None:
        return _JOB
    if k32 is None:
        try:
            _JOB = _attach(_kernel32())
        except Exception:
            return None
        return _JOB
    _JOB = _attach(k32)
    return _JOB
