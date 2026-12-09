"""uwcard：超声焊缝检验采集卡的先验封（inspect）再回放（render）库。

业务约定（见题面）：
- 采集卡独占 8 MiB + 12 字节；Capture(d, n) 中 n 为帧字节数。
- 帧结构（小端）：b"UW01" | u32 正游程数 R | R * (u16 次数, i16 值) | u32 CRC32。
- inspect() 零写，返回 (展开点数, 有符号峰峰值)；任何拒收情形返回 None 且整卡原样。
- 验封通过后 render() 恰好可用一次，返回回放字节数，自偏移 8 起写入原序小端 i16。
- 未验、拒收或已转时 render() 抛 ValueError 且零写。
"""

from .capture import Capture, CARD_SIZE, MAGIC, SAMPLE_AREA_BYTES

__all__ = ["Capture", "CARD_SIZE", "MAGIC", "SAMPLE_AREA_BYTES"]
