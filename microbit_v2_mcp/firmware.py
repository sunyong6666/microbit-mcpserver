"""Validate the supplied V2 image, including segmented Intel HEX and layout v1."""
import struct
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

HEX = Path(__file__).with_name("MICROBIT.hex")
if (HEX.parent.parent / "pyproject.toml").is_file():
    HEX = HEX.parent.parent / HEX.name
FLASH_SIZE = 512 * 1024
PAGE = 4096

# CODAL MicroBit::eraseUserStorage clears reflash_status on first boot.
# The linker can move this word. Pin its address to the application bytes,
# not the version string (custom builds can share the same version).
REFLASH_STATUS_BY_APP = {
    "9063f1b5405024cd829c43fb89e988966bfcf03407793efef7c7c062dbed57cf": 0x5A2A4,
}


@dataclass(frozen=True)
class Firmware:
    build: str
    digest: str
    start: int
    application: bytes
    table_start: int
    table: bytes
    fs_start: int
    fs_size: int
    payload: bytes

    @property
    def reflash_status(self):
        return REFLASH_STATUS_BY_APP.get(sha256(self.application).hexdigest())

    def with_filesystem(self, filesystem: bytes) -> bytes:
        if len(filesystem) != self.fs_size:
            raise ValueError("文件系统镜像大小不符合固件分区表")
        return _decode(self.payload, (self.fs_start, filesystem))[2]


def _record(addr, kind, data):
    body = struct.pack(">BHB", len(data), addr, kind) + data
    return b":" + body.hex().upper().encode() + b"%02X\r\n" % (-sum(body) & 255)


def _decode(raw, extra=None):
    base = 0
    records, entry = [], []
    eof = False
    for n, line in enumerate(raw.splitlines(), 1):
        if not line:
            continue
        row = bytes.fromhex(line[1:].decode("ascii"))
        if (eof or line[:1] != b":" or len(row) < 5 or len(row) != row[0]+5
                or sum(row) % 256):
            raise ValueError(f"HEX 第 {n} 行校验失败")
        _, offset, kind = struct.unpack(">BHB", row[:4])
        data = row[4:-1]
        if kind == 0 and data and offset + len(data) <= 65536:
            addr = base + offset
            if not (addr + len(data) <= FLASH_SIZE or
                    0x10001000 <= addr < addr + len(data) <= 0x10002000):
                raise ValueError("HEX 地址超出 nRF52833 范围")
            records.append((addr, data))
        elif kind in (2, 4) and len(data) == 2 and not offset:
            base = int.from_bytes(data, "big") << (4 if kind == 2 else 16)
        elif kind in (3, 5) and len(data) == 4 and not offset and not entry:
            entry.append(_record(0, kind, data))
        elif kind == 1 and not data and not offset:
            eof = True
        else:
            raise ValueError(f"不支持的 Intel HEX 记录，行 {n}")
    if not eof:
        raise ValueError("HEX 缺少结束记录")
    if extra is not None:
        start, image = extra
        if start % PAGE or len(image) % PAGE or not 0 <= start < start + len(image) <= FLASH_SIZE:
            raise ValueError("文件系统分区不合法")
        records.extend((start + i, image[i:i+16]) for i in range(0, len(image), 16))
    flash = bytearray(b"\xff" * FLASH_SIZE)
    present = bytearray(FLASH_SIZE)
    # The supplied image places its layout after UICR. Stream ascending addresses.
    output = []
    last, high = 0, None
    for addr, data in sorted(records):
        if addr < last:
            raise ValueError("HEX 地址重叠")
        last = addr + len(data)
        if addr < FLASH_SIZE:
            flash[addr:last] = data
            present[addr:last] = b"\x01" * len(data)
        if high != addr >> 16:
            high = addr >> 16
            output.append(_record(0, 4, high.to_bytes(2, "big")))
        output.append(_record(addr & 65535, 0, data))
    return flash, present, b"".join(output + entry + [_record(0, 1, b"")])


def load_firmware(path=HEX):
    raw = path.read_bytes()
    flash, present, payload = _decode(raw)
    for stop in range(PAGE, FLASH_SIZE + 1, PAGE):
        magic, version, size, count, log, tail = struct.unpack_from("<IHHHHI", flash, stop-16)
        if (magic, version, log, tail) != (0x597F30FE, 1, 12, 0xC1B1D79D):
            continue
        if not 0 < size == count * 16 < PAGE:
            raise ValueError("V2 分区表长度异常")
        table_start = stop-16-size
        regions = {r[0]: r for r in struct.iter_unpack("<BBHIQ", flash[table_start:stop-16])}
        if len(regions) != count or not {1, 2, 3} <= regions.keys() or not all(present[table_start:stop]):
            raise ValueError("缺少 V2 固件分区")
        _, flag, page, length, pointer = regions[2]
        begin, end = page*PAGE, page*PAGE + length
        if not (flag == 2 and 0 < begin <= pointer < end <= table_start
                and all(present[begin:end])
                and all(present[:8]) and not length % 2):
            raise ValueError("V2 应用区或版本指针异常")
        _, _, fs_page, fs_size, _ = regions[3]
        fs_start = fs_page * PAGE
        if (fs_start < stop or not 2*PAGE <= fs_size <= 8*PAGE or fs_size % PAGE
                or fs_start + fs_size > FLASH_SIZE or any(present[fs_start:fs_start+fs_size])):
            raise ValueError("V2 文件系统越界、与固件重叠或已有预置文件，已停止")
        build = flash[pointer:end].split(b"\0", 1)[0].decode("ascii")
        if not build.startswith("micro:bit v2.") or "; MicroPython v" not in build:
            raise ValueError("固件版本不符合 micro:bit V2 MicroPython 格式")
        return Firmware(build, sha256(raw).hexdigest(), begin, bytes(flash[begin:end]),
                        table_start, bytes(flash[table_start:stop]), fs_start, fs_size, payload)
    raise ValueError("未找到 micro:bit V2 分区表")
