"""FastMCP stdio entry point. Device selection lasts for this server process."""
import logging

import anyio
from fastmcp import Context, FastMCP

from . import service
from .manager import DeviceManager, SelectionRequired

mcp = FastMCP("microbit-connector", strict_input_validation=True)
manager = DeviceManager()
logger = logging.getLogger(__name__)


async def _run(ctx, operation, *args):
    # Deliver each notification before continuing the worker. A disconnected
    # progress listener must never interrupt a flash or cause a write retry.
    async def send(percent, message):
        for action, args in ((ctx.report_progress, (percent, 100, message)), (ctx.info, (message,))):
            try:
                with anyio.move_on_after(1, shield=True):
                    await action(*args)
            except Exception:
                logger.debug("MCP notification unavailable", exc_info=True)

    def notify(percent, message):
        try:
            anyio.from_thread.run(send, percent, message)
        except Exception:
            logger.debug("MCP client unavailable", exc_info=True)

    try:
        return await anyio.to_thread.run_sync(operation, manager, *args, notify)
    except (SelectionRequired, service.VerificationIncomplete) as exc:
        # Only selection_required may be resubmitted with a selected device.
        # unverified means the HEX was sent and only readback is appropriate.
        return exc.result


@mcp.tool()
async def get_device_status() -> dict:
    """查看当前设备的连接、固件、工作模式、进度和错误。工作中直接返回状态，不打断烧录。"""
    return await anyio.to_thread.run_sync(manager.status)


@mcp.tool()
async def list_devices() -> dict:
    """扫描 USB 上的 micro:bit V2，列出设备编号、串口、盘符和选中标记。不连接、不读固件。"""
    return await anyio.to_thread.run_sync(manager.list_devices)


@mcp.tool()
async def connect_device(ctx: Context, device_id: str = "") -> dict:
    """只读连接并检查固件。固件匹配时返回板上 main.py 的 program 摘要，可用于下载超时后的核对。
    不烧录、不重启。多板未选时返回候选设备。

    Args:
        device_id: 留空使用已选或唯一设备。选择或切换时填 list_devices 返回的完整编号。
    """
    return await _run(ctx, service.connect, device_id)


@mcp.tool()
async def disconnect_device() -> dict:
    """断开逻辑连接并清除当前选择，不修改板上程序。连接检查或烧录过程中拒绝断开。"""
    return manager.disconnect()


@mcp.tool()
async def flash_program(code: str, ctx: Context, device_id: str = "", check_only: bool = False) -> dict:
    """只传代码即可自动连接、持久化烧录、回读校验并重启。
    烧录前告知用户正在烧录，请勿拔线。固件匹配时增量更新，不匹配时自动全量烧录并替换原文件。
    unverified 表示已传输但未确认，只用 connect_device 核对原板程序，不重复下载。

    Args:
        code: 完整的 MicroPython main.py 源码。
        device_id: 留空使用已选或唯一设备。返回 selection_required 时从 devices 中选择完整编号。
        check_only: 勾选后仅离线检查基础语法和 UTF-8 字节数，不访问设备。默认不勾选，会实际烧录。
    """
    if check_only:
        return await anyio.to_thread.run_sync(service.check_code, code)
    return await _run(ctx, service.flash_program, code, device_id)


def main():
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
