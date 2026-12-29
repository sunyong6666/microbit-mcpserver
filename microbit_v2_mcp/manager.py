"""One logical device selection per local MCP server process."""
from contextlib import contextmanager
from threading import Lock

from . import devices
from .dap import UnsupportedBoard


def _empty():
    return dict(device_id=None, port=None, drive=None, connection="disconnected",
                mode="idle", busy=False, serial_open=False, firmware="unknown",
                build=None, target_build=None, progress=0, message="", last_error=None,
                flash_mode=None, requested_program=None, program=None)


def _candidates(boards, uid):
    return [dict(**board.public(), selected=board.uid == uid) for board in boards]


class SelectionRequired(ValueError):
    """An initial scan found no unique target. No device has been opened."""

    def __init__(self, boards, uid):
        if uid:
            status, message = "no_device", "未找到指定设备，请重新连接原板或明确指定另一块板。"
        elif boards:
            status, message = "selection_required", "检测到多块 micro:bit V2，请选择一个 device_id。"
        else:
            status, message = "no_device", "未检测到 micro:bit V2，请检查 USB 数据线和串口驱动。"
        super().__init__(message)
        self.result = dict(status=status, message=message, device_id=uid or None,
                           devices=_candidates(boards, uid))


class DeviceManager:
    def __init__(self):
        self._state = _empty()
        self._lock = Lock()

    def update(self, **fields):
        with self._lock:
            self._state.update(fields)

    def snapshot(self):
        with self._lock:
            return self._state.copy()

    def _refresh(self, boards, previous):
        # Never hold the state lock over USB I/O or overwrite a newer operation.
        with self._lock:
            if previous != self._state or previous["busy"] or not previous["device_id"]:
                return self._state.copy()
            matches = [b for b in boards if b.uid == previous["device_id"]]
            if len(matches) != 1:
                self._state.update(port=None, drive=None, connection="disconnected",
                                   firmware="unknown", build=None, program=None, progress=0,
                                   message="等待原设备重新连接")
            elif previous["connection"] == "error":
                self._state.update(**matches[0].public())
            elif (previous["connection"] == "disconnected" or
                  previous["port"] != matches[0].port or
                  previous["drive"] != matches[0].public()["drive"]):
                self._state.update(**matches[0].public(), connection="connected",
                                   firmware="unknown", build=None, program=None, progress=0,
                                   message="已重新连接，烧录前会复查固件", last_error=None)
            return self._state.copy()

    def status(self):
        previous = self.snapshot()
        if previous["busy"] or not previous["device_id"]:
            return previous
        return self._refresh(devices.discover(), previous)

    def list_devices(self):
        previous = self.snapshot()
        boards = devices.discover()
        state = self._refresh(boards, previous)
        uid = state["device_id"]
        return dict(devices=_candidates(boards, uid), selected_device_id=uid)

    def disconnect(self):
        with self._lock:
            if self._state["busy"]:
                raise RuntimeError("设备正在工作，请等待操作结束后再断开")
            self._state = _empty()
            return self._state.copy()

    @contextmanager
    def operation(self, device_id, mode, fw, notify):
        with self._lock:
            if self._state["busy"]:
                raise RuntimeError("设备正在工作，调用 get_device_status 查看进度")
            uid = device_id.lower() or self._state["device_id"] or ""
            self._state = _empty()
            self._state.update(busy=True, device_id=uid or None, mode=mode,
                               connection="connecting", target_build=fw.build)

        def report(percent, message):
            self.update(progress=percent, message=message)
            if notify:
                notify(percent, message)

        try:
            report(1, "正在烧录……正在连接 micro:bit V2" if mode == "flash" else "正在连接 micro:bit V2")
            boards = devices.discover()
            board = devices.find_unique(boards, uid)
            if not board:
                if len({b.uid for b in boards}) != len(boards):
                    raise ValueError("发现重复的设备编号，请仅保留目标设备后重试。")
                raise SelectionRequired(boards, uid)
            self.update(**board.public(), connection="connected")
            yield board, report
        except SelectionRequired as exc:
            self.update(connection="disconnected", progress=0, message=str(exc))
            raise
        except Exception as exc:
            self.update(connection="error", last_error=str(exc), message=str(exc),
                        firmware="unsupported" if isinstance(exc, UnsupportedBoard) else "unknown",
                        build=None)
            raise
        finally:
            self.update(mode="idle", busy=False)
