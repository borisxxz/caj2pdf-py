"""Unit tests for PDF syntax parsing, tail footer recognition, and page-tree walk.

Ports all unit tests from caj2pdf-rust `pdf/input/parser.rs:906-1316` plus
coverage for `footer.rs` and `page_walk.rs`.
"""

from __future__ import annotations

import struct
import zlib

import pytest

from caj2pdf_py.core.error import U16_MAX, U32_MAX, OperationCancelledError
from caj2pdf_py.core.iosrc import NEVER_CANCEL, CancelAfter
from caj2pdf_py.core.pdf.input.footer import block_padding, recognized
from caj2pdf_py.core.pdf.input.parser import (
    MAX_DICTIONARY_ENTRIES,
    MAX_REFERENCES_PER_OBJECT,
    MAX_SYNTAX_DEPTH,
    EndObjectTail,
    ParseError,
    ParseIssue,
    StreamTail,
    Syntax,
    array_values,
    destination_page,
    exact_name,
    exact_reference,
    exact_unsigned,
    first_id_string,
    goto_destination,
    media_box,
    parse_object_head,
    parse_resource_repair_candidate,
    reference_array,
    unsigned_array,
    valid_text_string,
    xyz_destination_page,
)
from caj2pdf_py.core.pdf.page_walk import CountMismatch, PageNode, PageStep, PageWalk
from caj2pdf_py.core.pdf.types import PdfRef


def _head_issue(raw: bytes) -> ParseIssue:
    with pytest.raises(ParseError) as exc:
        parse_object_head(raw)
    return exc.value.issue


def test_nested_values_keep_dictionary_names_and_indirect_references() -> None:
    raw = (
        b"12 0 obj\r<< /Ty#70e /Page "
        b"/Values [true false null -2 .5 <ABC> (a\\(b\\)c) << /Child 3 1 R >>] "
        b"/Parent 2 0 R >>\rendobj"
    )
    head = parse_object_head(raw)
    assert head.reference == PdfRef(12, 0)
    assert head.dictionary is not None
    assert head.dictionary.value(b"Type") == b"/Page"
    assert head.references == [PdfRef(3, 1), PdfRef(2, 0)]
    assert head.max_reference == 3
    assert isinstance(head.tail, EndObjectTail)


def test_stream_head_stops_at_binary_payload_with_crlf() -> None:
    raw = b"5 0 obj\n<< /Length 8 >>\nstream\r\nendobj!!\nendstream\nendobj"
    head = parse_object_head(raw)
    assert isinstance(head.tail, StreamTail)
    assert head.bytes[head.tail.data_start : head.tail.data_start + 8] == b"endobj!!"

    lone_cr = parse_object_head(b"5 0 obj << /Length 1 >> stream\rX")
    assert isinstance(lone_cr.tail, StreamTail)
    assert lone_cr.bytes[lone_cr.tail.data_start : lone_cr.tail.data_start + 1] == b"X"

    with pytest.raises(ParseError):
        parse_object_head(b"5 0 obj << /Length 0 >> stream X")

    split = _head_issue(b"5 0 obj << /Length 1 >> stream\r")
    assert split.incomplete


def test_invalid_values_and_limits_fail_without_guessing() -> None:
    for raw in (
        b"1 0 obj <ABG> endobj",
        b"1 0 obj (unterminated endobj",
        b"1 0 obj /Bad#GG endobj",
        b"1 0 obj /Bad#",
        b"1 0 obj 1.2.3 endobj",
        b"1 0 obj << /A [1 2 >> endobj",
        b"0 0 obj null endobj",
        b"4294967296 0 obj null endobj",
    ):
        with pytest.raises(ParseError, match="."):
            parse_object_head(raw)

    nested = (
        b"1 0 obj "
        + b"[" * (MAX_SYNTAX_DEPTH + 1)
        + b"0"
        + b"]" * (MAX_SYNTAX_DEPTH + 1)
        + b" endobj"
    )
    issue = _head_issue(nested)
    assert issue.limit == ("PDF syntax depth", MAX_SYNTAX_DEPTH, MAX_SYNTAX_DEPTH + 1)


def test_destination_and_box_helpers_reject_ambiguous_values() -> None:
    page = PdfRef(7, 2)
    assert destination_page(b"[7 2 R /XYZ 0 300 null]") == page
    assert destination_page(b"[7 2 R null]") is None
    assert destination_page(b"/named") is None
    assert xyz_destination_page(b"[7 2 R /XYZ 0 300 null]") == page
    assert xyz_destination_page(b"[7 2 R /Fit]") is None
    assert xyz_destination_page(b"[7 2 R /XYZ 0 300]") is None
    assert len(reference_array(b"[7 2 R 8 0 R]", 2) or []) == 2
    assert reference_array(b"[7 2 R 8 0 R]", 1) is None
    assert media_box(b"[0 0 100 200]") == (0.0, 0.0, 100.0, 200.0)
    assert media_box(b"[0 0 0 200]") is None
    assert media_box(b"[0 0 1 NaN]") is None
    assert exact_unsigned(b"18446744073709551616") is None
    assert exact_reference(b"0 0 R") is None
    assert goto_destination(b"<< /Type /Action /S /GoTo /D [7 2 R /Fit] >>") == b"[7 2 R /Fit]"
    assert goto_destination(b"<< /S /GoTo /D (dest) >>") == b"(dest)"
    assert goto_destination(b"<< /S /URI /URI (https://example.invalid) >>") is None
    assert goto_destination(b"<< /S /GoTo /D (x) /Next <<>> >>") is None


def test_nested_duplicate_names_and_invalid_id_forms_are_rejected() -> None:
    issue = _head_issue(
        b"1 0 obj << /Resources << /ProcSet [/PDF] /ProcSet [/Text] >> >> endobj"
    )
    assert issue.ambiguous

    dup_raw = (
        b"1 0 obj << /Type /Page /Resources << /ExtGState "
        b"<< /GS1 2 0 R /GS1 3 0 R >> >> >> endobj"
    )
    assert _head_issue(dup_raw).ambiguous
    cand = parse_resource_repair_candidate(dup_raw)
    assert cand.resource_duplicate is not None
    assert cand.resource_duplicate.first == PdfRef(2, 0)
    assert cand.resource_duplicate.second == PdfRef(3, 0)
    assert (
        dup_raw[cand.resource_duplicate.blank_start : cand.resource_duplicate.blank_end]
        == b"/GS1 3 0 R"
    )

    assert first_id_string(b" [ % comment\r\n <0123> (second) ] ") == b"<0123>"
    assert first_id_string(rb"[(first\)id) <ABCD>]") == rb"(first\)id)"
    assert first_id_string(b"[(a (nested) b) < 0a 1B >]") == b"(a (nested) b)"
    assert first_id_string(b"[<00 11\n22> (x)] % trailing comment") == b"<00 11\n22>"
    for value in (
        b"/Bogus",
        b"[]",
        b"[<01>]",
        b"[1 2]",
        b"[1 0 R <00>]",
        b"[<01> <02> <03>]",
        b"[<<>> <02>]",
        b"<00> <11>",
        b"[<00> <11>] junk",
        b"[<00> <11",
        rb"[(ends with escape\\",
        b"[(unbalanced (nested) <11>]",
    ):
        assert first_id_string(value) is None, f"accepted invalid ID: {value!r}"


def test_comments_are_whitespace_between_tokens() -> None:
    raw = (
        b"% leading comment\r\n+7 % number comment\n"
        b"0 obj%\r<< /Kind /Note % trailing\n>> % tail\nendobj"
    )
    head = parse_object_head(raw)
    assert head.reference == PdfRef(7, 0)
    assert head.dictionary is not None
    assert head.dictionary.value(b"Kind") == b"/Note"
    assert isinstance(head.tail, EndObjectTail)
    assert exact_unsigned(b" +42 % explicit sign\n") == 42


def test_object_keywords_distinguish_truncation_from_bad_syntax() -> None:
    trunc = _head_issue(b"1 0 ob")
    assert trunc.incomplete
    assert trunc.reason == "PDF keyword is truncated"
    assert trunc.at == 4

    glued = _head_issue(b"1 0 objx null endobj")
    assert not glued.incomplete
    assert glued.reason == "PDF keyword lacks a delimiter"
    assert glued.at == 7

    missing_tail = _head_issue(b"1 0 obj null trailer")
    assert not missing_tail.incomplete
    assert missing_tail.reason == "PDF object lacks endobj or stream"
    assert missing_tail.at == 13

    dangling_pair = _head_issue(b"1 0 obj 5 0")
    assert dangling_pair.incomplete
    assert dangling_pair.reason == "PDF reference may be truncated"

    other = _head_issue(b"1 0 xyz null endobj")
    assert not other.incomplete
    assert other.reason == "unexpected PDF keyword"
    assert other.at == 4


def test_name_escapes_decode_or_report_their_position() -> None:
    head = parse_object_head(b"1 0 obj << /A#42 /V#43 >> endobj")
    assert head.dictionary is not None
    assert head.dictionary.value(b"AB") == b"/V#43"
    assert exact_name(b"/V#43") == b"VC"
    for raw, at, inc, reason in (
        (b"1 0 obj << /A#4", 13, True, "escaped PDF name is truncated"),
        (b"1 0 obj << /A#G1 1 >> endobj", 14, False, "invalid PDF name escape"),
        (b"1 0 obj << /A#4G 1 >> endobj", 15, False, "invalid PDF name escape"),
        (b"1 0 obj << /A /V#4", 16, True, "escaped PDF name is truncated"),
        (b"1 0 obj << /A /V#G1 >> endobj", 17, False, "invalid PDF name escape"),
        (b"1 0 obj << /A /V#4G >> endobj", 18, False, "invalid PDF name escape"),
    ):
        issue = _head_issue(raw)
        assert (issue.at, issue.incomplete, issue.reason) == (at, inc, reason), raw


def test_oversized_reference_components_are_not_remembered() -> None:
    for raw in (b"1 0 obj [4294967296 0 R] endobj", b"1 0 obj [1 65536 R] endobj"):
        issue = _head_issue(raw)
        assert issue.reason == "invalid PDF value token"
        assert raw[issue.at] == ord("R")
    head = parse_object_head(b"1 0 obj [4294967295 65535 R] endobj")
    assert head.references == [PdfRef(U32_MAX, U16_MAX)]


def test_exact_references_and_object_heads_reject_oversized_components() -> None:
    assert exact_reference(b"4294967295 65535 R") == PdfRef(U32_MAX, U16_MAX)
    assert exact_reference(b"4294967296 0 R") is None
    assert exact_reference(b"1 65536 R") is None
    issue = _head_issue(b"1 65536 obj null endobj")
    assert (issue.at, issue.reason) == (0, "PDF generation exceeds 16 bits")


def test_string_nesting_is_bounded() -> None:
    def _nested(depth: int) -> bytes:
        return b"1 0 obj " + b"(" * depth + b")" * depth + b" endobj"

    parse_object_head(_nested(MAX_SYNTAX_DEPTH))
    issue = _head_issue(_nested(MAX_SYNTAX_DEPTH + 1))
    assert issue.limit == ("PDF string nesting", MAX_SYNTAX_DEPTH, MAX_SYNTAX_DEPTH + 1)
    assert issue.at == 8 + MAX_SYNTAX_DEPTH + 1


def test_dictionary_entry_point_rejects_depth_truncation_and_wrong_tokens() -> None:
    with pytest.raises(ParseError) as exc:
        Syntax(b"<< >>").dictionary(MAX_SYNTAX_DEPTH + 1)
    assert exc.value.issue.limit == (
        "PDF dictionary depth",
        MAX_SYNTAX_DEPTH,
        MAX_SYNTAX_DEPTH + 1,
    )

    with pytest.raises(ParseError) as exc:
        Syntax(b"<").dictionary(0)
    assert exc.value.issue.incomplete
    assert exc.value.issue.reason == "PDF dictionary is truncated"

    with pytest.raises(ParseError) as exc:
        Syntax(b"[1]").dictionary(0)
    assert not exc.value.issue.incomplete
    assert (exc.value.issue.at, exc.value.issue.reason) == (0, "expected PDF dictionary")

    with pytest.raises(ParseError) as exc:
        Syntax(b"<< /A 1").dictionary(0)
    assert exc.value.issue.incomplete
    assert (exc.value.issue.at, exc.value.issue.reason) == (7, "PDF dictionary is truncated")


def test_dictionary_entry_count_is_bounded() -> None:
    prefix = b"<<" + b"/A 1 " * MAX_DICTIONARY_ENTRIES
    over = prefix + b"/B 2 >>"
    with pytest.raises(ParseError) as exc:
        Syntax(over).dictionary(0)
    assert exc.value.issue.limit == (
        "PDF dictionary entries",
        MAX_DICTIONARY_ENTRIES,
        MAX_DICTIONARY_ENTRIES + 1,
    )
    assert over[exc.value.issue.at : exc.value.issue.at + 2] == b"/B"
    assert len(Syntax(prefix + b">>").dictionary(0)) == MAX_DICTIONARY_ENTRIES


def test_references_per_object_are_bounded() -> None:
    prefix = b"1 0 obj [" + b"2 0 R " * MAX_REFERENCES_PER_OBJECT
    issue = _head_issue(prefix + b"3 0 R] endobj")
    assert issue.limit == (
        "PDF object references",
        MAX_REFERENCES_PER_OBJECT,
        MAX_REFERENCES_PER_OBJECT + 1,
    )
    assert issue.reason == "PDF syntax resource limit exceeded"

    head = parse_object_head(prefix + b"] endobj")
    assert len(head.references) == MAX_REFERENCES_PER_OBJECT
    assert head.max_reference == 2


def test_value_helpers_reject_extra_items_and_unusable_numbers() -> None:
    assert unsigned_array(b"[1 +2 3]", 3) == [1, 2, 3]
    assert unsigned_array(b"[1 2 3]", 2) is None
    assert unsigned_array(b"[1 -2]", 2) is None
    assert destination_page(b"[7 0 R / 0 0 0]") is None
    overflowing = f"[0 0 1{'0' * 400} 1]".encode("ascii")
    assert media_box(overflowing) is None
    assert media_box(b"[-1.5 +0 .5 2.]") == (-1.5, 0.0, 0.5, 2.0)
    assert valid_text_string(b"<feff00e9>")
    assert valid_text_string(b"(plain)")
    assert not valid_text_string(b"<< /Not /Text >>")
    assert not valid_text_string(b"<fg>")
    assert list(array_values(b"[1 (a) 2 0 R]")) == [b"1", b"(a)", b"2 0 R"]
    with pytest.raises(ParseError):
        list(array_values(b"[1] junk"))


def test_footer_recognition_and_block_padding() -> None:
    assert recognized(b"WebFastLoad", 100, NEVER_CANCEL)
    assert recognized(b"WebFastLoadPxyz", 100, NEVER_CANCEL)
    assert recognized(b"WebFastLoadWxyz", 100, NEVER_CANCEL)
    assert not recognized(b"WebFastLoadP%%EOF", 100, NEVER_CANCEL)
    assert not recognized(b"WebFastLoadPstartxref", 100, NEVER_CANCEL)

    gb = (
        b'WebFastLoad\r\n<?xml version="1.0" encoding="gb2312"?>'
        b"<FileProperty-Package><DOI>10.1</DOI><SCODE/>"
        b"<PCODE>1</PCODE><DURL/></FileProperty-Package>"
    )
    assert not recognized(gb, 100, NEVER_CANCEL)  # requires " />" not "/>"
    gb_ok = gb.replace(b"/>", b" />")
    assert recognized(gb_ok, 100, NEVER_CANCEL)

    utf8_prop = (
        b"WebFastLoad\xef\xbb\xbf"
        b"<FileProperty><Doi>10.1</Doi><FileName>\xe6\xb5\x8b\xe8\xaf\x95</FileName>"
        b"<TableName>CJFD</TableName><Type>1</Type></FileProperty>"
    )
    assert recognized(utf8_prop, 100, NEVER_CANCEL)
    assert not recognized(utf8_prop.replace(b"10.1", b"a&b"), 100, NEVER_CANCEL)

    raw_meta = b"hello metadata" * 500
    compressed = zlib.compress(raw_meta)
    framed = (
        b"WebFastLoad"
        + struct.pack("<II", len(raw_meta), len(compressed))
        + compressed
        + b"APPINFOSIGN 111"
    )
    assert recognized(framed, 100, NEVER_CANCEL)
    assert not recognized(framed, 101, NEVER_CANCEL)
    with pytest.raises(OperationCancelledError):
        recognized(framed, 100, CancelAfter.always())

    assert block_padding(bytes([4, 4, 4, 4]), 32)
    assert block_padding(b"WebFastLoad" + bytes([3, 3, 3]), 16)
    assert not block_padding(bytes([4, 4, 4, 4]), 30)
    assert not block_padding(bytes([4, 4, 4, 3]), 32)


def test_page_walk_orders_dfs_and_checks_count() -> None:
    def _push(stack: list[PageStep], step: PageStep) -> None:
        stack.append(step)

    root = PdfRef(2, 0)
    walk = PageWalk.start(root, _push)
    first = walk.next(0)
    assert first == PageNode(root, None, False)
    walk.push_kids(root, 2, [PdfRef(3, 0), PdfRef(4, 0)], True, 0, _push)
    assert walk.next(0) == PageNode(PdfRef(3, 0), root, True)
    assert walk.next(1) == PageNode(PdfRef(4, 0), root, True)
    assert walk.next(2) is None

    bad = PageWalk.start(root, _push)
    assert bad.next(0) == PageNode(root, None, False)
    bad.push_kids(root, 3, [PdfRef(3, 0)], True, 0, _push)
    assert bad.next(0) == PageNode(PdfRef(3, 0), root, True)
    assert bad.next(1) == CountMismatch(root)
