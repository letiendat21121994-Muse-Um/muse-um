import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tools.muse_client import ipc, winpipe

OWNER = "S-1-5-21-123-456-789-1001"
OTHER = "S-1-5-21-123-456-789-1002"
SYSTEM = "S-1-5-18"
FILE_ALL_ACCESS = 0x1F01FF


class WinError(Exception):
    def __init__(self, winerror):
        self.winerror = winerror


def allow(sid):
    return (0, 0), FILE_ALL_ACCESS, sid


def descriptor(owner, aces):
    dacl = None if aces is None else SimpleNamespace(
        GetAceCount=lambda: len(aces), GetAce=aces.__getitem__,
    )
    return SimpleNamespace(
        GetSecurityDescriptorOwner=lambda: owner,
        GetSecurityDescriptorDacl=lambda: dacl,
    )


class MockedWinPipeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.raw_handle = Mock()
        self.security = SimpleNamespace(
            GetSecurityInfo=Mock(return_value=descriptor(OWNER, [allow(OWNER), allow(SYSTEM)])),
            ConvertSidToStringSid=str,
            ConvertStringSecurityDescriptorToSecurityDescriptor=Mock(return_value=object()),
            SE_FILE_OBJECT=1, OWNER_SECURITY_INFORMATION=1, DACL_SECURITY_INFORMATION=4,
            ACCESS_ALLOWED_ACE_TYPE=0, SDDL_REVISION_1=1,
        )
        self.owner_sid = Mock(return_value=OWNER)
        self.create_file = Mock(return_value=self.raw_handle)
        self.create_pipe = Mock(return_value=self.raw_handle)
        self.pipe_handle = Mock()
        patcher = patch.multiple(
            winpipe, create=True, _current_user_sid=self.owner_sid,
            win32security=self.security, PipeHandle=self.pipe_handle, BUFSIZE=8192,
            pywintypes=SimpleNamespace(error=WinError, SECURITY_ATTRIBUTES=SimpleNamespace),
            winerror=SimpleNamespace(ERROR_PIPE_BUSY=231, ERROR_NO_DATA=232),
            win32file=SimpleNamespace(CreateFile=self.create_file),
            win32pipe=SimpleNamespace(CreateNamedPipe=self.create_pipe, PIPE_ACCESS_DUPLEX=3,
                                      PIPE_TYPE_BYTE=0, PIPE_REJECT_REMOTE_CLIENTS=8,
                                      FILE_FLAG_FIRST_PIPE_INSTANCE=0x80000, PIPE_UNLIMITED_INSTANCES=255),
            win32con=SimpleNamespace(FILE_FLAG_OVERLAPPED=0x40000000, SECURITY_SQOS_PRESENT=0x100000,
                                     OPEN_EXISTING=3),
            ntsecuritycon=SimpleNamespace(FILE_ALL_ACCESS=FILE_ALL_ACCESS, FILE_READ_DATA=1,
                                          FILE_WRITE_DATA=2, READ_CONTROL=0x20000, SYNCHRONIZE=0x100000),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.loop = SimpleNamespace(_make_duplex_pipe_transport=Mock(),
                                    create_task=asyncio.create_task,
                                    _proactor=SimpleNamespace(accept_pipe=AsyncMock(side_effect=self.wait)))

    async def wait(self, _pipe):
        await asyncio.Future()

    async def test_server_creates_restricted_first_and_replacement_instances(self):
        server = winpipe.PipeServer(self.loop, Mock(), "pipe")
        try:
            await asyncio.sleep(0)
            first, next_instance = (call.args for call in self.create_pipe.call_args_list)
            self.assertEqual(first[:7], ("pipe", 0x40080003, 8, 255, 8192, 8192, 0))
            self.assertEqual(next_instance[:7], ("pipe", 0x40000003, 8, 255, 8192, 8192, 0))
            self.assertIs(first[7], next_instance[7])
            self.security.ConvertStringSecurityDescriptorToSecurityDescriptor.assert_called_once_with(
                f"O:{OWNER}D:P(A;;FA;;;{OWNER})(A;;FA;;;{SYSTEM})", 1,
            )
        finally:
            await server.close()

    async def test_client_verifies_the_handle_it_passes_to_asyncio(self):
        transport = await winpipe.connect(self.loop, "protocol", "pipe")
        self.create_file.assert_called_once_with("pipe", 0x120003, 0, None, 3, 0x40100000, None)
        self.security.GetSecurityInfo.assert_called_once_with(self.raw_handle, 1, 5)
        self.pipe_handle.assert_called_once_with(self.raw_handle.Detach.return_value)
        self.loop._make_duplex_pipe_transport.assert_called_once_with(
            self.pipe_handle.return_value, "protocol", extra={"addr": "pipe"},
        )
        self.assertIs(transport, self.loop._make_duplex_pipe_transport.return_value)

    async def test_rejected_handles_never_reach_asyncio(self):
        for owner, aces in [
            (OTHER, [allow(OWNER), allow(SYSTEM)]),
            (OWNER, None),
            (OWNER, []),
            (OWNER, [allow(OWNER), allow("S-1-1-0")]),
            (OWNER, [allow(OWNER), allow(OWNER)]),
            (OWNER, [allow(OWNER), ((1, 0), FILE_ALL_ACCESS, SYSTEM)]),
        ]:
            with self.subTest(owner=owner, aces=aces):
                self.security.GetSecurityInfo.return_value = descriptor(owner, aces)
                with self.assertRaises(PermissionError):
                    await winpipe.connect(self.loop, "protocol", "pipe")
        self.security.GetSecurityInfo.side_effect = WinError(5)
        with self.assertRaises(PermissionError):
            await winpipe.connect(self.loop, "protocol", "pipe")
        self.assertEqual(self.raw_handle.Close.call_count, 7)
        self.raw_handle.Detach.assert_not_called()
        self.loop._make_duplex_pipe_transport.assert_not_called()

    async def test_local_system_owner_uses_one_ace(self):
        self.owner_sid.return_value = SYSTEM
        winpipe._pipe_security()
        self.security.ConvertStringSecurityDescriptorToSecurityDescriptor.assert_called_once_with(
            f"O:{SYSTEM}D:P(A;;FA;;;{SYSTEM})", 1,
        )
        self.security.GetSecurityInfo.return_value = descriptor(SYSTEM, [allow(SYSTEM)])
        await winpipe.connect(self.loop, "protocol", "pipe")


@unittest.skipUnless(sys.platform == "win32", "requires native Windows named pipes")
class NativeWinPipeTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_pipe_round_trips_a_stream(self):
        payload = b"x" * 100_000 + b"\n"

        async def echo(reader, writer):
            try:
                writer.write(await reader.readline())
                await writer.drain()
            finally:
                writer.close()

        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            server = await ipc.start_server(echo, state)
            try:
                reader, writer = await ipc.open_connection(state, 2)
                try:
                    writer.write(payload)
                    await writer.drain()
                    self.assertEqual(await asyncio.wait_for(reader.readline(), 2), payload)
                finally:
                    writer.close()
            finally:
                await ipc.close_server(server, state)
