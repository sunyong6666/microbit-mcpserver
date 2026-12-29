"""Exercise real HEX, MBFS, orchestration and page logic with a simulated nRF52833."""
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from microbit_v2_mcp import dap, devices, firmware, service
from microbit_v2_mcp.filesystem import FileSystem, MAIN, capacity
from microbit_v2_mcp.firmware import PAGE
from microbit_v2_mcp.manager import DeviceManager


class Target:
    Operation = SimpleNamespace(ERASE=1, PROGRAM=2)

    def __init__(self, fw):
        self.memory = firmware._decode(fw.payload)[0]
        self.memory[fw.fs_start:fw.fs_start+fw.fs_size] = FileSystem.empty(fw.fs_size).image
        self.memory_map = self
        self.flash = self
        self.erased = []
        self.halted = False
        self.fail_once = False
        self.resets = 0

    def read_memory_block8(self, address, length):
        return self.memory[address:address+length]

    def get_region_for_address(self, address):
        return self

    def get_page_info(self, address):
        return SimpleNamespace(base_addr=address, size=PAGE)

    get_sector_info = get_page_info

    def init(self, operation):
        self.operation = operation

    def cleanup(self):
        self.operation = None

    def halt(self):
        self.halted = True

    def is_halted(self):
        return self.halted

    reset_and_halt = halt

    def reset(self):
        self.halted = False
        self.resets += 1

    def erase_sector(self, address):
        assert self.halted and self.operation == self.Operation.ERASE
        self.erased.append(address)
        self.memory[address:address+PAGE] = b"\xff" * PAGE

    def program_page(self, address, data):
        assert self.halted and self.operation == self.Operation.PROGRAM and len(data) == PAGE
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("simulated failure")
        self.memory[address:address+PAGE] = data


class FileSystemTest(unittest.TestCase):
    def test_boundaries_and_size(self):
        empty = FileSystem.empty(6 * PAGE)
        self.assertEqual(capacity(6 * PAGE), 20150)
        for size in (1, 116, 117, 118, 243, 244, 5000, 20150):
            data = b"x" * size
            image = empty.with_main(data)
            self.assertEqual(image[1], (size + 9) % 126)
            self.assertEqual(FileSystem(image).files, {MAIN: data})
        with self.assertRaises(ValueError):
            empty.with_main(b"x" * 20151)

    def test_preserve_other_file_first_and_last_config_page(self):
        for first in (True, False):
            area = bytearray(b"\xff" * (5 * PAGE))
            area[:11] = b"\xfe\x0a\x07data.pyX"
            config = b"\xfd123".ljust(PAGE, b"\xff")
            image = config + area if first else area + config
            original = FileSystem(image)
            new = FileSystem(original.with_main(b"x"*5000))
            self.assertEqual(new.files, {b"data.py": b"X", MAIN: b"x"*5000})
            self.assertEqual(new.chunks[1], original.chunks[1])
            self.assertEqual(new.image[:PAGE] if first else new.image[-PAGE:], config)
            self.assertEqual(FileSystem(new.with_main(b"pass")).files[b"data.py"], b"X")
            with self.assertRaises(ValueError):
                new.with_main(b"x"*20150)

    def test_broken_chain_is_not_overwritten(self):
        image = bytearray(FileSystem.empty(6*PAGE).with_main(b"x"*200))
        image[127] = 1
        with self.assertRaises(ValueError):
            FileSystem(image)


class DeploymentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fw = firmware.load_firmware()

    def setUp(self):
        self.manager = DeviceManager()
        self.target = Target(self.fw)
        self.board = devices.Board("9906000000000000", "COM7", Path("fake-drive"))
        self.boards = self.enterContext(patch.object(devices, "discover", return_value=[self.board]))
        self.enterContext(patch.object(service, "load_firmware", return_value=self.fw))
        self.probe = self.enterContext(patch.object(dap, "open_target", return_value=nullcontext(self.target)))
        self.flash = self.enterContext(patch.object(devices, "flash"))
        self.enterContext(patch.object(devices, "check_failure"))
        self.enterContext(patch.object(service.time, "sleep"))

    def test_reject_invalid_source_before_usb(self):
        for code, error in (("while True", SyntaxError), ("#comment", ValueError),
                            ("a=0" + " " * 20149, ValueError)):
            with self.assertRaises(error):
                service.flash_program(self.manager, code)
        self.boards.assert_not_called()

    def test_connect_disconnect_hotplug_and_selection(self):
        other = devices.Board("9906000000000001", "COM8", None)
        self.boards.return_value = [self.board, other]
        with self.assertRaises(ValueError):
            service.flash_program(self.manager, "pass")
        self.probe.assert_not_called()
        status = service.connect(self.manager, self.board.uid)
        self.assertFalse(status["serial_open"] or status["busy"])
        self.assertEqual(status["firmware"], "matched")
        scan = self.manager.list_devices()
        self.assertEqual(scan["selected_device_id"], self.board.uid)
        self.assertEqual([b["selected"] for b in scan["devices"]], [True, False])
        self.boards.return_value = [other]
        self.assertEqual(self.manager.status()["connection"], "disconnected")
        with self.assertRaises(ValueError):
            service.flash_program(self.manager, "pass")
        self.boards.return_value = [other, devices.Board(self.board.uid, "COM42", None)]
        status = self.manager.status()
        self.assertEqual((status["port"], status["firmware"]), ("COM42", "unknown"))
        self.assertEqual(service.flash_program(self.manager, "pass")["port"], "COM42")
        self.assertIsNone(self.manager.disconnect()["device_id"])
        self.flash.assert_not_called()

    def test_incremental_then_identical(self):
        code = "print('你好')\n" * 45
        result = service.flash_program(self.manager, code)
        self.assertEqual(result["mode"], "incremental")
        self.assertEqual(self.target.erased, [self.fw.fs_start])
        self.assertEqual(service.flash_program(self.manager, code)["status"], "unchanged")
        self.assertEqual(self.target.resets, 2)
        self.assertEqual(self.target.erased, [self.fw.fs_start])
        self.flash.assert_not_called()

    def test_first_boot_marker_full_readback_then_incremental(self):
        addr = self.fw.reflash_status
        self.assertEqual(self.target.memory[addr:addr+4], b"\xff" * 4)
        self.target.memory[self.fw.start+42] ^= 1

        def transfer(board, payload, progress):
            self.target.memory = firmware._decode(payload)[0]
            self.target.memory[addr:addr+4] = bytes(4)
            progress(1)

        self.flash.side_effect = transfer
        written = service.flash_program(self.manager, "print('烟花')\r\n")
        self.assertEqual(written["mode"], "full")
        self.assertTrue(written["verified"])
        self.assertEqual(self.manager.status()["flash_mode"], "full")
        connected = service.connect(self.manager)
        self.assertEqual(connected["firmware"], "matched")
        self.assertEqual(connected["program"], service.summary("print('烟花')\n".encode()))
        self.assertEqual(connected["program"], written["program"])
        self.assertEqual(self.target.resets, 0)
        self.assertEqual(self.target.erased, [])
        self.assertEqual(service.flash_program(self.manager, "print('烟花')\n")["status"], "unchanged")
        self.assertEqual(service.flash_program(self.manager, "pass")["mode"], "incremental")
        self.assertEqual(self.manager.status()["flash_mode"], "incremental")
        self.assertEqual(self.target.erased, [self.fw.fs_start])
        self.flash.assert_called_once()

    def test_marker_exception_is_exact_and_build_specific(self):
        addr = self.fw.reflash_status
        for value in (b"\xff\xff\xff\x00", b"\x01\x00\x00\x00"):
            self.target.memory[addr:addr+4] = value
            self.assertEqual(dap.identify(self.target, self.fw)[0], "mismatched")
        self.target.memory[addr:addr+4] = bytes(4)
        for i in (addr-1, addr+4, self.fw.table_start):
            self.target.memory[i] ^= 1
            self.assertEqual(dap.identify(self.target, self.fw)[0], "mismatched")
            self.target.memory[i] ^= 1
        self.target.memory[self.fw.start] ^= 1
        other = replace(self.fw, application=bytes(self.target.memory[
            self.fw.start:self.fw.start+1]) + self.fw.application[1:])
        self.assertIsNone(other.reflash_status)
        self.assertEqual(dap.identify(self.target, other)[0], "mismatched")
        self.flash.assert_not_called()

    def test_failed_incremental_readback_rechecks_before_restore(self):
        read = self.target.read_memory_block8
        attempts = []

        def fail_once(address, length):
            self.assertLessEqual(length, PAGE)
            if self.target.erased and address == self.fw.fs_start:
                attempts.append(address)
                if len(attempts) == 1:
                    raise dap.ProbeError("timeout")
            return read(address, length)

        with patch.object(self.target, "read_memory_block8", side_effect=fail_once):
            result = service.flash_program(self.manager, "pass")
        self.assertTrue(result["verified"])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.target.erased, [self.fw.fs_start])
        self.assertEqual(service.connect(self.manager)["program"], service.summary(b"pass"))
        self.flash.assert_not_called()

    def test_full_remount_and_probe_timeout_retry_reads_only(self):
        self.target.memory[self.fw.start+42] ^= 1
        def transfer(board, payload, progress):
            self.target.memory = firmware._decode(payload)[0]
            progress(1)
            raise OSError("drive disconnected on close")

        self.flash.side_effect = transfer
        self.probe.side_effect = [nullcontext(self.target), dap.ProbeError("Timeout reading from probe"),
                                  nullcontext(self.target)]
        result = service.flash_program(self.manager, "pass")
        self.assertEqual(result["mode"], "full")
        self.assertTrue(result["verified"])
        self.assertEqual(self.probe.call_count, 3)
        self.flash.assert_called_once()

    def test_incomplete_transfer_is_never_reported_as_verified(self):
        self.target.memory[self.fw.start+42] ^= 1
        def transfer(board, payload, progress):
            progress(.5)
            raise OSError("interrupted")

        self.flash.side_effect = transfer
        with self.assertRaisesRegex(OSError, "interrupted"):
            service.flash_program(self.manager, "pass")
        self.flash.assert_called_once()
        self.assertIsNone(self.manager.status()["program"])
        self.probe.assert_called_once()

    def test_read_only_recheck_does_not_reuse_previous_program(self):
        service.flash_program(self.manager, "pass")
        self.assertEqual(self.manager.status()["program"], service.summary(b"pass"))
        self.boards.return_value = []
        self.assertIsNone(self.manager.status()["program"])
        self.boards.return_value = [self.board]
        self.target.memory[self.fw.fs_start] = 0xfd
        state = service.connect(self.manager)
        self.assertIsNone(state["program"])
        self.assertIn("未核实", state["message"])
        self.assertEqual(self.target.resets, 1)
        self.flash.assert_not_called()

    def test_incremental_restore_on_error(self):
        service.flash_program(self.manager, "print('old')")
        original = bytes(self.target.memory)
        self.target.fail_once = True
        with self.assertRaisesRegex(RuntimeError, "已核对原文件系统完整"):
            service.flash_program(self.manager, "print('new')")
        self.assertEqual(self.target.memory, original)
        self.assertFalse(self.manager.status()["busy"])
        self.assertEqual(self.manager.status()["mode"], "idle")
        self.flash.assert_not_called()

    def test_no_auto_full_on_read_errors(self):
        with patch.object(dap, "identify", return_value=("unknown", None)):
            with self.assertRaises(dap.ProbeError):
                service.flash_program(self.manager, "pass")
        with patch.object(self.target, "read_memory_block8", return_value=b""):
            with self.assertRaises(dap.ProbeError):
                service.flash_program(self.manager, "pass")
        with patch.object(self.target, "read_memory_block8", side_effect=[b"x"*64, b"y"*64]):
            with self.assertRaises(dap.ProbeError):
                service.flash_program(self.manager, "pass")
        self.probe.side_effect = dap.ProbeError("busy")
        with self.assertRaises(dap.ProbeError):
            service.flash_program(self.manager, "pass")
        self.assertEqual(self.manager.status()["connection"], "error")
        self.flash.assert_not_called()

    def test_no_auto_full_on_bad_fs(self):
        self.target.memory[self.fw.fs_start] = 0xfd
        with self.assertRaises(ValueError):
            service.flash_program(self.manager, "pass")
        self.assertEqual(self.target.erased, [])
        self.flash.assert_not_called()

    def test_full_auto_even_if_build_string_identical(self):
        self.assertEqual(service.connect(self.manager)["firmware"], "matched")
        self.target.memory[self.fw.start+42] ^= 1
        events = []
        new = devices.Board(self.board.uid, "COM42", Path("new-drive"))

        def transfer(board, payload, progress):
            self.assertEqual(board, self.board)
            self.assertIn("正在全量烧录", events[-1][1])
            self.assertEqual(self.manager.status()["mode"], "flash")
            self.assertTrue(self.manager.status()["busy"])
            with self.assertRaises(RuntimeError):
                self.manager.disconnect()
            with self.assertRaises(RuntimeError):
                service.connect(self.manager)
            self.target.memory = firmware._decode(payload)[0]
            self.boards.side_effect = [[], [new], [new]]
            progress(1)

        self.flash.side_effect = transfer
        result = service.flash_program(self.manager, "pass", notify=lambda p, m: events.append((p, m)))
        self.flash.assert_called_once()
        self.assertEqual(result["mode"], "full")
        self.assertEqual(result["previous_build"], self.fw.build)
        self.assertEqual(result["port"], "COM42")
        self.assertTrue(result["verified"])
        self.assertEqual(self.manager.status()["connection"], "connected")
        self.assertEqual([p for p, _ in events], sorted(p for p, _ in events))
        self.assertEqual(events[-1][0], 100)
        self.assertFalse(self.target.erased)

    def test_full_never_retries_write_on_failure(self):
        self.target.memory[self.fw.table_start] ^= 1
        with patch.object(devices, "check_failure", side_effect=RuntimeError("DAPLink FAIL")):
            with self.assertRaisesRegex(RuntimeError, "DAPLink FAIL"):
                service.flash_program(self.manager, "pass")
        self.flash.assert_called_once()
        self.assertFalse(self.manager.snapshot()["busy"])
        self.assertEqual(self.manager.status()["last_error"], "DAPLink FAIL")

    def test_full_timeout_never_switches_to_another_board(self):
        self.target.memory[self.fw.table_start] ^= 1
        other = devices.Board("9906000000000001", "COM8", None)
        self.boards.side_effect = [[self.board], [other], [other], [other]]
        events = []
        with patch.object(service, "time") as clock:
            clock.monotonic.side_effect = range(0, 120, 6)
            with self.assertRaisesRegex(service.VerificationIncomplete, "未重复写入") as error:
                service.flash_program(self.manager, "pass", notify=lambda p, m: events.append(p))
        result = error.exception.result
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["requested_program"], service.summary(b"pass"))
        self.assertEqual(self.manager.snapshot()["requested_program"], result["requested_program"])
        self.assertEqual(result["device_id"], self.board.uid)
        self.flash.assert_called_once()
        self.probe.assert_called_once_with(self.board)
        self.assertIn(79, events)
        self.assertNotIn(100, events)

    def test_full_rejects_wrong_program_even_after_firmware_matches(self):
        self.target.memory[self.fw.table_start] ^= 1
        def transfer(board, payload, progress):
            self.target.memory = Target(self.fw).memory

        self.flash.side_effect = transfer
        with self.assertRaisesRegex(RuntimeError, "main.py 回读不一致"):
            service.flash_program(self.manager, "pass")
        self.flash.assert_called_once()

    def test_missing_drive_stops_full_flash(self):
        self.boards.return_value = [devices.Board(self.board.uid, self.board.port, None)]
        self.target.memory[self.fw.table_start] ^= 1
        with self.assertRaisesRegex(ValueError, "DAPLink"):
            service.flash_program(self.manager, "pass")
        self.flash.assert_not_called()


class FullImageTest(unittest.TestCase):
    def test_recheck_volume_and_embedded_image(self):
        fw = firmware.load_firmware()
        data = "print('你好')\n".encode()
        image = FileSystem.empty(fw.fs_size).with_main(data)
        payload = fw.with_filesystem(image)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            board = devices.Board("9906000000000001", "COM7", root)
            details = root / "DETAILS.TXT"
            text = "# DAPLink\nDaplink Mode: Interface\nUnique ID: "
            details.write_text(text + "other")
            progress = []
            with patch.object(devices, "select", return_value=board):
                with self.assertRaises(ValueError):
                    devices.flash(board, payload, progress.append)
                details.write_text(text + board.uid)
                devices.flash(board, payload, progress.append)
            received = (root / "MICROBIT.HEX").read_bytes()
            self.assertEqual(progress[-1], 1)
            self.assertEqual(received, payload)
            memory = firmware._decode(received)[0]
            start, end = fw.fs_start, fw.fs_start + fw.fs_size
            self.assertEqual(FileSystem(memory[start:end]).files, {MAIN: data})
            original = firmware._decode(firmware.HEX.read_bytes())[0]
            self.assertEqual(memory[:start] + memory[end:], original[:start] + original[end:])
            self.assertIn(b":081014000070070000E0070076", received)
