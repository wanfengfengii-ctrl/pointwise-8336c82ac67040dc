"""uwcard 契约回归测试。

覆盖：
- 小样验封/回放字节序与峰峰值；
- render 的未验/拒收/已转 ValueError 且零写；
- 坏魔数、坏 CRC、零游程、零次数、错长、截断、展开超 8 MiB 全部拒收且整卡原样；
- 满卡预算：实传 <= 48 MiB、tracemalloc 峰值增量 <= 1 MiB；
- 短读设备下的正确性；
- 坏件后同进程续收好卡。
"""

import os
import struct
import tempfile
import tracemalloc
import unittest
import zlib

from uwcard.capture import CARD_SIZE, MAGIC, MAX_POINTS, Capture
from uwcard.device import CardDevice
from uwcard.frames import (
    FULL_RUN_COUNTS,
    build_frame,
    build_raw_frame,
    full_runs,
    small_runs,
    write_card,
)

TRANSFER_BUDGET = 48 * 1024 * 1024
MEMORY_BUDGET = 1024 * 1024


class _ShortReadDevice:
    """把每次 read 限制在至多 chunk 字节，强制 Capture 走短读续读路径。"""

    def __init__(self, path, size, chunk=37):
        self._d = CardDevice(path, size, create=False)
        self._chunk = chunk
        self.bytes_read = 0
        self.bytes_written = 0

    def read(self, p, k):
        buf = self._d.read(p, min(k, self._chunk))
        self.bytes_read += len(buf)
        return buf

    def write(self, p, b):
        self._d.write(p, b)
        self.bytes_written += len(b)

    def close(self):
        self._d.close()


class _WriteLimitProbe:
    """记录每次写长度，断言 render 的任何单次写都 <= 32 KiB。"""

    def __init__(self, path, size):
        self._d = CardDevice(path, size, create=False)
        self.max_write = 0
        self.bytes_read = 0
        self.bytes_written = 0

    def read(self, p, k):
        return self._d.read(p, k)

    def write(self, p, b):
        from uwcard.device import MAX_WRITE

        self.max_write = max(self.max_write, len(b))
        assert len(b) <= MAX_WRITE
        self._d.write(p, b)
        self.bytes_written += len(b)

    def close(self):
        self._d.close()


class UwcardTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="uwtest_")

    def tearDown(self):
        for name in os.listdir(self.tmp):
            os.remove(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def card_path(self, name="c.card"):
        return os.path.join(self.tmp, name)

    def make_device(self, frame, name="c.card", truncated=False, short=False):
        path = self.card_path(name)
        if truncated:
            with open(path, "wb") as f:
                f.truncate(CARD_SIZE)
            with open(path, "r+b") as f:
                os.pwrite(f.fileno(), frame[:8], 0)  # 只落头
        else:
            write_card(path, frame)
        if short:
            return _ShortReadDevice(path, CARD_SIZE), path
        return CardDevice(path, CARD_SIZE, create=False), path

    @staticmethod
    def read_file(path):
        with open(path, "rb") as f:
            return f.read()


class TestGoodCards(UwcardTestBase):
    def test_small_sample_contract(self):
        frame = build_frame(small_runs())
        d, path = self.make_device(frame)
        cap = Capture(d, len(frame))
        self.assertEqual(cap.inspect(), (3, 65535))
        self.assertEqual(cap.render(), 6)
        d.close()
        with open(path, "rb") as f:
            self.assertEqual(os.pread(f.fileno(), 6, 8).hex(),
                             "0080ff7fff7f")

    def test_render_twice_raises_and_second_is_zero_write(self):
        frame = build_frame(small_runs())
        d, _ = self.make_device(frame)
        cap = Capture(d, len(frame))
        cap.inspect()
        self.assertEqual(cap.render(), 6)
        written_before = d.bytes_written
        with self.assertRaises(ValueError):
            cap.render()
        self.assertEqual(d.bytes_written, written_before)  # 零写
        d.close()

    def test_render_without_inspect_raises_zero_write(self):
        frame = build_frame(small_runs())
        d, path = self.make_device(frame)
        before = self.read_file(path)
        cap = Capture(d, len(frame))
        with self.assertRaises(ValueError):
            cap.render()
        self.assertEqual(d.bytes_written, 0)
        d.close()
        self.assertEqual(self.read_file(path), before)

    def test_render_after_rejection_raises_zero_write(self):
        good = build_frame(small_runs())
        bad = b"UWXX" + good[4:]
        d, path = self.make_device(bad)
        before = self.read_file(path)
        cap = Capture(d, len(bad))
        self.assertIsNone(cap.inspect())
        with self.assertRaises(ValueError):
            cap.render()
        self.assertEqual(d.bytes_written, 0)
        d.close()
        self.assertEqual(self.read_file(path), before)

    def test_inspect_is_zero_write(self):
        frame = build_frame(full_runs())
        d, path = self.make_device(frame)
        before = self.read_file(path)
        cap = Capture(d, len(frame))
        result = cap.inspect()
        self.assertIsNotNone(result)
        self.assertEqual(d.bytes_written, 0)
        d.close()
        self.assertEqual(self.read_file(path), before)

    def test_short_read_device_still_works(self):
        frame = build_frame([(5, -1), (3, 200), (2, -30000)])
        d, path = self.make_device(frame, short=True)
        cap = Capture(d, len(frame))
        points, pp = cap.inspect()
        self.assertEqual((points, pp), (10, 30200))
        self.assertEqual(cap.render(), 20)
        d.close()
        expected = (struct.pack("<h", -1) * 5
                    + struct.pack("<h", 200) * 3
                    + struct.pack("<h", -30000) * 2)
        with open(path, "rb") as f:
            self.assertEqual(os.pread(f.fileno(), 20, 8), expected)

    def test_full_card_budgets(self):
        frame = build_frame(full_runs())
        self.assertEqual(len(FULL_RUN_COUNTS), 19)
        self.assertEqual(sum(FULL_RUN_COUNTS), MAX_POINTS)
        d, _ = self.make_device(frame, name="full.card")
        cap = Capture(d, len(frame))
        tracemalloc.start()
        base, _ = tracemalloc.get_traced_memory()
        result = cap.inspect()
        rendered = cap.render()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        d.close()

        self.assertEqual(result[0], MAX_POINTS)
        self.assertEqual(rendered, MAX_POINTS * 2)
        self.assertLessEqual(peak - base, MEMORY_BUDGET)
        transfer = d.bytes_read + d.bytes_written
        self.assertLessEqual(transfer, TRANSFER_BUDGET)
        # 实传量级合理：两遍帧 + 8 MiB 回放
        self.assertGreater(transfer, MAX_POINTS * 2)

    def test_full_card_readback_matches_runs(self):
        frame = build_frame(full_runs())
        d, path = self.make_device(frame)
        cap = Capture(d, len(frame))
        cap.inspect()
        cap.render()
        d.close()
        fd = os.open(path, os.O_RDONLY)
        try:
            pos = 8
            for count, value in full_runs():
                chunk = os.pread(fd, count * 2, pos)
                self.assertEqual(chunk, struct.pack("<h", value) * count)
                pos += count * 2
        finally:
            os.close(fd)

    def test_every_single_write_within_32kib(self):
        from uwcard.device import MAX_WRITE

        frame = build_frame(full_runs())
        path = self.card_path("probe.card")
        write_card(path, frame)
        d = _WriteLimitProbe(path, CARD_SIZE)
        cap = Capture(d, len(frame))
        cap.inspect()
        cap.render()
        self.assertLessEqual(d.max_write, MAX_WRITE)
        self.assertEqual(d.bytes_written, MAX_POINTS * 2)
        d.close()


class TestRejections(UwcardTestBase):
    def _assert_rejected_untouched(self, frame, n=None, truncated=False):
        d, path = self.make_device(frame, truncated=truncated)
        before = self.read_file(path)
        cap = Capture(d, n if n is not None else len(frame))
        self.assertIsNone(cap.inspect())
        with self.assertRaises(ValueError):
            cap.render()
        self.assertEqual(d.bytes_written, 0)
        d.close()
        self.assertEqual(self.read_file(path), before)

    def test_bad_magic(self):
        frame = build_frame(small_runs())
        self._assert_rejected_untouched(b"UWXX" + frame[4:])

    def test_bad_crc(self):
        frame = build_frame(full_runs())
        bad = frame[:-4] + struct.pack(
            "<I", (struct.unpack("<I", frame[-4:])[0] ^ 0xDEADBEEF) & 0xFFFFFFFF
        )
        self._assert_rejected_untouched(bad)

    def test_zero_run_count_in_header(self):
        frame = MAGIC + struct.pack("<I", 0)
        frame += struct.pack("<Hh", 1, 1) + struct.pack(
            "<I", zlib.crc32(frame) & 0xFFFFFFFF)
        self._assert_rejected_untouched(frame)

    def test_zero_count_in_record(self):
        self._assert_rejected_untouched(
            build_raw_frame([(0, 1), (4, 2)]))

    def test_wrong_length_mismatch(self):
        frame = build_frame(small_runs())
        # 头声明 3 条，按实际帧 n 只能推出 2 条
        bad = MAGIC + struct.pack("<I", 3) + frame[8:]
        self._assert_rejected_untouched(bad)

    def test_truncated_card_empty_read(self):
        frame = build_frame(full_runs())
        self._assert_rejected_untouched(frame, n=len(frame), truncated=True)

    def test_oversized_expansion(self):
        frame = build_frame([(32768, i % 100 - 50) for i in range(130)])
        # 130 * 32768 = 4,259,840 > 4,194,304
        self.assertGreater(130 * 32768, MAX_POINTS)
        self._assert_rejected_untouched(frame)

    def test_n_too_small_or_misaligned(self):
        frame = build_frame(small_runs())
        for bad_n in (0, 8, 11, 13, CARD_SIZE + 1):
            d, _ = self.make_device(frame, name="n%d.card" % bad_n)
            cap = Capture(d, bad_n)
            self.assertIsNone(cap.inspect(), "n=%d 应拒收" % bad_n)
            with self.assertRaises(ValueError):
                cap.render()
            d.close()


class TestDeviceContract(UwcardTestBase):
    def test_write_limits_and_empty_read(self):
        from uwcard.device import MAX_WRITE

        path = self.card_path("d.card")
        d = CardDevice(path, CARD_SIZE, create=True)
        # 单次写 <= 32 KiB
        with self.assertRaises(ValueError):
            d.write(0, b"\x00" * (MAX_WRITE + 1))
        # 无外写
        with self.assertRaises(ValueError):
            d.write(CARD_SIZE - 1, b"\x00\x00")
        # 合法写全写、可正确读回
        d.write(10, b"ABCDEF")
        self.assertEqual(d.read(10, 6), b"ABCDEF")
        # 越界空读
        self.assertEqual(d.read(CARD_SIZE, 4), b"")
        d.close()

    def test_short_read_on_file_tail(self):
        path = self.card_path("t.card")
        with open(path, "wb") as f:
            f.truncate(100)  # 截断卡：尾部短读、再读为空
        d = CardDevice(path, CARD_SIZE, create=False)
        self.assertEqual(d.read(98, 8), b"\x00\x00")  # 短读
        self.assertEqual(d.read(100, 8), b"")         # 空读
        d.close()


class TestContinuation(UwcardTestBase):
    def test_good_card_after_bad_in_same_process(self):
        bad_frame = b"NOPE" + build_frame(small_runs())[4:]
        d1, p1 = self.make_device(bad_frame, name="bad.card")
        cap1 = Capture(d1, len(bad_frame))
        self.assertIsNone(cap1.inspect())
        d1.close()

        good = build_frame(small_runs())
        d2, p2 = self.make_device(good, name="good.card")
        cap2 = Capture(d2, len(good))
        self.assertEqual(cap2.inspect(), (3, 65535))
        self.assertEqual(cap2.render(), 6)
        d2.close()
        with open(p2, "rb") as f:
            self.assertEqual(os.pread(f.fileno(), 6, 8).hex(),
                             "0080ff7fff7f")


class TestRunSplitting(unittest.TestCase):
    """满卡逻辑游程次数超过 u16 上限，编码层切分后线路格式仍是 u16+i16。"""

    def test_physical_records_fit_u16_and_preserve_expansion(self):
        from uwcard.frames import _split_oversized

        runs = full_runs()
        physical = _split_oversized(runs)
        self.assertTrue(all(1 <= c <= 0xFFFF for c, _ in physical))
        self.assertEqual(sum(c for c, _ in physical), MAX_POINTS)
        # 131072=2*65535+2（3 段）；1835008=28*65535+28（29 段）
        self.assertEqual(len(physical), 9 * 3 + 29 + 9 * 3)
        # 物理记录逐条都是定宽 4 字节，帧长与 R 自洽
        frame = build_frame(runs)
        r = struct.unpack_from("<I", frame, 4)[0]
        self.assertEqual(r, len(physical))
        self.assertEqual(len(frame), 8 + r * 4 + 4)

    def test_split_full_card_render_roundtrip(self):
        frame = build_frame(full_runs())
        tmp = tempfile.mkdtemp(prefix="uwsplit_")
        try:
            path = os.path.join(tmp, "c.card")
            write_card(path, frame)
            d = CardDevice(path, CARD_SIZE, create=False)
            cap = Capture(d, len(frame))
            points, _ = cap.inspect()
            self.assertEqual(points, MAX_POINTS)
            self.assertEqual(cap.render(), MAX_POINTS * 2)
            d.close()
            fd = os.open(path, os.O_RDONLY)
            try:
                pos = 8
                for count, value in full_runs():
                    chunk = os.pread(fd, count * 2, pos)
                    self.assertEqual(chunk, struct.pack("<h", value) * count)
                    pos += count * 2
            finally:
                os.close(fd)
        finally:
            for name in os.listdir(tmp):
                os.remove(os.path.join(tmp, name))
            os.rmdir(tmp)


if __name__ == "__main__":
    unittest.main()
