"""ITU-T T.88 (02/2000) Annex E Table E.1 MQ probability states.

Ported verbatim from caj2pdf-rust `crates/caj2pdf-core/src/jbig2/mq/standard.rs`
(MIT licence).  Each tuple is `(qe, next_mps, next_lps, switch_mps)` in T.88
Table E.1 order (47 entries, indices 0..46).
"""

from __future__ import annotations

MqStateTuple = tuple[int, int, int, bool]

MQ_STATE_COUNT: int = 47

STANDARD_STATES: tuple[MqStateTuple, ...] = (
    (0x5601, 1, 1, True),     # 0
    (0x3401, 2, 6, False),    # 1
    (0x1801, 3, 9, False),    # 2
    (0x0AC1, 4, 12, False),   # 3
    (0x0521, 5, 29, False),   # 4
    (0x0221, 38, 33, False),  # 5
    (0x5601, 7, 6, True),     # 6
    (0x5401, 8, 14, False),   # 7
    (0x4801, 9, 14, False),   # 8
    (0x3801, 10, 14, False),  # 9
    (0x3001, 11, 17, False),  # 10
    (0x2401, 12, 18, False),  # 11
    (0x1C01, 13, 20, False),  # 12
    (0x1601, 29, 21, False),  # 13
    (0x5601, 15, 14, True),   # 14
    (0x5401, 16, 14, False),  # 15
    (0x5101, 17, 15, False),  # 16
    (0x4801, 18, 16, False),  # 17
    (0x3801, 19, 17, False),  # 18
    (0x3401, 20, 18, False),  # 19
    (0x3001, 21, 19, False),  # 20
    (0x2801, 22, 19, False),  # 21
    (0x2401, 23, 20, False),  # 22
    (0x2201, 24, 21, False),  # 23
    (0x1C01, 25, 22, False),  # 24
    (0x1801, 26, 23, False),  # 25
    (0x1601, 27, 24, False),  # 26
    (0x1401, 28, 25, False),  # 27
    (0x1201, 29, 26, False),  # 28
    (0x1101, 30, 27, False),  # 29
    (0x0AC1, 31, 28, False),  # 30
    (0x09C1, 32, 29, False),  # 31
    (0x08A1, 33, 30, False),  # 32
    (0x0521, 34, 31, False),  # 33
    (0x0441, 35, 32, False),  # 34
    (0x02A1, 36, 33, False),  # 35
    (0x0221, 37, 34, False),  # 36
    (0x0141, 38, 35, False),  # 37
    (0x0111, 39, 36, False),  # 38
    (0x0085, 40, 37, False),  # 39
    (0x0049, 41, 38, False),  # 40
    (0x0025, 42, 39, False),  # 41
    (0x0015, 43, 40, False),  # 42
    (0x0009, 44, 41, False),  # 43
    (0x0005, 45, 42, False),  # 44
    (0x0001, 45, 43, False),  # 45
    (0x5601, 46, 46, False),  # 46
)

assert len(STANDARD_STATES) == MQ_STATE_COUNT
