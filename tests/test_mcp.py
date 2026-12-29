"""Exercise FastMCP's CLI loader, which can choose a different transport from main()."""
import asyncio
import os
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest.mock import patch

from fastmcp import Client
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from microbit_v2_mcp import dap, devices, server, service
from microbit_v2_mcp.manager import DeviceManager


class InspectorTest(unittest.IsolatedAsyncioTestCase):
    async def test_cli_default_transport(self):
        cli = Path(sys.executable).with_name("fastmcp.exe" if os.name == "nt" else "fastmcp")
        params = StdioServerParameters(
            command=str(cli),
            args=["run", "server.py", "--no-banner", "--no-reload", "--stateless"],
            cwd=Path(__file__).resolve().parents[1],
        )
        async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
            result = await client.initialize()
            self.assertEqual(result.serverInfo.name, "microbit-connector")
            tools = {tool.name: tool.inputSchema for tool in (await client.list_tools()).tools}
            no_args = {"get_device_status", "list_devices", "disconnect_device"}
            self.assertEqual(set(tools), no_args | {"connect_device", "flash_program"})
            for name in no_args:
                self.assertFalse(tools[name].get("properties"))
                self.assertFalse(tools[name].get("required"))
            connect = tools["connect_device"]
            self.assertFalse(connect.get("required"))
            self.assertEqual(set(connect["properties"]), {"device_id"})
            flash = tools["flash_program"]
            self.assertEqual(set(flash["properties"]), {"code", "device_id", "check_only"})
            self.assertEqual(flash["required"], ["code"])
            self.assertIs(flash["properties"]["check_only"]["default"], False)
            self.assertIn("实际烧录", flash["properties"]["check_only"]["description"])
            status = await client.call_tool("get_device_status")
            self.assertEqual(status.structuredContent["connection"], "disconnected")


class ToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.board = devices.Board("9906000000000000", "COM7", None)
        self.other = devices.Board("9906000000000001", "COM8", None)
        self.enterContext(patch.object(server, "manager", DeviceManager()))
        self.scan = self.enterContext(patch.object(devices, "discover", return_value=[self.board]))
        self.probe = self.enterContext(patch.object(dap, "open_target"))
        self.full = self.enterContext(patch.object(devices, "flash"))

    async def test_scan_status_connect_disconnect_are_independent(self):
        async with Client(server.mcp) as client:
            before = (await client.call_tool("get_device_status")).data
            self.assertEqual(before["connection"], "disconnected")
            self.assertNotIn("devices", before)
            self.scan.assert_not_called()
            scan = (await client.call_tool("list_devices")).data
            self.assertIsNone(scan["selected_device_id"])
            self.assertEqual(scan["devices"], [dict(**self.board.public(), selected=False)])
            self.assertEqual((await client.call_tool("get_device_status")).data, before)
            self.scan.assert_called_once()
            self.probe.assert_not_called()

            with patch.object(dap, "identify", return_value=("matched", "test")), \
                    patch.object(dap, "read", return_value=b"\xff" * service.load_firmware().fs_size):
                connected = (await client.call_tool("connect_device")).data
            self.assertIsNone(connected["program"])
            self.assertEqual(connected["connection"], "connected")
            self.assertEqual(connected["device_id"], self.board.uid)
            self.assertEqual((await client.call_tool("get_device_status")).data, connected)
            self.assertEqual((await client.call_tool("list_devices")).data["selected_device_id"],
                             self.board.uid)
            self.assertEqual((await client.call_tool("disconnect_device")).data, before)
            self.assertEqual((await client.call_tool("get_device_status")).data, before)
            self.probe.assert_called_once_with(self.board)
            self.full.assert_not_called()

    async def test_check_only_and_bad_arguments_never_access_usb(self):
        async with Client(server.mcp) as client:
            result = await client.call_tool("flash_program", {"code": "print('你好')", "check_only": True})
            self.assertEqual(result.data["status"], "checked")
            self.assertEqual(result.data["bytes"], len("print('你好')".encode()))
            for args in ({"check_ony": True}, {"check_only": "false"}, {"code": "if"}):
                result = await client.call_tool("flash_program", {"code": "pass", **args},
                                                raise_on_error=False)
                self.assertTrue(result.is_error)
        self.scan.assert_not_called()
        self.probe.assert_not_called()
        self.full.assert_not_called()

    async def test_unverified_download_can_be_checked_without_resending(self):
        self.scan.return_value = [devices.Board(self.board.uid, self.board.port, Path("fake-drive"))]
        fw = service.load_firmware()
        code = "print('hello')\r\n"
        data = service.prepare(code, fw)
        image = service.FileSystem.empty(fw.fs_size).with_main(data)
        with patch.object(dap, "identify", side_effect=[("mismatched", None), ("matched", fw.build)]), \
                patch.object(service, "_verify_full",
                             side_effect=service.VerificationIncomplete(self.board.uid, data, "timeout")), \
                patch.object(dap, "read", return_value=image):
            async with Client(server.mcp) as client:
                result = (await client.call_tool("flash_program", {"code": code})).data
                self.assertEqual(result["status"], "unverified")
                self.assertFalse(result["verified"])
                state = (await client.call_tool("get_device_status")).data
                self.assertEqual(state["flash_mode"], "full")
                self.assertIsNone(state["program"])
                self.assertFalse(state["busy"])
                readback = (await client.call_tool("connect_device", {"device_id": result["device_id"]})).data
                self.assertEqual(readback["program"], result["requested_program"])
                self.assertEqual(readback["program"], service.summary(data))
                self.assertEqual(readback["firmware"], "matched")
        self.full.assert_called_once()

    async def test_single_call_download(self):
        async with Client(server.mcp) as client:
            with patch.object(dap, "identify", return_value=("matched", "test")), \
                    patch.object(service, "_incremental", return_value=1) as write:
                result = await client.call_tool("flash_program", {"code": "pass"})
            self.assertEqual(result.data["status"], "written")
            self.assertEqual(result.data["mode"], "incremental")
            self.assertEqual(result.data["device_id"], self.board.uid)
            self.scan.assert_called_once()
            self.probe.assert_called_once_with(self.board)
            write.assert_called_once()
            self.assertEqual(write.call_args.args[2], b"pass")
            self.full.assert_not_called()

    async def test_flash_after_choice_needs_no_connect(self):
        self.scan.return_value = [self.board, self.other]
        async with Client(server.mcp) as client:
            args = {"code": "pass"}
            choices = (await client.call_tool("flash_program", args)).data
            self.assertEqual(choices["status"], "selection_required")
            self.probe.assert_not_called()
            args["device_id"] = choices["devices"][1]["device_id"]
            with patch.object(dap, "identify", return_value=("matched", "test")), \
                    patch.object(service, "_incremental", return_value=1) as write:
                result = await client.call_tool("flash_program", args)
            self.assertEqual(result.data["device_id"], self.other.uid)
            self.assertTrue(result.data["verified"])
            self.probe.assert_called_once_with(self.other)
            write.assert_called_once()
            status = (await client.call_tool("get_device_status")).data
            self.assertEqual(status["device_id"], self.other.uid)
            scan = (await client.call_tool("list_devices")).data
            self.assertTrue(scan["devices"][1]["selected"])

    async def test_choose_board_status_and_disconnect(self):
        async with Client(server.mcp) as client:
            for tool, args in (("flash_program", {"code": "pass"}), ("connect_device", {})):
                self.scan.return_value = []
                self.assertEqual((await client.call_tool(tool, args)).data["status"], "no_device")
                self.scan.return_value = [self.board, self.other]
                choices = (await client.call_tool(tool, args)).data
                self.assertEqual(choices["status"], "selection_required")
                self.assertEqual([b["device_id"] for b in choices["devices"]],
                                 [self.board.uid, self.other.uid])
            scan = await client.call_tool("list_devices")
            self.assertEqual(len(scan.data["devices"]), 2)
            self.probe.assert_not_called()
            with patch.object(dap, "identify", return_value=("mismatched", "test")):
                result = await client.call_tool("connect_device", {"device_id": self.other.uid})
            self.assertEqual(result.data["firmware"], "mismatched")
            self.scan.return_value = [self.board]
            missing = (await client.call_tool("flash_program", {"code": "pass"})).data
            self.assertEqual(missing["status"], "no_device")
            self.assertEqual(missing["device_id"], self.other.uid)
            self.assertFalse(missing["devices"][0]["selected"])
            state = await client.call_tool("disconnect_device")
            self.assertIsNone(state.data["device_id"])
            self.probe.assert_called_once_with(self.other)
            self.full.assert_not_called()

    async def test_failure_after_selection_is_not_a_selection_request(self):
        self.probe.side_effect = dap.ProbeError("通信中断")
        async with Client(server.mcp) as client:
            result = await client.call_tool("flash_program", {"code": "pass"}, raise_on_error=False)
            self.assertTrue(result.is_error)
            state = await client.call_tool("get_device_status")
            self.assertEqual(state.data["last_error"], "通信中断")
            self.full.assert_not_called()

    async def test_live_flash_progress_and_concurrent_status(self):
        # Stop a simulated long write until the client sees its notification
        # and reads status through a second request on the same connection.
        notified = asyncio.Event()
        proceed = Event()
        events = []

        async def progress(percent, total, message):
            events.append((percent, total, message))
            if percent == 38:
                notified.set()

        def simulated_flash(manager, code, device_id, notify):
            with manager.operation(device_id, "flash", fw, notify) as (_, report):
                report(38, "正在全量烧录……")
                if not proceed.wait(timeout=5):
                    raise TimeoutError("状态请求阻塞")
                report(100, "校验完成")
                return {"status": "written"}

        fw = service.load_firmware()
        self.enterContext(patch.object(service, "flash_program", simulated_flash))
        async with Client(server.mcp) as client:
            call = asyncio.create_task(client.call_tool("flash_program", {"code": "pass"},
                                                        progress_handler=progress))
            try:
                await asyncio.wait_for(notified.wait(), timeout=4)
                result = await client.call_tool("get_device_status", timeout=3)
                self.scan.assert_called_once()
                self.assertTrue(result.data["busy"])
                self.assertEqual(result.data["mode"], "flash")
                self.assertEqual(result.data["progress"], 38)
                self.assertEqual(result.data["message"], "正在全量烧录……")
                disconnect = await client.call_tool("disconnect_device", raise_on_error=False)
                self.assertTrue(disconnect.is_error)
                self.assertEqual((await client.call_tool("get_device_status")).data, result.data)
            finally:
                proceed.set()
                await call
            self.assertEqual([e[0] for e in events], [1, 38, 100])
            status = await client.call_tool("get_device_status")
            self.assertFalse(status.data["busy"])
