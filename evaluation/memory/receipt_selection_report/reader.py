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

"""Stream, validate, and deduplicate Atomic Memory prepare receipt JSONL windows."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, TypeGuard

ATOMIC_MEMORY_KIND: Final[str] = "atomic-memory"
_IGNORED_NON_ATOMIC_MARKER: Final[tuple[str]] = ("non-atomic",)

_CanonicalItem = tuple[str] | tuple[str, str, str, int, int, bool]


class ReceiptReportError(ValueError):
    """Privacy-safe input or validation error. Messages never include raw payloads, IDs, or digests."""

    @classmethod
    def for_window(cls, label: str, reason: str) -> ReceiptReportError:
        return cls(f"{label}: {reason}")

    @classmethod
    def for_line(cls, label: str, line_number: int, reason: str) -> ReceiptReportError:
        return cls(f"{label} line {line_number}: {reason}")

    @classmethod
    def invalid_top_n(cls) -> ReceiptReportError:
        return cls("top_n must be a positive integer")


@dataclass(frozen=True)
class AtomicSelection:
    source_scope_id: str
    artifact_id: str
    revision: int
    rendered_bytes: int
    truncated: bool


@dataclass(frozen=True)
class NormalizedReceipt:
    receipt_id: str
    request_scope_id: str
    atomic_selections: tuple[AtomicSelection, ...]
    ignored_non_atomic_count: int


@dataclass(frozen=True)
class LoadedWindow:
    label: str
    request_scope_id: str
    total_rows: int
    missing_receipt_rows: int
    duplicate_receipt_rows: int
    receipts: tuple[NormalizedReceipt, ...]


def load_window(path: Path, *, label: str = "window1") -> LoadedWindow:
    """Read and validate one observation window JSONL file without echoing sensitive payloads."""
    window_scope_id: str | None = None
    total_rows = 0
    missing_receipt_rows = 0
    duplicate_receipt_rows = 0
    seen_receipts: dict[str, tuple[int, tuple[str, tuple[_CanonicalItem, ...]]]] = {}
    receipts: list[NormalizedReceipt] = []

    for line_number, raw_line in _iter_jsonl_lines(path, label=label):
        total_rows = line_number
        scope_id, parsed_receipt, canonical_selected = _parse_row(raw_line, label=label, line_number=line_number)
        window_scope_id = _check_window_scope(window_scope_id, scope_id, label=label, line_number=line_number)

        if parsed_receipt is None:
            missing_receipt_rows += 1
            continue

        is_duplicate = _register_receipt(
            seen_receipts,
            parsed_receipt.receipt_id,
            (scope_id, canonical_selected),
            label=label,
            line_number=line_number,
        )
        if is_duplicate:
            duplicate_receipt_rows += 1
            continue
        receipts.append(parsed_receipt)

    if total_rows == 0:
        raise ReceiptReportError.for_window(label, "input file contains no JSONL records")

    assert window_scope_id is not None  # noqa: S101 - non-empty lines always set scope_id
    return LoadedWindow(
        label=label,
        request_scope_id=window_scope_id,
        total_rows=total_rows,
        missing_receipt_rows=missing_receipt_rows,
        duplicate_receipt_rows=duplicate_receipt_rows,
        receipts=tuple(receipts),
    )


def _iter_jsonl_lines(path: Path, *, label: str) -> Iterator[tuple[int, str]]:
    """Yield physical 1-based JSONL lines decoded as UTF-8 without splitting on U+2028/U+2029."""
    try:
        handle = path.open("rb")
    except OSError as exc:
        raise ReceiptReportError.for_window(label, "input file could not be read") from exc

    with handle:
        line_number = 0
        while True:
            try:
                raw_bytes = handle.readline()
            except OSError as exc:
                raise ReceiptReportError.for_window(label, "input file could not be read") from exc
            if not raw_bytes:
                break
            line_number += 1
            try:
                line = raw_bytes.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ReceiptReportError.for_line(label, line_number, "line is not valid UTF-8") from exc
            yield line_number, line


def _check_window_scope(current: str | None, scope_id: str, *, label: str, line_number: int) -> str:
    if current is None:
        return scope_id
    if scope_id != current:
        raise ReceiptReportError.for_line(label, line_number, "multiple request scopes in one window are not supported")
    return current


def _register_receipt(
    seen_receipts: dict[str, tuple[int, tuple[str, tuple[_CanonicalItem, ...]]]],
    receipt_id: str,
    canonical_record: tuple[str, tuple[_CanonicalItem, ...]],
    *,
    label: str,
    line_number: int,
) -> bool:
    previous = seen_receipts.get(receipt_id)
    if previous is None:
        seen_receipts[receipt_id] = (line_number, canonical_record)
        return False
    first_line, previous_canonical = previous
    if previous_canonical != canonical_record:
        raise ReceiptReportError.for_line(
            label,
            line_number,
            f"conflicting duplicate receipt_id (first seen on line {first_line})",
        )
    return True


def _parse_row(
    raw_line: str,
    *,
    label: str,
    line_number: int,
) -> tuple[str, NormalizedReceipt | None, tuple[_CanonicalItem, ...]]:
    row = _decode_json_object(raw_line, label=label, line_number=line_number)
    scope_id = row.get("scope_id")
    if not _is_non_empty_str(scope_id):
        raise ReceiptReportError.for_line(label, line_number, "missing or invalid scope_id")

    raw_receipt = _extract_raw_receipt(row, label=label, line_number=line_number)
    if raw_receipt is None:
        return scope_id, None, ()

    receipt_id = raw_receipt.get("receipt_id")
    if not _is_non_empty_str(receipt_id):
        raise ReceiptReportError.for_line(label, line_number, "missing or invalid receipt_id")

    selected = raw_receipt.get("selected")
    if not isinstance(selected, list):
        raise ReceiptReportError.for_line(label, line_number, "missing or invalid selected list")

    atomic_selections, canonical_items, ignored_non_atomic = _parse_selected_items(
        selected,
        label=label,
        line_number=line_number,
    )
    return (
        scope_id,
        NormalizedReceipt(
            receipt_id=receipt_id,
            request_scope_id=scope_id,
            atomic_selections=atomic_selections,
            ignored_non_atomic_count=ignored_non_atomic,
        ),
        canonical_items,
    )


def _decode_json_object(raw_line: str, *, label: str, line_number: int) -> Mapping[str, Any]:
    if not raw_line.strip():
        raise ReceiptReportError.for_line(label, line_number, "empty line is not a valid JSON object")
    try:
        row = json.loads(raw_line)
    except json.JSONDecodeError as exc:
        raise ReceiptReportError.for_line(label, line_number, "malformed JSON") from exc
    if not isinstance(row, dict):
        raise ReceiptReportError.for_line(label, line_number, "expected a JSON object")
    return row


def _extract_raw_receipt(row: Mapping[str, Any], *, label: str, line_number: int) -> Mapping[str, Any] | None:
    carriers: list[Any] = []
    if "receipt" in row:
        carriers.append(row["receipt"])
    if "receipt_payload" in row:
        carriers.append(row["receipt_payload"])
    context = row.get("context")
    if isinstance(context, dict) and "receipt" in context:
        carriers.append(context["receipt"])

    if len(carriers) > 1:
        raise ReceiptReportError.for_line(label, line_number, "row cannot contain multiple receipt fields")
    if not carriers:
        return None
    raw_receipt = carriers[0]
    if raw_receipt is None:
        return None
    if not isinstance(raw_receipt, dict):
        raise ReceiptReportError.for_line(label, line_number, "receipt must be a JSON object or null")
    return raw_receipt


def _parse_selected_items(
    selected: list[Any],
    *,
    label: str,
    line_number: int,
) -> tuple[tuple[AtomicSelection, ...], tuple[_CanonicalItem, ...], int]:
    atomic_selections: list[AtomicSelection] = []
    canonical_items: list[_CanonicalItem] = []
    ignored_non_atomic = 0

    for idx, item in enumerate(selected):
        if not isinstance(item, dict):
            raise ReceiptReportError.for_line(label, line_number, f"selected item {idx} must be a JSON object")
        kind = item.get("kind")
        if not _is_non_empty_str(kind):
            raise ReceiptReportError.for_line(label, line_number, f"selected item {idx} has missing or invalid kind")
        if kind != ATOMIC_MEMORY_KIND:
            ignored_non_atomic += 1
            # Retain only a bare marker so ignored counts survive replay validation without copying raw fields.
            canonical_items.append(_IGNORED_NON_ATOMIC_MARKER)
            continue

        selection = _parse_atomic_selection(item, label=label, line_number=line_number, index=idx)
        atomic_selections.append(selection)
        canonical_items.append((
            ATOMIC_MEMORY_KIND,
            selection.source_scope_id,
            selection.artifact_id,
            selection.revision,
            selection.rendered_bytes,
            selection.truncated,
        ))

    return tuple(atomic_selections), tuple(canonical_items), ignored_non_atomic


def _parse_atomic_selection(
    item: Mapping[str, Any],
    *,
    label: str,
    line_number: int,
    index: int,
) -> AtomicSelection:
    source_scope_id, artifact_id, revision = _parse_atomic_address(
        item.get("artifact_address"),
        label=label,
        line_number=line_number,
        index=index,
    )

    rendered_bytes = item.get("rendered_bytes")
    if not _is_strict_int(rendered_bytes) or rendered_bytes < 0:
        raise ReceiptReportError.for_line(label, line_number, f"selected item {index} has invalid rendered_bytes")

    truncated = item.get("truncated")
    if not isinstance(truncated, bool):
        raise ReceiptReportError.for_line(label, line_number, f"selected item {index} has missing or invalid truncated")

    return AtomicSelection(
        source_scope_id=source_scope_id,
        artifact_id=artifact_id,
        revision=revision,
        rendered_bytes=rendered_bytes,
        truncated=truncated,
    )


def _parse_atomic_address(
    address: Any,
    *,
    label: str,
    line_number: int,
    index: int,
) -> tuple[str, str, int]:
    if not isinstance(address, dict):
        raise ReceiptReportError.for_line(
            label,
            line_number,
            f"selected item {index} has missing or invalid artifact_address",
        )

    source_scope_id = address.get("scope_id")
    if not _is_non_empty_str(source_scope_id):
        raise ReceiptReportError.for_line(
            label,
            line_number,
            f"selected item {index} has missing or invalid artifact_address.scope_id",
        )

    artifact = address.get("artifact")
    if not isinstance(artifact, dict):
        raise ReceiptReportError.for_line(
            label,
            line_number,
            f"selected item {index} has missing or invalid artifact_address.artifact",
        )

    if "family" in artifact and artifact["family"] != ATOMIC_MEMORY_KIND:
        raise ReceiptReportError.for_line(label, line_number, f"selected item {index} has mismatched artifact family")

    artifact_id = artifact.get("artifact_id")
    if not _is_non_empty_str(artifact_id):
        raise ReceiptReportError.for_line(
            label, line_number, f"selected item {index} has missing or invalid artifact_id"
        )

    revision = artifact.get("revision")
    if not _is_strict_int(revision) or revision < 1:
        raise ReceiptReportError.for_line(label, line_number, f"selected item {index} has invalid revision")

    return source_scope_id, artifact_id, revision


def _is_non_empty_str(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)
