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

"""Tests for the offline Atomic Memory receipt selection and byte-share report."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from evaluation.memory.receipt_selection_report import (
    REPORT_SCHEMA_VERSION,
    ReceiptReportError,
    analyze_windows,
    load_window,
    render_json,
    render_markdown,
    report_payload,
)
from evaluation.memory.receipt_selection_report.run import main
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.client import PowerContextClient
from powercontext.http import CreateScopeRequest, RememberMemoryRequest, ReplaceArtifactRequest
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, MetricsConfig, ServerSettings

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FIXTURES = _REPO_ROOT / "evaluation" / "memory" / "receipt_selection_report" / "fixtures"


def _atomic_item(
    scope_id: str,
    artifact_id: str,
    revision: int,
    rendered_bytes: int,
    *,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "kind": "atomic-memory",
        "artifact_address": {
            "scope_id": scope_id,
            "artifact": {
                "family": "atomic-memory",
                "artifact_id": artifact_id,
                "revision": revision,
            },
        },
        "rendered_bytes": rendered_bytes,
        "truncated": truncated,
    }


def _write_jsonl(path: Path, rows: Sequence[dict[str, Any] | str]) -> Path:
    lines = [row if isinstance(row, str) else json.dumps(row, separators=(",", ":")) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def test_exact_math_verification_two_windows(tmp_path: Path) -> None:
    scope = "project:math-check"
    # Window 1: 3 measured requests.
    # A rev 1 appears twice for 200 B total (100 B + 100 B), A rev 2 once for 200 B, B once for 100 B.
    # Total included Atomic Memory bytes = 500 B (used_bytes=9999 on receipt must not be used).
    w1_path = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "rcpt-w1-1",
                    "used_bytes": 9999,
                    "selected": [
                        _atomic_item(scope, "mem-A", 1, 100),
                        _atomic_item(scope, "mem-B", 1, 100),
                    ],
                },
            },
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "rcpt-w1-2",
                    "used_bytes": 9999,
                    "selected": [_atomic_item(scope, "mem-A", 1, 100)],
                },
            },
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "rcpt-w1-3",
                    "used_bytes": 9999,
                    "selected": [_atomic_item(scope, "mem-A", 2, 200, truncated=True)],
                },
            },
        ],
    )
    # Window 2: A accounts for 180 of 300 B (60.0%), C accounts for 120 of 300 B (40.0%).
    w2_path = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "rcpt-w2-1",
                    "selected": [_atomic_item(scope, "mem-A", 2, 180)],
                },
            },
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "rcpt-w2-2",
                    "selected": [_atomic_item(scope, "mem-C", 1, 120)],
                },
            },
        ],
    )

    report = analyze_windows(load_window(w1_path, label="window1"), load_window(w2_path, label="window2"))
    payload = report_payload(report)
    md = render_markdown(report)

    assert payload["schema_version"] == REPORT_SCHEMA_VERSION
    assert payload["window1"]["measured_requests"] == 3
    assert payload["window1"]["total_rendered_bytes"] == 500
    assert payload["window2"]["measured_requests"] == 2
    assert payload["window2"]["total_rendered_bytes"] == 300

    # A gets deterministic alias M1 in both windows.
    w1_a = payload["window1"]["memories"][0]
    assert w1_a["memory_alias"] == "M1"
    assert w1_a["selections"] == 3
    assert w1_a["distinct_requests"] == 3
    assert w1_a["rendered_bytes"] == 400
    assert w1_a["truncated_selections"] == 1
    assert w1_a["byte_share_pct"] == 80.0
    assert [(r["revision"], r["selections"], r["rendered_bytes"], r["byte_share_pct"]) for r in w1_a["revisions"]] == [
        (1, 2, 200, 40.0),
        (2, 1, 200, 40.0),
    ]

    w2_a = next(entry for entry in payload["window2"]["memories"] if entry["memory_alias"] == "M1")
    assert w2_a["rendered_bytes"] == 180
    assert w2_a["byte_share_pct"] == 60.0

    comp = payload["comparison"]
    assert comp["byte_share_comparable"] is True
    comp_a = next(entry for entry in comp["entries"] if entry["memory_alias"] == "M1")
    assert comp_a["presence"] == "both"
    assert comp_a["window1_rendered_bytes"] == 400
    assert comp_a["window2_rendered_bytes"] == 180
    assert comp_a["delta_bytes"] == -220
    assert comp_a["window1_byte_share_pct"] == 80.0
    assert comp_a["window2_byte_share_pct"] == 60.0
    assert comp_a["delta_byte_share_pp"] == -20.0

    assert len(comp["window1_only"]) == 1
    assert len(comp["window2_only"]) == 1
    assert comp["shared"] == ["M1"]

    # Both Markdown and JSON outputs must show -220 B and -20.0 pp.
    assert "-220 B" in md
    assert "-20.0 pp" in md
    assert "80.0%" in md
    assert "60.0%" in md
    json_text = render_json(report)
    assert '"delta_bytes": -220' in json_text
    assert '"delta_byte_share_pp": -20.0' in json_text


def test_accepts_receipt_and_receipt_payload_and_ignores_non_atomic_items(tmp_path: Path) -> None:
    scope = "project:mixed-families"
    w1_path = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            {
                "scope_id": scope,
                "status": "ready",
                "content": "PRIVATE_PREPARED_BODY",
                "content_bytes": 1200,
                "receipt": {
                    "receipt_id": "rcpt-1",
                    "selected": [
                        _atomic_item(scope, "mem-1", 1, 150, truncated=True),
                        {
                            "kind": "topic-memory",
                            "artifact_address": {
                                "scope_id": scope,
                                "artifact": {"family": "topic-memory", "artifact_id": "topic-1", "revision": 1},
                            },
                            "rendered_bytes": 500,
                            "truncated": False,
                        },
                        {
                            "kind": "code",
                            "code_evidence": {
                                "scope_id": scope,
                                "fingerprint": "fp-1",
                                "path": "src/app.py",
                                "file_sha256": "abc",
                                "start_line": 1,
                                "end_line": 10,
                                "snippet_sha256": "def",
                            },
                            "rendered_bytes": 400,
                            "truncated": False,
                        },
                    ],
                },
            }
        ],
    )
    w2_path = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            {
                "scope_id": scope,
                "record_id": "pcd_123",
                "query_text": "PRIVATE_QUERY_TEXT",
                "receipt_payload": {
                    "receipt_id": "rcpt-2",
                    "selected": [
                        _atomic_item(scope, "mem-1", 1, 150, truncated=False),
                        {
                            "kind": "experience",
                            "artifact_address": {
                                "scope_id": scope,
                                "artifact": {"family": "experience", "artifact_id": "exp-1", "revision": 1},
                            },
                            "rendered_bytes": 300,
                            "truncated": False,
                        },
                    ],
                },
            }
        ],
    )

    report = analyze_windows(load_window(w1_path, label="window1"), load_window(w2_path, label="window2"))
    assert report.window1.total_atomic_selections == 1
    assert report.window1.total_truncated_selections == 1
    assert report.window1.ignored_non_atomic_selections == 2
    assert report.window1.total_rendered_bytes == 150
    assert report.window2 is not None
    assert report.window2.total_atomic_selections == 1
    assert report.window2.total_truncated_selections == 0
    assert report.window2.ignored_non_atomic_selections == 1
    assert report.window2.total_rendered_bytes == 150

    serialized = render_json(report) + render_markdown(report)
    assert "PRIVATE_PREPARED_BODY" not in serialized
    assert "PRIVATE_QUERY_TEXT" not in serialized
    assert "topic-1" not in serialized
    assert "exp-1" not in serialized


def test_empty_receipt_counts_as_measured_and_missing_receipt_is_excluded(tmp_path: Path) -> None:
    scope = "project:missing-and-empty"
    path = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-1", "selected": [_atomic_item(scope, "mem-1", 1, 80)]}},
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-empty", "selected": []}},
            {"scope_id": scope, "receipt": None},
            {"scope_id": scope, "receipt_payload": None},
            {"scope_id": scope, "status": "ready", "content_bytes": 120},
        ],
    )

    report = analyze_windows(load_window(path, label="window1"))
    assert report.window1.total_rows == 5
    assert report.window1.measured_requests == 2
    assert report.window1.empty_selection_requests == 1
    assert report.window1.missing_receipt_rows == 3
    assert report.window1.total_rendered_bytes == 80


def test_zero_rendered_bytes_reports_unavailable_byte_share(tmp_path: Path) -> None:
    scope = "project:zero-bytes"
    empty_only = _write_jsonl(
        tmp_path / "empty.jsonl",
        [{"scope_id": scope, "receipt": {"receipt_id": "rcpt-empty", "selected": []}}],
    )
    zero_byte_sel = _write_jsonl(
        tmp_path / "zero.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {"receipt_id": "rcpt-zero", "selected": [_atomic_item(scope, "mem-z", 1, 0)]},
            }
        ],
    )
    positive = _write_jsonl(
        tmp_path / "pos.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {"receipt_id": "rcpt-pos", "selected": [_atomic_item(scope, "mem-z", 1, 200)]},
            }
        ],
    )

    r_empty = analyze_windows(load_window(empty_only, label="window1"))
    assert r_empty.window1.measured_requests == 1
    assert r_empty.window1.total_rendered_bytes == 0
    assert r_empty.window1.byte_share_available is False
    assert "unavailable" in render_markdown(r_empty)

    r_zero_vs_pos = analyze_windows(
        load_window(zero_byte_sel, label="window1"),
        load_window(positive, label="window2"),
    )
    assert r_zero_vs_pos.window1.byte_share_available is False
    assert r_zero_vs_pos.window1.memories[0].byte_share_pct is None
    assert r_zero_vs_pos.window1.memories[0].revisions[0].byte_share_pct is None
    assert r_zero_vs_pos.comparison is not None
    assert r_zero_vs_pos.comparison.byte_share_comparable is False
    assert r_zero_vs_pos.comparison.entries[0].delta_bytes == 200
    assert r_zero_vs_pos.comparison.entries[0].delta_byte_share_pp is None
    md = render_markdown(r_zero_vs_pos)
    assert "unavailable" in md
    assert "+200 B" in md


def test_deduplication_distinct_receipts_and_conflicting_duplicates(tmp_path: Path) -> None:
    scope = "project:dedup"
    item = _atomic_item(scope, "mem-1", 1, 120)
    ok_path = _write_jsonl(
        tmp_path / "dedup.jsonl",
        [
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-dup", "selected": [item]}},
            # Identical normalized data under receipt_payload wrapper -> deduplicated.
            {"scope_id": scope, "receipt_payload": {"selected": [item], "receipt_id": "rcpt-dup"}},
            # Different receipt_id for the same question -> counted separately.
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-second-question", "selected": [item]}},
        ],
    )
    report = analyze_windows(load_window(ok_path, label="window1"))
    assert report.window1.total_rows == 3
    assert report.window1.measured_requests == 2
    assert report.window1.duplicate_receipt_rows == 1
    assert report.window1.total_atomic_selections == 2
    assert report.window1.total_rendered_bytes == 240
    assert report.window1.memories[0].selections == 2
    assert report.window1.memories[0].distinct_requests == 2

    # Conflicting duplicate receipt_id must fail with 1-based line number and zero raw IDs.
    conflict_path = _write_jsonl(
        tmp_path / "conflict.jsonl",
        [
            {"scope_id": scope, "receipt": {"receipt_id": "SECRET_RCPT_ID_42", "selected": [item]}},
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "SECRET_RCPT_ID_42",
                    "selected": [_atomic_item(scope, "SECRET_MEM_ID_99", 1, 130)],
                },
            },
        ],
    )
    with pytest.raises(ReceiptReportError) as exc_info:
        load_window(conflict_path, label="window1")
    message = str(exc_info.value)
    assert "window1 line 2" in message
    assert "first seen on line 1" in message
    assert "SECRET_RCPT_ID_42" not in message
    assert "SECRET_MEM_ID_99" not in message
    assert scope not in message


@pytest.mark.parametrize(
    "bad_row",
    [
        '{"scope_id": "SECRET_SCOPE", "broken": "SECRET_CANARY_TOKEN"',
        '["SECRET_CANARY_TOKEN"]',
        "   ",
        {"receipt": {"receipt_id": "SECRET_CANARY_TOKEN", "selected": []}},
        {
            "scope_id": "project:ok",
            "receipt": {"receipt_id": "SECRET_CANARY_TOKEN", "selected": []},
            "receipt_payload": None,
        },
        {"scope_id": "project:ok", "receipt": "SECRET_CANARY_TOKEN"},
        {"scope_id": "project:ok", "receipt": {"receipt_id": "", "selected": []}},
        {"scope_id": "project:ok", "receipt": {"receipt_id": "SECRET_CANARY_TOKEN", "selected": "not-a-list"}},
        {"scope_id": "project:ok", "receipt": {"receipt_id": "rcpt-bad", "selected": ["SECRET_CANARY_TOKEN"]}},
        {
            "scope_id": "project:ok",
            "receipt": {"receipt_id": "rcpt-bad", "selected": [{"kind": ""}]},
        },
        {
            "scope_id": "project:ok",
            "receipt": {
                "receipt_id": "rcpt-bad",
                "selected": [
                    {
                        "kind": "atomic-memory",
                        "artifact_address": {
                            "scope_id": "SECRET_CANARY_TOKEN",
                            "artifact": {"family": "topic-memory", "artifact_id": "mem-1", "revision": 1},
                        },
                        "rendered_bytes": 10,
                        "truncated": False,
                    }
                ],
            },
        },
        {
            "scope_id": "project:ok",
            "receipt": {
                "receipt_id": "rcpt-bad",
                "selected": [
                    {
                        "kind": "atomic-memory",
                        "artifact_address": {
                            "scope_id": "project:ok",
                            "artifact": {
                                "family": "atomic-memory",
                                "artifact_id": "SECRET_CANARY_TOKEN",
                                "revision": 0,
                            },
                        },
                        "rendered_bytes": 10,
                        "truncated": False,
                    }
                ],
            },
        },
        {
            "scope_id": "project:ok",
            "receipt": {
                "receipt_id": "rcpt-bad",
                "selected": [
                    {
                        "kind": "atomic-memory",
                        "artifact_address": {
                            "scope_id": "project:ok",
                            "artifact": {
                                "family": "atomic-memory",
                                "artifact_id": "SECRET_CANARY_TOKEN",
                                "revision": True,
                            },
                        },
                        "rendered_bytes": 10,
                        "truncated": False,
                    }
                ],
            },
        },
        {
            "scope_id": "project:ok",
            "receipt": {
                "receipt_id": "rcpt-bad",
                "selected": [
                    {
                        "kind": "atomic-memory",
                        "artifact_address": {
                            "scope_id": "project:ok",
                            "artifact": {
                                "family": "atomic-memory",
                                "artifact_id": "SECRET_CANARY_TOKEN",
                                "revision": 1,
                            },
                        },
                        "rendered_bytes": -5,
                        "truncated": False,
                    }
                ],
            },
        },
        {
            "scope_id": "project:ok",
            "receipt": {
                "receipt_id": "rcpt-bad",
                "selected": [
                    {
                        "kind": "atomic-memory",
                        "artifact_address": {
                            "scope_id": "project:ok",
                            "artifact": {
                                "family": "atomic-memory",
                                "artifact_id": "SECRET_CANARY_TOKEN",
                                "revision": 1,
                            },
                        },
                        "rendered_bytes": 10,
                        "truncated": "yes",
                    }
                ],
            },
        },
    ],
)
def test_malformed_rows_report_line_number_without_echoing_content(
    tmp_path: Path,
    bad_row: dict[str, Any] | str,
) -> None:
    path = _write_jsonl(
        tmp_path / "bad.jsonl",
        [
            {"scope_id": "project:ok", "receipt": {"receipt_id": "rcpt-1", "selected": []}},
            bad_row,
        ],
    )
    with pytest.raises(ReceiptReportError) as exc_info:
        load_window(path, label="window1")
    message = str(exc_info.value)
    assert "window1 line 2" in message
    assert "SECRET_CANARY_TOKEN" not in message
    assert "SECRET_SCOPE" not in message


def test_top_10_rankings_and_row_order_invariance(tmp_path: Path) -> None:
    scope = "project:top10"
    rows: list[dict[str, Any]] = []
    # Memory 0: high selection count (12 x 10 B = 120 B)
    for idx in range(12):
        rows.append({
            "scope_id": scope,
            "receipt": {"receipt_id": f"rcpt-freq-{idx}", "selected": [_atomic_item(scope, "mem-frequent", 1, 10)]},
        })
    # Memory 1: single huge selection (1 x 900 B = 900 B)
    rows.append({
        "scope_id": scope,
        "receipt": {"receipt_id": "rcpt-big", "selected": [_atomic_item(scope, "mem-huge", 1, 900)]},
    })
    # 13 more memories with tied counts/bytes to exercise top-10 cap and deterministic tie-breaking
    for idx in range(13):
        rows.append({
            "scope_id": scope,
            "receipt": {
                "receipt_id": f"rcpt-extra-{idx}",
                "selected": [_atomic_item(scope, f"mem-tie-{idx:02d}", 1, 50)],
            },
        })

    forward = _write_jsonl(tmp_path / "forward.jsonl", rows)
    reversed_path = _write_jsonl(tmp_path / "reversed.jsonl", list(reversed(rows)))

    report_fwd = analyze_windows(load_window(forward, label="window1"))
    report_rev = analyze_windows(load_window(reversed_path, label="window1"))

    assert report_fwd.window1.distinct_memories == 15
    assert len(report_fwd.window1.top_by_selection_count) == 10
    assert len(report_fwd.window1.top_by_byte_share) == 10
    assert report_fwd.window1.top_by_selection_count[0].selections == 12
    assert report_fwd.window1.top_by_selection_count[0].rendered_bytes == 120
    assert report_fwd.window1.top_by_byte_share[0].rendered_bytes == 900
    assert report_fwd.window1.top_by_byte_share[0].selections == 1
    # Row reordering produces byte-identical JSON and Markdown reports.
    assert render_json(report_fwd) == render_json(report_rev)
    assert render_markdown(report_fwd) == render_markdown(report_rev)


def test_same_artifact_id_across_different_source_scopes_never_merged(tmp_path: Path) -> None:
    req_scope = "project:consumer"
    ref_scope = "org:shared"
    path = _write_jsonl(
        tmp_path / "cross-scope.jsonl",
        [
            {
                "scope_id": req_scope,
                "receipt": {
                    "receipt_id": "rcpt-1",
                    "selected": [
                        _atomic_item(req_scope, "same-artifact-id", 1, 100),
                        _atomic_item(ref_scope, "same-artifact-id", 1, 300),
                    ],
                },
            }
        ],
    )

    report = analyze_windows(load_window(path, label="window1"))
    assert report.request_scope == "S1"
    assert report.source_scope_count == 2
    assert report.window1.distinct_memories == 2
    assert report.window1.total_rendered_bytes == 400
    by_scope = {entry.source_scope: entry for entry in report.window1.memories}
    assert set(by_scope) == {"S1", "S2"}
    assert by_scope["S1"].rendered_bytes == 100
    assert by_scope["S1"].byte_share_pct == 25.0
    assert by_scope["S2"].rendered_bytes == 300
    assert by_scope["S2"].byte_share_pct == 75.0
    assert by_scope["S1"].memory_alias != by_scope["S2"].memory_alias


def test_source_scope_count_tracks_only_observed_atomic_sources(tmp_path: Path) -> None:
    req_scope = "project:consumer"
    ref_scope = "org:shared"

    # Empty receipt (and ignored non-atomic item from another scope): 0 observed source scopes.
    empty_path = _write_jsonl(
        tmp_path / "empty-sources.jsonl",
        [
            {"scope_id": req_scope, "receipt": {"receipt_id": "rcpt-empty", "selected": []}},
            {
                "scope_id": req_scope,
                "receipt": {
                    "receipt_id": "rcpt-non-atomic",
                    "selected": [
                        {
                            "kind": "topic-memory",
                            "artifact_address": {
                                "scope_id": ref_scope,
                                "artifact": {"family": "topic-memory", "artifact_id": "topic-1", "revision": 1},
                            },
                            "rendered_bytes": 120,
                            "truncated": False,
                        }
                    ],
                },
            },
        ],
    )
    empty_report = analyze_windows(load_window(empty_path, label="window1"))
    assert empty_report.request_scope == "S1"
    assert empty_report.source_scope_count == 0
    assert report_payload(empty_report)["source_scope_count"] == 0
    assert "- Observed source scopes: 0" in render_markdown(empty_report)

    # Selections coming solely from another scope: request_scope stays S1, contributing scope is S2, count is 1.
    other_only_path = _write_jsonl(
        tmp_path / "other-only.jsonl",
        [
            {
                "scope_id": req_scope,
                "receipt": {
                    "receipt_id": "rcpt-other",
                    "selected": [_atomic_item(ref_scope, "shared-mem", 1, 250)],
                },
            }
        ],
    )
    other_report = analyze_windows(load_window(other_only_path, label="window1"))
    assert other_report.request_scope == "S1"
    assert other_report.source_scope_count == 1
    assert other_report.window1.memories[0].source_scope == "S2"
    assert report_payload(other_report)["source_scope_count"] == 1
    assert "- Observed source scopes: 1" in render_markdown(other_report)


def test_invalid_utf8_reports_exact_line_number_without_leaking_content(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scope = "project:utf8-check"
    valid_rows = [
        json.dumps(
            {
                "scope_id": scope,
                "receipt": {"receipt_id": f"rcpt-{idx}", "selected": [_atomic_item(scope, "mem-1", 1, 40)]},
            },
            separators=(",", ":"),
        ).encode("utf-8")
        for idx in range(1, 5)
    ]
    bad_line_5 = b'{"scope_id":"SECRET_SCOPE_UTF8","query_text":"SECRET_CANARY_\xff"}\n'
    path = tmp_path / "bad-utf8.jsonl"
    path.write_bytes(b"\n".join(valid_rows) + b"\n" + bad_line_5)

    with pytest.raises(ReceiptReportError) as exc_info:
        load_window(path, label="window1")
    message = str(exc_info.value)
    assert "window1 line 5" in message
    assert "UTF-8" in message
    assert "SECRET_SCOPE_UTF8" not in message
    assert "SECRET_CANARY_" not in message

    assert main(["--window1", str(path)]) == 1
    err = capsys.readouterr().err
    assert "window1 line 5" in err
    assert "SECRET_SCOPE_UTF8" not in err
    assert "SECRET_CANARY_" not in err


def test_literal_unicode_line_separators_inside_json_strings_do_not_split_records(tmp_path: Path) -> None:
    scope = "project:unicode-sep"
    row_u2028 = (
        '{"scope_id":"project:unicode-sep","query_text":"SECRET_LINE1\u2028SECRET_LINE2",'
        '"receipt":{"receipt_id":"rcpt-1","selected":['
        + json.dumps(_atomic_item(scope, "mem-1", 1, 100), separators=(",", ":"))
        + "]}}"
    )
    row_u2029 = (
        '{"scope_id":"project:unicode-sep","query_text":"SECRET_PARA1\u2029SECRET_PARA2",'
        '"receipt":{"receipt_id":"rcpt-2","selected":['
        + json.dumps(_atomic_item(scope, "mem-1", 1, 150), separators=(",", ":"))
        + "]}}"
    )
    path = tmp_path / "unicode-separators.jsonl"
    path.write_bytes((row_u2028 + "\n" + row_u2029 + "\r\n").encode("utf-8"))

    loaded = load_window(path, label="window1")
    report = analyze_windows(loaded)
    assert loaded.total_rows == 2
    assert report.window1.measured_requests == 2
    assert report.window1.total_rendered_bytes == 250
    assert report.source_scope_count == 1
    combined = render_json(report) + render_markdown(report)
    assert "SECRET_LINE1" not in combined
    assert "SECRET_PARA1" not in combined


def test_rejects_mismatched_request_scopes(tmp_path: Path) -> None:
    mixed = _write_jsonl(
        tmp_path / "mixed.jsonl",
        [
            {"scope_id": "SECRET_SCOPE_ALPHA", "receipt": {"receipt_id": "r1", "selected": []}},
            {"scope_id": "SECRET_SCOPE_BETA", "receipt": {"receipt_id": "r2", "selected": []}},
        ],
    )
    with pytest.raises(ReceiptReportError) as mixed_exc:
        load_window(mixed, label="window1")
    assert "window1 line 2" in str(mixed_exc.value)
    assert "SECRET_SCOPE_ALPHA" not in str(mixed_exc.value)
    assert "SECRET_SCOPE_BETA" not in str(mixed_exc.value)

    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [{"scope_id": "SECRET_SCOPE_ALPHA", "receipt": {"receipt_id": "r1", "selected": []}}],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [{"scope_id": "SECRET_SCOPE_BETA", "receipt": {"receipt_id": "r2", "selected": []}}],
    )
    with pytest.raises(ReceiptReportError) as mismatch_exc:
        analyze_windows(load_window(w1, label="window1"), load_window(w2, label="window2"))
    assert "request scope does not match window1" in str(mismatch_exc.value)
    assert "SECRET_SCOPE_ALPHA" not in str(mismatch_exc.value)
    assert "SECRET_SCOPE_BETA" not in str(mismatch_exc.value)


def test_privacy_excludes_raw_ids_digests_and_content_and_states_non_claims(tmp_path: Path) -> None:
    path = _write_jsonl(
        tmp_path / "private.jsonl",
        [
            {
                "scope_id": "tenant:acme/secret-project",
                "query_text": "confidential salary question",
                "prepared_content": "secret memory paragraph",
                "authorization": "Bearer sk-live-secret",
                "receipt": {
                    "receipt_id": "rcpt_secret_987654",
                    "query_digest": "sha256:1111111111111111",
                    "content_digest": "sha256:2222222222222222",
                    "selected": [
                        _atomic_item("tenant:acme/secret-project", "mem_secret_123456", 1, 200),
                    ],
                },
            }
        ],
    )

    report = analyze_windows(load_window(path, label="window1"))
    combined = render_json(report) + "\n" + render_markdown(report)
    for forbidden in (
        "tenant:acme/secret-project",
        "confidential salary question",
        "secret memory paragraph",
        "sk-live-secret",
        "rcpt_secret_987654",
        "mem_secret_123456",
        "sha256:1111111111111111",
        "sha256:2222222222222222",
    ):
        assert forbidden not in combined

    md_lower = render_markdown(report).lower()
    assert "relevance" in md_lower
    assert "delivery to an agent" in md_lower
    assert "token savings" in md_lower


def test_cli_writes_lf_reports_and_reports_errors_safely(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_dir = tmp_path / "out"
    code = main([
        "--window1",
        str(_FIXTURES / "server-demo-window1.jsonl"),
        "--window2",
        str(_FIXTURES / "server-demo-window2.jsonl"),
        "--output",
        str(out_dir),
    ])
    assert code == 0
    json_bytes = (out_dir / "report.json").read_bytes()
    md_bytes = (out_dir / "report.md").read_bytes()
    assert b"\r\n" not in json_bytes
    assert b"\r\n" not in md_bytes
    parsed = json.loads(json_bytes.decode("utf-8"))
    assert parsed["schema_version"] == REPORT_SCHEMA_VERSION
    assert parsed["window1"]["measured_requests"] == 4
    assert parsed["window1"]["empty_selection_requests"] == 1
    assert parsed["window2"]["measured_requests"] == 3
    assert parsed["window2"]["empty_selection_requests"] == 1
    # M1 transitions from revision 1 in Window 1 to revision 2 in Window 2.
    m1_comp = next(entry for entry in parsed["comparison"]["entries"] if entry["memory_alias"] == "M1")
    assert [(r["revision"], r["presence"]) for r in m1_comp["revisions"]] == [
        (1, "window1_only"),
        (2, "window2_only"),
    ]
    assert len(parsed["comparison"]["window1_only"]) == 1
    assert len(parsed["comparison"]["window2_only"]) == 1

    # Stdout JSON mode works without --output.
    capsys.readouterr()
    assert main(["--window1", str(_FIXTURES / "server-demo-window1.jsonl"), "--format", "json"]) == 0
    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["window2"] is None
    assert stdout_payload["comparison"] is None

    # Invalid file returns exit code 1 with privacy-safe error on stderr.
    bad = _write_jsonl(tmp_path / "bad.jsonl", ['{"scope_id": "SECRET_SCOPE_CLI"'])
    assert main(["--window1", str(bad)]) == 1
    err = capsys.readouterr().err
    assert "window1 line 1: malformed JSON" in err
    assert "SECRET_SCOPE_CLI" not in err


def test_real_local_server_prepare_receipts_end_to_end(tmp_path: Path) -> None:
    """Exercise real POST /v1/context/prepare receipts from a local Server, then analyze offline."""
    raw_scope_id: list[str] = []
    raw_artifact_ids: list[str] = []
    raw_receipt_ids: list[str] = []
    raw_digests: list[str] = []
    w1_path = tmp_path / "server-w1.jsonl"
    w2_path = tmp_path / "server-w2.jsonl"

    async def collect() -> None:
        app = create_server_app(
            settings=ServerSettings(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'local.db'}"),
                mcp=McpConfig(enabled=False),
                metrics=MetricsConfig(enabled=False),
            )
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            scope = await client.create_scope(
                CreateScopeRequest(title="Offline Receipt Report", summary="E2E demo", idempotency_key="receipt-e2e")
            )
            scope_id = scope.scope_id
            raw_scope_id.append(scope_id)

            mem_a = await client.remember_memory(
                RememberMemoryRequest(
                    scope_id=scope_id,
                    kind="fact",
                    text=(
                        "Release verification checklist requires checking migration history, validating schema "
                        "compatibility, and confirming rollback instructions before deployment."
                    ),
                )
            )
            mem_b = await client.remember_memory(
                RememberMemoryRequest(
                    scope_id=scope_id,
                    kind="fact",
                    text="Release verification checklist runs every Wednesday.",
                )
            )
            raw_artifact_ids.extend([mem_a.records[0].artifact.artifact_id, mem_b.records[0].artifact.artifact_id])

            async def call_prepare(query: str) -> dict[str, Any]:
                resp = await transport.post(
                    "/v1/context/prepare",
                    json={"scope_id": scope_id, "query": query, "include_receipt": True},
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["receipt"] is not None
                raw_receipt_ids.append(body["receipt"]["receipt_id"])
                raw_digests.append(body["receipt"]["query_digest"])
                if body["receipt"]["content_digest"] is not None:
                    raw_digests.append(body["receipt"]["content_digest"])
                return {"scope_id": scope_id, "receipt": body["receipt"]}

            # Window 1: repeated question + valid empty result
            w1_rows = [
                await call_prepare("release verification checklist"),
                await call_prepare("release verification checklist"),
                await call_prepare("zzzznonexistentquerytoken999"),
            ]
            assert w1_rows[0]["receipt"]["receipt_id"] != w1_rows[1]["receipt"]["receipt_id"]
            assert w1_rows[2]["receipt"]["selected"] == []

            # Revise mem_a from revision 1 to revision 2 with shorter text
            art = mem_a.records[0].artifact
            head = await transport.get(f"/v1/scopes/{scope_id}/artifacts/atomic-memory/{art.artifact_id}")
            assert head.status_code == 200
            revised = await client.replace_artifact(
                scope_id,
                art.family,
                art.artifact_id,
                ReplaceArtifactRequest.model_validate({
                    "content": {"kind": "fact", "text": "Release verification checklist checks migration history."}
                }),
                expected_etag=head.headers["ETag"],
            )
            assert revised.revision == 2

            # Window 2: same question now hits revision 2 + valid empty result
            w2_rows = [
                await call_prepare("release verification checklist"),
                await call_prepare("zzzznonexistentquerytoken999"),
            ]
            _write_jsonl(w1_path, w1_rows)
            _write_jsonl(w2_path, w2_rows)

    asyncio.run(collect())

    # Server is now closed; run the offline CLI against the recorded JSONL windows.
    out_dir = tmp_path / "offline-report"
    assert main(["--window1", str(w1_path), "--window2", str(w2_path), "--output", str(out_dir)]) == 0

    json_text = (out_dir / "report.json").read_text(encoding="utf-8")
    md_text = (out_dir / "report.md").read_text(encoding="utf-8")
    payload = json.loads(json_text)

    assert payload["window1"]["measured_requests"] == 3
    assert payload["window1"]["empty_selection_requests"] == 1
    assert payload["window2"]["measured_requests"] == 2
    assert payload["window2"]["empty_selection_requests"] == 1
    assert payload["comparison"]["delta_total_rendered_bytes"] < 0
    assert any(
        any(r["revision"] == 2 and r["presence"] == "window2_only" for r in entry["revisions"])
        for entry in payload["comparison"]["entries"]
    )

    combined = json_text + "\n" + md_text
    for secret in [
        *raw_scope_id,
        *raw_artifact_ids,
        *raw_receipt_ids,
        *raw_digests,
        "Release verification checklist",
        "zzzznonexistentquerytoken999",
    ]:
        assert secret not in combined


def test_unrounded_byte_share_and_percentage_point_deltas(tmp_path: Path) -> None:
    scope = "project:exact-shares"
    # W1: mem-1 = 100/300 (33.3333...%), mem-2 = 200/300 (66.6666...%).
    # W2: mem-1 = 200/300 (66.6666...%), mem-2 = 100/300 (33.3333...%).
    w1 = _write_jsonl(
        tmp_path / "w1.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "r1",
                    "selected": [
                        _atomic_item(scope, "mem-1", 1, 100),
                        _atomic_item(scope, "mem-2", 1, 200),
                    ],
                },
            }
        ],
    )
    w2 = _write_jsonl(
        tmp_path / "w2.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "r2",
                    "selected": [
                        _atomic_item(scope, "mem-1", 1, 200),
                        _atomic_item(scope, "mem-2", 1, 100),
                    ],
                },
            }
        ],
    )

    report = analyze_windows(load_window(w1, label="window1"), load_window(w2, label="window2"))
    payload = report_payload(report)
    md = render_markdown(report)

    assert report.comparison is not None
    by_w1_bytes = {entry["window1_rendered_bytes"]: entry for entry in payload["comparison"]["entries"]}
    gainer = by_w1_bytes[100]
    loser = by_w1_bytes[200]

    # JSON preserves unrounded rational-backed IEEE-754 floats (not 4-decimal rounded 33.3333 / 66.6667).
    assert gainer["window1_byte_share_pct"] == pytest.approx(100.0 / 3.0, rel=0, abs=1e-12)
    assert gainer["window2_byte_share_pct"] == pytest.approx(200.0 / 3.0, rel=0, abs=1e-12)
    assert gainer["delta_byte_share_pp"] == pytest.approx(100.0 / 3.0, rel=0, abs=1e-12)
    assert loser["delta_byte_share_pp"] == pytest.approx(-100.0 / 3.0, rel=0, abs=1e-12)

    # Markdown computes delta from unrounded shares (+33.3 pp / -33.3 pp), not 66.7 - 33.3 = +33.4 pp.
    assert "33.3%" in md
    assert "66.7%" in md
    assert "+33.3 pp" in md
    assert "-33.3 pp" in md
    assert "+33.4 pp" not in md
    assert "-33.4 pp" not in md

    # Equal ratios across different totals (100/300 vs 200/600) yield exact 0.0 pp without float drift.
    w2_equal_ratio = _write_jsonl(
        tmp_path / "w2-equal.jsonl",
        [
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "r3",
                    "selected": [
                        _atomic_item(scope, "mem-1", 1, 200),
                        _atomic_item(scope, "mem-2", 1, 400),
                    ],
                },
            }
        ],
    )
    equal_report = analyze_windows(load_window(w1, label="window1"), load_window(w2_equal_ratio, label="window2"))
    assert equal_report.comparison is not None
    assert all(entry.delta_byte_share_pp == 0.0 for entry in equal_report.comparison.entries)
    equal_md = render_markdown(equal_report)
    assert "0.0 pp" in equal_md
    assert "-0.0 pp" not in equal_md
    assert "+0.0 pp" not in equal_md


def test_mixed_kind_bare_marker_replay_and_line5_conflict(tmp_path: Path) -> None:
    scope = "project:mixed-replay"
    ignored_scope = "org:ignored-secret-scope"
    raw_mixed_selected: list[dict[str, Any]] = [
        _atomic_item(scope, "mem-core", 1, 150),
        {
            "kind": "topic-memory",
            "artifact_address": {
                "scope_id": ignored_scope,
                "artifact": {"family": "topic-memory", "artifact_id": "SECRET_TOPIC_ID", "revision": 1},
            },
            "rendered_bytes": 500,
            "truncated": False,
        },
        {
            "kind": "experience",
            "artifact_address": {
                "scope_id": ignored_scope,
                "artifact": {"family": "experience", "artifact_id": "SECRET_EXP_ID", "revision": 2},
            },
            "rendered_bytes": 300,
            "truncated": False,
        },
        {
            "kind": "profile",
            "artifact_address": {
                "scope_id": ignored_scope,
                "artifact": {"family": "profile", "artifact_id": "profile", "revision": 1},
            },
            "rendered_bytes": 200,
            "truncated": False,
        },
        {
            "kind": "code",
            "code_evidence": {
                "scope_id": ignored_scope,
                "path": "src/SECRET_FILE.py",
                "file_sha256": "SECRET_SHA256",
            },
            "rendered_bytes": 400,
            "truncated": False,
        },
        {"kind": "plugin:SECRET_PLUGIN", "extra_payload": "SECRET_PLUGIN_DATA"},
    ]
    bare_marker_selected: list[dict[str, Any]] = [
        _atomic_item(scope, "mem-core", 1, 150),
        {"kind": "non-atomic"},
        {"kind": "non-atomic"},
        {"kind": "non-atomic"},
        {"kind": "non-atomic"},
        {"kind": "non-atomic"},
    ]

    ok_path = _write_jsonl(
        tmp_path / "mixed-replay.jsonl",
        [
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-mixed-1", "selected": raw_mixed_selected}},
            # Replay of the same receipt projected with bare non-atomic markers -> deduplicated once.
            {"scope_id": scope, "receipt_payload": {"receipt_id": "rcpt-mixed-1", "selected": bare_marker_selected}},
            {
                "scope_id": scope,
                "receipt": {"receipt_id": "rcpt-mixed-2", "selected": [_atomic_item(scope, "mem-core", 1, 50)]},
            },
        ],
    )
    report = analyze_windows(load_window(ok_path, label="window1"))
    payload = report_payload(report)
    md = render_markdown(report)

    assert payload["source_scope_count"] == 1
    assert payload["distinct_memory_count"] == 1
    assert payload["window1"]["total_rows"] == 3
    assert payload["window1"]["measured_requests"] == 2
    assert payload["window1"]["duplicate_receipt_rows"] == 1
    assert payload["window1"]["ignored_non_atomic_selections"] == 5
    assert payload["window1"]["total_atomic_selections"] == 2
    assert payload["window1"]["total_rendered_bytes"] == 200
    assert "- Ignored non-atomic-memory selections: 5" in md
    assert "- Included Atomic Memory rendered bytes: 200 B" in md

    combined = render_json(report) + md
    for secret in (
        ignored_scope,
        "SECRET_TOPIC_ID",
        "SECRET_EXP_ID",
        "SECRET_FILE.py",
        "SECRET_SHA256",
        "SECRET_PLUGIN",
        "SECRET_PLUGIN_DATA",
    ):
        assert secret not in combined

    # Conflicting replay on line 5 (different ignored count) must fail with exact line 5 and zero leakage.
    conflict_ignored_path = _write_jsonl(
        tmp_path / "conflict-line5-ignored.jsonl",
        [
            {"scope_id": scope, "receipt": {"receipt_id": "SECRET_REPLAY_L5", "selected": raw_mixed_selected}},
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-2", "selected": []}},
            {"scope_id": scope, "receipt": None},
            {
                "scope_id": scope,
                "receipt": {"receipt_id": "rcpt-4", "selected": [_atomic_item(scope, "mem-core", 1, 50)]},
            },
            {
                "scope_id": scope,
                "receipt": {
                    "receipt_id": "SECRET_REPLAY_L5",
                    "selected": bare_marker_selected[:-1],  # Missing one ignored marker -> conflict on line 5.
                },
            },
        ],
    )
    with pytest.raises(ReceiptReportError) as exc_info:
        load_window(conflict_ignored_path, label="window1")
    err_msg = str(exc_info.value)
    assert "window1 line 5" in err_msg
    assert "first seen on line 1" in err_msg
    assert "SECRET_REPLAY_L5" not in err_msg
    assert scope not in err_msg


def test_context_receipt_wrapper_and_multiple_carriers_rejected(tmp_path: Path) -> None:
    scope = "project:reuse-wrapper"
    item = _atomic_item(scope, "mem-reuse", 1, 160)
    path = _write_jsonl(
        tmp_path / "reuse.jsonl",
        [
            {
                "scope_id": scope,
                "context": {
                    "status": "ready",
                    "content": "SECRET_CONTEXT_CONTENT",
                    "receipt": {"receipt_id": "rcpt-reuse-1", "selected": [item]},
                },
                "reuse": {"binding": "SECRET_REUSE_BINDING"},
            },
            # Identical replay under top-level receipt deduplicates cleanly.
            {"scope_id": scope, "receipt": {"receipt_id": "rcpt-reuse-1", "selected": [item]}},
            # Missing receipt inside context counts as missing_receipt_rows.
            {"scope_id": scope, "context": {"status": "ready", "content": "SECRET"}, "reuse": {"binding": "SECRET"}},
            {"scope_id": scope, "context": {"receipt": None}},
        ],
    )

    report = analyze_windows(load_window(path, label="window1"))
    assert report.window1.total_rows == 4
    assert report.window1.measured_requests == 1
    assert report.window1.duplicate_receipt_rows == 1
    assert report.window1.missing_receipt_rows == 2
    assert report.window1.total_rendered_bytes == 160
    combined = render_json(report) + render_markdown(report)
    assert "SECRET_CONTEXT_CONTENT" not in combined
    assert "SECRET_REUSE_BINDING" not in combined

    ambiguous = _write_jsonl(
        tmp_path / "ambiguous.jsonl",
        [
            {"scope_id": scope, "receipt": {"receipt_id": "r1", "selected": []}},
            {
                "scope_id": scope,
                "receipt": {"receipt_id": "SECRET_AMB", "selected": []},
                "context": {"receipt": {"receipt_id": "SECRET_AMB", "selected": []}},
            },
        ],
    )
    with pytest.raises(ReceiptReportError) as exc_info:
        load_window(ambiguous, label="window1")
    assert "window1 line 2" in str(exc_info.value)
    assert "SECRET_AMB" not in str(exc_info.value)


def _extract_documented_jq_filters(markdown_path: Path) -> list[str]:
    text = markdown_path.read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL)
    filters: list[str] = []
    for block in blocks:
        match = re.search(r"jq -c(?: --arg scope_id \"\$SCOPE_ID\")? '(.+?)'", block, flags=re.DOTALL)
        if match:
            filters.append(match.group(1))
    return filters


def test_documented_jq_filters_retain_identical_selection_for_top_level_and_context_receipt(tmp_path: Path) -> None:
    doc_paths = [
        _REPO_ROOT / "evaluation" / "memory" / "receipt_selection_report" / "README.md",
        _REPO_ROOT / "docs" / "en" / "docs" / "workflows" / "prepare-context-text.md",
        _REPO_ROOT / "docs" / "zh" / "docs" / "workflows" / "prepare-context-text.md",
    ]
    extracted = [_extract_documented_jq_filters(path) for path in doc_paths]
    for filters in extracted:
        assert len(filters) == 2
    # EN doc, ZH doc, and suite README stay in exact lockstep on both jq filters.
    assert extracted[0] == extracted[1] == extracted[2]

    jq_bin = shutil.which("jq")
    if jq_bin is None:
        pytest.skip("jq binary is not installed in this environment")

    prepare_filter, diagnostics_filter = extracted[0]
    scope = "project:jq-check"
    receipt = {
        "receipt_id": "rcpt-jq-1",
        "query_digest": "sha256:SECRET_DIGEST",
        "selected": [
            {**_atomic_item(scope, "mem-jq-1", 2, 180, truncated=True), "extra_field": "SECRET_EXTRA"},
            {
                "kind": "topic-memory",
                "artifact_address": {
                    "scope_id": "org:SECRET_TOPIC_SCOPE",
                    "artifact": {"family": "topic-memory", "artifact_id": "SECRET_TOPIC", "revision": 1},
                },
                "rendered_bytes": 420,
                "truncated": False,
            },
            {
                "kind": "code",
                "code_evidence": {"path": "src/SECRET.py", "file_sha256": "SECRET_FILE_HASH"},
                "rendered_bytes": 310,
                "truncated": False,
            },
        ],
    }

    def run_jq(jq_filter: str, payload_obj: dict[str, Any], *, pass_scope: bool) -> dict[str, Any]:
        cmd = [jq_bin, "-c"]
        if pass_scope:
            cmd.extend(["--arg", "scope_id", scope])
        cmd.append(jq_filter)
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload_obj).encode("utf-8"),
            check=True,
            capture_output=True,
        )
        out_text = proc.stdout.decode("utf-8").strip()
        for secret in (
            "SECRET_CONTENT",
            "SECRET_BINDING",
            "SECRET_DIGEST",
            "SECRET_EXTRA",
            "SECRET_TOPIC_SCOPE",
            "SECRET_TOPIC",
            "src/SECRET.py",
            "SECRET_FILE_HASH",
            "SECRET_QUERY",
        ):
            assert secret not in out_text
        return json.loads(out_text)

    # Filter 1: top-level .receipt, nested .context.receipt, and bare receipt produce identical output.
    f1_top = run_jq(
        prepare_filter,
        {"status": "ready", "content": "SECRET_CONTENT", "receipt": receipt},
        pass_scope=True,
    )
    f1_ctx = run_jq(
        prepare_filter,
        {
            "context": {"status": "ready", "content": "SECRET_CONTENT", "receipt": receipt},
            "reuse": {"binding": "SECRET_BINDING"},
        },
        pass_scope=True,
    )
    f1_bare = run_jq(prepare_filter, receipt, pass_scope=True)
    f1_missing = run_jq(prepare_filter, {"status": "ready", "content": "SECRET_CONTENT"}, pass_scope=True)
    f1_missing_ctx = run_jq(
        prepare_filter,
        {"context": {"status": "ready", "content": "SECRET_CONTENT"}, "reuse": {"binding": "SECRET_BINDING"}},
        pass_scope=True,
    )
    assert f1_top == f1_ctx == f1_bare
    assert f1_missing == {"scope_id": scope, "receipt": None}
    assert f1_missing_ctx == {"scope_id": scope, "receipt": None}

    # Filter 2: diagnostics .receipt_payload, top-level .receipt, and nested .context.receipt produce identical output.
    f2_diag = run_jq(
        diagnostics_filter,
        {"scope_id": scope, "query_text": "SECRET_QUERY", "receipt_payload": receipt},
        pass_scope=False,
    )
    f2_top = run_jq(diagnostics_filter, {"scope_id": scope, "receipt": receipt}, pass_scope=False)
    f2_ctx = run_jq(
        diagnostics_filter,
        {"scope_id": scope, "context": {"receipt": receipt}, "reuse": {"binding": "SECRET_BINDING"}},
        pass_scope=False,
    )
    f2_missing = run_jq(diagnostics_filter, {"scope_id": scope, "receipt_payload": None}, pass_scope=False)
    assert f2_diag == f2_top == f2_ctx
    assert f2_missing == {"scope_id": scope, "receipt_payload": None}

    # Both filters retain the exact same normalized selection and bare markers, matching raw ingestion.
    assert f1_top["receipt"] == f2_diag["receipt_payload"]
    projected_w = _write_jsonl(tmp_path / "projected.jsonl", [f1_top, f2_ctx, f1_missing])
    raw_w = _write_jsonl(
        tmp_path / "raw.jsonl",
        [
            {"scope_id": scope, "receipt": receipt},
            {"scope_id": scope, "context": {"receipt": receipt}},
            {"scope_id": scope, "receipt": None},
        ],
    )
    projected_report = analyze_windows(load_window(projected_w, label="window1"))
    raw_report = analyze_windows(load_window(raw_w, label="window1"))
    assert render_json(projected_report) == render_json(raw_report)
    assert render_markdown(projected_report) == render_markdown(raw_report)
    assert projected_report.window1.measured_requests == 1
    assert projected_report.window1.duplicate_receipt_rows == 1
    assert projected_report.window1.missing_receipt_rows == 1
    assert projected_report.window1.ignored_non_atomic_selections == 2
    assert projected_report.window1.total_atomic_selections == 1
    assert projected_report.window1.total_rendered_bytes == 180
    assert projected_report.source_scope_count == 1
