"""What starter.py needs from Windows itself. Imported on Windows only."""

import asyncio
import ctypes
import os
import secrets
import threading
from ctypes import wintypes

import aiohttp

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_pointer = ctypes.POINTER(ctypes.c_void_p)
for function, result, arguments in (
    (kernel32.CreateJobObjectW, wintypes.HANDLE, (ctypes.c_void_p, wintypes.LPCWSTR)),
    (kernel32.SetInformationJobObject, wintypes.BOOL, (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)),
    (kernel32.AssignProcessToJobObject, wintypes.BOOL, (wintypes.HANDLE, wintypes.HANDLE)),
    (kernel32.GetCurrentProcess, wintypes.HANDLE, ()),
    (kernel32.CloseHandle, wintypes.BOOL, (wintypes.HANDLE,)),
    (kernel32.LocalFree, ctypes.c_void_p, (ctypes.c_void_p,)),
    (kernel32.SetThreadExecutionState, wintypes.DWORD, (wintypes.DWORD,)),
    (advapi32.GetSecurityInfo, wintypes.DWORD, (wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, _pointer, _pointer, _pointer, _pointer, _pointer)),
    (advapi32.OpenProcessToken, wintypes.BOOL, (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))),
    (advapi32.GetTokenInformation, wintypes.BOOL, (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))),
    (advapi32.EqualSid, wintypes.BOOL, (ctypes.c_void_p, ctypes.c_void_p)),
):
    function.restype, function.argtypes = result, arguments


def _checked(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    return ok


class _JobLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("working_set", ctypes.c_size_t * 2), ("processes", wintypes.DWORD),
                ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
                ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


def end_children_with_us() -> None:
    """Puts this process and all that it starts into a job that Windows ends when this process is gone, however it went."""
    job = _checked(kernel32.CreateJobObjectW(None, None))  # never closed: that would end us
    limits = _JobLimits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    _checked(kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
    _checked(kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()))


async def stay_awake(casting, every: float = 5) -> None:
    """Holds off idle sleep during a cast. It counts for this thread, so Windows forgets it when the process ends."""
    while True:
        kernel32.SetThreadExecutionState(0x80000001 if casting() else 0x80000000)  # ES_CONTINUOUS, with ES_SYSTEM_REQUIRED
        await asyncio.sleep(every)


def feed_stdin(reader: asyncio.StreamReader) -> None:
    """asyncio cannot wait for the stdin that Windows gives us, so a thread reads it."""
    loop = asyncio.get_running_loop()

    def pump() -> None:
        try:
            while data := os.read(0, 1 << 16):
                loop.call_soon_threadsafe(reader.feed_data, data)
            loop.call_soon_threadsafe(reader.feed_eof)
        except RuntimeError:  # the loop has ended
            pass

    threading.Thread(target=pump, daemon=True).start()


def is_ours(handle: int) -> bool:
    """Whether what the handle opens was made by a program of this user. Nobody can make something in another user's name."""
    owner, descriptor, token, size = ctypes.c_void_p(), ctypes.c_void_p(), wintypes.HANDLE(), wintypes.DWORD()
    if error := advapi32.GetSecurityInfo(handle, 6, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor)):  # the owner of a kernel object
        raise ctypes.WinError(error)
    try:
        _checked(advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 8, ctypes.byref(token)))  # TOKEN_QUERY
        try:
            us = ctypes.create_string_buffer(256)
            _checked(advapi32.GetTokenInformation(token, 4, us, len(us), ctypes.byref(size)))  # TokenOwner: who owns what we make
            return bool(advapi32.EqualSid(owner, ctypes.cast(us, _pointer)[0]))
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.LocalFree(descriptor)


class OwnPipe(aiohttp.NamedPipeConnector):
    """The way to the relay's named pipe. Other users can list the names of pipes and could open one with the name of a relay
    that has just ended, so every relay gets a new name, and nothing is sent before the pipe proves to be ours."""

    def __init__(self) -> None:
        super().__init__(self._name())

    @staticmethod
    def _name() -> str:
        return rf"\\.\pipe\beamos-{secrets.token_hex(16)}"

    def renew(self) -> str:
        self._path = self._name()
        return self._path

    async def _create_connection(self, req, traces, timeout):
        protocol = await super()._create_connection(req, traces, timeout)
        try:
            if not is_ours(protocol.transport.get_extra_info("pipe").handle):
                raise aiohttp.ClientConnectionError("the pipe belongs to somebody else")
        except BaseException:  # also when Windows does not say whose it is
            protocol.close()
            raise
        return protocol
