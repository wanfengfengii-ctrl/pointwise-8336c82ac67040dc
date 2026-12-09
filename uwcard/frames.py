"""帧构造、样值序列与备卡/坏卡夹具。

帧布局（小端）：
    b"UW01" | u32 游程数 R | R * (u16 次数, i16 值) | u32 CRC32
CRC32 覆盖此前全部字节（标准 zlib CRC，初值 0）。
"""

import os
import random
import struct
import zlib

from .capture import CARD_SIZE, MAGIC, MAX_POINTS

# 满卡游程次数：9×131072、1×1835008、9×131072（共 19 条，合计 4,194,304 点 = 8 MiB）
FULL_RUN_COUNTS = [131072] * 9 + [1835008] + [131072] * 9
SAMPLE_SEED = 9173
U16_MAX = 0xFFFF


def _split_oversized(runs):
    """帧格式明定“次数”为 u16（上限 65535），而满卡逻辑游程次数（131072、
    1835008）超出该上限。严格保留 u16+i16 的定宽 4 字节记录格式：将超长逻辑
    游程在编码层切成若干 u16 可表示的同值物理记录。展开点数与样值原序不变，
    游程数 R 按物理记录计数。
    """
    physical = []
    for count, value in runs:
        while count > U16_MAX:
            physical.append((U16_MAX, value))
            count -= U16_MAX
        if count > 0:
            physical.append((count, value))
    return physical


def build_frame(runs):
    """由 [(次数, 值), ...] 构造一帧（含 CRC32）；超 u16 的次数自动切分。"""
    runs = _split_oversized(runs)
    return build_raw_frame(runs)


def build_raw_frame(runs):
    """不做任何规范化的帧构造（用于构造零次数等坏卡夹具）。"""
    body = b"".join(struct.pack("<Hh", c, v) for c, v in runs)
    head = MAGIC + struct.pack("<I", len(runs))
    crc = zlib.crc32(head + body) & 0xFFFFFFFF
    return head + body + struct.pack("<I", crc)


def full_runs():
    """满卡 19 条游程；样值逐条取 Random(9173).randint(-32768, 32767)。"""
    rng = random.Random(SAMPLE_SEED)
    return [(c, rng.randint(-32768, 32767)) for c in FULL_RUN_COUNTS]


def small_runs():
    """小样：(1,-32768),(2,32767)。"""
    return [(1, -32768), (2, 32767)]


def _new_zeroed_card(path, size=CARD_SIZE):
    with open(path, "wb") as f:
        f.truncate(size)


def write_card(path, frame, size=CARD_SIZE):
    """备卡：整卡清零后从偏移 0 写入帧。"""
    _new_zeroed_card(path, size)
    if len(frame) > size:
        raise ValueError("frame larger than card")
    with open(path, "r+b") as f:
        os.pwrite(f.fileno(), frame, 0)


def build_all_fixtures(cards_dir):
    """在 cards_dir 下生成全套备卡与坏卡，返回 {名称: (路径, 帧字节数)}。"""
    os.makedirs(cards_dir, exist_ok=True)
    fixtures = {}

    def put(name, frame):
        path = os.path.join(cards_dir, name + ".card")
        write_card(path, frame)
        fixtures[name] = (path, len(frame))
        return path

    # 好卡：满卡
    full = build_frame(full_runs())
    put("full", full)

    # 好卡：小样
    small = build_frame(small_runs())
    put("small", small)

    # 坏魔数（首 4 字节翻转）
    bad_magic = b"UWXX" + full[4:]
    put("bad_magic", bad_magic)

    # 坏 CRC（末 4 字节加一）
    bad_crc = full[:-4] + struct.pack(
        "<I", (struct.unpack("<I", full[-4:])[0] + 1) & 0xFFFFFFFF
    )
    put("bad_crc", bad_crc)

    # 截断卡：整卡仍为标准大小，但只落 8 字节头，读取记录时空读
    trunc_path = os.path.join(cards_dir, "truncated.card")
    _new_zeroed_card(trunc_path)
    with open(trunc_path, "r+b") as f:
        os.pwrite(f.fileno(), full[:8], 0)
    fixtures["truncated"] = (trunc_path, len(full))

    # 零游程数（头中标 0）
    zero_run = build_raw_frame([(1, 1)])
    zero_run = MAGIC + struct.pack("<I", 0) + zero_run[8:]
    put("zero_runs", zero_run)

    # 记录内零次数（CRC 合法，但次数字段为 0，必须拒收）
    zero_count_frame = build_raw_frame([(0, 123), (5, 7)])
    put("zero_count", zero_count_frame)

    # 展开超 8 MiB：130 条 × 32768 点 = 4,259,840 > 4,194,304
    oversized = build_frame([(32768, i % 100 - 50) for i in range(130)])
    put("oversized", oversized)

    # 错长：头声明的游程数与 n 推算不一致（按 full 的 n 读，但头里多写一条）
    wrong_len = MAGIC + struct.pack("<I", 25) + full[8:]
    put("wrong_length", wrong_len)

    return fixtures


def frame_n(frame):
    return len(frame)
