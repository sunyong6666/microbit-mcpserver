"""Pair USB CDC and DAPLink mass storage by full hardware ID."""
import ctypes
import os
import re
import string
import sys
from dataclasses import dataclass
from pathlib import Path

from serial.tools import list_ports


@dataclass(frozen=True)
class Board:
    uid: str
    port: str
    drive: Path | None

    def public(self):
        return dict(device_id=self.uid, port=self.port,
                    drive=str(self.drive) if self.drive else None)


def mounts():
    if sys.platform == "win32":
        kernel = ctypes.windll.kernel32
        mask = kernel.GetLogicalDrives()
        for index, letter in enumerate(string.ascii_uppercase):
            root = letter + ":\\"
            if mask & (1 << index) and kernel.GetDriveTypeW(root) == 2:
                yield Path(root)
    else:
        for base in (Path("/Volumes"), Path("/media"), Path("/run/media"), Path("/mnt")):
            if base.is_dir():
                for pattern in ("MICROBIT*", "*/MICROBIT*"):
                    yield from base.glob(pattern)


def drive_id(root):
    try:
        with (root / "DETAILS.TXT").open("rb") as f:
            details = f.read(4096).decode("ascii", "replace")
    except OSError:
        return None
    fields = {k.lower(): v.strip().lower() for k, _, v in
              (line.partition(":") for line in details.splitlines())}
    if "DAPLink" in details and fields.get("daplink mode") == "interface":
        return fields.get("unique id")
    return None


def discover():
    drives = [(p, drive_id(p)) for p in mounts()]
    boards = []
    for info in list_ports.comports():
        if (info.vid, info.pid) != (0x0D28, 0x0204):
            continue
        uid = (info.serial_number or "").lower()
        if not re.fullmatch(r"990[3-6][0-9a-f]{12,60}", uid):
            continue
        matches = [p for p, serial in drives if uid == serial]
        boards.append(Board(uid, info.device, matches[0] if len(matches) == 1 else None))
    return sorted(boards, key=lambda b: b.port)


def find_unique(boards, device_id):
    matches = [b for b in boards if not device_id or b.uid == device_id.lower()]
    return matches[0] if len(matches) == 1 else None


def select(device_id):
    # Once a board has been selected, every recheck requires the same ID.
    board = find_unique(discover(), device_id)
    if not device_id or not board:
        raise ValueError("无法确认原设备，请检查 USB 连接和设备编号。")
    return board


def flash(board, payload, report):
    current = select(board.uid)
    root = current.drive
    if not root or root != board.drive or drive_id(root) != board.uid:
        raise ValueError("无法确认同一块板的 DAPLink 盘，未写入。")
    target = root / "MICROBIT.HEX"
    if target.is_symlink() or target.exists():
        raise ValueError("目标盘已存在 MICROBIT.HEX，请检查挂载状态。")
    with target.open("xb", buffering=0) as stream:
        block = 128 * 1024
        for i in range(0, len(payload), block):
            chunk = payload[i:i+block]
            if stream.write(chunk) != len(chunk):
                raise OSError("固件传输不完整，请检查连接。")
            report((i + len(chunk)) / len(payload))
        os.fsync(stream.fileno())


def check_failure(board):
    if board.drive and drive_id(board.drive) == board.uid:
        try:
            with (board.drive / "FAIL.TXT").open("rb") as f:
                error = f.read(512).decode("ascii", "replace")
        except FileNotFoundError:
            return
        raise RuntimeError("DAPLink 报告写入失败 " + error)
