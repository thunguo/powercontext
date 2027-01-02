# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Anonymize, count, rank, and compare Atomic Memory prepare receipt windows."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Literal

from .reader import (
    ATOMIC_MEMORY_KIND,
    AtomicSelection,
    LoadedWindow,
    NormalizedReceipt,
    ReceiptReportError,
    _is_strict_int,
    load_window,
)

Presence = Literal["both", "window1_only", "window2_only"]

__all__ = [
    "ATOMIC_MEMORY_KIND",
    "AtomicSelection",
    "LoadedWindow",
    "MemoryComparison",
    "MemoryStats",
    "NormalizedReceipt",
    "Presence",
    "ReceiptReportError",
    "RevisionComparison",
    "RevisionStats",
    "SelectionReport",
    "WindowComparison",
    "WindowReport",
    "analyze_windows",
    "load_window",
]


@dataclass(frozen=True)
class RevisionStats:
    revision: int
    selections: int
    distinct_requests: int
    rendered_bytes: int
    truncated_selections: int
    byte_share_pct: float | None


@dataclass(frozen=True)
class MemoryStats:
    memory_alias: str
    source_scope: str
    selections: int
    distinct_requests: int
    rendered_bytes: int
    truncated_selections: int
    byte_share_pct: float | None
    revisions: tuple[RevisionStats, ...]


@dataclass(frozen=True)
class WindowReport:
    label: str
    request_scope: str
    total_rows: int
    measured_requests: int
    empty_selection_requests: int
    missing_receipt_rows: int
    duplicate_receipt_rows: int
    ignored_non_atomic_selections: int
    total_atomic_selections: int
    total_truncated_selections: int
    total_rendered_bytes: int
    byte_share_available: bool
    distinct_memories: int
    top_n: int
    top_by_selection_count: tuple[MemoryStats, ...]
    top_by_byte_share: tuple[MemoryStats, ...]
    memories: tuple[MemoryStats, ...]


@dataclass(frozen=True)
class RevisionComparison:
    revision: int
    presence: Presence
    window1_selections: int
    window2_selections: int
    delta_selections: int
    window1_distinct_requests: int
    window2_distinct_requests: int
    delta_distinct_requests: int
    window1_truncated_selections: int
    window2_truncated_selections: int
    delta_truncated_selections: int
    window1_rendered_bytes: int
    window2_rendered_bytes: int
    delta_bytes: int
    window1_byte_share_pct: float | None
    window2_byte_share_pct: float | None
    delta_byte_share_pp: float | None


@dataclass(frozen=True)
class MemoryComparison:
    memory_alias: str
    source_scope: str
    presence: Presence
    window1_selections: int
    window2_selections: int
    delta_selections: int
    window1_distinct_requests: int
    window2_distinct_requests: int
    delta_distinct_requests: int
    window1_truncated_selections: int
    window2_truncated_selections: int
    delta_truncated_selections: int
    window1_rendered_bytes: int
    window2_rendered_bytes: int
    delta_bytes: int
    window1_byte_share_pct: float | None
    window2_byte_share_pct: float | None
    delta_byte_share_pp: float | None
    revisions: tuple[RevisionComparison, ...]


@dataclass(frozen=True)
class WindowComparison:
    request_scope: str
    window1_measured_requests: int
    window2_measured_requests: int
    delta_measured_requests: int
    window1_missing_receipt_rows: int
    window2_missing_receipt_rows: int
    window1_total_atomic_selections: int
    window2_total_atomic_selections: int
    delta_atomic_selections: int
    window1_total_rendered_bytes: int
    window2_total_rendered_bytes: int
    delta_total_rendered_bytes: int
    byte_share_comparable: bool
    shared: tuple[str, ...]
    window1_only: tuple[str, ...]
    window2_only: tuple[str, ...]
    entries: tuple[MemoryComparison, ...]


@dataclass(frozen=True)
class SelectionReport:
    request_scope: str
    source_scope_count: int
    distinct_memory_count: int
    top_n: int
    window1: WindowReport
    window2: WindowReport | None
    comparison: WindowComparison | None


@dataclass
class _WindowCounters:
    empty_selection_requests: int = 0
    ignored_non_atomic: int = 0
    total_atomic_selections: int = 0
    total_truncated_selections: int = 0
    total_rendered_bytes: int = 0
    mem_selections: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    mem_requests: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    mem_bytes: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    mem_truncated: dict[tuple[str, str], int] = field(default_factory=lambda: defaultdict(int))
    rev_selections: dict[tuple[str, str, int], int] = field(default_factory=lambda: defaultdict(int))
    rev_requests: dict[tuple[str, str, int], int] = field(default_factory=lambda: defaultdict(int))
    rev_bytes: dict[tuple[str, str, int], int] = field(default_factory=lambda: defaultdict(int))
    rev_truncated: dict[tuple[str, str, int], int] = field(default_factory=lambda: defaultdict(int))
    mem_revisions: dict[tuple[str, str], set[int]] = field(default_factory=lambda: defaultdict(set))


def analyze_windows(
    window1: LoadedWindow,
    window2: LoadedWindow | None = None,
    *,
    top_n: int = 10,
) -> SelectionReport:
    """Aggregate one or two observation windows into anonymized statistics, rankings, and deltas."""
    if not _is_strict_int(top_n) or top_n < 1:
        raise ReceiptReportError.invalid_top_n()

    windows = (window1,) if window2 is None else (window1, window2)
    if window2 is not None and window1.request_scope_id != window2.request_scope_id:
        raise ReceiptReportError.for_window("window2", "request scope does not match window1")

    scope_aliases, observed_source_scopes, memory_aliases, memory_order = _assign_aliases(
        window1.request_scope_id, windows
    )
    report1 = _summarize_window(
        window1,
        scope_aliases=scope_aliases,
        memory_aliases=memory_aliases,
        memory_order=memory_order,
        top_n=top_n,
    )
    report2 = (
        None
        if window2 is None
        else _summarize_window(
            window2,
            scope_aliases=scope_aliases,
            memory_aliases=memory_aliases,
            memory_order=memory_order,
            top_n=top_n,
        )
    )
    comparison = None if report2 is None else _compare_windows(report1, report2, memory_order=memory_order)

    return SelectionReport(
        request_scope=scope_aliases[window1.request_scope_id],
        source_scope_count=len(observed_source_scopes),
        distinct_memory_count=len(memory_aliases),
        top_n=top_n,
        window1=report1,
        window2=report2,
        comparison=comparison,
    )


def _assign_aliases(
    request_scope_id: str,
    windows: tuple[LoadedWindow, ...],
) -> tuple[dict[str, str], frozenset[str], dict[tuple[str, str], str], dict[str, int]]:
    scope_bytes: dict[str, int] = defaultdict(int)
    scope_selections: dict[str, int] = defaultdict(int)
    memory_bytes: dict[tuple[str, str], int] = defaultdict(int)
    memory_selections: dict[tuple[str, str], int] = defaultdict(int)

    for window in windows:
        for receipt in window.receipts:
            for selection in receipt.atomic_selections:
                scope_bytes[selection.source_scope_id] += selection.rendered_bytes
                scope_selections[selection.source_scope_id] += 1
                key = (selection.source_scope_id, selection.artifact_id)
                memory_bytes[key] += selection.rendered_bytes
                memory_selections[key] += 1

    observed_source_scopes = frozenset(scope_selections)
    scope_aliases: dict[str, str] = {request_scope_id: "S1"}
    scope_order: dict[str, int] = {request_scope_id: 1}
    other_scopes = sorted(
        (scope_id for scope_id in scope_bytes if scope_id != request_scope_id),
        key=lambda sid: (-scope_bytes[sid], -scope_selections[sid], sid),
    )
    for idx, scope_id in enumerate(other_scopes, start=2):
        scope_aliases[scope_id] = f"S{idx}"
        scope_order[scope_id] = idx

    sorted_memories = sorted(
        memory_bytes,
        key=lambda key: (-memory_bytes[key], -memory_selections[key], scope_order[key[0]], key[1]),
    )
    memory_aliases: dict[tuple[str, str], str] = {}
    memory_order: dict[str, int] = {}
    for idx, key in enumerate(sorted_memories, start=1):
        alias = f"M{idx}"
        memory_aliases[key] = alias
        memory_order[alias] = idx

    return scope_aliases, observed_source_scopes, memory_aliases, memory_order


def _count_window(window: LoadedWindow) -> _WindowCounters:
    counters = _WindowCounters()
    for receipt in window.receipts:
        counters.ignored_non_atomic += receipt.ignored_non_atomic_count
        if not receipt.atomic_selections:
            counters.empty_selection_requests += 1
            continue

        seen_memories_in_request: set[tuple[str, str]] = set()
        seen_revisions_in_request: set[tuple[str, str, int]] = set()

        for sel in receipt.atomic_selections:
            counters.total_atomic_selections += 1
            counters.total_rendered_bytes += sel.rendered_bytes
            if sel.truncated:
                counters.total_truncated_selections += 1

            mem_key = (sel.source_scope_id, sel.artifact_id)
            rev_key = (sel.source_scope_id, sel.artifact_id, sel.revision)

            counters.mem_selections[mem_key] += 1
            counters.mem_bytes[mem_key] += sel.rendered_bytes
            if sel.truncated:
                counters.mem_truncated[mem_key] += 1
            seen_memories_in_request.add(mem_key)

            counters.rev_selections[rev_key] += 1
            counters.rev_bytes[rev_key] += sel.rendered_bytes
            if sel.truncated:
                counters.rev_truncated[rev_key] += 1
            seen_revisions_in_request.add(rev_key)
            counters.mem_revisions[mem_key].add(sel.revision)

        for mem_key in seen_memories_in_request:
            counters.mem_requests[mem_key] += 1
        for rev_key in seen_revisions_in_request:
            counters.rev_requests[rev_key] += 1

    return counters


def _summarize_window(
    window: LoadedWindow,
    *,
    scope_aliases: dict[str, str],
    memory_aliases: dict[tuple[str, str], str],
    memory_order: dict[str, int],
    top_n: int,
) -> WindowReport:
    counters = _count_window(window)
    total_bytes = counters.total_rendered_bytes

    memories = [
        MemoryStats(
            memory_alias=memory_aliases[mem_key],
            source_scope=scope_aliases[mem_key[0]],
            selections=counters.mem_selections[mem_key],
            distinct_requests=counters.mem_requests[mem_key],
            rendered_bytes=counters.mem_bytes[mem_key],
            truncated_selections=counters.mem_truncated[mem_key],
            byte_share_pct=_share_pct(counters.mem_bytes[mem_key], total_bytes),
            revisions=tuple(
                RevisionStats(
                    revision=rev,
                    selections=counters.rev_selections[(mem_key[0], mem_key[1], rev)],
                    distinct_requests=counters.rev_requests[(mem_key[0], mem_key[1], rev)],
                    rendered_bytes=counters.rev_bytes[(mem_key[0], mem_key[1], rev)],
                    truncated_selections=counters.rev_truncated[(mem_key[0], mem_key[1], rev)],
                    byte_share_pct=_share_pct(counters.rev_bytes[(mem_key[0], mem_key[1], rev)], total_bytes),
                )
                for rev in sorted(counters.mem_revisions[mem_key])
            ),
        )
        for mem_key in counters.mem_selections
    ]

    by_byte_share = tuple(
        sorted(
            memories,
            key=lambda entry: (
                -entry.rendered_bytes,
                -entry.selections,
                -entry.distinct_requests,
                memory_order[entry.memory_alias],
            ),
        )
    )
    by_selection_count = tuple(
        sorted(
            memories,
            key=lambda entry: (
                -entry.selections,
                -entry.rendered_bytes,
                -entry.distinct_requests,
                memory_order[entry.memory_alias],
            ),
        )
    )

    return WindowReport(
        label=window.label,
        request_scope=scope_aliases[window.request_scope_id],
        total_rows=window.total_rows,
        measured_requests=len(window.receipts),
        empty_selection_requests=counters.empty_selection_requests,
        missing_receipt_rows=window.missing_receipt_rows,
        duplicate_receipt_rows=window.duplicate_receipt_rows,
        ignored_non_atomic_selections=counters.ignored_non_atomic,
        total_atomic_selections=counters.total_atomic_selections,
        total_truncated_selections=counters.total_truncated_selections,
        total_rendered_bytes=total_bytes,
        byte_share_available=total_bytes > 0,
        distinct_memories=len(by_byte_share),
        top_n=top_n,
        top_by_selection_count=by_selection_count[:top_n],
        top_by_byte_share=by_byte_share[:top_n],
        memories=by_byte_share,
    )


def _compare_windows(
    window1: WindowReport,
    window2: WindowReport,
    *,
    memory_order: dict[str, int],
) -> WindowComparison:
    w1_by_alias = {entry.memory_alias: entry for entry in window1.memories}
    w2_by_alias = {entry.memory_alias: entry for entry in window2.memories}
    all_aliases = sorted(set(w1_by_alias) | set(w2_by_alias), key=lambda alias: memory_order[alias])

    entries = [
        _compare_memory(alias, w1_by_alias.get(alias), w2_by_alias.get(alias), window1, window2)
        for alias in all_aliases
    ]
    sorted_entries = tuple(
        sorted(
            entries,
            key=lambda entry: (
                -abs(entry.delta_bytes),
                -max(entry.window1_rendered_bytes, entry.window2_rendered_bytes),
                memory_order[entry.memory_alias],
            ),
        )
    )

    return WindowComparison(
        request_scope=window1.request_scope,
        window1_measured_requests=window1.measured_requests,
        window2_measured_requests=window2.measured_requests,
        delta_measured_requests=window2.measured_requests - window1.measured_requests,
        window1_missing_receipt_rows=window1.missing_receipt_rows,
        window2_missing_receipt_rows=window2.missing_receipt_rows,
        window1_total_atomic_selections=window1.total_atomic_selections,
        window2_total_atomic_selections=window2.total_atomic_selections,
        delta_atomic_selections=window2.total_atomic_selections - window1.total_atomic_selections,
        window1_total_rendered_bytes=window1.total_rendered_bytes,
        window2_total_rendered_bytes=window2.total_rendered_bytes,
        delta_total_rendered_bytes=window2.total_rendered_bytes - window1.total_rendered_bytes,
        byte_share_comparable=window1.byte_share_available and window2.byte_share_available,
        shared=tuple(entry.memory_alias for entry in sorted_entries if entry.presence == "both"),
        window1_only=tuple(entry.memory_alias for entry in sorted_entries if entry.presence == "window1_only"),
        window2_only=tuple(entry.memory_alias for entry in sorted_entries if entry.presence == "window2_only"),
        entries=sorted_entries,
    )


def _compare_memory(
    alias: str,
    m1: MemoryStats | None,
    m2: MemoryStats | None,
    window1: WindowReport,
    window2: WindowReport,
) -> MemoryComparison:
    source_scope = m1.source_scope if m1 is not None else (m2.source_scope if m2 is not None else window1.request_scope)
    presence: Presence = (
        "both" if (m1 is not None and m2 is not None) else ("window1_only" if m1 is not None else "window2_only")
    )
    w1_sel = m1.selections if m1 is not None else 0
    w2_sel = m2.selections if m2 is not None else 0
    w1_req = m1.distinct_requests if m1 is not None else 0
    w2_req = m2.distinct_requests if m2 is not None else 0
    w1_trunc = m1.truncated_selections if m1 is not None else 0
    w2_trunc = m2.truncated_selections if m2 is not None else 0
    w1_bytes = m1.rendered_bytes if m1 is not None else 0
    w2_bytes = m2.rendered_bytes if m2 is not None else 0

    r1_map = {rev.revision: rev for rev in (m1.revisions if m1 is not None else ())}
    r2_map = {rev.revision: rev for rev in (m2.revisions if m2 is not None else ())}
    revisions = tuple(
        _compare_revision(rev, r1_map.get(rev), r2_map.get(rev), window1, window2)
        for rev in sorted(set(r1_map) | set(r2_map))
    )

    return MemoryComparison(
        memory_alias=alias,
        source_scope=source_scope,
        presence=presence,
        window1_selections=w1_sel,
        window2_selections=w2_sel,
        delta_selections=w2_sel - w1_sel,
        window1_distinct_requests=w1_req,
        window2_distinct_requests=w2_req,
        delta_distinct_requests=w2_req - w1_req,
        window1_truncated_selections=w1_trunc,
        window2_truncated_selections=w2_trunc,
        delta_truncated_selections=w2_trunc - w1_trunc,
        window1_rendered_bytes=w1_bytes,
        window2_rendered_bytes=w2_bytes,
        delta_bytes=w2_bytes - w1_bytes,
        window1_byte_share_pct=_share_pct(w1_bytes, window1.total_rendered_bytes),
        window2_byte_share_pct=_share_pct(w2_bytes, window2.total_rendered_bytes),
        delta_byte_share_pp=_delta_share_pp(
            w1_bytes, window1.total_rendered_bytes, w2_bytes, window2.total_rendered_bytes
        ),
        revisions=revisions,
    )


def _compare_revision(
    revision: int,
    rv1: RevisionStats | None,
    rv2: RevisionStats | None,
    window1: WindowReport,
    window2: WindowReport,
) -> RevisionComparison:
    presence: Presence = (
        "both" if (rv1 is not None and rv2 is not None) else ("window1_only" if rv1 is not None else "window2_only")
    )
    rv1_sel = rv1.selections if rv1 is not None else 0
    rv2_sel = rv2.selections if rv2 is not None else 0
    rv1_req = rv1.distinct_requests if rv1 is not None else 0
    rv2_req = rv2.distinct_requests if rv2 is not None else 0
    rv1_trunc = rv1.truncated_selections if rv1 is not None else 0
    rv2_trunc = rv2.truncated_selections if rv2 is not None else 0
    rv1_bytes = rv1.rendered_bytes if rv1 is not None else 0
    rv2_bytes = rv2.rendered_bytes if rv2 is not None else 0

    return RevisionComparison(
        revision=revision,
        presence=presence,
        window1_selections=rv1_sel,
        window2_selections=rv2_sel,
        delta_selections=rv2_sel - rv1_sel,
        window1_distinct_requests=rv1_req,
        window2_distinct_requests=rv2_req,
        delta_distinct_requests=rv2_req - rv1_req,
        window1_truncated_selections=rv1_trunc,
        window2_truncated_selections=rv2_trunc,
        delta_truncated_selections=rv2_trunc - rv1_trunc,
        window1_rendered_bytes=rv1_bytes,
        window2_rendered_bytes=rv2_bytes,
        delta_bytes=rv2_bytes - rv1_bytes,
        window1_byte_share_pct=_share_pct(rv1_bytes, window1.total_rendered_bytes),
        window2_byte_share_pct=_share_pct(rv2_bytes, window2.total_rendered_bytes),
        delta_byte_share_pp=_delta_share_pp(
            rv1_bytes, window1.total_rendered_bytes, rv2_bytes, window2.total_rendered_bytes
        ),
    )


def _share_pct(rendered_bytes: int, total_rendered_bytes: int) -> float | None:
    if total_rendered_bytes <= 0:
        return None
    return float(Fraction(rendered_bytes * 100, total_rendered_bytes))


def _delta_share_pp(w1_bytes: int, w1_total: int, w2_bytes: int, w2_total: int) -> float | None:
    if w1_total <= 0 or w2_total <= 0:
        return None
    return float((Fraction(w2_bytes, w2_total) - Fraction(w1_bytes, w1_total)) * 100)
