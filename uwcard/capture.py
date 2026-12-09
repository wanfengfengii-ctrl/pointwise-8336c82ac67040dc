"""Capture：采集卡验封与回放的核心实现。

设计要点：
- 全程流式读取（16 KiB 分块），任何时刻 Python 堆上只保留小块缓冲，
  满卡（8 MiB 展开）也不缓存整帧或整段波形，tracemalloc 峰值增量远低于 1 MiB。
- inspect() 只调用 d.read，绝不调用 d.write；拒收时整卡原样。
- render() 重新流式解析同一帧并分块写出（每块 16 KiB，远低于单次 32 KiB 上限），
  自卡内偏移 8 起按原序写小端 i16。
"""

import struct
import zlib

MAGIC = b"UW01"
CARD_SIZE = 8 * 1024 * 1024 + 12          # 独占 8 MiB + 12 字节
SAMPLE_AREA_BYTES = 8 * 1024 * 1024       # 展开样本区上限 8 MiB
MAX_POINTS = SAMPLE_AREA_BYTES // 2       # i16：4,194,304 点
_READ_CHUNK = 16 * 1024
_WRITE_CHUNK = 16 * 1024                   # 单次写 16 KiB <= 32 KiB

_STATE_FRESH = "fresh"        # 尚未验封
_STATE_REJECTED = "rejected"  # 验封拒收
_STATE_VERIFIED = "verified"  # 验封通过、待回放
_STATE_RENDERED = "rendered"  # 已回放（render 仅一次）


class _Truncated(Exception):
    """空读（d.read 返回空 bytes）导致的帧截断。"""


class Capture:
    def __init__(self, d, n):
        self._d = d
        self._n = int(n)
        self._state = _STATE_FRESH
        self._points = 0

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _read_exact(self, offset, length):
        """从 offset 精确读 length 字节；空读即截断，短读自动续读。"""
        chunks = []
        pos = offset
        remaining = length
        while remaining > 0:
            k = min(_READ_CHUNK, remaining)
            buf = self._d.read(pos, k)
            if not buf:
                raise _Truncated()
            chunks.append(buf)
            pos += len(buf)
            remaining -= len(buf)
        return b"".join(chunks)

    def _iter_records(self, r_count, body_len):
        """流式读取 r_count 条 (次数 u16, 值 i16) 记录，逐条产出。

        只保留至多一个分块加 4 字节跨块尾巴，不缓存整帧。
        """
        pos = 8
        remaining = body_len
        carry = b""
        produced = 0
        while remaining > 0:
            k = min(_READ_CHUNK, remaining)
            buf = self._d.read(pos, k)
            if not buf:
                raise _Truncated()
            pos += len(buf)
            remaining -= len(buf)
            data = carry + buf
            usable = len(data) - (len(data) % 4)
            for i in range(0, usable, 4):
                count, value = struct.unpack_from("<Hh", data, i)
                produced += 1
                yield count, value
            carry = data[usable:]
        if carry or produced != r_count:
            raise _Truncated()

    # ------------------------------------------------------------------
    # 验封：零写
    # ------------------------------------------------------------------
    def inspect(self):
        # 任何路径都只碰 d.read，拒收后整卡原样。
        n = self._n
        if n < 12 or (n - 12) % 4 != 0 or n > CARD_SIZE:
            self._state = _STATE_REJECTED
            return None
        r_from_n = (n - 12) // 4
        try:
            header = self._read_exact(0, 8)
        except _Truncated:
            self._state = _STATE_REJECTED
            return None
        if header[:4] != MAGIC:
            self._state = _STATE_REJECTED
            return None

        r_count = struct.unpack_from("<I", header, 4)[0]
        if r_count == 0 or r_count != r_from_n:  # 零次数 / 错长
            self._state = _STATE_REJECTED
            return None

        crc = zlib.crc32(header)  # CRC 覆盖魔数与游程数
        total_points = 0
        vmin = None
        vmax = None
        try:
            for count, value in self._iter_records(r_count, body_len=r_count * 4):
                if count == 0:                     # 零次数
                    self._state = _STATE_REJECTED
                    return None
                total_points += count
                if total_points > MAX_POINTS:     # 展开超 8 MiB
                    self._state = _STATE_REJECTED
                    return None
                if vmin is None or value < vmin:
                    vmin = value
                if vmax is None or value > vmax:
                    vmax = value
                crc = zlib.crc32(
                    struct.pack("<Hh", count, value), crc
                )
            stored_crc = struct.unpack(
                "<I", self._read_exact(8 + r_count * 4, 4)
            )[0]
        except _Truncated:
            self._state = _STATE_REJECTED
            return None

        if stored_crc != crc:                      # 坏 CRC
            self._state = _STATE_REJECTED
            return None

        self._points = total_points
        self._state = _STATE_VERIFIED
        return total_points, vmax - vmin

    # ------------------------------------------------------------------
    # 回放：验封通过后恰好一次
    # ------------------------------------------------------------------
    def render(self):
        if self._state != _STATE_VERIFIED:
            # 未验 / 拒收 / 已转：抛 ValueError，且在任何写之前，零写。
            raise ValueError(
                "render() requires a card that passed inspect() exactly once "
                "(current state: %s)" % self._state
            )

        r_count = (self._n - 12) // 4
        out = bytearray()
        write_pos = 8  # 偏移 8 起存原序小端 i16
        written = 0

        def flush_all():
            nonlocal write_pos, written
            while out:
                chunk = bytes(out[:_WRITE_CHUNK])  # 单次 <= 16 KiB，远低于 32 KiB 上限
                del out[:len(chunk)]
                self._d.write(write_pos, chunk)
                write_pos += len(chunk)
                written += len(chunk)

        try:
            for count, value in self._iter_records(r_count, body_len=r_count * 4):
                out += struct.pack("<h", value) * count
                while len(out) >= _WRITE_CHUNK:
                    chunk = bytes(out[:_WRITE_CHUNK])
                    del out[:_WRITE_CHUNK]
                    self._d.write(write_pos, chunk)
                    write_pos += len(chunk)
                    written += len(chunk)
        except _Truncated:
            # inspect 已确认整帧可读；走到这里说明卡被外部破坏。
            self._state = _STATE_REJECTED
            raise ValueError("card content changed after inspect(); truncated")

        flush_all()

        if written != self._points * 2:
            self._state = _STATE_REJECTED
            raise ValueError("rendered size mismatch")

        self._state = _STATE_RENDERED
        return written
