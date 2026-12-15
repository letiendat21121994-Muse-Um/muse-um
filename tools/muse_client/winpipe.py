"""Restricted Windows named pipes with asyncio Proactor transports."""
from __future__ import annotations

import asyncio
import sys

if sys.platform == "win32":
    from asyncio.windows_utils import BUFSIZE, PipeHandle

    import ntsecuritycon
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32pipe
    import win32security
    import winerror

SYSTEM_SID = "S-1-5-18"


def _current_user_sid():
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    finally:
        token.Close()
    return win32security.ConvertSidToStringSid(sid)


def _allowed_sids(owner):
    return (owner,) if owner == SYSTEM_SID else (owner, SYSTEM_SID)


def _pipe_security():
    owner = _current_user_sid()
    dacl = "".join(f"(A;;FA;;;{sid})" for sid in _allowed_sids(owner))
    attrs = pywintypes.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{owner}D:P{dacl}", win32security.SDDL_REVISION_1
    )
    return attrs


def _verify_server(handle):
    owner = _current_user_sid()
    descriptor = win32security.GetSecurityInfo(
        handle, win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
    )
    actual_owner = descriptor.GetSecurityDescriptorOwner()
    if actual_owner is None or win32security.ConvertSidToStringSid(actual_owner) != owner:
        raise PermissionError("Unexpected Windows daemon pipe owner")
    dacl = descriptor.GetSecurityDescriptorDacl()
    expected = set(_allowed_sids(owner))
    if dacl is None or dacl.GetAceCount() != len(expected):
        raise PermissionError("Unexpected Windows daemon pipe DACL")
    for index in range(dacl.GetAceCount()):
        try:
            ace = dacl.GetAce(index)
        except NotImplementedError as exc:
            raise PermissionError("Unexpected Windows daemon pipe DACL") from exc
        if len(ace) != 3:
            raise PermissionError("Unexpected Windows daemon pipe DACL")
        (kind, flags), mask, sid = ace
        sid = win32security.ConvertSidToStringSid(sid)
        if (kind != win32security.ACCESS_ALLOWED_ACE_TYPE or flags != 0
                or mask != ntsecuritycon.FILE_ALL_ACCESS or sid not in expected):
            raise PermissionError("Unexpected Windows daemon pipe DACL")
        expected.remove(sid)


class PipeServer:
    def __init__(self, loop, protocol_factory, address):
        self._loop = loop
        self._protocol_factory = protocol_factory
        self._address = address
        self._security = _pipe_security()
        self._listener = self._open_pipe(first=True)
        self._task = loop.create_task(self._serve())

    def _open_pipe(self, *, first=False):
        flags = win32pipe.PIPE_ACCESS_DUPLEX | win32con.FILE_FLAG_OVERLAPPED
        if first:
            flags |= win32pipe.FILE_FLAG_FIRST_PIPE_INSTANCE
        handle = win32pipe.CreateNamedPipe(
            self._address, flags,
            win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_REJECT_REMOTE_CLIENTS,
            win32pipe.PIPE_UNLIMITED_INSTANCES, BUFSIZE, BUFSIZE, 0, self._security,
        )
        return PipeHandle(handle.Detach())

    async def _serve(self):
        try:
            while True:
                pipe = self._listener
                try:
                    # Keep the pipe name reserved even when a client disconnects.
                    self._listener = self._open_pipe()
                    try:
                        await self._loop._proactor.accept_pipe(pipe)
                    except OSError as exc:
                        if (isinstance(exc, BrokenPipeError)
                                or getattr(exc, "winerror", None) == winerror.ERROR_NO_DATA):
                            continue
                        raise
                    self._loop._make_duplex_pipe_transport(
                        pipe, self._protocol_factory(), extra={"addr": self._address},
                    )
                    pipe = None
                finally:
                    if pipe is not None:
                        pipe.close()
        except (OSError, pywintypes.error) as exc:
            self._loop.call_exception_handler({"message": "Windows daemon pipe accept failed",
                                               "exception": exc})
        finally:
            self._listener.close()

    async def close(self):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._listener.close()


async def connect(loop, protocol, address):
    # GENERIC_WRITE also grants FILE_CREATE_PIPE_INSTANCE on a named pipe.
    access = (ntsecuritycon.FILE_READ_DATA | ntsecuritycon.FILE_WRITE_DATA
              | ntsecuritycon.READ_CONTROL | ntsecuritycon.SYNCHRONIZE)
    # SECURITY_SQOS_PRESENT with a zero impersonation level is SecurityAnonymous.
    flags = win32con.FILE_FLAG_OVERLAPPED | win32con.SECURITY_SQOS_PRESENT
    delay = 0.001
    while True:
        try:
            handle = win32file.CreateFile(address, access, 0, None, win32con.OPEN_EXISTING,
                                          flags, None)
        except pywintypes.error as exc:
            if exc.winerror != winerror.ERROR_PIPE_BUSY:
                raise OSError(exc.winerror, "Could not open Windows daemon pipe") from exc
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.1)
        else:
            break
    try:
        try:
            _verify_server(handle)
        except pywintypes.error as exc:
            raise PermissionError("Could not verify Windows daemon pipe security") from exc
        pipe = PipeHandle(handle.Detach())
    finally:
        handle.Close()
    try:
        return loop._make_duplex_pipe_transport(pipe, protocol, extra={"addr": address})
    except BaseException:
        pipe.close()
        raise
