"""CardDevice：采集卡设备 d 的参考实现。

约束兑现：
- 仅使用本对象（Python 堆 + 一个临时文件后端）与传入的 d，无其他外部存储。
- read(p, k) 可短读：文件尾部按需返回少于 k 的字节；空读（越界/空卡/截断卡）
  返回 b""，由上层按“空读即截断”处理。
- write(p, b) 全写：内部循环直到 b 全部落盘，单次调用对外仍视为一次写，
  且强制 p 为字节偏移、len(b) <= 32 KiB、无外写（不越过卡容量）。
- bytes_read / bytes_written 记录实传字节，供 48 MiB 预算核验。
"""

import os

MAX_WRITE = 32 * 1024


class CardDevice:
    def __init__(self, path, size, create=True):
        self.size = int(size)
        self.bytes_read = 0
        self.bytes_written = 0
        if create:
            # 新建独占卡：整卡清零。
            self._f = open(path, "w+b", buffering=0)
            self._f.truncate(self.size)
        else:
            # 导入已备卡（可能被截断，以实际文件长度为准，空读照常出现）。
            self._f = open(path, "r+b", buffering=0)

    def read(self, p, k):
        if p < 0 or k < 0:
            raise ValueError("bad read offset/length")
        if p >= self.size:
            return b""
        data = os.pread(self._f.fileno(), k, p)
        self.bytes_read += len(data)
        return data  # 短读自然发生：文件尾部或截断卡

    def write(self, p, b):
        if p < 0:
            raise ValueError("bad write offset")
        if len(b) > MAX_WRITE:
            raise ValueError("single write must be <= 32 KiB")
        if p + len(b) > self.size:  # 无外写
            raise ValueError("write beyond card size")
        view = memoryview(b)
        total = 0
        while total < len(view):
            done = os.pwrite(self._f.fileno(), view[total:], p + total)
            if done <= 0:
                raise OSError("short write")
            total += done
        self.bytes_written += total

    def close(self):
        if self._f is not None:
            self._f.close()
            self._f = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
