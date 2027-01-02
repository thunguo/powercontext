# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Verify Dashboard context preview behavior, receipts, empty states, and security."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
from html import unescape
from pathlib import Path
from secrets import token_urlsafe
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime.config import (
    GenerationOperationBudgetConfig,
    InferenceConfig,
    RuntimeConfig,
)
from powercontext.server.dashboard import api as dashboard_api_module
from powercontext.server.dashboard import context_preview as context_preview_module
from powercontext.server.dashboard.api import DEFAULT_REQUEST_TIMEOUT_SECONDS, DashboardAPI
from powercontext.server.dashboard.context_preview import (
    DEFAULT_BUDGET_BYTES,
    FAMILY_SPECS,
    MAX_BUDGET_BYTES,
    MIN_BUDGET_BYTES,
    configured_prepare_timeout_seconds,
    effective_family_limits,
    fit_section_limits,
    parse_preview_request,
)
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

ORIGIN = {"Origin": "http://testserver"}
DASHBOARD_ROOT = Path(__file__).resolve().parents[1] / "src" / "powercontext" / "server" / "dashboard"


def _find_node() -> str | None:
    node = shutil.which("node")
    if node:
        return node
    for candidate in ("/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _make_receipt(
    *,
    content: str | None,
    requested_max_bytes: int = 4096,
    searches: list[dict[str, Any]] | None = None,
    selected: list[dict[str, Any]] | None = None,
    omitted: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    encoded = b"" if content is None else content.encode("utf-8")
    selected_items = selected or []
    return {
        "schema": "powercontext.prepared-context-receipt.v1",
        "receipt_id": "00000000-0000-4000-8000-000000000001",
        "policy_id": "powercontext.prepared-context-receipt.v1",
        "query_digest": "sha256:" + "a" * 64,
        "content_digest": None if content is None else "sha256:" + hashlib.sha256(encoded).hexdigest(),
        "requested_max_bytes": requested_max_bytes,
        "used_bytes": len(encoded),
        "truncated": any(item["truncated"] for item in selected_items),
        "non_deterministic": False,
        "retrieval": {
            "rounds": [{"round": 0, "outcome": "completed", "retained": True}],
            "searches": searches
            if searches is not None
            else [
                {
                    "round": 0,
                    "family": "atomic-memory",
                    "mode": "fts",
                    "outcome": "completed",
                    "fallback_reason": "none",
                    "count": 1,
                }
            ],
            "rerank_configs": [],
            "reranks": [],
        },
        "selected": selected_items,
        "omitted": omitted or [],
        "stages": [{"stage": "context.build", "duration_ms": 1.2, "count": 1}],
    }


@pytest.mark.parametrize("language", ["en", "zh"])
def test_opening_preview_page_renders_notice_and_never_calls_prepare(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    scope = create_scope(dashboard, "Preview page open")["scope_id"]
    original_send = DashboardAPI.send
    prepare_calls: list[dict[str, Any] | None] = []

    async def guard_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        if path == "/v1/context/prepare":
            prepare_calls.append(payload)
        return await original_send(self, method, path, payload, headers=headers, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", guard_send)

    response = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": language})
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert prepare_calls == []
    labels = CATALOGS[language]
    assert labels["context-preview"] in response.text
    assert labels["context_preview_notice_body"] in response.text
    assert "data-context-preview" in response.text
    assert 'src="/dashboard/static/context-preview.js"' in response.text
    form_match = re.search(r'<form[^>]*id="context-preview-form"[^>]*>', response.text)
    assert form_match is not None
    assert 'hx-boost="false"' in form_match[0]
    for error_id in ("preview-query-error", "preview-families-error", "preview-budget-error"):
        error_match = re.search(rf'<div[^>]*id="{error_id}"[^>]*>', response.text)
        assert error_match is not None
        assert "hidden" in error_match[0]
        assert "d-block" not in error_match[0]
    for family in ("memory", "experience", "profile", "topic-memory"):
        assert f'value="{family}"' in response.text


def test_labels_catalogs_stay_aligned_with_utf8_chinese() -> None:
    zh_raw = (DASHBOARD_ROOT / "labels.json").read_text(encoding="utf-8")
    en_raw = (DASHBOARD_ROOT / "labels.en.json").read_text(encoding="utf-8")
    assert "\\u" not in zh_raw
    zh_labels = json.loads(zh_raw)
    en_labels = json.loads(en_raw)
    assert set(zh_labels) == set(en_labels) == set(CATALOGS["zh"]) == set(CATALOGS["en"])
    assert zh_labels["context-preview"] == "上下文预览"


@pytest.mark.parametrize(
    ("payload_patch", "expected_field", "expected_code"),
    [
        ({"query": ""}, "query", "blank"),
        ({"query": "   \n\t  "}, "query", "blank"),
        ({"query": "x" * 8193}, "query", "too_long"),
        ({"families": []}, "families", "empty"),
        ({"families": ["atomic-memory"]}, "families", "invalid"),
        ({"families": "memory"}, "families", "invalid"),
        ({"max_bytes": MIN_BUDGET_BYTES - 1}, "max_bytes", "out_of_range"),
        ({"max_bytes": MAX_BUDGET_BYTES + 1}, "max_bytes", "out_of_range"),
        ({"max_bytes": -100}, "max_bytes", "out_of_range"),
        ({"max_bytes": "512.5"}, "max_bytes", "invalid"),
        ({"max_bytes": "abc"}, "max_bytes", "invalid"),
        ({"max_bytes": True}, "max_bytes", "invalid"),
        ({"max_bytes": ""}, "max_bytes", "invalid"),
    ],
)
def test_invalid_preview_inputs_return_inline_validation_without_calling_prepare(
    dashboard: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    payload_patch: dict[str, Any],
    expected_field: str,
    expected_code: str,
) -> None:
    scope = create_scope(dashboard, "Preview validation")["scope_id"]
    prepare_calls = 0
    original_send = DashboardAPI.send

    async def spy_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        nonlocal prepare_calls
        if path == "/v1/context/prepare":
            prepare_calls += 1
        return await original_send(self, method, path, payload, headers=headers, **kwargs)

    monkeypatch.setattr(DashboardAPI, "send", spy_send)

    body = {
        "scope_id": scope,
        "query": "How do we release this project?",
        "families": ["memory"],
        "max_bytes": DEFAULT_BUDGET_BYTES,
        **payload_patch,
    }
    response = dashboard.post("/dashboard/context-preview/run", json=body, headers=ORIGIN)
    assert response.status_code == 422, response.text
    assert response.headers["Cache-Control"] == "no-store"
    error = response.json()["error"]
    assert error["code"] == "invalid_request"
    assert error["fields"][expected_field] == expected_code
    assert prepare_calls == 0


def test_family_mapping_receipt_and_utf8_byte_count_are_exact(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Preview mapping")["scope_id"]
    captured_payloads: list[dict[str, Any]] = []
    exact_content = "# PowerContext historical context\n发布说明: 先运行测试, 再打标签。\n保留末尾空白  \n"
    exact_bytes = len(exact_content.encode("utf-8"))
    assert exact_bytes > len(exact_content)

    receipt = _make_receipt(
        content=exact_content,
        requested_max_bytes=4096,
        selected=[
            {
                "kind": "atomic-memory",
                "artifact_address": {
                    "scope_id": scope,
                    "artifact": {"family": "atomic-memory", "artifact_id": "mem_release_1", "revision": 3},
                },
                "rendered_bytes": exact_bytes,
                "truncated": True,
            },
            {
                "kind": "profile",
                "artifact_address": {
                    "scope_id": scope,
                    "artifact": {"family": "profile", "artifact_id": "profile", "revision": 2},
                },
                "rendered_bytes": 120,
                "truncated": False,
            },
        ],
        omitted=[
            {"family": "atomic-memory", "reason": "no_fitting_truncation", "count": 1},
            {"family": "topic-memory", "reason": "not_retrieved", "count": 1},
        ],
    )

    async def fake_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        assert method == "POST"
        assert path == "/v1/context/prepare"
        assert isinstance(payload, dict)
        captured_payloads.append(payload)
        return httpx.Response(
            200,
            json={
                "schema": "powercontext.prepared-context.v1",
                "status": "ready",
                "content": exact_content,
                "content_bytes": exact_bytes,
                "receipt": receipt,
            },
            headers={"X-PowerContext-Request-ID": "req-mapping-1"},
        )

    monkeypatch.setattr(DashboardAPI, "send", fake_send)

    # Deliberately pass families out of order to verify fixed section ordering.
    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={
            "scope_id": scope,
            "query": "How do we release this project?",
            "families": ["topic-memory", "profile", "experience", "memory"],
            "max_bytes": 4096,
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    assert len(captured_payloads) == 1
    sent = captured_payloads[0]
    assert sent["scope_id"] == scope
    assert sent["query"] == "How do we release this project?"
    assert sent["max_bytes"] == 4096
    assert sent["include_receipt"] is True
    assert sent["assembly"]["format"] == "markdown"
    assert [section["family"] for section in sent["assembly"]["sections"]] == [
        "memory",
        "experience",
        "profile",
        "topic-memory",
    ]

    data = response.json()
    assert data["status"] == "ready"
    assert data["content"] == exact_content
    assert data["content_bytes"] == exact_bytes
    assert data["budget_bytes"] == 4096
    assert data["receipt_state"] == "available"
    assert data["request_id"] == "req-mapping-1"
    assert len(data["receipt"]["selected"]) == 2
    first = data["receipt"]["selected"][0]
    assert first["kind"] == "atomic-memory"
    assert first["scope_id"] == scope
    assert first["artifact_id"] == "mem_release_1"
    assert first["revision"] == 3
    assert first["truncated"] is True
    assert "artifact=mem_release_1&revision=3" in first["url"]
    assert data["receipt"]["omitted"] == [
        {"family": "atomic-memory", "reason": "no_fitting_truncation", "count": 1},
        {"family": "topic-memory", "reason": "not_retrieved", "count": 1},
    ]


@pytest.mark.parametrize("receipt_mode", ["missing", "invalid"])
def test_response_without_valid_receipt_still_returns_exact_text_without_omission_assumptions(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch, receipt_mode: str
) -> None:
    scope = create_scope(dashboard, "Preview no receipt")["scope_id"]
    exact_content = "Exact returned text without receipt.\nLine 2."
    exact_bytes = len(exact_content.encode("utf-8"))

    async def fake_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        body: dict[str, Any] = {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready",
            "content": exact_content,
            "content_bytes": exact_bytes,
        }
        if receipt_mode == "invalid":
            body["receipt"] = {"schema": "broken-receipt"}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(DashboardAPI, "send", fake_send)

    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={
            "scope_id": scope,
            "query": "How do we release this project?",
            "families": ["memory"],
            "max_bytes": 4096,
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["content"] == exact_content
    assert data["content_bytes"] == exact_bytes
    assert data["receipt_state"] == receipt_mode
    assert data["receipt"] is None


@pytest.mark.parametrize(
    ("status_code", "error_code"),
    [
        (403, "forbidden"),
        (503, "service_unavailable"),
        (500, "internal_error"),
    ],
)
def test_access_denied_and_service_failures_are_distinct_from_empty_responses(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch, status_code: int, error_code: str
) -> None:
    scope = create_scope(dashboard, "Preview error distinction")["scope_id"]

    async def fake_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        return httpx.Response(
            status_code,
            json={"error": {"code": error_code, "message": "failed"}},
            headers={"X-PowerContext-Request-ID": f"req-{status_code}"},
        )

    monkeypatch.setattr(DashboardAPI, "send", fake_send)

    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={
            "scope_id": scope,
            "query": "How do we release this project?",
            "families": ["memory"],
            "max_bytes": 4096,
        },
        headers=ORIGIN,
    )
    assert response.status_code == status_code
    payload = response.json()
    assert "status" not in payload
    assert payload["error"]["code"] == error_code
    assert payload["error"]["request_id"] == f"req-{status_code}"


def test_transport_timeout_returns_service_error(dashboard: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    scope = create_scope(dashboard, "Preview timeout")["scope_id"]

    async def timeout_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        raise ReadError(503, "service_unavailable", "req-timeout")

    monkeypatch.setattr(DashboardAPI, "send", timeout_send)

    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={
            "scope_id": scope,
            "query": "How do we release this project?",
            "families": ["memory"],
            "max_bytes": 4096,
        },
        headers=ORIGIN,
    )
    assert response.status_code == 503
    assert response.json()["error"] == {"code": "service_unavailable", "request_id": "req-timeout"}


@pytest.mark.parametrize(
    ("scenario", "expected_kind", "expected_reasons"),
    [
        ("no_fitting_truncation", "budget_omission", ["no_fitting_truncation"]),
        ("below_min_bytes", "budget_omission", ["below_min_bytes"]),
        ("confirmed_no_matches", "no_matches", ["not_retrieved"]),
        ("failed_search", "unknown", []),
        ("rerank_filtered", "unknown", []),
        ("missing_receipt", "unknown", []),
    ],
)
def test_empty_response_causes_are_classified_only_from_supported_evidence(
    dashboard: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_kind: str,
    expected_reasons: list[str],
) -> None:
    scope = create_scope(dashboard, f"Preview empty {scenario}")["scope_id"]

    receipt: dict[str, Any] | None
    if scenario == "no_fitting_truncation":
        receipt = _make_receipt(
            content=None,
            requested_max_bytes=512,
            omitted=[{"family": "atomic-memory", "reason": "no_fitting_truncation", "count": 2}],
        )
    elif scenario == "below_min_bytes":
        receipt = _make_receipt(
            content=None,
            requested_max_bytes=512,
            omitted=[{"family": "atomic-memory", "reason": "below_min_bytes", "count": 1}],
        )
    elif scenario == "confirmed_no_matches":
        receipt = _make_receipt(
            content=None,
            requested_max_bytes=4096,
            omitted=[{"family": "atomic-memory", "reason": "not_retrieved", "count": 1}],
        )
    elif scenario == "failed_search":
        receipt = _make_receipt(
            content=None,
            requested_max_bytes=4096,
            searches=[
                {
                    "round": 0,
                    "family": "atomic-memory",
                    "mode": "fts",
                    "outcome": "failed",
                    "fallback_reason": "none",
                    "count": 1,
                }
            ],
            omitted=[{"family": "atomic-memory", "reason": "not_retrieved", "count": 1}],
        )
    elif scenario == "rerank_filtered":
        receipt = _make_receipt(
            content=None,
            requested_max_bytes=4096,
            omitted=[{"family": "atomic-memory", "reason": "rerank_not_selected", "count": 2}],
        )
    else:
        receipt = None

    async def fake_send(self, method: str, path: str, payload=None, headers=None, **kwargs):
        body: dict[str, Any] = {
            "schema": "powercontext.prepared-context.v1",
            "status": "empty",
            "content": None,
            "content_bytes": 0,
        }
        if receipt is not None:
            body["receipt"] = receipt
        return httpx.Response(200, json=body)

    monkeypatch.setattr(DashboardAPI, "send", fake_send)

    response = dashboard.post(
        "/dashboard/context-preview/run",
        json={
            "scope_id": scope,
            "query": "How do we release this project?",
            "families": ["memory"],
            "max_bytes": 512 if scenario in {"no_fitting_truncation", "below_min_bytes"} else 4096,
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "empty"
    assert data["content"] is None
    assert data["content_bytes"] == 0
    assert data["empty_reason"] == {"kind": expected_kind, "reasons": expected_reasons}


def test_real_signed_in_session_compares_4096_and_512_budgets_and_enforces_csrf(tmp_path: Path) -> None:
    """Exercise the complete access-controlled Dashboard sign-in + real /v1/context/prepare flow."""
    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/preview-auth.db"),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(enabled=True, token=SecretStr(token)),
            mcp=McpConfig(enabled=False),
        ),
    )
    with TestClient(app) as client:
        # Seed a Scope and two memories of different lengths via the authenticated API.
        auth_headers = {"Authorization": f"Bearer {token}"}
        scope = client.post(
            "/v1/scopes",
            json={
                "title": "Release preview",
                "summary": "Release runbook",
                "idempotency_key": "release-preview-test",
            },
            headers=auth_headers,
        ).json()["scope_id"]

        short_memory = "Release project checklist: run make check and tag vX.Y.Z before publishing."
        long_memory = (
            "Release project detailed runbook: "
            + "Verify changelog entries, freeze schema migrations, run release acceptance checks, "
            + "validate wheels and checksums, coordinate release announcement, and monitor post-release alerts. " * 8
        )
        for text in (short_memory, long_memory):
            saved = client.post(
                "/v1/memory/remember",
                json={"scope_id": scope, "kind": "fact", "text": text},
                headers=auth_headers,
            )
            assert saved.status_code == 200, saved.text

        # Without a Dashboard session, opening the preview page redirects/challenges with 401 and preserves next_url.
        target = f"/dashboard/context-preview?scope={scope}&lang=en"
        unauthenticated = client.get(target)
        assert unauthenticated.status_code == 401
        next_match = re.search(r'name="next" value="([^"]+)"', unauthenticated.text)
        assert next_match is not None
        assert unescape(next_match[1]) == target
        # Direct preview submission without session is also rejected.
        assert (
            client.post(
                "/dashboard/context-preview/run",
                json={
                    "scope_id": scope,
                    "query": "How do we release this project?",
                    "families": ["memory"],
                    "max_bytes": 4096,
                },
                headers=ORIGIN,
            ).status_code
            == 401
        )

        # Sign in through the Dashboard session alone (no Authorization header from here on).
        signed_in = client.post(
            "/dashboard/session",
            data={"token": token, "next": unescape(next_match[1])},
            headers=ORIGIN,
        )
        assert signed_in.status_code == 200
        assert signed_in.url.path == "/dashboard/context-preview"
        assert f'data-scope="{scope}"' in signed_in.text
        assert token not in signed_in.text

        # CSRF checks: cross-origin and missing-origin POSTs must be rejected with 403.
        for bad_headers in ({"Origin": "https://evil.example"}, {}):
            csrf = client.post(
                "/dashboard/context-preview/run",
                json={
                    "scope_id": scope,
                    "query": "How do we release this project?",
                    "families": ["memory"],
                    "max_bytes": 4096,
                },
                headers=bad_headers,
            )
            assert csrf.status_code == 403
            assert csrf.json()["error"]["code"] == "cross_origin_request"

        # Compare 4,096-byte budget vs 512-byte budget using ONLY the Dashboard session cookie.
        question = "How do we release this project?"
        large = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": question,
                "families": ["memory"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert large.status_code == 200, large.text
        large_data = large.json()
        assert large_data["status"] == "ready"
        assert isinstance(large_data["content"], str)
        assert large_data["content_bytes"] == len(large_data["content"].encode("utf-8"))
        assert 0 < large_data["content_bytes"] <= 4096
        assert large_data["budget_bytes"] == 4096
        assert large_data["receipt_state"] == "available"
        assert len(large_data["receipt"]["selected"]) == 2
        assert {item["kind"] for item in large_data["receipt"]["selected"]} == {"atomic-memory"}
        assert "Release project checklist" in large_data["content"]
        assert "Release project detailed runbook" in large_data["content"]
        assert token not in large.text

        # Compare direct POST /v1/context/prepare (both with receipt and receipt-free)
        # against the Dashboard preview to verify exact text and byte-count parity.
        direct_with_receipt = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": scope,
                "query": question,
                "max_bytes": 4096,
                "include_receipt": True,
                "assembly": {"format": "markdown", "sections": [{"family": "memory", "limit": 3}]},
            },
            headers=auth_headers,
        )
        direct_no_receipt = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": scope,
                "query": question,
                "max_bytes": 4096,
                "include_receipt": False,
                "assembly": {"format": "markdown", "sections": [{"family": "memory", "limit": 3}]},
            },
            headers=auth_headers,
        )
        assert direct_with_receipt.status_code == 200, direct_with_receipt.text
        assert direct_no_receipt.status_code == 200, direct_no_receipt.text
        assert large_data["content"] == direct_with_receipt.json()["content"] == direct_no_receipt.json()["content"]
        assert (
            large_data["content_bytes"]
            == direct_with_receipt.json()["content_bytes"]
            == direct_no_receipt.json()["content_bytes"]
        )

        # Intermediate tight budget (960 B) shows partial/truncated selection while matching direct prepare.
        tight = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": question,
                "families": ["memory"],
                "max_bytes": 960,
            },
            headers=ORIGIN,
        )
        assert tight.status_code == 200, tight.text
        tight_data = tight.json()
        direct_tight = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": scope,
                "query": question,
                "max_bytes": 960,
                "include_receipt": False,
                "assembly": {"format": "markdown", "sections": [{"family": "memory", "limit": 3}]},
            },
            headers=auth_headers,
        )
        assert direct_tight.status_code == 200, direct_tight.text
        assert tight_data["status"] == "ready"
        assert tight_data["content"] == direct_tight.json()["content"]
        assert tight_data["content_bytes"] == direct_tight.json()["content_bytes"] <= 960
        assert tight_data["content_bytes"] < large_data["content_bytes"]
        assert (
            len(tight_data["receipt"]["selected"]) < len(large_data["receipt"]["selected"])
            or any(item["truncated"] for item in tight_data["receipt"]["selected"])
            or any(
                group["reason"] in {"no_fitting_truncation", "below_min_bytes"}
                for group in tight_data["receipt"]["omitted"]
            )
        )

        # Minimum valid budget (512 B) fits zero assembled items and reports explicit budget omission,
        # matching direct POST /v1/context/prepare.
        small = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": question,
                "families": ["memory"],
                "max_bytes": 512,
            },
            headers=ORIGIN,
        )
        assert small.status_code == 200, small.text
        small_data = small.json()
        direct_512 = client.post(
            "/v1/context/prepare",
            json={
                "scope_id": scope,
                "query": question,
                "max_bytes": 512,
                "include_receipt": True,
                "assembly": {"format": "markdown", "sections": [{"family": "memory", "limit": 3}]},
            },
            headers=auth_headers,
        )
        assert direct_512.status_code == 200, direct_512.text
        direct_512_data = direct_512.json()
        assert small_data["budget_bytes"] == 512
        assert small_data["status"] == direct_512_data["status"] == "empty"
        assert small_data["content"] is None
        assert small_data["content_bytes"] == direct_512_data["content_bytes"] == 0
        assert small_data["receipt_state"] == "available"
        assert small_data["receipt"]["selected"] == []
        assert small_data["empty_reason"]["kind"] == "budget_omission"
        assert any(
            reason in {"no_fitting_truncation", "below_min_bytes"} for reason in small_data["empty_reason"]["reasons"]
        )
        assert any(
            group["reason"] in {"no_fitting_truncation", "below_min_bytes"}
            for group in small_data["receipt"]["omitted"]
        )

        # Also verify real no-matches empty classification on an unmatched question.
        unmatched = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": "zxqvbnm_nonexistent_token_9999",
                "families": ["memory"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert unmatched.status_code == 200, unmatched.text
        unmatched_data = unmatched.json()
        assert unmatched_data["status"] == "empty"
        assert unmatched_data["receipt_state"] == "available"
        assert unmatched_data["empty_reason"] == {"kind": "no_matches", "reasons": ["not_retrieved"]}


def test_parse_preview_request_uses_fixed_section_order() -> None:
    payload, requested, errors = parse_preview_request({
        "scope_id": "scope-1",
        "query": "How do we release?",
        "families": ["topic-memory", "memory"],
        "max_bytes": "1024",
    })
    assert errors == {}
    assert requested == ("memory", "topic-memory")
    assert payload == {
        "scope_id": "scope-1",
        "query": "How do we release?",
        "max_bytes": 1024,
        "include_receipt": True,
        "assembly": {
            "format": "markdown",
            "sections": [
                {"family": "memory", "limit": 3},
                {"family": "topic-memory", "limit": 2},
            ],
        },
    }


@pytest.mark.parametrize(
    ("families", "max_entries", "expected"),
    [
        (("memory", "experience"), 8, [{"family": "memory", "limit": 3}, {"family": "experience", "limit": 2}]),
        (("memory", "experience"), 16, [{"family": "memory", "limit": 3}, {"family": "experience", "limit": 2}]),
        (("memory", "experience"), 4, [{"family": "memory", "limit": 2}, {"family": "experience", "limit": 2}]),
        (("memory", "experience"), 3, [{"family": "memory", "limit": 2}, {"family": "experience", "limit": 1}]),
        (("memory", "experience"), 2, [{"family": "memory", "limit": 1}, {"family": "experience", "limit": 1}]),
        (("memory",), 2, [{"family": "memory", "limit": 2}]),
        (("memory",), 1, [{"family": "memory", "limit": 1}]),
        (
            ("memory", "experience", "profile", "topic-memory"),
            4,
            [
                {"family": "memory", "limit": 1},
                {"family": "experience", "limit": 1},
                {"family": "profile", "limit": 1},
                {"family": "topic-memory", "limit": 1},
            ],
        ),
        (
            ("memory", "experience", "profile", "topic-memory"),
            6,
            [
                {"family": "memory", "limit": 2},
                {"family": "experience", "limit": 2},
                {"family": "profile", "limit": 1},
                {"family": "topic-memory", "limit": 1},
            ],
        ),
        (("memory", "experience"), 1, None),
        (("memory", "experience", "profile"), 2, None),
        (("memory", "experience", "profile", "topic-memory"), 3, None),
    ],
)
def test_fit_section_limits_respects_configured_max_entries(
    families: tuple[str, ...], max_entries: int, expected: list[dict[str, Any]] | None
) -> None:
    fitted = fit_section_limits(families, max_entries=max_entries)
    assert fitted == expected
    if fitted is not None:
        assert sum(item["limit"] for item in fitted) <= max_entries
        assert all(item["limit"] >= 1 for item in fitted)


def test_configured_context_assembly_max_entries_4_and_2_succeed_without_422(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify preview adapts section limits to context_assembly_max_entries=4, 2, and 1."""
    # Case 1: max_entries=4 with default Memory + Experience preview at 4,096 bytes.
    app_4 = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/preview-cap4.db"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
            runtime=RuntimeConfig(context_assembly_max_entries=4),
        ),
    )
    with TestClient(app_4) as client:
        scope = create_scope(client, "Cap 4 preview")["scope_id"]
        for text in (
            "Release checklist step one: run make check before tagging.",
            "Release checklist step two: publish wheel and verify checksums.",
        ):
            saved = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
            assert saved.status_code == 200, saved.text

        page = client.get("/dashboard/context-preview", params={"scope": scope, "lang": "en"})
        assert page.status_code == 200
        assert '"maxEntries": 4' in page.text
        assert "limits combined assembly sections to 4 entries" in page.text
        assert 'data-family-limit="memory">≤ 2<' in page.text
        assert 'data-family-limit="experience">≤ 2<' in page.text

        res = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": "How do we release this project?",
                "families": ["memory", "experience"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["status"] == "ready"
        assert len(data["receipt"]["selected"]) == 2
        assert "Release checklist step one" in data["content"]
        assert "Release checklist step two" in data["content"]

    # Case 2: max_entries=2 with Memory alone (succeeds with both memories) and 3 families (rejected before prepare).
    app_2 = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/preview-cap2.db"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
            runtime=RuntimeConfig(context_assembly_max_entries=2),
        ),
    )
    with TestClient(app_2) as client:
        scope = create_scope(client, "Cap 2 preview")["scope_id"]
        for text in (
            "Release checklist alpha: freeze migrations.",
            "Release checklist beta: run release acceptance.",
        ):
            saved = client.post("/v1/memory/remember", json={"scope_id": scope, "kind": "fact", "text": text})
            assert saved.status_code == 200, saved.text

        page = client.get("/dashboard/context-preview", params={"scope": scope, "lang": "en"})
        assert page.status_code == 200
        assert '"maxEntries": 2' in page.text
        # Default selection checks both memory and experience, so SSR shows fitted limits (1 + 1 = 2).
        assert 'data-family-limit="memory">≤ 1<' in page.text
        assert 'data-family-limit="experience">≤ 1<' in page.text
        assert effective_family_limits(("memory",), max_entries=2)["memory"] == 2

        res_mem = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": "How do we release this project?",
                "families": ["memory"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert res_mem.status_code == 200, res_mem.text
        mem_data = res_mem.json()
        assert mem_data["status"] == "ready"
        assert len(mem_data["receipt"]["selected"]) == 2
        assert "Release checklist alpha" in mem_data["content"]
        assert "Release checklist beta" in mem_data["content"]

        prepare_calls = 0
        original_send = DashboardAPI.send

        async def spy_send(self, method: str, path: str, payload=None, headers=None):
            nonlocal prepare_calls
            if path == "/v1/context/prepare":
                prepare_calls += 1
            return await original_send(self, method, path, payload, headers=headers)

        monkeypatch.setattr(DashboardAPI, "send", spy_send)
        too_many = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": "How do we release this project?",
                "families": ["memory", "experience", "profile"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert too_many.status_code == 422
        assert too_many.json()["error"] == {"code": "invalid_request", "fields": {"families": "too_many"}}
        assert prepare_calls == 0

    # Case 3: max_entries=1 pre-checks only Memory so the default selection is immediately valid.
    app_1 = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/preview-cap1.db"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
            runtime=RuntimeConfig(context_assembly_max_entries=1),
        ),
    )
    with TestClient(app_1) as client:
        scope = create_scope(client, "Cap 1 preview")["scope_id"]
        page = client.get("/dashboard/context-preview", params={"scope": scope, "lang": "en"})
        assert page.status_code == 200
        assert '"maxEntries": 1' in page.text
        assert '"defaultFamilies": ["memory"]' in page.text
        mem_box = re.search(r'<input[^>]*id="preview-family-memory"[^>]*>', page.text)
        exp_box = re.search(r'<input[^>]*id="preview-family-experience"[^>]*>', page.text)
        assert mem_box is not None and "checked" in mem_box[0]
        assert exp_box is not None and "checked" not in exp_box[0]


def test_shipped_css_shows_explicit_d_block_invalid_feedback_and_hides_when_hidden() -> None:
    css = (DASHBOARD_ROOT / "static" / "vendor" / "tabler.min.css").read_text(encoding="utf-8")
    hidden_pos = css.find("[hidden]{display:none!important}")
    feedback_pos = css.find(".invalid-feedback{display:none;")
    d_block_pos = css.find(".d-block{display:block!important}")
    assert hidden_pos != -1 and feedback_pos != -1 and d_block_pos != -1
    # Because .d-block appears after [hidden] at equal specificity, error elements must
    # NOT carry d-block when hidden, and MUST toggle d-block on when showing an error.
    assert d_block_pos > hidden_pos
    assert d_block_pos > feedback_pos


def test_client_script_syntax_and_state_machine_behavior() -> None:
    node = _find_node()
    if node is None:
        pytest.skip("node is not available")
    script_path = DASHBOARD_ROOT / "static" / "context-preview.js"
    syntax = subprocess.run([node, "--check", str(script_path)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    harness = r"""
const fs = require('fs');
const assert = require('assert');

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach(n => this.set.add(n)); }
  remove(...names) { names.forEach(n => this.set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) this.set.add(name); else this.set.delete(name);
    return Boolean(force);
  }
  contains(name) { return this.set.has(name); }
}

class FakeElement {
  constructor(tag = 'div', attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.dataset = {};
    this.children = [];
    this.listeners = new Map();
    this.classList = new FakeClassList();
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.textContent = '';
    this.isConnected = true;
    this.style = {};
    this.id = attrs.id || '';
    this.name = attrs.name || '';
    this.className = '';
    this.href = '';
    this.colSpan = 1;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatch(type, event = {}) {
    const list = this.listeners.get(type) || [];
    for (const fn of list) fn(event);
  }
  contains(other) { return this === other || this.children.some(c => c.contains && c.contains(other)); }
  remove() {}
  select() {}
}

const docListeners = new Map();
const config = {
  scope: 'scope-a',
  minBudget: 512,
  maxBudget: 32768,
  defaultBudget: 8000,
  defaultFamilies: ['memory', 'experience'],
  familySpecs: [
    { family: 'memory', limit: 3 },
    { family: 'experience', limit: 2 },
    { family: 'profile', limit: 1 },
    { family: 'topic-memory', limit: 2 },
  ],
  maxQueryChars: 8192,
  maxEntries: 2,
  labels: {
    submit: 'Preview context',
    running: 'Preparing context...',
    ready: 'Context prepared',
    empty: 'No context selected',
    unknownValue: '—',
    requestId: 'Request ID',
    receiptAvailable: 'Available',
    receiptMissing: 'Not returned',
    receiptInvalid: 'Invalid',
    noReceiptNotice: 'No receipt returned.',
    invalidReceiptNotice: 'Invalid receipt.',
    copied: 'Copied exact text',
    copyFailed: 'Copy failed',
    truncated: 'Truncated',
    full: 'Complete',
    noSelected: 'No references selected.',
    noOmissions: 'No omitted candidates.',
    emptyBudget: 'Budget omission: {reasons}.',
    emptyNoMatches: 'No matches found.',
    emptyUnknown: 'No context was returned.',
    validationQueryBlank: 'Blank query',
    validationQueryTooLong: 'Too long',
    validationFamiliesEmpty: 'Select family',
    validationFamiliesLimit: 'At most {count} families allowed.',
    validationFamiliesLimitOne: 'At most 1 family allowed.',
    validationBudgetRange: 'Out of range',
    validationBudgetInvalid: 'Invalid integer',
    errorUnauthorizedTitle: 'Sign-in required',
    errorUnauthorizedBody: 'Please sign in.',
    errorForbiddenTitle: 'Access denied',
    errorForbiddenBody: 'Denied.',
    errorNotFoundTitle: 'Not found',
    errorNotFoundBody: 'Missing.',
    errorInvalidTitle: 'Invalid',
    errorInvalidBody: 'Bad params.',
    errorServiceTitle: 'Service failure',
    errorServiceBody: 'Failed.',
    families: { memory: 'Atomic Memory', 'atomic-memory': 'Atomic Memory', experience: 'Experience', profile: 'Profile', 'topic-memory': 'Topic Memory' },
    omissions: { no_fitting_truncation: 'No fitting truncation', not_retrieved: 'Not retrieved' },
  },
};

const root = new FakeElement('section');
root.dataset.scope = 'scope-a';
root.dataset.runUrl = '/dashboard/context-preview/run?lang=en';

const configEl = new FakeElement('script');
configEl.textContent = JSON.stringify(config);
const form = new FakeElement('form');
const queryInput = new FakeElement('textarea', { id: 'preview-query' });
const budgetInput = new FakeElement('input', { id: 'preview-budget' });
budgetInput.value = '8000';
const familiesFieldset = new FakeElement('fieldset', { id: 'preview-families' });
const famMemory = new FakeElement('input', { name: 'families' }); famMemory.value = 'memory'; famMemory.checked = true;
const famExp = new FakeElement('input', { name: 'families' }); famExp.value = 'experience'; famExp.checked = true;
const famProfile = new FakeElement('input', { name: 'families' }); famProfile.value = 'profile'; famProfile.checked = false;
const famTopic = new FakeElement('input', { name: 'families' }); famTopic.value = 'topic-memory'; famTopic.checked = false;
const limMemory = new FakeElement('span');
const limExp = new FakeElement('span');
const limProfile = new FakeElement('span');
const limTopic = new FakeElement('span');
const preset512 = new FakeElement('button'); preset512.dataset.budgetPreset = '512';
const submitBtn = new FakeElement('button');
const spinner = new FakeElement('span'); spinner.hidden = true;
const submitLabel = new FakeElement('span');
const statusText = new FakeElement('span');
const errQuery = new FakeElement('div'); errQuery.hidden = true;
const errFamilies = new FakeElement('div'); errFamilies.hidden = true;
const errBudget = new FakeElement('div'); errBudget.hidden = true;
const results = new FakeElement('section'); results.hidden = true;
const staleBanner = new FakeElement('div'); staleBanner.hidden = true;
const errorBox = new FakeElement('div'); errorBox.hidden = true;
const errorTitle = new FakeElement('h2');
const errorBody = new FakeElement('p');
const errorAction = new FakeElement('div'); errorAction.hidden = true;
const errorRequestId = new FakeElement('p'); errorRequestId.hidden = true;
const summaryCard = new FakeElement('section'); summaryCard.hidden = true;
const resultStatusEl = new FakeElement('dd');
const bytesSummaryEl = new FakeElement('dd');
const selectedCountEl = new FakeElement('dd');
const receiptStatusEl = new FakeElement('dd');
const emptyExplanation = new FakeElement('div'); emptyExplanation.hidden = true;
const textCard = new FakeElement('section'); textCard.hidden = true;
const contentPre = new FakeElement('pre');
const copyBtn = new FakeElement('button');
const copyStatus = new FakeElement('span');
const receiptNotice = new FakeElement('div'); receiptNotice.hidden = true;
const selectedCard = new FakeElement('section'); selectedCard.hidden = true;
const selectedBody = new FakeElement('tbody');
const omittedCard = new FakeElement('section'); omittedCard.hidden = true;
const omittedBody = new FakeElement('tbody');
const boundaryEl = new FakeElement('p'); boundaryEl.hidden = true;

const selectors = {
  '[data-preview-config]': configEl,
  '[data-preview-form]': form,
  '#preview-query': queryInput,
  '#preview-budget': budgetInput,
  '#preview-families': familiesFieldset,
  '[data-preview-submit]': submitBtn,
  '[data-preview-spinner]': spinner,
  '[data-preview-submit-label]': submitLabel,
  '[data-preview-status-text]': statusText,
  '[data-error-for="query"]': errQuery,
  '[data-error-for="families"]': errFamilies,
  '[data-error-for="max_bytes"]': errBudget,
  '[data-family-limit="memory"]': limMemory,
  '[data-family-limit="experience"]': limExp,
  '[data-family-limit="profile"]': limProfile,
  '[data-family-limit="topic-memory"]': limTopic,
  '[data-preview-results]': results,
  '[data-preview-stale]': staleBanner,
  '[data-preview-error]': errorBox,
  '[data-preview-error-title]': errorTitle,
  '[data-preview-error-body]': errorBody,
  '[data-preview-error-action]': errorAction,
  '[data-preview-error-request-id]': errorRequestId,
  '[data-preview-summary]': summaryCard,
  '[data-preview-result-status]': resultStatusEl,
  '[data-preview-bytes-summary]': bytesSummaryEl,
  '[data-preview-selected-count]': selectedCountEl,
  '[data-preview-receipt-status]': receiptStatusEl,
  '[data-preview-empty-explanation]': emptyExplanation,
  '[data-preview-text-card]': textCard,
  '[data-preview-content]': contentPre,
  '[data-preview-copy]': copyBtn,
  '[data-preview-copy-status]': copyStatus,
  '[data-preview-receipt-notice]': receiptNotice,
  '[data-preview-selected-card]': selectedCard,
  '[data-preview-selected-body]': selectedBody,
  '[data-preview-omitted-card]': omittedCard,
  '[data-preview-omitted-body]': omittedBody,
  '[data-preview-boundary]': boundaryEl,
};
root.querySelector = sel => selectors[sel] || null;
root.querySelectorAll = sel => {
  if (sel === 'input[name="families"]') return [famMemory, famExp, famProfile, famTopic];
  if (sel === '[data-budget-preset]') return [preset512];
  return [];
};

const workspace = new FakeElement('div');
workspace.appendChild(root);

global.document = {
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
  querySelectorAll(sel) { return sel === '[data-context-preview]' ? [root] : []; },
  createElement(tag) { return new FakeElement(tag); },
  body: new FakeElement('body'),
};
global.location = { href: 'http://testserver/dashboard/context-preview?scope=scope-a', pathname: '/dashboard/context-preview' };

let copiedText = null;
Object.defineProperty(global, 'navigator', {
  value: { clipboard: { writeText: async text => { copiedText = text; } } },
  configurable: true,
});

const fetchCalls = [];
global.fetch = (url, opts) => {
  let resolveFn, rejectFn;
  const promise = new Promise((resolve, reject) => { resolveFn = resolve; rejectFn = reject; });
  fetchCalls.push({ url, opts, body: JSON.parse(opts.body), resolve: resolveFn, reject: rejectFn });
  return promise;
};

eval(fs.readFileSync(process.argv[1], 'utf8'));
for (const fn of (docListeners.get('DOMContentLoaded') || [])) fn();

(async () => {
  // 0. Shared per-family limit parity with server fit_section_limits across caps.
  const api = globalThis.__powercontextContextPreview;
  const specs = config.familySpecs;
  const serverCases = JSON.parse(process.argv[2]);
  for (const [families, maxEntries, expected] of serverCases) {
    assert.deepStrictEqual(api.fitSectionLimits(families, specs, maxEntries), expected);
  }
  // Initial mount with maxEntries=2 and [memory, experience] shows fitted limits 1 & 1.
  assert.strictEqual(limMemory.textContent, '≤ 1');
  assert.strictEqual(limExp.textContent, '≤ 1');

  // 1. Mount & edits send zero requests.
  assert.strictEqual(fetchCalls.length, 0);
  queryInput.value = '   ';
  queryInput.dispatch('input');
  preset512.dispatch('click');
  assert.strictEqual(budgetInput.value, '512');
  assert.strictEqual(fetchCalls.length, 0);

  // 2. Inline validation blocks blank query, empty families, and out-of-range budget,
  // toggling both hidden and d-block so Tabler CSS displays the messages even inside nested rows.
  famMemory.checked = false; famExp.checked = false;
  budgetInput.value = '511';
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 0);
  assert.strictEqual(errQuery.textContent, 'Blank query');
  assert.strictEqual(errQuery.hidden, false);
  assert.strictEqual(errQuery.classList.contains('d-block'), true);
  assert.strictEqual(errFamilies.textContent, 'Select family');
  assert.strictEqual(errFamilies.hidden, false);
  assert.strictEqual(errFamilies.classList.contains('d-block'), true);
  assert.strictEqual(errBudget.textContent, 'Out of range');
  assert.strictEqual(errBudget.hidden, false);
  assert.strictEqual(errBudget.classList.contains('d-block'), true);
  assert.strictEqual(budgetInput.classList.contains('is-invalid'), true);
  assert.strictEqual(budgetInput.getAttribute('aria-invalid'), 'true');

  // Editing budget clears error visibility and d-block.
  budgetInput.value = '4096';
  budgetInput.dispatch('input');
  assert.strictEqual(errBudget.hidden, true);
  assert.strictEqual(errBudget.classList.contains('d-block'), false);
  assert.strictEqual(budgetInput.classList.contains('is-invalid'), false);
  assert.strictEqual(budgetInput.getAttribute('aria-invalid'), 'false');

  // 2b. Selecting more families than maxEntries (2) explains the constraint BEFORE submission.
  queryInput.value = 'How do we release?';
  famMemory.checked = true; famExp.checked = true; famProfile.checked = true;
  famProfile.dispatch('change');
  assert.strictEqual(errFamilies.hidden, false);
  assert.strictEqual(errFamilies.classList.contains('d-block'), true);
  assert.strictEqual(errFamilies.textContent, 'At most 2 families allowed.');
  assert.strictEqual(familiesFieldset.getAttribute('aria-invalid'), 'true');
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 0);

  // Unchecking back within maxEntries clears the constraint immediately,
  // and selecting only memory updates its effective limit from ≤ 1 to ≤ 2.
  famProfile.checked = false;
  famProfile.dispatch('change');
  assert.strictEqual(errFamilies.hidden, true);
  assert.strictEqual(errFamilies.classList.contains('d-block'), false);
  assert.strictEqual(familiesFieldset.getAttribute('aria-invalid'), 'false');
  assert.strictEqual(limMemory.textContent, '≤ 1');
  assert.strictEqual(limExp.textContent, '≤ 1');

  famExp.checked = false;
  famExp.dispatch('change');
  assert.strictEqual(limMemory.textContent, '≤ 2');

  // 3. Valid submission #1 (kept pending to test late response suppression!).
  queryInput.value = 'How do we release?';
  famMemory.checked = true; famExp.checked = false;
  budgetInput.value = '4096';
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(submitBtn.disabled, true);

  // Double-submit while in-flight is ignored.
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 1);

  // Edit input while #1 is in-flight -> supersedes & aborts #1, allows submission #2.
  queryInput.value = 'How do we release this project?';
  queryInput.dispatch('input');
  assert.strictEqual(submitBtn.disabled, false);
  assert.strictEqual(fetchCalls[0].opts.signal.aborted, true);

  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 2);

  // Resolve #2 with Chinese multi-byte text + receipt.
  const exactText = '发布步骤:\n1. 运行测试\n2. 确认版本  ';
  fetchCalls[1].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: 'scope-a',
      status: 'ready',
      content: exactText,
      content_bytes: Buffer.byteLength(exactText, 'utf8'),
      budget_bytes: 4096,
      receipt_state: 'available',
      receipt: {
        receipt_id: 'rcpt-2',
        selected: [{ kind: 'atomic-memory', scope_id: 'scope-a', artifact_id: 'mem_2', revision: 4, rendered_bytes: 50, truncated: false, url: '/dashboard/notes?artifact=mem_2&revision=4' }],
        omitted: [],
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(contentPre.textContent, exactText);
  assert.strictEqual(bytesSummaryEl.dataset.actualBytes, String(Buffer.byteLength(exactText, 'utf8')));

  // Copy reproduces exact returned text verbatim.
  copyBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.strictEqual(copiedText, exactText);

  // Now resolve stale #1 late -> MUST NOT overwrite #2's view!
  fetchCalls[0].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: 'scope-a',
      status: 'ready',
      content: 'STALE_OVERWRITE_BUG',
      content_bytes: 19,
      budget_bytes: 4096,
      receipt_state: 'missing',
      receipt: null,
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(contentPre.textContent, exactText);

  // 4. Editing input marks displayed result stale.
  budgetInput.value = '512';
  budgetInput.dispatch('input');
  assert.strictEqual(staleBanner.hidden, false);
  assert.strictEqual(results.classList.contains('is-stale'), true);

  // 5. Missing receipt still renders text and hides omission/selected tables.
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 3);
  fetchCalls[2].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: 'scope-a',
      status: 'ready',
      content: 'Text without receipt',
      content_bytes: 20,
      budget_bytes: 512,
      receipt_state: 'missing',
      receipt: null,
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(contentPre.textContent, 'Text without receipt');
  assert.strictEqual(receiptNotice.hidden, false);
  assert.strictEqual(selectedCard.hidden, true);
  assert.strictEqual(omittedCard.hidden, true);

  // 5b. 512 B empty result renders budget explanation, disables copy, and shows omitted table.
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 4);
  fetchCalls[3].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: 'scope-a',
      status: 'empty',
      content: null,
      content_bytes: 0,
      budget_bytes: 512,
      empty_reason: { kind: 'budget_omission', reasons: ['no_fitting_truncation'] },
      receipt_state: 'available',
      receipt: {
        receipt_id: 'rcpt-512',
        selected: [],
        omitted: [{ family: 'atomic-memory', reason: 'no_fitting_truncation', count: 2 }],
      },
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(resultStatusEl.dataset.resultStatus, 'empty');
  assert.strictEqual(bytesSummaryEl.textContent, '0 / 512 B');
  assert.strictEqual(emptyExplanation.hidden, false);
  assert.strictEqual(emptyExplanation.dataset.emptyKind, 'budget_omission');
  assert.ok(emptyExplanation.textContent.includes('no_fitting_truncation'));
  assert.strictEqual(textCard.hidden, true);
  assert.strictEqual(copyBtn.disabled, true);
  assert.strictEqual(selectedCard.hidden, false);
  assert.strictEqual(omittedCard.hidden, false);
  assert.strictEqual(omittedBody.children.length, 1);

  // 6. Access denied (403) renders distinct error box (not empty summary).
  form.dispatch('submit', { preventDefault() {} });
  fetchCalls[4].resolve({
    status: 403,
    ok: false,
    json: async () => ({ error: { code: 'forbidden', request_id: 'req-403' } }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(errorBox.hidden, false);
  assert.strictEqual(errorBox.dataset.errorKind, 'forbidden');
  assert.strictEqual(summaryCard.hidden, true);

  // 7. Scope change clears inputs, hides results, and aborts any in-flight request.
  queryInput.value = 'Old scope question';
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(fetchCalls.length, 6);
  for (const fn of (docListeners.get('htmx:beforeRequest') || [])) {
    fn({ detail: { target: workspace, pathInfo: { finalRequestPath: '/dashboard/context-preview?scope=scope-b' } } });
  }
  assert.strictEqual(queryInput.value, '');
  assert.strictEqual(budgetInput.value, '8000');
  assert.strictEqual(limMemory.textContent, '≤ 1');
  assert.strictEqual(limExp.textContent, '≤ 1');
  assert.strictEqual(results.hidden, true);
  assert.strictEqual(fetchCalls[5].opts.signal.aborted, true);

  // Late response from old scope cannot repopulate the cleared view.
  fetchCalls[5].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: 'scope-a',
      status: 'ready',
      content: 'OLD_SCOPE_LEAK',
      content_bytes: 14,
      budget_bytes: 512,
      receipt_state: 'missing',
      receipt: null,
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(results.hidden, true);
  assert.strictEqual(contentPre.textContent, '');
})().catch(err => { console.error(err); process.exit(1); });
"""

    server_cases = [
        (list(families), max_entries, fit_section_limits(families, max_entries=max_entries))
        for families in (
            ("memory",),
            ("memory", "experience"),
            ("topic-memory", "memory"),
            tuple(family for family, _ in FAMILY_SPECS),
        )
        for max_entries in (1, 2, 3, 4, 6, 8, 16)
    ]
    result = subprocess.run(
        [node, "-e", harness, str(script_path), json.dumps(server_cases)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"


def test_scope_picker_401_invalidates_delayed_preview_and_blocks_copy(dashboard: TestClient) -> None:
    """Reproduce the delayed preview + Scope picker 401 session-expiry ordering."""
    node = _find_node()
    if node is None:
        pytest.skip("node is not available")
    scope = create_scope(dashboard, "Session expiry race")["scope_id"]
    page = dashboard.get("/dashboard/context-preview", params={"scope": scope, "lang": "en"})
    assert page.status_code == 200
    picker_match = re.search(
        r'<div class="scope-picker"[^>]*>.*?<script>(.*?)</script>\s*</div>',
        page.text,
        re.DOTALL,
    )
    assert picker_match is not None
    picker_script = picker_match.group(1)
    script_path = DASHBOARD_ROOT / "static" / "context-preview.js"

    harness = r"""
const fs = require('fs');
const assert = require('assert');

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...names) { names.forEach(n => this.set.add(n)); }
  remove(...names) { names.forEach(n => this.set.delete(n)); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) { this.set.delete(name); return false; }
      this.set.add(name); return true;
    }
    if (force) this.set.add(name); else this.set.delete(name);
    return Boolean(force);
  }
  contains(name) { return this.set.has(name); }
}

class FakeElement {
  constructor(tag = 'div', attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.dataset = {};
    this.children = [];
    this.listeners = new Map();
    this.classList = new FakeClassList();
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.textContent = '';
    this.isConnected = true;
    this.style = {};
    this.id = attrs.id || '';
    this.name = attrs.name || '';
    this.className = '';
    this.href = '';
    this.colSpan = 1;
    this._closest = {};
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  on(type, fn) { this.addEventListener(type, fn); }
  dispatch(type, event = {}) {
    const list = this.listeners.get(type) || [];
    for (const fn of list) fn(event);
  }
  closest(sel) { return this._closest[sel] || null; }
  contains(other) { return this === other || this.children.some(c => c.contains && c.contains(other)); }
  remove() {}
  select() {}
}

const docListeners = new Map();
const dispatchedEvents = [];
const scopeId = process.argv[3];

const config = {
  scope: scopeId,
  minBudget: 512,
  maxBudget: 32768,
  defaultBudget: 8000,
  defaultFamilies: ['memory'],
  familySpecs: [{ family: 'memory', limit: 3 }],
  maxQueryChars: 8192,
  maxEntries: 8,
  labels: {
    submit: 'Preview context',
    running: 'Preparing context...',
    ready: 'Context prepared',
    empty: 'No context selected',
    unknownValue: '—',
    requestId: 'Request ID',
    receiptAvailable: 'Available',
    receiptMissing: 'Not returned',
    receiptInvalid: 'Invalid',
    noReceiptNotice: 'No receipt returned.',
    invalidReceiptNotice: 'Invalid receipt.',
    copied: 'Copied exact text',
    copyFailed: 'Copy failed',
    truncated: 'Truncated',
    full: 'Complete',
    noSelected: 'No references selected.',
    noOmissions: 'No omitted candidates.',
    emptyBudget: 'Budget omission: {reasons}.',
    emptyNoMatches: 'No matches found.',
    emptyUnknown: 'No context was returned.',
    validationQueryBlank: 'Blank query',
    validationQueryTooLong: 'Too long',
    validationFamiliesEmpty: 'Select family',
    validationFamiliesLimit: 'At most {count} families allowed.',
    validationFamiliesLimitOne: 'At most 1 family allowed.',
    validationBudgetRange: 'Out of range',
    validationBudgetInvalid: 'Invalid integer',
    errorUnauthorizedTitle: 'Sign-in required',
    errorUnauthorizedBody: 'Please sign in.',
    errorForbiddenTitle: 'Access denied',
    errorForbiddenBody: 'Denied.',
    errorNotFoundTitle: 'Not found',
    errorNotFoundBody: 'Missing.',
    errorInvalidTitle: 'Invalid',
    errorInvalidBody: 'Bad params.',
    errorServiceTitle: 'Service failure',
    errorServiceBody: 'Failed.',
    families: { memory: 'Atomic Memory', 'atomic-memory': 'Atomic Memory' },
    omissions: { no_fitting_truncation: 'No fitting truncation', not_retrieved: 'Not retrieved' },
  },
};

const root = new FakeElement('section');
root.dataset.scope = scopeId;
root.dataset.runUrl = '/dashboard/context-preview/run?lang=en';

const configEl = new FakeElement('script');
configEl.textContent = JSON.stringify(config);
const form = new FakeElement('form');
const queryInput = new FakeElement('textarea', { id: 'preview-query' });
const budgetInput = new FakeElement('input', { id: 'preview-budget' });
budgetInput.value = '4096';
const familiesFieldset = new FakeElement('fieldset', { id: 'preview-families' });
const famMemory = new FakeElement('input', { name: 'families' });
famMemory.value = 'memory';
famMemory.checked = true;
const limMemory = new FakeElement('span');
const submitBtn = new FakeElement('button');
const spinner = new FakeElement('span'); spinner.hidden = true;
const submitLabel = new FakeElement('span');
const statusText = new FakeElement('span');
const errQuery = new FakeElement('div'); errQuery.hidden = true;
const errFamilies = new FakeElement('div'); errFamilies.hidden = true;
const errBudget = new FakeElement('div'); errBudget.hidden = true;
const results = new FakeElement('section'); results.hidden = true;
const staleBanner = new FakeElement('div'); staleBanner.hidden = true;
const errorBox = new FakeElement('div'); errorBox.hidden = true;
const errorTitle = new FakeElement('h2');
const errorBody = new FakeElement('p');
const errorAction = new FakeElement('div'); errorAction.hidden = true;
const errorRequestId = new FakeElement('p'); errorRequestId.hidden = true;
const summaryCard = new FakeElement('section'); summaryCard.hidden = true;
const resultStatusEl = new FakeElement('dd');
const bytesSummaryEl = new FakeElement('dd');
const selectedCountEl = new FakeElement('dd');
const receiptStatusEl = new FakeElement('dd');
const emptyExplanation = new FakeElement('div'); emptyExplanation.hidden = true;
const textCard = new FakeElement('section'); textCard.hidden = true;
const contentPre = new FakeElement('pre');
const copyBtn = new FakeElement('button'); copyBtn.disabled = true;
const copyStatus = new FakeElement('span');
const receiptNotice = new FakeElement('div'); receiptNotice.hidden = true;
const selectedCard = new FakeElement('section'); selectedCard.hidden = true;
const selectedBody = new FakeElement('tbody');
const omittedCard = new FakeElement('section'); omittedCard.hidden = true;
const omittedBody = new FakeElement('tbody');
const boundaryEl = new FakeElement('p'); boundaryEl.hidden = true;

const selectors = {
  '[data-preview-config]': configEl,
  '[data-preview-form]': form,
  '#preview-query': queryInput,
  '#preview-budget': budgetInput,
  '#preview-families': familiesFieldset,
  '[data-preview-submit]': submitBtn,
  '[data-preview-spinner]': spinner,
  '[data-preview-submit-label]': submitLabel,
  '[data-preview-status-text]': statusText,
  '[data-error-for="query"]': errQuery,
  '[data-error-for="families"]': errFamilies,
  '[data-error-for="max_bytes"]': errBudget,
  '[data-family-limit="memory"]': limMemory,
  '[data-preview-results]': results,
  '[data-preview-stale]': staleBanner,
  '[data-preview-error]': errorBox,
  '[data-preview-error-title]': errorTitle,
  '[data-preview-error-body]': errorBody,
  '[data-preview-error-action]': errorAction,
  '[data-preview-error-request-id]': errorRequestId,
  '[data-preview-summary]': summaryCard,
  '[data-preview-result-status]': resultStatusEl,
  '[data-preview-bytes-summary]': bytesSummaryEl,
  '[data-preview-selected-count]': selectedCountEl,
  '[data-preview-receipt-status]': receiptStatusEl,
  '[data-preview-empty-explanation]': emptyExplanation,
  '[data-preview-text-card]': textCard,
  '[data-preview-content]': contentPre,
  '[data-preview-copy]': copyBtn,
  '[data-preview-copy-status]': copyStatus,
  '[data-preview-receipt-notice]': receiptNotice,
  '[data-preview-selected-card]': selectedCard,
  '[data-preview-selected-body]': selectedBody,
  '[data-preview-omitted-card]': omittedCard,
  '[data-preview-omitted-body]': omittedBody,
  '[data-preview-boundary]': boundaryEl,
};
root.querySelector = sel => selectors[sel] || null;
root.querySelectorAll = sel => (sel === 'input[name="families"]' ? [famMemory] : []);

// Scope picker DOM + Surreal + TomSelect shims to execute the real scope-options.html script.
const workspace = new FakeElement('div', { id: 'workspace' });
const scopeForm = new FakeElement('form');
const scopeError = new FakeElement('p'); scopeError.hidden = true;
scopeForm.querySelector = sel => (sel === '[data-scope-error]' ? scopeError : null);
const pickerComponent = new FakeElement('div');
const scopeSelect = new FakeElement('select', { id: 'scope' });
const scopeSwitchError = new FakeElement('p'); scopeSwitchError.hidden = true;
pickerComponent.querySelector = sel => (sel === '[data-scope-switch-error]' ? scopeSwitchError : null);
pickerComponent._closest = { form: scopeForm, '#workspace': workspace };
workspace.appendChild(pickerComponent);
workspace.appendChild(root);

let pickerInstance = null;
global.TomSelect = class FakeTomSelect {
  constructor(select, opts) {
    this.select = select;
    this.opts = opts;
    this.options = {};
    this.nextUrls = new Map();
    pickerInstance = this;
  }
  getUrl(query) { return this.nextUrls.has(query) ? this.nextUrls.get(query) : this.opts.firstUrl(query); }
  setNextUrl(query, url) { this.nextUrls.set(query, url); }
  addOption(opt) { this.options[opt.scope_id] = opt; }
  updateOption(id, opt) { this.options[id] = opt; }
  getValue() { return scopeId; }
  setValue() {}
  blur() {}
  destroy() {}
  triggerSearch(query) {
    return new Promise(resolve => {
      this.opts.load.call(this, query, resolve);
    });
  }
};
global.me = sel => {
  if (!sel) {
    return { run(fn) { fn(pickerComponent); } };
  }
  if (sel === 'select') return scopeSelect;
  return pickerComponent;
};

global.document = {
  addEventListener(type, fn) {
    if (!docListeners.has(type)) docListeners.set(type, []);
    docListeners.get(type).push(fn);
  },
  dispatchEvent(event) {
    dispatchedEvents.push(event);
    const list = docListeners.get(event.type) || [];
    for (const fn of list) fn(event);
    return true;
  },
  querySelectorAll(sel) { return sel === '[data-context-preview]' ? [root] : []; },
  createElement(tag) { return new FakeElement(tag); },
  body: new FakeElement('body'),
};
global.location = { href: `http://testserver/dashboard/context-preview?scope=${scopeId}`, pathname: '/dashboard/context-preview' };

let copiedText = null;
Object.defineProperty(global, 'navigator', {
  value: { clipboard: { writeText: async text => { copiedText = text; } } },
  configurable: true,
});

const previewCalls = [];
const scopeOptionCalls = [];
global.fetch = (url, opts = {}) => {
  let resolveFn, rejectFn;
  const promise = new Promise((resolve, reject) => { resolveFn = resolve; rejectFn = reject; });
  const entry = { url: String(url), opts, resolve: resolveFn, reject: rejectFn };
  if (String(url).startsWith('/dashboard/scope-options')) {
    scopeOptionCalls.push(entry);
  } else {
    previewCalls.push(entry);
  }
  return promise;
};

eval(fs.readFileSync(process.argv[1], 'utf8'));
for (const fn of (docListeners.get('DOMContentLoaded') || [])) fn();
eval(process.argv[2]);

(async () => {
  const payload604 = 'A'.repeat(604);
  assert.strictEqual(Buffer.byteLength(payload604, 'utf8'), 604);

  // Case A: First preview is in-flight (delayed); session expires and Scope picker gets 401;
  // then the earlier 200 preview response with 604 bytes is released.
  queryInput.value = 'How do we release this project?';
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(previewCalls.length, 1);
  assert.strictEqual(submitBtn.disabled, true);

  const searchDone = pickerInstance.triggerSearch('expired-check');
  assert.strictEqual(scopeOptionCalls.length, 1);
  scopeOptionCalls[0].resolve({ status: 401, ok: false, json: async () => ({ error: { code: 'unauthorized' } }) });
  await searchDone;
  await new Promise(r => setImmediate(r));

  // Session expiry must abort & invalidate the pending preview and render the unauthorized error.
  assert.strictEqual(dispatchedEvents.filter(e => e.type === 'dashboard:session-expired').length, 1);
  assert.strictEqual(previewCalls[0].opts.signal.aborted, true);
  assert.strictEqual(submitBtn.disabled, false);
  assert.strictEqual(spinner.hidden, true);
  assert.strictEqual(errorBox.hidden, false);
  assert.strictEqual(errorBox.dataset.errorKind, 'unauthorized');
  assert.strictEqual(errorAction.hidden, false);
  assert.strictEqual(copyBtn.disabled, true);

  // Now release the earlier delayed 200 preview response carrying 604 bytes.
  previewCalls[0].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: scopeId,
      status: 'ready',
      content: payload604,
      content_bytes: 604,
      budget_bytes: 4096,
      receipt_state: 'missing',
      receipt: null,
    }),
  });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  // Must NOT render the 604 bytes, and Copy must NOT transfer anything.
  assert.strictEqual(textCard.hidden, true);
  assert.strictEqual(summaryCard.hidden, true);
  assert.strictEqual(contentPre.textContent, '');
  assert.strictEqual(errorBox.hidden, false);
  assert.strictEqual(errorBox.dataset.errorKind, 'unauthorized');
  assert.strictEqual(copyBtn.disabled, true);
  copyBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.strictEqual(copiedText, null);

  // Case B: Preview response headers already arrived and body JSON is delayed while picker returns 401.
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(previewCalls.length, 2);
  let resolveJson;
  const jsonPromise = new Promise(resolve => { resolveJson = resolve; });
  previewCalls[1].resolve({ status: 200, ok: true, json: () => jsonPromise });
  await new Promise(r => setImmediate(r));

  const searchDone2 = pickerInstance.triggerSearch('expired-during-json');
  assert.strictEqual(scopeOptionCalls.length, 2);
  scopeOptionCalls[1].resolve({ status: 401, ok: false, json: async () => ({ error: { code: 'unauthorized' } }) });
  await searchDone2;
  await new Promise(r => setImmediate(r));

  resolveJson({
    scope_id: scopeId,
    status: 'ready',
    content: payload604,
    content_bytes: 604,
    budget_bytes: 4096,
    receipt_state: 'missing',
    receipt: null,
  });
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));

  assert.strictEqual(textCard.hidden, true);
  assert.strictEqual(contentPre.textContent, '');
  assert.strictEqual(errorBox.dataset.errorKind, 'unauthorized');
  assert.strictEqual(copyBtn.disabled, true);
  copyBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.strictEqual(copiedText, null);

  // Case C: Already-rendered preview is also cleared and Copy disabled if picker later reports 401.
  form.dispatch('submit', { preventDefault() {} });
  assert.strictEqual(previewCalls.length, 3);
  previewCalls[2].resolve({
    status: 200,
    ok: true,
    json: async () => ({
      scope_id: scopeId,
      status: 'ready',
      content: payload604,
      content_bytes: 604,
      budget_bytes: 4096,
      receipt_state: 'missing',
      receipt: null,
    }),
  });
  await new Promise(r => setImmediate(r));
  assert.strictEqual(contentPre.textContent, payload604);
  assert.strictEqual(copyBtn.disabled, false);

  const searchDone3 = pickerInstance.triggerSearch('expired-after-render');
  assert.strictEqual(scopeOptionCalls.length, 3);
  scopeOptionCalls[2].resolve({ status: 401, ok: false, json: async () => ({ error: { code: 'unauthorized' } }) });
  await searchDone3;
  await new Promise(r => setImmediate(r));

  assert.strictEqual(textCard.hidden, true);
  assert.strictEqual(contentPre.textContent, '');
  assert.strictEqual(copyBtn.disabled, true);
  assert.strictEqual(errorBox.dataset.errorKind, 'unauthorized');
  copyBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.strictEqual(copiedText, null);
})().catch(err => { console.error(err); process.exit(1); });
"""

    result = subprocess.run(
        [node, "-e", harness, str(script_path), picker_script, scope],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"


def test_prepare_timeout_budget_honors_runtime_inference_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview preparation must use a deadline derived from the runtime's configured inference budget."""
    cases = [
        (
            "default-30s",
            InferenceConfig(),
            RuntimeConfig(),
            40.5,
        ),
        (
            "custom-rerank-and-embedding",
            InferenceConfig(generation_timeout_seconds=30.0, rerank_timeout_seconds=45.0),
            RuntimeConfig(recall_embedding_timeout_seconds=5.0),
            60.0,
        ),
        (
            "operation-budget-narrowed",
            InferenceConfig(
                generation_timeout_seconds=60.0,
                generation_operation_budgets={"memory.rerank": GenerationOperationBudgetConfig(timeout_seconds=25.0)},
            ),
            RuntimeConfig(),
            35.5,
        ),
        (
            "small-inference-floored-at-dashboard-default",
            InferenceConfig(generation_timeout_seconds=5.0),
            RuntimeConfig(),
            DEFAULT_REQUEST_TIMEOUT_SECONDS,
        ),
    ]

    for index, (label, inference_cfg, runtime_cfg, expected_timeout) in enumerate(cases):
        app = create_server_app(
            settings=ServerSettings(
                database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/timeout-{index}.db"),
                dashboard=DashboardConfig(enabled=True),
                mcp=McpConfig(enabled=False),
                inference=inference_cfg,
                runtime=runtime_cfg,
            ),
        )
        with TestClient(app) as client:
            scope = create_scope(client, f"Timeout {label}")["scope_id"]
            dummy_request = Request({"type": "http", "app": app})
            assert configured_prepare_timeout_seconds(dummy_request) == pytest.approx(expected_timeout)

            observed_timeouts: list[float | None] = []
            original_send = DashboardAPI.send

            async def spy_send(
                self,
                method: str,
                path: str,
                payload: dict[str, Any] | None = None,
                headers: dict[str, str] | None = None,
                *,
                timeout_seconds: float | None = DEFAULT_REQUEST_TIMEOUT_SECONDS,
                _orig=original_send,
                _seen=observed_timeouts,
            ):
                if path == "/v1/context/prepare":
                    _seen.append(timeout_seconds)
                return await _orig(self, method, path, payload, headers=headers, timeout_seconds=timeout_seconds)

            monkeypatch.setattr(DashboardAPI, "send", spy_send)
            response = client.post(
                "/dashboard/context-preview/run",
                json={
                    "scope_id": scope,
                    "query": "How do we release this project?",
                    "families": ["memory"],
                    "max_bytes": 4096,
                },
                headers=ORIGIN,
            )
            assert response.status_code == 200, response.text
            assert observed_timeouts == [pytest.approx(expected_timeout)]


def test_slow_prepare_within_inference_budget_succeeds_past_default_dashboard_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preparation slower than DashboardAPI's fixed timeout succeeds within its inference budget, and still times out past it."""
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path}/slow-prepare.db"),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
        ),
    )
    with TestClient(app) as client:
        scope = create_scope(client, "Slow rerank preview")["scope_id"]
        saved = client.post(
            "/v1/memory/remember",
            json={
                "scope_id": scope,
                "kind": "fact",
                "text": "Release project checklist: wait for reranking within the inference timeout.",
            },
        )
        assert saved.status_code == 200, saved.text

        # Shrink time scale to keep the test fast while reproducing a 20s default vs 30s inference budget:
        # Dashboard fixed default = 0.05s, configured preparation budget = 0.30s + 0.05s + 0.05s = 0.40s.
        monkeypatch.setattr(dashboard_api_module, "DEFAULT_REQUEST_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(context_preview_module, "DEFAULT_REQUEST_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(context_preview_module, "PREPARE_TIMEOUT_HEADROOM_SECONDS", 0.05)
        monkeypatch.setitem(app.state.dashboard_runtime_configuration, "rerank_timeout_seconds", 0.30)
        monkeypatch.setitem(app.state.dashboard_runtime_configuration, "recall_embedding_timeout_seconds", 0.05)
        monkeypatch.setattr(app.state.application, "recall_embedding_timeout_seconds", 0.05)
        assert configured_prepare_timeout_seconds(Request({"type": "http", "app": app})) == pytest.approx(0.40)

        delay_seconds = 0.15
        original_for_scope = app.state.application.context.for_scope

        def slow_for_scope(scope_id: str):
            scoped = original_for_scope(scope_id)
            original_prepare = scoped.prepare

            async def delayed_prepare(*args: Any, **kwargs: Any):
                await asyncio.sleep(delay_seconds)
                return await original_prepare(*args, **kwargs)

            scoped.prepare = delayed_prepare
            return scoped

        monkeypatch.setattr(app.state.application.context, "for_scope", slow_for_scope)

        # Within the configured preparation budget (0.15s > 0.05s default, < 0.40s budget): succeeds!
        ok_response = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": "How do we release this project?",
                "families": ["memory"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert ok_response.status_code == 200, ok_response.text
        data = ok_response.json()
        assert data["status"] == "ready"
        assert "wait for reranking within the inference timeout" in data["content"]

        # Exceeding the configured preparation budget (0.60s > 0.40s): still cancels and returns 503.
        delay_seconds = 0.60
        timed_out = client.post(
            "/dashboard/context-preview/run",
            json={
                "scope_id": scope,
                "query": "How do we release this project?",
                "families": ["memory"],
                "max_bytes": 4096,
            },
            headers=ORIGIN,
        )
        assert timed_out.status_code == 503, timed_out.text
        assert timed_out.json()["error"]["code"] == "service_unavailable"
