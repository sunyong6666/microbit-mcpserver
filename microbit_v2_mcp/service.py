"""Persistent program deployment, independent of the USB serial console."""
import ast
import hashlib
import time

from . import dap, devices
from .filesystem import FileSystem, MAIN, capacity
from .firmware import load_firmware


class VerificationIncomplete(RuntimeError):
    """HEX transfer completed, but the original board could not be verified."""

    def __init__(self, uid, data, problem):
        super().__init__(f"已发送 HEX，未能确认烧录结果，未重复写入。{problem}")
        self.result = dict(status="unverified", mode="full", device_id=uid, verified=False,
                           requested_program=summary(data), message=str(self))


def prepare(code, fw):
    code = code.replace("\r\n", "\n").replace("\r", "\n")
    if not code.strip():
        raise ValueError("请输入完整的 main.py")
    data = code.encode("utf-8")
    limit = capacity(fw.fs_size)
    if len(data) > limit:
        raise ValueError(f"main.py 超过本地固件的文件系统上限 {limit} 字节，请精简程序")
    tree = ast.parse(code, "main.py")
    compile(tree, "main.py", "exec")
    if not tree.body:
        raise ValueError("程序只有注释")
    unsupported = (ast.Match, ast.NamedExpr, ast.TryStar, ast.JoinedStr)
    if any(isinstance(node, unsupported) for node in ast.walk(tree)):
        raise ValueError("请采用兼容此板卡的基础语法，避免 match、海象运算符、except* 和 f 字符串")
    return data


def summary(data):
    return dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


def check_code(code):
    fw = load_firmware()
    return dict(status="checked", **summary(prepare(code, fw)), max_bytes=capacity(fw.fs_size))


def _inspect(manager, target, fw, report):
    report(5, "正在读取板上固件并与本地 MICROBIT.hex 对比")

    def progress(fraction):
        report(5 + int(30 * fraction), f"正在校验固件应用区，已读取 {int(fraction * 100)}%")

    state, build = dap.identify(target, fw, progress)
    manager.update(firmware=state, build=build)
    return state, build


def connect(manager, device_id="", notify=None):
    fw = load_firmware()
    with manager.operation(device_id, "idle", fw, notify) as (board, report):
        with dap.open_target(board) as target:
            state, _ = _inspect(manager, target, fw, report)
            if state == "matched":
                report(80, "正在只读检查板上 main.py")
                image = dap.read(target, fw.fs_start, fw.fs_size)
                try:
                    main = None if image == b"\xff" * fw.fs_size else FileSystem(image).files.get(MAIN)
                except ValueError:
                    # The running program may have an open file. Don't infer
                    # anything about main.py from an unreadable filesystem.
                    message = "已连接，固件匹配，文件系统当前无法解析，未核实 main.py"
                else:
                    manager.update(program=summary(main) if main is not None else None)
                    message = ("已连接，固件匹配，已读取 main.py 摘要" if main is not None
                               else "已连接，固件匹配，未发现 main.py")
            else:
                message = "已连接，固件不匹配，下载时将自动全量烧录"
        report(100, message)
        result = manager.snapshot()
        result.update(busy=False)
        return result


def _incremental(target, fw, data, report):
    report(40, "固件匹配，正在检查板上 main.py 和剩余空间")
    target.halt()
    try:
        if not target.is_halted():
            raise dap.ProbeError("无法暂停处理器，未写入文件系统")
        before = dap.read(target, fw.fs_start, fw.fs_size)
        fs = FileSystem.empty(fw.fs_size) if before == b"\xff" * fw.fs_size else FileSystem(before)
        after = fs.with_main(data)
        pages = dap.update_pages(target, fw, before, after, report)
        report(95, "已校验程序，正在重启设备" if pages else "程序相同，跳过写入，正在重启设备")
        return pages
    finally:
        target.reset()


def _verify_full(manager, uid, fw, data, report):
    # DAPLink may disappear, then return with another COM number or drive.
    manager.update(connection="reconnecting", port=None, drive=None, firmware="unknown", build=None)
    report(78, "固件和程序已传输，正在等待原设备重新连接")
    deadline = time.monotonic() + 45
    problem = "设备未就绪"
    progress = 78
    next_update = time.monotonic() + 5
    time.sleep(2)
    while time.monotonic() < deadline:
        if progress < 94 and time.monotonic() >= next_update:
            progress += 1
            report(progress, "已传输 HEX，仍在等待原设备就绪并校验，请勿拔线")
            next_update = time.monotonic() + 5
        try:
            board = devices.select(uid)
        except (ValueError, OSError) as exc:
            problem = str(exc)
        else:
            try:
                devices.check_failure(board)
                with dap.open_target(board) as target:
                    if progress < 85:
                        progress = 85
                        report(progress, "正在回读全量烧录后的固件和 main.py")
                    state, _ = dap.identify(target, fw)
                    if state == "matched":
                        if progress < 96:
                            progress = 96
                            report(progress, "固件校验通过，正在核对 main.py")
                        fs = FileSystem(dap.read(target, fw.fs_start, fw.fs_size))
                        if fs.files.get(MAIN) != data:
                            raise RuntimeError("固件已匹配，但 main.py 回读不一致，未重复烧录")
                        manager.update(**board.public(), connection="connected",
                                       firmware=state, build=fw.build)
                        return board
                    problem = "固件仍不匹配"
            except (dap.ProbeError, OSError) as exc:
                problem = str(exc)
        time.sleep(1)
    raise VerificationIncomplete(uid, data, problem)


def flash_program(manager, code, device_id="", notify=None):
    fw = load_firmware()
    data = prepare(code, fw)
    with manager.operation(device_id, "flash", fw, notify) as (board, report):
        manager.update(requested_program=summary(data))
        # Always recheck the actual board, even if connect_device ran earlier.
        with dap.open_target(board) as target:
            state, build = _inspect(manager, target, fw, report)
            if state == "matched":
                manager.update(flash_mode="incremental")
                pages = _incremental(target, fw, data, report)
            elif state != "mismatched":
                raise dap.ProbeError("固件无法识别，未烧录")
        if state == "mismatched":
            if not board.drive:
                raise ValueError("固件不匹配，但找不到此设备的 DAPLink 盘，未烧录")
            manager.update(flash_mode="full")
            report(38, "固件不匹配，正在全量烧录……将替换固件和原文件，耗时较长，请勿断开 USB")
            image = FileSystem.empty(fw.fs_size).with_main(data)
            payload = fw.with_filesystem(image)

            sent = False

            def transfer(fraction):
                nonlocal sent
                sent = fraction == 1
                report(40 + int(fraction * 35), f"正在全量烧录，已传输 {int(fraction * 100)}%")

            try:
                devices.flash(board, payload, transfer)
            except OSError:
                # DAPLink can unmount during fsync/close after accepting all
                # bytes. Never send again. The readback is still mandatory.
                if not sent:
                    raise
                report(76, "HEX 已传输，关闭文件时连接中断，正在只读复查原板")
            board = _verify_full(manager, board.uid, fw, data, report)
            mode, changed = "full", True
        else:
            mode, changed = "incremental", bool(pages)
        manager.update(program=summary(data))
        report(100, "烧录完成，回读校验通过" if changed else "程序相同，已跳过写入并重启")
        return dict(**board.public(), status="written" if changed else "unchanged",
                    mode=mode, changed=changed, verified=True, program=summary(data),
                    previous_firmware=state, previous_build=build, firmware="matched",
                    build=fw.build, firmware_sha256=fw.digest)
