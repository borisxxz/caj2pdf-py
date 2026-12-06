"""Unit tests for native text record decoding, glyph aliases, and C8 URI links."""

from __future__ import annotations

import pytest

from caj2pdf_py.core.bookmarks import decode_gb18030_two_byte
from caj2pdf_py.core.error import (
    ErrorKind,
    LimitExceededError,
    MalformedError,
    OperationCancelledError,
    UnsupportedFormatError,
)
from caj2pdf_py.core.hnc8.appinfo import MAX_APPLICATION_INFO_FIELD_BYTES, _scan
from caj2pdf_py.core.hnc8.appinfo_links import MAX_LINKS, parse_links
from caj2pdf_py.core.hnc8.container import Location, Variant
from caj2pdf_py.core.hnc8.native import (
    decode_native_character,
    decode_native_character_for_mode,
    decode_native_image_coordinate,
)
from caj2pdf_py.core.hnc8.native_glyphs import (
    NativeFontGlyphAlias,
    aliases_for_font,
    lookup_alias,
    validate_aliases,
)
from caj2pdf_py.core.iosrc import CancelAfter
from caj2pdf_py.core.limits import Limits


def test_decode_native_characters_mode2_and_mode0() -> None:
    assert decode_gb18030_two_byte(0x41, 0x42) is None
    assert decode_gb18030_two_byte(0xD6, 0xD0) == "中"
    assert decode_native_character(0xD6D0) == "中"
    assert decode_native_character(0xA0C1) == "A"
    assert decode_native_character(0xA0B0) == "0"
    assert decode_native_character(0xA0A6) == "＆"
    assert decode_native_character(0xA0BA) == ":"
    assert decode_native_character(0xAAB1) == "∙"
    assert decode_native_character(0xACA3) == "►"
    # PUA code `0xa661` (U+E6C7) is filtered out of decode_native_character.
    assert decode_native_character(0xA661) is None
    assert decode_native_character(0xA000) is None

    # Mode 0 mappings (`native.rs:105-142`).
    assert decode_native_character_for_mode(0, 0xA980) == "A"
    assert decode_native_character_for_mode(0, 0xA99A) == "a"
    assert decode_native_character_for_mode(0, 0xA3C1) == "A"
    assert decode_native_character_for_mode(0, 0xA3E1) == "a"
    assert decode_native_character_for_mode(0, 0xA3B5) == "5"
    assert decode_native_character_for_mode(0, 0xA1A1) == " "
    assert decode_native_character_for_mode(0, 0x9FF5) == "／"
    assert decode_native_character_for_mode(0, 0xA3A7) == "’"
    assert decode_native_character_for_mode(0, 0xAAB1) == "."
    assert decode_native_character_for_mode(0, 0xAAB2) == "-"
    assert decode_native_character_for_mode(0, 0xA1A3) == "。"
    assert decode_native_character_for_mode(0, 0xD6D0) == "中"
    assert decode_native_character_for_mode(1, 0xD6D0) is None


def test_decode_native_image_coordinate() -> None:
    words = [0xD300, 0xC100, 250, 0xC200, 400] + [0] * 8
    coord = decode_native_image_coordinate(words)
    assert coord is not None
    assert (coord.x, coord.y, coord.width, coord.height) == (0x0100, 250, 0x0200, 400)
    assert decode_native_image_coordinate([0xD301] + words[1:]) is None
    assert decode_native_image_coordinate([0xD300, 0x0100, 250, 0xC200, 400] + [0] * 8) is None
    assert decode_native_image_coordinate([0xD300, 0xC100, 250, 0xC000, 400] + [0] * 8) is None


def test_native_glyph_alias_validation_and_lookup() -> None:
    aliases = [
        NativeFontGlyphAlias(1, "0", chr(25967)),
        NativeFontGlyphAlias(1, "1", chr(25969)),
        NativeFontGlyphAlias(2, "0", chr(25967)),
    ]
    validate_aliases(aliases, 3, Limits())
    assert len(aliases_for_font(aliases, 1)) == 2
    assert len(aliases_for_font(aliases, 0)) == 0
    assert lookup_alias(aliases, 1, "1") == chr(25969)
    assert lookup_alias(aliases, 1, "9") is None

    with pytest.raises(MalformedError):
        validate_aliases(aliases, 2, Limits())
    with pytest.raises(MalformedError):
        validate_aliases([aliases[1], aliases[0]], 3, Limits())
    with pytest.raises(MalformedError):
        validate_aliases([aliases[0], aliases[0]], 3, Limits())
    with pytest.raises(MalformedError):
        validate_aliases([NativeFontGlyphAlias(0, "\U00010000", "A")], 1, Limits())
    with pytest.raises(LimitExceededError):
        validate_aliases(aliases, 3, Limits(max_allocation_bytes=16))


# ---------------------------------------------------------------------------
# C8 application-info links (`appinfo/links.rs:361-515`)
# ---------------------------------------------------------------------------

_ITEM = (
    "<Item Type='Link' Page='2' Color='000000FF' LineStyle='4' ShowType='1'>"
    "<RC l='2500' t='2500' r='15500' b='4500'/>"
    "<Item Type='UrlLink' Aim='https://example.invalid/a?x=1&amp;y=2' ID='0'/>"
    "</Item>"
)


def _pkg(items: str) -> bytes:
    return (
        "<Package><Note-Package>"
        f"<NoteItems Unit='PointsM' Version='1.0'>{items}</NoteItems>"
        "</Note-Package></Package>"
    ).encode()


def _read_links(xml: bytes, limits: Limits | None = None, cancel: CancelAfter | None = None):
    loc = Location(Variant.C8, 123, None, None)
    info = _scan(xml, loc)
    return parse_links(xml, info, 2, limits or Limits(), cancel or CancelAfter.never(), loc)


def test_measured_links_order_rect_color_and_entities() -> None:
    item1 = _ITEM.replace("Page='2'", "Page='1'").replace("000000FF", "00808080")
    links = _read_links(_pkg(_ITEM + item1))
    assert [lk.page for lk in links] == [1, 2]
    assert links[0].rect == (2500, 2500, 15500, 4500)
    assert links[0].rgb == (128, 128, 128)
    assert links[1].rgb == (255, 0, 0)
    assert links[0].uri == "https://example.invalid/a?x=1&y=2"
    assert _read_links(b"<Package><Note-Package><NoteItems/></Note-Package></Package>") == []


def test_unmeasured_link_profiles_fail_unsupported() -> None:
    base = _pkg(_ITEM).decode("utf-8")
    for old, new in (
        ("PointsM", "Points"),
        ("1.0", "2.0"),
        ("LineStyle='4'", "LineStyle='3'"),
        ("ShowType='1'", "ShowType='0'"),
        ("Type='Link'", "Type='Note'"),
        ("Type='UrlLink'", "Type='FileLink'"),
        ("000000FF", "FF0000FF"),
        ("https://example.invalid", "file:///example.invalid"),
        (" ID='0'", " Extra='value'"),
    ):
        with pytest.raises(UnsupportedFormatError) as exc:
            _read_links(base.replace(old, new).encode("utf-8"))
        assert exc.value.offset == 123


def test_malformed_links_rejected() -> None:
    base = _pkg(_ITEM).decode("utf-8")
    for old, new in (
        ("Page='2'", "Page='0'"),
        ("Page='2'", "Page='3'"),
        ("Page='2'", "Page='2' Page='1'"),
        ("Color='000000FF'", "Color='not-rgb'"),
        ("r='15500'", "r='2500'"),
        ("l='2500'", "l='NaN'"),
        ("l='2500'", ""),
        ("l='2500'", "l='2500' l='2501'"),
        ("&amp;", "&unknown;"),
    ):
        with pytest.raises(MalformedError):
            _read_links(base.replace(old, new).encode("utf-8"))
    for body in (
        "<Item Type='Link' Page='2' Color='00000000' LineStyle='4' ShowType='1'/>",
        "<Item Type='Link' Page='2' Color='00000000' LineStyle='4' ShowType='1'>"
        "<RC l='1' t='2' r='3' b='4'/></Item>",
    ):
        with pytest.raises(MalformedError):
            _read_links(_pkg(body))


def test_link_limits_and_cancellation() -> None:
    xml = _pkg(_ITEM)
    with pytest.raises(LimitExceededError):
        _read_links(xml, limits=Limits(max_allocation_bytes=100))
    with pytest.raises(LimitExceededError) as exc_cnt:
        _read_links(_pkg(_ITEM * (MAX_LINKS + 1)))
    assert exc_cnt.value.resource == "application-info links"
    long_xml = xml.decode("utf-8").replace(
        "https://example.invalid/a?x=1&amp;y=2",
        "https://example.invalid/" + "a" * MAX_APPLICATION_INFO_FIELD_BYTES,
    )
    with pytest.raises(LimitExceededError):
        _read_links(long_xml.encode("utf-8"))
    counter = CancelAfter.never()
    _read_links(xml, cancel=counter)
    for allowed in range(counter.queries):
        with pytest.raises(OperationCancelledError) as exc_c:
            _read_links(xml, cancel=CancelAfter(allowed))
        assert exc_c.value.kind is ErrorKind.CANCELLED
