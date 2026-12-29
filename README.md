# microbit-connector

本地 MCP 服务 `microbit-connector` 为 micro:bit V2 提供设备管理和 MicroPython 程序下载。服务使用 FastMCP 和 uv，开发时直接运行项目源码，使用官方 MCP Inspector。

MCP 客户端的服务名和 Skill 的 MCP 依赖名均使用 `microbit-connector`。技能仍以 `$microbit-v2` 调用。若客户端已有指向本项目的连接配置，可以沿用该别名，无需重复添加服务。

使用 Skill 时，直接描述功能即可，例如“按 A 显示笑脸，按 B 清屏”。技能会生成程序，提示正在烧录，随即调用 `flash_program` 自动连接并下载，无需确认。多板无法确定目标或缺少必要参数时只询问缺失信息。明确说“只给代码”或“先别下载”时仅离线检查。

## 启动 Inspector

在已装好依赖的环境中运行以下命令。

```powershell
Set-Location D:\aaa\microbit-skill\mcp-server
uv run --no-sync fastmcp dev inspector server.py
```

新环境或依赖变动时先执行一次 `uv sync --locked --no-install-project --link-mode copy`。本机需有 Node.js 和 npx。原来的 `uv run fastmcp dev inspector server.py` 也可用，会按需同步项目和依赖。

若 Inspector 已经打开，断开后重新连接，确认 Tools 列出下面五个接口。旧进程未刷新时可在原终端按 Ctrl+C 后重新启动。手动配置用 STDIO，Command 填 `uv`，Arguments 填 `--directory D:\aaa\microbit-skill\mcp-server run --no-sync python server.py`。全刷耗时可能超过 30 秒，测试长任务时可将 Inspector 的请求超时设为 120000 ms。发生超时时先用 `get_device_status` 查状态，勿立即重复调用。

## 五个工具

| 工具 | 作用 |
| --- | --- |
| `get_device_status()` | 查询当前目标的连接状态、工作模式、固件、进度和错误。工作中直接返回进度，不扫描 USB |
| `list_devices()` | 扫描 USB 上的 micro:bit V2，返回 `devices` 和 `selected_device_id`。不选板、不打开串口、不检查固件 |
| `connect_device()` | 自动选板并只读检查固件。匹配时读取板上 `main.py` 的字节数和 SHA-256 摘要，不烧录 |
| `disconnect_device()` | 断开逻辑连接并清除选择。连接检查或烧录期间拒绝断开 |
| `flash_program(code)` | 只填完整的 `main.py` 即可检查代码、自动连接、对比固件、持久化烧录并回读校验。无需先调用连接工具 |

### 在 Inspector 中试用

**只测试设备管理**时，可以依次运行以下工具，全程不写入板上文件。

1. 用 `list_devices` 扫描 USB。每块板列出 `device_id`、`port`、`drive` 和 `selected`。
2. 用 `connect_device` 连接。单板留空即可，多板时填目标设备的完整 `device_id`。
3. 用 `get_device_status` 查看当前设备的 `connection`、`firmware` 和 `mode`。
4. 用 `disconnect_device` 解除选择。再次查状态应看到 `disconnected`，仍插着的板子依然会出现在扫描列表里。

**下载程序**时可以直接打开 `flash_program`，在 `code` 中填入以下源码。

```python
from microbit import display, Image
display.show(Image.HAPPY)
```

- **仅检查代码**时勾选 `check_only`。返回 `status=checked`，全程离线，只检查基础语法和 UTF-8 字节数。当前固件空文件系统允许 `main.py` 最多 20,150 字节，其他文件会占用空间。
- **实际下载**时保持 `check_only=false`（默认）。程序会持久化并重启，固件不匹配时自动全刷并替换原文件。

`connect_device` 和 `flash_program` 都可通过 `device_id` 指定完整设备编号。省略时沿用已选设备，尚未选择时自动使用唯一的一块 V2。多板未选返回 `status=selection_required` 和 `devices`，此时尚未写入。按端口找到对应的 `device_id`，填回原工具即可。无板或原板离线返回 `status=no_device`，不会自动改用另一块板。

## 连接与进度

同一服务进程保留逻辑连接。已选设备空闲时，查询状态会按原 ID 刷新插拔情况。拔出后仍记住原 ID，重新插入后按该 ID 更新端口和盘符。进程重启或代码热重载后选择会清空。设备操作互斥，进行中仍可查询状态。每次下载都会重新对比固件。

- `connection` 的值为 `disconnected`、`connecting`、`connected`、`reconnecting` 或 `error`。
- `mode` 为 `idle` 或 `flash`。`busy` 也覆盖连接检查。USB 串口仅用于枚举，`serial_open` 保持 `false`。暂不支持 REPL 临时运行。
- `firmware` 为 `unknown`、`matched`、`mismatched` 或 `unsupported`。`build` 为可读取的板上构建，`target_build` 为本地构建。
- `progress` 表示整个任务的阶段进度，范围 0 到 100。`message` 说明当前步骤，`last_error` 保留失败原因。服务发送 MCP 进度通知和日志。进度通知需客户端发送 progress token，显示方式由客户端决定。技能会在调用之前先发一条对话提示。

## 持久化烧录

- 固件匹配时，通过 pyOCD 和 CMSIS-DAP 读取 MicroPython 文件系统，保留其他文件和配置页，仅擦写发生变化的 4 KiB 页。回读整个文件系统后重启。程序相同则跳过写入并重启。失败后仅在同一调试连接上尝试恢复原页，断电或拔线可能导致恢复失败。
- 固件不匹配时，服务先提示正在全量烧录，随后自动把本地 `MICROBIT.hex` 和包含 `main.py` 的全新文件系统合成一个 HEX，写入同 ID 的 DAPLink 盘。**会替换板上固件和文件，包括更新的固件，无需二次确认。** 等待同一设备重新连接并回读校验。源 HEX 不变。
- 连接失败、芯片不符、读取不完整或不稳定、增量写入出错时停止，不自动改用全刷。仅在确认固件不同且有匹配的 DAPLink 盘时全刷。传输后校验失败不会自动重刷。
- 成功返回的 `mode` 表示本次方式 `incremental` 或 `full`，`status` 为 `written` 或 `unchanged`。`verified=true` 表示程序内容回读通过。程序启动异常、传感器和外设行为需另行观察。

## 下载结果复查

HEX 全部发出后，即使盘符在文件关闭时消失，服务也只核验原设备，不会再次发送 HEX。回读超时返回 `status=unverified`、`verified=false` 和程序的预期摘要 `requested_program`。DAPLink 明确报错、传输未完成或读出的内容不同仍会报错。

1. 用 `get_device_status` 检查 `busy`。记录原板 `device_id`、本次方式 `flash_mode` 和 `requested_program`。若客户端超时后丢失了预期摘要，可以用当时提交的原始代码和 `check_only=true` 离线计算。
2. 任务结束后，用 `connect_device(device_id)` 只读复查同一块板。检查 `firmware=matched`，将返回的 `program.bytes` 和 `program.sha256` 与预期逐项比较。两项都一致才能确认当前板上程序内容匹配。`program=null` 时参考 `message`，不要根据盘符或固件版本判断程序是否写入。
3. 电脑上的 `MICROBIT` 盘用于 DAPLink 传输 HEX，板载 `main.py` 在芯片内部的 MicroPython 文件系统中。无需在盘符下查找或复制 Python 源文件。

当前定制固件首次启动时，CODAL 的 `MicroBit::eraseUserStorage` 会将 `reflash_status` 从 `0xFFFFFFFF` 清零。校验只对已识别应用镜像的 `0x5A2A4` 接受这两种值，其余应用区和分区表仍逐字节比较。更换定制 HEX 时请从新构建的链接映射核对该符号的地址，必要时更新 `firmware.py` 的 `REFLASH_STATUS_BY_APP`。键取应用区字节的 SHA-256。未登记的镜像使用严格比较。

## 开发验证

```powershell
uv run --no-sync python -m unittest discover -s tests -v
```

测试使用临时目录、模拟设备和 FastMCP 客户端，覆盖分区和文件块边界、自动分流、增量失败恢复、同 ID 重连、状态查询与进度。技能位于 `../skill/microbit-v2`，标准 API 按功能分文件，定制接口由 `references/extensions.md` 索引。
