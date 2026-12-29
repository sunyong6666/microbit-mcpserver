"""micro:bit V2 MicroPython MBFS (codal_port/microbitfs.c)."""
from .firmware import PAGE

CHUNK = 128
DATA = CHUNK - 2
START, SPARE, FREE, UNUSED = 0xFE, 0xFD, 0, 0xFF
MAIN = b"main.py"


def capacity(size):
    # A whole page is reserved for compaction. Exact multiples of DATA
    # consume one more chunk for the zero-length end of the file.
    if size % PAGE or not 2 * PAGE <= size <= 8 * PAGE:
        raise ValueError("不支持的 MicroPython 文件系统大小")
    return (size - PAGE) // CHUNK * DATA - (2 + len(MAIN)) - 1


class FileSystem:
    """Keep unrelated files and the active configuration page in place."""

    def __init__(self, image):
        capacity(len(image))
        self.image = image = bytes(image)
        first, last = image[0] == SPARE, image[-PAGE] == SPARE
        if first == last:
            raise ValueError("文件系统配置页无法识别，已停止增量烧录")
        self.offset = PAGE if first else 0
        self.chunks = {}
        for index in range(1, (len(image) - PAGE) // CHUNK + 1):
            pos = self.offset + (index - 1) * CHUNK
            self.chunks[index] = image[pos:pos+CHUNK]
        self.files = {}
        self.chains = {}
        used = set()
        for index, head in self.chunks.items():
            if head[0] != START:
                continue
            end, length = head[1:3]
            name = head[3:3+length]
            if not 1 <= length <= 120 or name in self.files or end >= DATA:
                raise ValueError("文件头异常或文件未关闭，已停止增量烧录")
            chain, data = [], bytearray()
            while True:
                chunk = self.chunks.get(index)
                if not chunk or index in used or (chain and chunk[0] != chain[-1]):
                    raise ValueError("文件块链损坏，已停止增量烧录")
                used.add(index)
                chain.append(index)
                if chunk[-1] == UNUSED:
                    data.extend(chunk[1:1+end])
                    break
                data.extend(chunk[1:-1])
                index = chunk[-1]
            if len(data) < 2 + length:
                raise ValueError("文件长度异常，已停止增量烧录")
            self.files[name] = bytes(data[2+length:])
            self.chains[name] = chain
        self.available = []
        for index, chunk in self.chunks.items():
            if index not in used:
                if chunk[0] not in (FREE, UNUSED):
                    raise ValueError("文件系统包含未知数据，已停止增量烧录")
                self.available.append(index)

    @classmethod
    def empty(cls, size):
        capacity(size)
        image = bytearray(b"\xff" * size)
        image[-PAGE] = SPARE
        return cls(bytes(image))

    def with_main(self, source: bytes) -> bytes:
        if self.files.get(MAIN) == source:
            return self.image
        old = self.chains.get(MAIN, [])
        slots = old + self.available
        body = bytes([len(MAIN)]) + MAIN + source
        body = bytes([(len(body) + 1) % DATA]) + body
        count = len(body) // DATA + 1
        if count > len(slots):
            raise ValueError("板上可用空间不足，已保留原程序和其他文件")
        image = bytearray(self.image)
        for i, index in enumerate(slots[:max(count, len(old))]):
            pos = self.offset + (index - 1) * CHUNK
            if i >= count:
                image[pos:pos+CHUNK] = b"\xff" * CHUNK
                continue
            part = body[i*DATA:(i+1)*DATA]
            image[pos] = START if i == 0 else slots[i-1]
            image[pos+1:pos+CHUNK-1] = part.ljust(DATA, b"\xff")
            image[pos+CHUNK-1] = UNUSED if i == count - 1 else slots[i+1]
        result = bytes(image)
        if FileSystem(result).files != {**self.files, MAIN: source}:
            raise ValueError("文件系统镜像自检未通过")
        return result
