"""Access the V2 target through its USB CMSIS-DAP interface, never via REPL."""
import os
import struct
from contextlib import contextmanager

from .firmware import FLASH_SIZE, PAGE


class ProbeError(RuntimeError):
    """The target could not be read reliably. This is never a firmware mismatch."""


class UnsupportedBoard(RuntimeError):
    pass


@contextmanager
def open_target(board):
    # Keep the heavy pyOCD imports off the Inspector startup path.
    from pyocd.core.exceptions import Error
    from pyocd.core.session import Session
    from pyocd.probe.cmsis_dap_probe import CMSISDAPProbe

    try:
        probes = [p for p in CMSISDAPProbe.get_all_connected_probes()
                  if (p.unique_id or "").lower() == board.uid]
        if len(probes) != 1:
            raise ProbeError("找不到唯一对应的 CMSIS-DAP 接口，请关闭占用设备的编辑器并检查 USB")
        # Never let a debug attach unlock/erase a protected target or run a local script.
        with Session(probes[0], target_override="nrf52833", auto_unlock=False,
                     connect_mode="attach", no_config=True, user_script=os.devnull,
                     project_dir=os.getcwd(), frequency=4_000_000,
                     # Avoid lost responses on long DAPLink USB reads.
                     options={"cmsis_dap.limit_packets": True}) as session:
            target = session.target
            if target.is_locked():
                raise ProbeError("芯片受保护，无法读取固件，未执行解锁或擦除")
            if target.read32(0x10000100) != 0x52833:
                raise UnsupportedBoard("芯片型号与 micro:bit V2 不匹配，已停止")
            yield target
    except Error as exc:
        raise ProbeError(f"CMSIS-DAP 通信失败，请检查设备连接和占用情况。{exc}") from exc


def read(target, address, size):
    if not 0 <= address < address + size <= FLASH_SIZE:
        raise ValueError("读取范围超出芯片 Flash")
    data = bytearray()
    for offset in range(0, size, PAGE):
        count = min(PAGE, size - offset)
        block = target.read_memory_block8(address + offset, count)
        if len(block) != count:
            raise ProbeError("Flash 读取不完整，无法判断固件")
        data.extend(block)
    return bytes(data)


def _other_build(target):
    # Other builds can move their region table. Only read a bounded version
    # string from within the application region, never use it for writes.
    for stop in range(FLASH_SIZE, 0, -PAGE):
        header = read(target, stop-16, 16)
        magic, version, size, count, log, tail = struct.unpack("<IHHHHI", header)
        if (magic, version, log, tail) != (0x597F30FE, 1, 12, 0xC1B1D79D):
            continue
        if not 0 < size == count * 16 < PAGE:
            continue
        rows = read(target, stop-16-size, size)
        for kind, flag, page, length, ptr in struct.iter_unpack("<BBHIQ", rows):
            end = page * PAGE + length
            if (kind == 2 and flag == 2 and page * PAGE <= ptr < end <= stop-16-size):
                value = read(target, ptr, min(192, end-ptr)).split(b"\0", 1)[0]
                if value.startswith(b"micro:bit v2.") and value.isascii() and value.decode().isprintable():
                    return value.decode()
    return None


def identify(target, fw, progress=None):
    """Compare the exact layout and application, including the boot marker state."""
    def differs(address, expected, marker=None):
        actual = read(target, address, len(expected))
        if actual == expected:
            return False
        if read(target, address, len(expected)) != actual:
            raise ProbeError("两次读取的固件数据不一致，已停止")
        if marker is not None and address <= marker <= address + len(expected) - 4:
            i = marker - address
            if expected[i:i+4] == b"\xff" * 4:
                return actual != expected[:i] + bytes(4) + expected[i+4:]
        return True

    if differs(fw.table_start, fw.table):
        return "mismatched", _other_build(target)
    marker = fw.reflash_status
    step = 16 * 1024
    for offset in range(0, len(fw.application), step):
        part = fw.application[offset:offset+step]
        if differs(fw.start + offset, part, marker):
            return "mismatched", _other_build(target)
        if progress:
            progress((offset + len(part)) / len(fw.application))
    return "matched", fw.build


def _write_pages(flash, pages):
    try:
        for address, data in pages:
            flash.init(flash.Operation.ERASE)
            flash.erase_sector(address)
            if data != b"\xff" * PAGE:
                flash.init(flash.Operation.PROGRAM)
                flash.program_page(address, data)
    finally:
        flash.cleanup()


def update_pages(target, fw, before, after, report):
    """Only touch changed MBFS pages. The caller holds the core halted."""
    start = fw.fs_start
    if (len(before) != fw.fs_size or len(after) != fw.fs_size or start % PAGE
            or fw.fs_size % PAGE or not 0 < start < start + fw.fs_size <= FLASH_SIZE):
        raise ValueError("文件系统写入范围无效")
    flash = target.memory_map.get_region_for_address(start).flash
    offsets = [i for i in range(0, len(after), PAGE) if before[i:i+PAGE] != after[i:i+PAGE]]
    for i in offsets:
        addr = start + i
        for info in (flash.get_sector_info(addr), flash.get_page_info(addr)):
            if not info or info.base_addr != addr or info.size != PAGE:
                raise ValueError("烧录器的擦除页大小与固件不符，已停止")
    if not offsets:
        return 0
    report(50, f"正在增量烧录 main.py，共更新 {len(offsets)} 页，请勿断开 USB")
    target.reset_and_halt()
    if not target.is_halted():
        raise ProbeError("未能暂停处理器，已停止增量烧录")
    programmed = False
    try:
        _write_pages(flash, [(start + i, after[i:i+PAGE]) for i in offsets])
        programmed = True
        report(85, "正在回读并校验程序和文件系统")
        if read(target, start, len(after)) != after:
            raise RuntimeError("文件系统回读不一致")
    except Exception as failure:
        # Only attempt recovery on the same live probe, never reconnect to write.
        try:
            current = read(target, start, len(before))
            if programmed and current == after:
                # A failed read is not evidence of a failed write. A complete
                # second read can verify the image without erasing it again.
                return len(offsets)
            restore = [(start + i, before[i:i+PAGE]) for i in offsets
                       if current[i:i+PAGE] != before[i:i+PAGE]]
            if restore:
                _write_pages(flash, restore)
            if read(target, start, len(before)) != before:
                raise RuntimeError("恢复校验未通过")
        except Exception as recovery:
            raise RuntimeError(f"增量烧录失败，无法确认原程序已恢复。{failure} / {recovery}") from failure
        raise RuntimeError(f"增量烧录失败，已核对原文件系统完整。{failure}") from failure
    return len(offsets)
