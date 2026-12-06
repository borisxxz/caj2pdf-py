"""Unit tests for CAJ fragment scanner and narrow PDF recovery submodules.

Ports unit cases from `pattern_matrix.rs`, `source_path.rs`, `link_repair.rs`,
`recovery.rs`, `stream_substitution.rs`, `empty_form.rs`, and `fragment_scan.rs`
in caj2pdf-rust (MIT licence).
"""

from __future__ import annotations

import zlib

import pytest

from caj2pdf_py.core import (
    NEVER_CANCEL,
    BytesSource,
    CancelAfter,
    LimitExceededError,
    Limits,
    MalformedError,
    OperationCancelledError,
)
from caj2pdf_py.core.caj.metadata import CajMetadata, CajPageRow
from caj2pdf_py.core.error import U64_MAX
from caj2pdf_py.core.pdf.fragment import FragmentObject
from caj2pdf_py.core.pdf.input import (
    empty_form,
    link_repair,
    pattern_matrix,
    source_path,
    stream_substitution,
)
from caj2pdf_py.core.pdf.input.fragment_inspect import inspect_head
from caj2pdf_py.core.pdf.input.fragment_scan import (
    FragmentScan,
    ScannedObject,
    scan_fragment_with_candidates,
)
from caj2pdf_py.core.pdf.input.index import Reader
from caj2pdf_py.core.pdf.input.parser import parse_object_head
from caj2pdf_py.core.pdf.input.recovery import (
    FragmentPatch,
    PatchedSource,
    blank_fragment_page,
    substitute_damaged_pages,
)
from caj2pdf_py.core.pdf.types import PdfRange, PdfRef


def _pattern_fixture() -> bytes:
    head = (
        b"7 0 obj\n<< /Type /Pattern /PatternType 1 /PaintType 1 /TilingType 1 "
        b"/Length 45 /Filter /FlateDecode /Resources 8 0 R /XStep 64 /YStep 64 "
        b"/BBox [0 0 64 64] /Matrix [0.72 0 0 -0.719999 -5e-006 842] >>\nstream\n"
    )
    return head + (b"x" * 45) + b"\nendstream\nendobj\n"


def test_pattern_matrix_normalizes_exact_profile_and_rejects_neighbors() -> None:
    data = _pattern_fixture()
    limits = Limits(io_chunk_bytes=1)
    reader = Reader(BytesSource(data), PdfRange(0, len(data)), limits, NEVER_CANCEL)
    res = pattern_matrix.candidate(reader, 0)
    assert res is not None
    scanned, patch = res
    assert scanned.object.reference == PdfRef(7, 0)
    assert patch.original == b"[0.72 0 0 -0.719999 -5e-006 842]"
    assert len(patch.original) == len(patch.replacement)
    assert patch.replacement.startswith(b"[1 0 0 1 0 0]")
    assert patch.replacement.rstrip(b" ") == b"[1 0 0 1 0 0]"

    # Byte-by-byte PatchedSource read
    patched = PatchedSource(BytesSource(data), [patch])
    out = b"".join(patched.read_at(i, 1) for i in range(len(data)))
    assert parse_object_head(out).reference == PdfRef(7, 0)

    # Mutated source fails closed in PatchedSource
    mutated = bytearray(data)
    mutated[patch.offset] ^= 1
    bad_patched = PatchedSource(BytesSource(bytes(mutated)), [patch])
    with pytest.raises(MalformedError, match="source changed"):
        bad_patched.read_at(patch.offset, 4)

    # Neighbor profiles never qualify
    text = data.decode("latin1")
    for src, dst in (
        ("7 0 obj", "7 1 obj"),
        ("7 0 obj", "0 0 obj"),
        ("/Type /Pattern", "/Type /XObject"),
        ("/PatternType 1", "/PatternType 2"),
        ("/PaintType 1", "/PaintType 2"),
        ("/TilingType 1", "/TilingType 2"),
        ("/Length 45", "/Length 44"),
        ("/Length 45", "/Length 45 0 R"),
        ("/Filter /FlateDecode", "/Filter /DCTDecode"),
        ("/Resources 8 0 R", "/Resources << >>"),
        ("/Resources 8 0 R", "/Resources 8 1 R"),
        ("/Resources 8 0 R", "/Resources 0 0 R"),
        ("/XStep 64", "/XStep 32"),
        ("/YStep 64", "/YStep 32"),
        ("/BBox [0 0 64 64]", "/BBox [0 0 65 64]"),
        ("0.72 0 0 -0.719999", "0.73 0 0 -0.719999"),
        ("842]", "843]"),
        ("-5e-006", "-5e+001"),
        ("-5e-006", "0"),
        ("/Matrix", "/Other"),
        ("/Matrix", "/Extra true /Matrix"),
        ("endstream", "endstreaX"),
        ("endobj", "endobX"),
    ):
        alt = text.replace(src, dst).encode("latin1")
        r = Reader(BytesSource(alt), PdfRange(0, len(alt)), Limits(), NEVER_CANCEL)
        assert pattern_matrix.candidate(r, 0) is None, f"{src} -> {dst}"

    # Tight allocation fails with LimitExceededError
    tight = Limits(io_chunk_bytes=1, max_allocation_bytes=len(data) * 3 - 1)
    r_tight = Reader(BytesSource(data), PdfRange(0, len(data)), tight, NEVER_CANCEL)
    with pytest.raises(LimitExceededError):
        pattern_matrix.candidate(r_tight, 0)


def test_pattern_matrix_near_u64_max_cannot_wrap() -> None:
    data = _pattern_fixture()
    end = data.index(b"stream\n") + len(b"stream\n")
    head_only = data[:end]
    start = U64_MAX - end

    class _TailSource:
        def size(self) -> int:
            return U64_MAX

        def read_at(self, offset: int, length: int) -> bytes:
            at = offset - start
            return head_only[at : at + length]

    limits = Limits(max_input_bytes=U64_MAX)
    r = Reader(_TailSource(), PdfRange(0, U64_MAX), limits, NEVER_CANCEL)
    assert pattern_matrix.candidate(r, start) is None


def test_source_path_candidate_neighbors_and_validation() -> None:
    raw = b"13 0 obj\r(/C/report(draft\xa3\xa9.pdf)\rendobj\r"
    limits = Limits(io_chunk_bytes=1)
    signal = CancelAfter.never()
    r = Reader(BytesSource(raw), PdfRange(0, len(raw)), limits, signal)
    res = source_path.candidate(r, 0)
    assert res is not None
    repair, insp = res
    assert repair.original == raw[:-1]
    assert b"<" in repair.replacement and b">" in repair.replacement

    # Cancellation check
    with pytest.raises(OperationCancelledError):
        r_c = Reader(BytesSource(raw), PdfRange(0, len(raw)), limits, CancelAfter(0))
        source_path.candidate(r_c, 0)

    # Neighbor literals rejected
    for bad in (
        b"",
        b"0 0 obj\n(/C/a(b\xa3\xa9.pdf)\nendobj",
        b"13 1 obj\n(/C/a(b\xa3\xa9.pdf)\nendobj",
        b"13 0 obj\n(/c/a(b\xa3\xa9.pdf)\nendobj",
        b"13 0 obj\n(/C:a(b\xa3\xa9.pdf)\nendobj",
        b"13 0 obj\n(/C/a(b).pdf)\nendobj",
        b"13 0 obj\n(/C/a(b\xa3\xa9.txt)\nendobj",
        b"13 0 obj\n(/C/a\\(b\xa3\xa9.pdf)\nendobj",
        b"13 0 obj\n(/C/a((b\xa3\xa9.pdf)\nendobj",
        b"13 0 obj\n(/C/a\xa3\xa9(b.pdf)\nendobj",
        b"13 0 obj\n(/C/a(b\xa3\xa9.pdf)\nendobx",
    ):
        assert source_path._path_span(bad) is None, bad

    # Validation requires sole direct QITE_pageid/F reference on a retained Page
    owner = b"9 0 obj\n<</Type/Page/Parent 5 0 R/QITE_pageid<</F 13 0 R>>>>\nendobj\n"
    combined = bytearray(raw + owner)
    owner_obj = FragmentObject(PdfRef(9, 0), PdfRange(len(raw), len(owner)))
    owner_head = parse_object_head(owner)
    owner_insp = inspect_head(owner_head, owner_obj.range, 0, Limits())
    objs = [
        ScannedObject(repair.object, insp, None),
        ScannedObject(owner_obj, owner_insp, None),
    ]
    assert source_path.validate(BytesSource(combined), repair, objs, [9], Limits(), NEVER_CANCEL)
    assert not source_path.validate(
        BytesSource(combined), repair, objs, [], Limits(), NEVER_CANCEL
    )
    assert not source_path.validate(
        BytesSource(combined), repair, objs[:1], [9], Limits(), NEVER_CANCEL
    )
    combined[11] = ord("D")
    with pytest.raises(MalformedError, match="changed after validation"):
        source_path.validate(BytesSource(combined), repair, objs, [9], Limits(), NEVER_CANCEL)


def test_empty_form_nested_wrapper_recovery_in_fragment_scan() -> None:
    inner = (
        b"5 0 obj\n"
        b"<< /Type /XObject /Subtype /Form /Length 0 "
        b"/BBox [0 0 10 10] /Matrix [1 0 0 1 0 0] >>\n"
        b"stream\n\nendstream\nendobj\n"
    )
    wrapped = (
        b"5 0 obj\n"
        b"<< /Type /XObject /Subtype /Form /Length 0 "
        b"/BBox [0 0 10 10] /Matrix [1 0 0 1 0 0] >>\n"
        b"stream\n"
        + inner
        + b"\nendstream\nendobj\n"
    )
    assert hasattr(empty_form, "candidate")
    scan = scan_fragment_with_candidates(
        BytesSource(wrapped), 0, len(wrapped), Limits(), NEVER_CANCEL, []
    )
    assert len(scan.objects) == 1
    assert scan.objects[0].object.reference == PdfRef(5, 0)
    assert scan.objects[0].object.range.offset > 0


def test_stream_substitution_restores_expanded_flate_and_maps_offsets() -> None:
    # Stored zlib block (level=0) deterministically places b"\xb5\xf4" inside [2, n-4).
    payload = b"CAJ stream substitution header " + b"\xb5\xf4" + b" trailing payload bytes" * 4
    compressed = zlib.compress(payload, 0)
    hit = compressed.find(b"\xb5\xf4", 2, len(compressed) - 4)
    assert hit >= 2, "expected zlib output containing 0xB5 0xF4"
    expanded = compressed[:hit] + b"\xca\xa7\xc2\xe4" + compressed[hit + 2 :]
    declared_len = len(compressed) + 1  # includes trailing LF before endstream
    # Ensure same digit width for direct /Length patch (+2 bytes)
    assert len(str(declared_len)) == len(str(declared_len + 2))
    obj1 = (
        f"1 0 obj\n<< /Filter /FlateDecode /Length {declared_len} >>\nstream\n".encode("ascii")
        + expanded
        + b"\n\r\nendstream\nendobj\n"
    )
    page2 = b"2 0 obj\n<< /Type /Page /Parent 10 0 R /MediaBox [0 0 100 100] >>\nendobj\n"
    body = obj1 + page2
    scan = scan_fragment_with_candidates(
        BytesSource(body), 0, len(body), Limits(), NEVER_CANCEL, []
    )
    assert len(scan.substitutions) == 1
    # Original CAJ page table recorded offset before the 2-byte expansion.
    meta = CajMetadata(
        page_count=1,
        body_start=0,
        body_end_hint=len(body) - 2,
        page_rows=[CajPageRow(offset=len(obj1) - 2, length=len(page2), page_object_id=2)],
        bookmarks=[],
    )
    plan = stream_substitution.Plan.from_scan(scan, meta, Limits())
    assert plan is not None
    src = BytesSource(body)
    plan.verify(src, Limits(), NEVER_CANCEL)
    sub = plan.source(src, Limits(), NEVER_CANCEL)
    assert sub.size() == len(body) - 2
    rescan = scan_fragment_with_candidates(
        sub, 0, meta.body_end_hint, Limits(), NEVER_CANCEL, []
    )
    assert rescan.substitutions == []
    assert rescan.patches == []
    # Logical offset past site maps +2 to physical
    err = MalformedError(offset=len(obj1) - 2, reason="probe")
    assert sub.locate(err).offset == len(obj1)
    assert zlib.decompress(compressed) == payload


def test_link_repair_direct_indirect_absent_ap_and_scalar() -> None:
    link_direct = (
        b"10 0 obj\n<< /Type /Annot /Subtype /Link /Rect [0 0 10 10] "
        b"/Dest [99 0 R /Fit] >>\nendobj\n"
    )
    cand = link_repair.inspect_link_destination_candidate(
        BytesSource(link_direct),
        FragmentObject(PdfRef(10, 0), PdfRange(0, len(link_direct))),
        Limits(),
        NEVER_CANCEL,
    )
    assert cand is not None
    assert cand.kind is link_repair.LinkRepairKind.LINK
    assert cand.target == link_repair.DirectPageTarget(PdfRef(99, 0))
    assert b"/Dest" not in cand.replacement

    link_ap = (
        b"11 0 obj\n<< /Type /Annot /Subtype /Link /BS << /W 0 >> "
        b"/AP << /N 77 0 R >> /Dest [2 0 R /Fit] >>\nendobj\n"
    )
    cand_ap = link_repair.inspect_link_missing_target_candidate(
        BytesSource(link_ap),
        FragmentObject(PdfRef(11, 0), PdfRange(0, len(link_ap))),
        PdfRef(77, 0),
        Limits(),
        NEVER_CANCEL,
    )
    assert cand_ap is not None
    assert cand_ap.target == link_repair.AbsentAppearanceTarget(PdfRef(77, 0), PdfRef(2, 0))
    assert b"/AP" not in cand_ap.replacement
    assert b"/Dest" in cand_ap.replacement

    scalar = b"12 0 obj\n[99 0 R /XYZ 0 0 null]\nendobj\n"
    cand_sc = link_repair.inspect_link_destination_candidate(
        BytesSource(scalar),
        FragmentObject(PdfRef(12, 0), PdfRange(0, len(scalar))),
        Limits(),
        NEVER_CANCEL,
    )
    assert cand_sc is not None
    assert cand_sc.kind is link_repair.LinkRepairKind.SCALAR_DESTINATION
    assert cand_sc.replacement == b"12 0 obj\nnull\nendobj\n"


def test_blank_fragment_page_and_transitive_damaged_substitution() -> None:
    p1 = (
        b"1 0 obj\n<< /Type /Page /Parent 10 0 R /MediaBox [0 0 200 300] "
        b"/Rotate 90 /Contents 3 0 R /Resources << >> >>\nendobj\n"
    )
    p2 = (
        b"2 0 obj\n<< /Type /Page /Parent 10 0 R /MediaBox [0 0 200 300] "
        b"/Contents 4 0 R /Resources << >> >>\nendobj\n"
    )
    c4 = b"4 0 obj\n<< /Length 0 >>\nstream\n\nendstream\nendobj\n"
    # Object 3 is missing -> page 1 must be blanked, page 2 kept.
    blob = p1 + p2 + c4
    src = BytesSource(blob)
    blank = blank_fragment_page(
        src, FragmentObject(PdfRef(1, 0), PdfRange(0, len(p1))), Limits(), NEVER_CANCEL
    )
    assert b"/Rotate 90" in blank and b"/Contents" not in blank and b"/Resources << >>" in blank

    o1 = FragmentObject(PdfRef(1, 0), PdfRange(0, len(p1)))
    o2 = FragmentObject(PdfRef(2, 0), PdfRange(len(p1), len(p2)))
    o4 = FragmentObject(PdfRef(4, 0), PdfRange(len(p1) + len(p2), len(c4)))
    scan = FragmentScan(
        objects=[
            ScannedObject(o1, inspect_head(parse_object_head(p1), o1.range, 0, Limits()), None),
            ScannedObject(o2, inspect_head(parse_object_head(p2), o2.range, 0, Limits()), None),
            ScannedObject(o4, inspect_head(parse_object_head(c4), o4.range, 0, Limits()), None),
        ],
        page_labels=None,
        patches=[],
        source_paths=[],
        substitutions=[],
        damaged=[(PdfRef(3, 0), 0)],
    )
    meta = CajMetadata(
        page_count=2,
        body_start=0,
        body_end_hint=len(blob),
        page_rows=[
            CajPageRow(0, len(p1), 1),
            CajPageRow(len(p1), len(p2) + len(c4), 2),
        ],
        bookmarks=[],
    )
    suffix, omitted = substitute_damaged_pages(src, meta, scan, Limits(), NEVER_CANCEL)
    assert len(omitted) == 1
    assert omitted[0].page_index == 0
    assert suffix.startswith(b"1 0 obj\n")
    assert scan.objects[0].object.range.offset == len(blob)
    assert isinstance(FragmentPatch(0, b"a", b"b"), FragmentPatch)


def test_stream_substitution_inflate_total_in_multi_step_with_trailing_bytes() -> None:
    compressed = zlib.compress(b"A" * 20_000, 6)
    for trailing in (b"", b"X" * 14, b"Y" * 200):
        blob = compressed + trailing
        for chunk in (1, 16, len(compressed), 4096):
            status, total_in = stream_substitution._inflate(
                BytesSource(blob),
                PdfRange(0, len(blob)),
                Limits(io_chunk_bytes=chunk),
                NEVER_CANCEL,
            )
            assert status == "valid"
            assert total_in == len(compressed), (len(trailing), chunk)
