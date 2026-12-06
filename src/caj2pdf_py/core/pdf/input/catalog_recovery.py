"""Recovery for a measured retained catalog with incomplete optional targets.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/input/catalog_recovery.rs`
(MIT licence).  Keeps its available decimal page-label tree and rebuilds only
the disconnected page tree.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...error import cancelled as _cancelled
from ..types import PdfRef
from .fragment_inspect import CatalogKind, PageKind, PagesKind
from .index import Reader
from .parser import (
    EndObjectTail,
    ObjectHead,
    ParseError,
    Syntax,
    exact_name,
    exact_reference,
    exact_unsigned,
    parse_object_head,
    reference_array,
)

if TYPE_CHECKING:
    from ..fragment import FragmentObject
    from .fragment_scan import ScannedObject

_MAX_HEADER = 256


@dataclass(frozen=True, slots=True)
class CatalogRecovery:
    """Validated objects to drop/retain from a measured catalog (`catalog_recovery.rs:16-21`)."""

    catalog: PdfRef
    root: PdfRef
    labels: PdfRef
    metadata: PdfRef


def _find_object(objects: Sequence[ScannedObject], reference: PdfRef) -> ScannedObject | None:
    for item in objects:
        if item.object.reference == reference:
            return item
    return None


def _small_head(reader: Reader, scanned: ScannedObject) -> ObjectHead | None:
    obj = scanned.object
    if obj.range.length > _MAX_HEADER or obj.reference.generation != 0:
        return None
    raw = reader.read_bytes(obj.range.offset - reader.range.offset, obj.range.length)
    try:
        head = parse_object_head(raw)
    except ParseError:
        return None
    if (
        head.reference == obj.reference
        and isinstance(head.tail, EndObjectTail)
        and head.tail.end == obj.range.length
        and scanned.inspection is not None
        and head.references == scanned.inspection.references
    ):
        return head
    return None


def _label_reference(data: bytes) -> PdfRef | None:
    syntax = Syntax(data)
    syntax.skip_space()
    if syntax.pos >= len(data) or data[syntax.pos] != 91:  # b'['
        return None
    syntax.pos += 1
    try:
        if syntax.unsigned() != 0:
            return None
        reference = syntax.reference()
    except ParseError:
        return None
    syntax.skip_space()
    if syntax.pos >= len(data) or data[syntax.pos] != 93:  # b']'
        return None
    syntax.pos += 1
    return reference if syntax.at_end() else None


def _metadata_prefix(
    reader: Reader,
    objects: Sequence[ScannedObject],
    prefix: FragmentObject,
) -> bool:
    length = prefix.range.length + 2
    if length > _MAX_HEADER or prefix.reference.generation != 0:
        return False
    rel = prefix.range.offset - reader.range.offset
    raw = reader.read_bytes(rel, length)
    opener = f"{prefix.reference.number} 0 obj<</Length ".encode("ascii")
    suffix = b"/Type/Metada\r\n"
    if not (raw.startswith(opener) and raw.endswith(suffix)):
        return False
    digits = raw[len(opener) : len(raw) - len(suffix)]
    val = exact_unsigned(digits)
    if val is None or val == 0:
        return False
    framed = digits == str(val).encode("ascii") and any(
        s.object.range.offset == prefix.range.offset + length for s in objects
    )
    if framed and reader.read_bytes(rel, length) != raw:
        raise reader.malformed(
            rel,
            prefix.reference,
            "retained catalog metadata prefix changed while reading",
        )
    return framed


def inspect(
    reader: Reader,
    objects: Sequence[ScannedObject],
    prefixes: Sequence[tuple[FragmentObject, FragmentObject | None]],
    orphans: Sequence[FragmentObject],
) -> CatalogRecovery | None:
    """Inspect whether `objects` matches the measured retained catalog (`L109-277`)."""
    from .orphan import independent_leaf

    if any(s.inspection_error is not None or s.inspection is None for s in objects):
        return None
    catalogs = [
        s
        for s in objects
        if s.inspection is not None and isinstance(s.inspection.kind, CatalogKind)
    ]
    if len(catalogs) != 1:
        return None
    catalog = catalogs[0]
    head = _small_head(reader, catalog)
    if head is None or head.dictionary is None:
        return None
    d = head.dictionary
    type_raw = d.value(b"Type")
    if len(d.entries) != 5 or type_raw is None or exact_name(type_raw) != b"Catalog":
        return None
    root_raw = d.value(b"Pages")
    labels_raw = d.value(b"PageLabels")
    form_raw = d.value(b"AcroForm")
    meta_raw = d.value(b"Metadata")
    root = exact_reference(root_raw) if root_raw is not None else None
    labels = exact_reference(labels_raw) if labels_raw is not None else None
    form = exact_reference(form_raw) if form_raw is not None else None
    metadata = exact_reference(meta_raw) if meta_raw is not None else None
    if root is None or labels is None or form is None or metadata is None:
        return None
    ids = (catalog.object.reference, root, labels, form, metadata)
    if (
        any(r.number == 0 or r.generation != 0 for r in ids)
        or len(set(ids)) != 5
        or _find_object(objects, form) is not None
        or _find_object(objects, metadata) is not None
        or any(
            p.reference in (form, root, catalog.object.reference) for p, _ in prefixes
        )
        or any(p.reference in ids for p in orphans)
    ):
        return None
    interrupted = [p for p, _ in prefixes if p.reference == metadata]
    if len(interrupted) != 1 or not _metadata_prefix(reader, objects, interrupted[0]):
        return None
    root_object = _find_object(objects, root)
    if root_object is None:
        return None
    root_head = _small_head(reader, root_object)
    if root_head is None or root_head.dictionary is None:
        return None
    rd = root_head.dictionary
    assert root_object.inspection is not None
    rkind = root_object.inspection.kind
    if not isinstance(rkind, PagesKind) or rkind.parent is not None:
        return None
    count = rkind.count
    kids = rkind.kids
    rd_type = rd.value(b"Type")
    rd_count = rd.value(b"Count")
    rd_kids = rd.value(b"Kids")
    if (
        len(rd.entries) != 3
        or rd_type is None
        or exact_name(rd_type) != b"Pages"
        or rd_count is None
        or exact_unsigned(rd_count) != count
        or rd_kids is None
        or reference_array(rd_kids, 64) != kids
        or not kids
        or len(kids) > 64
        or len(set(kids)) != len(kids)
        or any(
            r.generation != 0 or r.number == 0 or _find_object(objects, r) is not None
            for r in kids
        )
    ):
        return None
    label_tree = _find_object(objects, labels)
    if label_tree is None:
        return None
    lh = _small_head(reader, label_tree)
    if lh is None or lh.dictionary is None or len(lh.dictionary.entries) != 1:
        return None
    nums_raw = lh.dictionary.value(b"Nums")
    label = _label_reference(nums_raw) if nums_raw is not None else None
    if label is None:
        return None
    label_object = _find_object(objects, label)
    if label_object is None:
        return None
    lv = _small_head(reader, label_object)
    if lv is None or lv.dictionary is None or len(lv.dictionary.entries) != 1:
        return None
    s_raw = lv.dictionary.value(b"S")
    if s_raw is None or exact_name(s_raw) != b"D":
        return None
    dropped_targets = {root, form, metadata}
    pages = 0
    for scanned in objects:
        if reader.cancellation.is_cancelled():
            raise _cancelled()
        insp = scanned.inspection
        assert insp is not None
        if catalog.object.reference in insp.references or (
            scanned.object.reference != catalog.object.reference
            and any(r in dropped_targets for r in insp.references)
        ):
            return None
        if isinstance(insp.kind, PageKind):
            if not independent_leaf(reader, scanned, insp.kind.parent):
                return None
            h = reader.load_head(
                scanned.object.range.offset - reader.range.offset,
                scanned.object.reference,
            )
            if h.dictionary is None or h.dictionary.value(b"Annots") is not None:
                return None
            pages += 1
    if pages != count:
        return None
    for scanned, checked_head in ((catalog, head), (root_object, root_head)):
        rel = scanned.object.range.offset - reader.range.offset
        if reader.read_bytes(rel, len(checked_head.bytes)) != checked_head.bytes:
            raise reader.malformed(
                rel,
                scanned.object.reference,
                "retained catalog or root changed while reading",
            )
    return CatalogRecovery(
        catalog=catalog.object.reference,
        root=root,
        labels=labels,
        metadata=metadata,
    )


__all__ = ["CatalogRecovery", "inspect"]
