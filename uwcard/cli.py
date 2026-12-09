"""命令行入口：

    python3 -B -m uwcard setup   [--dir cards]   备卡（含好卡与各类坏卡）
    python3 -B -m uwcard verify                  回归核验（失败非零退出）
    python3 -B -m uwcard demo    [--dir cards]   坏卡拒收 + 续收读回实跑
"""

import argparse
import os
import struct
import sys
import tempfile
import tracemalloc
import unittest

from .capture import CARD_SIZE, Capture
from .device import CardDevice
from .frames import build_all_fixtures, build_frame, full_runs, small_runs

TRANSFER_BUDGET = 48 * 1024 * 1024
MEMORY_BUDGET = 1024 * 1024


# ----------------------------------------------------------------------
# 测量工具
# ----------------------------------------------------------------------
def stage_card(frame):
    """把帧落到一个独占大小的临时卡文件，模拟“导入备卡”。"""
    fd, path = tempfile.mkstemp(prefix="uwcard_", suffix=".card")
    os.close(fd)
    with open(path, "wb") as f:
        f.truncate(CARD_SIZE)
    with open(path, "r+b") as f:
        os.pwrite(f.fileno(), frame, 0)
    return path


def measure_card(frame):
    """导入一张备卡后执行验封+（若通过）回放，返回各项实测指标。"""
    path = stage_card(frame)
    try:
        d = CardDevice(path, CARD_SIZE, create=False)
        cap = Capture(d, len(frame))
        tracemalloc.start()
        baseline, _ = tracemalloc.get_traced_memory()
        result = cap.inspect()
        rendered = cap.render() if result is not None else None
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return {
            "inspect": result,
            "rendered": rendered,
            "read": d.bytes_read,
            "written": d.bytes_written,
            "transfer": d.bytes_read + d.bytes_written,
            "mem_peak_delta": peak - baseline,
        }
    finally:
        d.close()
        os.remove(path)


def read_whole(path):
    with open(path, "rb") as f:
        return f.read()


def readback_points(path, point_count):
    """自偏移 8 起流式读回 point_count 个 i16，逐条产出有符号值。"""
    remaining = point_count * 2
    pos = 8
    carry = b""
    fd = os.open(path, os.O_RDONLY)
    try:
        while remaining > 0:
            k = min(16 * 1024, remaining)
            buf = os.pread(fd, k, pos)
            if not buf:
                raise EOFError("unexpected empty read during readback")
            pos += len(buf)
            remaining -= len(buf)
            data = carry + buf
            usable = len(data) - (len(data) % 2)
            for i in range(0, usable, 2):
                yield struct.unpack_from("<h", data, i)[0]
            carry = data[usable:]
        if carry:
            raise ValueError("odd sample tail")
    finally:
        os.close(fd)


# ----------------------------------------------------------------------
# 子命令
# ----------------------------------------------------------------------
def cmd_setup(args):
    fixtures = build_all_fixtures(args.dir)
    print("备卡目录: %s" % os.path.abspath(args.dir))
    for name, (path, n) in sorted(fixtures.items()):
        print("  %-13s n=%4d  card=%d B  %s"
              % (name, n, os.path.getsize(path), path))
    return 0


def cmd_verify(args):
    start_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "tests")
    suite = unittest.TestLoader().discover(start_dir=start_dir, pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def _check_budgets(name, m, failures):
    if m["transfer"] > TRANSFER_BUDGET:
        print("  [超预算] %s 实传 %d > %d" % (name, m["transfer"], TRANSFER_BUDGET))
        failures += 1
    if m["mem_peak_delta"] > MEMORY_BUDGET:
        print("  [超预算] %s 峰值增量 %d > %d"
              % (name, m["mem_peak_delta"], MEMORY_BUDGET))
        failures += 1
    return failures


def cmd_demo(args):
    if not os.path.isdir(args.dir):
        os.makedirs(args.dir, exist_ok=True)
    meta = build_all_fixtures(args.dir)
    failures = 0

    print("=== 1) 小样好卡验封+回放（期望 3 点，峰峰 65535）===")
    m = measure_card(build_frame(small_runs()))
    print("  inspect=%s render=%s B 实传=%d B 峰值增量=%d B"
          % (m["inspect"], m["rendered"], m["transfer"], m["mem_peak_delta"]))
    if m["inspect"] != (3, 65535) or m["rendered"] != 6:
        print("  [FAIL] 小样结果不符")
        failures += 1
    failures = _check_budgets("small", m, failures)

    print("=== 2) 坏卡逐张拒收（同进程连续处理，整卡原样、render 拒绝）===")
    bad_order = [
        "bad_magic", "bad_crc", "truncated", "zero_runs",
        "zero_count", "oversized", "wrong_length",
    ]
    for name in bad_order:
        path, n = meta[name]
        before = read_whole(path)
        d = CardDevice(path, CARD_SIZE, create=False)
        cap = Capture(d, n)
        result = cap.inspect()
        raised = False
        try:
            cap.render()
        except ValueError:
            raised = True
        d.close()
        untouched = read_whole(path) == before
        ok = result is None and raised and untouched
        if not ok:
            failures += 1
        print("  %-13s inspect=%-4s render拒绝=%-5s 整卡原样=%-5s [%s]"
              % (name, result, raised, untouched, "OK" if ok else "FAIL"))

    print("=== 3) 坏件后同进程续收满卡好卡：验封 -> 回放 -> 读回 ===")
    full_path, full_n = meta["full"]
    d = CardDevice(full_path, CARD_SIZE, create=False)
    cap = Capture(d, full_n)
    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    result = cap.inspect()
    rendered = cap.render()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    points, pp = result
    expect_points = sum(c for c, _ in full_runs())
    print("  满卡 inspect=(点数=%d, 峰峰=%d) render=%d B" % (points, pp, rendered))
    print("  实传 read=%d B write=%d B 合计=%d B（预算 %d B）"
          % (d.bytes_read, d.bytes_written,
             d.bytes_read + d.bytes_written, TRANSFER_BUDGET))
    print("  tracemalloc 峰值增量=%d B（预算 %d B）"
          % (peak - baseline, MEMORY_BUDGET))
    if (points != expect_points or rendered != expect_points * 2
            or d.bytes_read + d.bytes_written > TRANSFER_BUDGET
            or peak - baseline > MEMORY_BUDGET):
        print("  [FAIL] 满卡指标不符")
        failures += 1
    d.close()

    want = (v for c, v in full_runs() for _ in range(c))
    mismatch = sum(
        1 for idx, (g, w) in enumerate(zip(readback_points(full_path, expect_points), want))
        if g != w
    )
    print("  读回比对 %d 点，不一致 %d 个" % (expect_points, mismatch))
    if mismatch:
        failures += 1

    print("=== 4) 小样回放字节（偏移 8 起 6 字节，期望 0080ff7fff7f）===")
    small_path, small_n = meta["small"]
    d2 = CardDevice(small_path, CARD_SIZE, create=False)
    cap2 = Capture(d2, small_n)
    cap2.inspect()
    cap2.render()
    d2.close()
    fd = os.open(small_path, os.O_RDONLY)
    sample_bytes = os.pread(fd, 6, 8)
    os.close(fd)
    ok = sample_bytes.hex() == "0080ff7fff7f"
    print("  %s [%s]" % (sample_bytes.hex(), "OK" if ok else "FAIL"))
    if not ok:
        failures += 1

    print("=== 结论: %s ==="
          % ("全部通过" if failures == 0 else "%d 项失败" % failures))
    return 0 if failures == 0 else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="uwcard")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_setup = sub.add_parser("setup", help="备卡（好卡+坏卡夹具）")
    p_setup.add_argument("--dir", default="cards")
    p_setup.set_defaults(func=cmd_setup)

    p_verify = sub.add_parser("verify", help="回归核验")
    p_verify.set_defaults(func=cmd_verify)

    p_demo = sub.add_parser("demo", help="坏卡拒收与续收读回实跑")
    p_demo.add_argument("--dir", default="cards")
    p_demo.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
