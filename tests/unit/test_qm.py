"""Hand-derived expectations ported from caj2pdf-rust qm.rs tests."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re

import pytest

from caj2pdf_py.core.qm import CONTEXT_COUNT, ArithmeticDecoder, ContextBank, DecodeError
from caj2pdf_py.core.qm_states import STANDARD_STATES

PINNED_TABLE_SHA256 = "30b944771e6f7815fdb1a6b9cb1864dd8d1403a96e19f33a82dbd65d42141220"


def decoder(data, length, contexts=None):
    return ArithmeticDecoder(data, 0, length, contexts or ContextBank())


def state_of(bank, index):
    return bank.state_index[index], bank.mps[index]


def test_standard_states_match_the_pinned_interoperability_data():
    digest = hashlib.sha256()
    for qe, next_lps, next_mps, switch_mps in STANDARD_STATES:
        digest.update(qe.to_bytes(2, "big"))
        digest.update(bytes([next_lps, next_mps, 1 if switch_mps else 0]))
    assert len(STANDARD_STATES) == 113
    assert digest.hexdigest() == PINNED_TABLE_SHA256


def _rust_repo() -> pathlib.Path | None:
    """The local caj2pdf-rust checkout, from the environment or local_paths.json."""
    value = os.environ.get("CAJ2PDF_RUST_REPO")
    if value:
        return pathlib.Path(value)
    local = pathlib.Path(__file__).resolve().parents[2] / "local_paths.json"
    if local.is_file():
        try:
            entry = json.loads(local.read_text(encoding="utf-8")).get("rust_repo")
        except ValueError:
            return None
        if entry:
            return pathlib.Path(entry)
    return None


def test_standard_states_match_the_rust_source_when_available():
    """Cross-check the transcription against the Rust table itself."""
    rust_repo = _rust_repo()
    if rust_repo is None:
        pytest.skip("CAJ2PDF_RUST_REPO is not set")
    text = (pathlib.Path(rust_repo) / "crates/caj2pdf-core/src/qm/standard.rs").read_text(
        encoding="utf-8"
    )
    rows = [
        (int(qe, 16), int(nlps), int(nmps), switch == "true")
        for qe, nlps, nmps, switch in re.findall(
            r"qe:\s*(0x[0-9a-fA-F]+),\s*next_lps:\s*(\d+),\s*next_mps:\s*(\d+),\s*switch_mps:\s*(true|false)",
            text,
        )
    ]
    assert rows == [tuple(state) for state in STANDARD_STATES]


def test_initializes_registers_with_virtual_zeros():
    bank = ContextBank()
    stripe = decoder([0x12, 0x34, 0x56, 0x78], 3, bank)
    assert (stripe.interval, stripe.code, stripe.bit_counter) == (0x10000, 0x12345600, 8)
    assert (stripe.synthesized_inputs, stripe.physical_bytes_consumed) == (0, 3)
    stripe.finish(0)

    empty = decoder([0xFF], 0, bank)
    assert (empty.code, empty.synthesized_inputs, empty.physical_bytes_consumed) == (0, 3, 0)


@pytest.mark.parametrize(
    ("data", "symbols", "expected"),
    [
        # A zero code stays in the lower subinterval: an MPS that keeps
        # A = 0xA5E3 unrenormalized, then an exchanged-LPS pixel, then the new MPS.
        (
            [0, 0, 0],
            3,
            [
                (False, 0xA5E3, 8, (0, False)),
                (True, 0x978C, 7, (1, True)),
                (True, 0xE40C, 6, (2, True)),
            ],
        ),
        # C = 0xC000 lies in the upper subinterval: an ordinary LPS, then an MPS.
        ([0xC0, 0, 0], 2, [(True, 0xB43A, 7, (1, True)), (True, 0x8EB4, 7, (1, True))]),
        # C = 0x8000 is an MPS first, then lies in the upper subinterval of an
        # exchanged split: an MPS that renormalizes.
        ([0x80, 0, 0], 2, [(False, 0xA5E3, 8, (0, False)), (False, 0xB43A, 7, (1, False))]),
    ],
)
def test_mps_lps_and_conditional_exchanges_update_contexts(data, symbols, expected):
    bank = ContextBank()
    stripe = decoder(data, 3, bank)
    trace = []
    for _ in range(symbols):
        bit = stripe.decode_symbol(0)
        trace.append((bit, stripe.interval, stripe.bit_counter, state_of(bank, 0)))
    assert trace == expected
    stripe.finish(symbols)


def test_the_subinterval_comparisons_are_strict_at_equality():
    """decode_symbol_inner (qm.rs:174-198) compares `code >> 16 < narrowed` and the
    lower subinterval's `narrowed < qe` strictly, and the upper subinterval's
    `narrowed >= qe` inclusively.  The registers are set directly, as the Rust
    tests do for the register operations; hand-derived from Table 24."""
    # code >> 16 == narrowed lies in the upper subinterval: with A = 0x10000 in
    # state 0, narrowed = 0xA5E3 is at least Qe = 0x5A1D, so the bit is the LPS,
    # the state moves to NLPS (1) and the MPS switches.
    bank = ContextBank()
    stripe = decoder([0, 0, 0], 3, bank)
    stripe.interval, stripe.code = 0x10000, 0xA5E3 << 16
    assert stripe.decode_symbol(0) is True
    assert (stripe.interval, stripe.bit_counter) == (0xB43A, 7)
    assert state_of(bank, 0) == (1, True)
    # Lower subinterval with narrowed == qe (state 1: Qe = 0x2586, NMPS = 2): no
    # conditional exchange, the state moves to NMPS and the bit is the MPS.
    bank = ContextBank()
    stripe = decoder([0, 0, 0], 3, bank)
    bank.state_index[0] = 1
    stripe.interval, stripe.code = 2 * 0x2586, 0
    assert stripe.decode_symbol(0) is False
    assert (stripe.interval, stripe.bit_counter) == (0x9618, 6)
    assert state_of(bank, 0) == (2, False)
    # Upper subinterval with narrowed == qe (state 1: NLPS = 14, no switch): the
    # exchange applies, the state moves to NLPS and the bit is the LPS.
    bank = ContextBank()
    stripe = decoder([0, 0, 0], 3, bank)
    bank.state_index[0] = 1
    stripe.interval, stripe.code = 2 * 0x2586, 0x2586 << 16
    assert stripe.decode_symbol(0) is True
    assert (stripe.interval, stripe.bit_counter) == (0x9618, 6)
    assert state_of(bank, 0) == (14, False)


def test_renormalize_inputs_a_byte_when_its_last_step_empties_the_counter():
    """renormalize (qm.rs:146-158) ends with a byte input whenever the loop left
    the bit counter at zero: eight doubling steps from 0x80 reach 0x8000 with
    the counter at zero, so the fourth coded byte is consumed."""
    bank = ContextBank()
    stripe = decoder([0, 0, 0, 0xAB], 4, bank)
    stripe.interval = 0x80
    stripe.renormalize()
    assert (stripe.interval, stripe.bit_counter, stripe.code) == (0x8000, 8, 0xAB00)
    assert stripe.physical_bytes_consumed == 4


def test_fixed_width_register_operations_are_explicit():
    bank = ContextBank()
    stripe = decoder([0, 0, 0, 0xFF], 4, bank)
    stripe.code = 0xFFFFFF00
    stripe.byte_in()
    assert (stripe.code, stripe.physical_bytes_consumed) == (0x0000FE00, 4)
    stripe.interval = 0x7FFF
    stripe.bit_counter = 8
    stripe.renormalize()
    assert (stripe.interval, stripe.bit_counter) == (0xFFFE, 7)


def test_adapted_context_survives_rejected_spans_and_resets():
    bank = ContextBank()
    stripe = decoder([0xC0, 0, 0], 3, bank)
    assert stripe.decode_symbol(1)
    stripe.finish(1)
    assert state_of(bank, 1) == (1, True)

    with pytest.raises(DecodeError) as rejected:
        ArithmeticDecoder([0, 0, 0], 2, 2, bank)
    assert (rejected.value.offset, rejected.value.reason) == (2, "coded span is outside the source")
    assert state_of(bank, 1) == (1, True)

    bank.reset()
    assert state_of(bank, 1) == (0, False)


def test_invalid_context_and_symbol_count_keep_actionable_locations():
    bank = ContextBank()
    stripe = decoder([0, 0, 0], 3, bank)
    with pytest.raises(DecodeError) as invalid:
        stripe.decode_symbol(CONTEXT_COUNT)
    assert (invalid.value.offset, invalid.value.reason) == (
        3,
        "invalid arithmetic context index or count",
    )
    assert stripe.decode_symbol(0) is False
    with pytest.raises(DecodeError) as incomplete:
        stripe.finish(2)
    assert incomplete.value.reason == "decoded symbol count differs from the expected count"


def test_context_bank_requires_exactly_1024_contexts():
    with pytest.raises(DecodeError):
        ContextBank(1023)


def test_a_new_decoder_resets_every_context():
    """Each coded stripe starts from reset contexts (qm.rs tests 440-463)."""
    bank = ContextBank()
    stripe = decoder([0xC0, 0, 0], 3, bank)
    assert stripe.decode_symbol(1)
    assert state_of(bank, 1) == (1, True)
    fresh = decoder([0, 0, 0], 3, bank)
    assert state_of(bank, 1) == (0, False)
    assert fresh.decode_symbol(0) is False


def test_renormalize_stops_as_soon_as_the_interval_reaches_0x8000():
    bank = ContextBank()
    stripe = decoder([0, 0, 0], 3, bank)
    stripe.interval = 0x4000
    stripe.bit_counter = 8
    stripe.renormalize()
    assert stripe.interval == 0x8000


def test_upper_subinterval_uses_the_table_transitions_that_differ():
    """State 0 has equal NLPS and NMPS, so both upper paths agree there."""
    # State 112: Qe 0x59EB, NLPS 112, NMPS 111, no switch. With A = 0x8000 the
    # upper subinterval (A - Qe = 0x2615) is smaller than Qe: the decoded bit is
    # the MPS and the state moves to NMPS.
    bank = ContextBank()
    stripe = decoder([0, 0, 0], 3, bank)
    bank.state_index[0] = 112
    stripe.interval = 0x8000
    stripe.code = 0x8000 << 16
    assert stripe.decode_symbol(0) is False
    assert state_of(bank, 0) == (111, False)
    # State 1: Qe 0x2586, NLPS 14, NMPS 2, no switch. The upper subinterval (0x5A7A)
    # is at least Qe: the bit is the LPS and the state moves to NLPS.
    bank.state_index[0] = 1
    stripe.interval = 0x8000
    stripe.code = 0x8000 << 16
    assert stripe.decode_symbol(0) is True
    assert state_of(bank, 0) == (14, False)
