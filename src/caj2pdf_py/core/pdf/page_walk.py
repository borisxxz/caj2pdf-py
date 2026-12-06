"""Depth-first PDF page-tree traversal shared by inspection and fragment validation.

Ported from caj2pdf-rust `crates/caj2pdf-core/src/pdf/page_walk.rs` (MIT licence).

The walk only orders visits and verifies each `/Pages` node's `/Count`. Callers
load and classify every node themselves.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .types import PdfRef


@dataclass(frozen=True, slots=True)
class PageNode:
    """A page-tree node to visit next (`page_walk.rs:15-21`)."""

    reference: PdfRef
    parent: PdfRef | None
    """The node whose `/Kids` named this one; `None` for the root."""
    inherited_media_box: bool
    """Whether an ancestor has a `/MediaBox`."""


@dataclass(frozen=True, slots=True)
class EnterStep:
    """Pending visit of a page-tree node (`PageStep::Enter`, `page_walk.rs:26`)."""

    node: PageNode


@dataclass(frozen=True, slots=True)
class ExitStep:
    """End of a `/Pages` subtree where `/Count` is checked (`page_walk.rs:28-32`)."""

    reference: PdfRef
    declared_count: int
    first_leaf: int


PageStep = EnterStep | ExitStep

PAGE_STEP_BYTES = 32
"""64-bit `size_of::<PageStep>()` in Rust (`page_walk.rs:25-33`)."""


@dataclass(frozen=True, slots=True)
class CountMismatch:
    """Returned by `PageWalk.next` when a `/Pages` `/Count` disagrees with its leaf descendants."""

    reference: PdfRef


class PageWalk:
    """Visits a page tree depth-first in document order (`page_walk.rs:39-114`)."""

    def __init__(self, stack: list[PageStep]) -> None:
        self._stack = stack

    @classmethod
    def start(
        cls,
        root: PdfRef,
        push: Callable[[list[PageStep], PageStep], None],
    ) -> PageWalk:
        """Start a walk at `root`, pushing the initial step through `push`."""
        stack: list[PageStep] = []
        push(
            stack,
            EnterStep(
                PageNode(
                    reference=root,
                    parent=None,
                    inherited_media_box=False,
                )
            ),
        )
        return cls(stack)

    def next(self, leaves: int) -> PageNode | CountMismatch | None:
        """Return the next node to visit, a `CountMismatch`, or `None` when complete."""
        while self._stack:
            step = self._stack.pop()
            if isinstance(step, EnterStep):
                return step.node
            found = max(0, leaves - step.first_leaf)
            if found != step.declared_count:
                return CountMismatch(step.reference)
        return None

    def push_kids(
        self,
        reference: PdfRef,
        declared_count: int,
        kids: Sequence[PdfRef],
        media_box: bool,
        leaves: int,
        push: Callable[[list[PageStep], PageStep], None],
    ) -> None:
        """Schedule `kids` of `reference` in order, followed by its `/Count` check."""
        push(
            self._stack,
            ExitStep(
                reference=reference,
                declared_count=declared_count,
                first_leaf=leaves,
            ),
        )
        for kid in reversed(kids):
            push(
                self._stack,
                EnterStep(
                    PageNode(
                        reference=kid,
                        parent=reference,
                        inherited_media_box=media_box,
                    )
                ),
            )


__all__ = [
    "PAGE_STEP_BYTES",
    "CountMismatch",
    "EnterStep",
    "ExitStep",
    "PageNode",
    "PageStep",
    "PageWalk",
]
