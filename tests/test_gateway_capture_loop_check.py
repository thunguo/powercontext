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

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import httpx2
import httpx2._utils
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI
from openai._models import FinalRequestOptions
from pydantic import AnyHttpUrl, SecretStr, TypeAdapter
from pydantic_ai.providers.azure import AzureProvider
from pydantic_ai.providers.deepseek import DeepSeekProvider
from pydantic_ai.providers.github_copilot import GitHubCopilotProvider
from pydantic_ai.providers.ollama import OllamaProvider
from typer.testing import CliRunner, Result

import powercontext.cli.config as config_cli
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.inference.protected_transport import ProtectedAsyncTransport
from powercontext.builtin.runtime.composition import _provider_factory
from powercontext.cli.app import create_cli
from powercontext.server.gateway_loop_check import (
    CheckStatus,
    GatewayCaptureSetting,
    RouteAssessment,
    TurnHeaderStatus,
    check_gateway_capture_loop,
    endpoints_match,
    format_text_report,
    normalize_endpoint_url,
    validate_turn_header,
)


def _write_env(path: Path, lines: list[str]) -> bytes:
    content = ("\n".join(lines) + "\n").encode("utf-8")
    path.write_bytes(content)
    return content


@pytest.fixture(autouse=True)
def _clean_ambient_provider_and_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests deterministic regardless of host shell proxy or provider env vars."""

    for name in list(os.environ):
        upper = name.upper()
        if (
            upper.startswith("POWERCONTEXT_SERVER_")
            or upper
            in {
                "OPENAI_BASE_URL",
                "OPENAI_CUSTOM_HEADERS",
                "OPENAI_API_VERSION",
                "ANTHROPIC_BASE_URL",
                "ANTHROPIC_CUSTOM_HEADERS",
                "AZURE_OPENAI_ENDPOINT",
                "AZURE_OPENAI_API_KEY",
                "OLLAMA_BASE_URL",
                "VLLM_BASE_URL",
                "MOONSHOTAI_BASE_URL",
                "SAMBANOVA_BASE_URL",
                "GITHUB_COPILOT_BASE_URL",
                "COPILOT_API_URL",
                "GITHUB_COPILOT_API_BASE",
                "GITHUB_COPILOT_API_KEY",
                "GITHUB_COPILOT_API_TOKEN",
                "COPILOT_GITHUB_TOKEN",
                "SYSTEM_ONE_BASE_URL",
                "REQUEST_METHOD",
            }
            or upper.endswith("_PROXY")
        ):
            monkeypatch.delenv(name, raising=False)


def _invoke_pair(args: list[str]) -> tuple[Result, Result, dict[str, Any]]:
    runner = CliRunner()
    text_res = runner.invoke(config_cli.app, ["check-gateway-loop", *args])
    json_res = runner.invoke(config_cli.app, ["check-gateway-loop", *args, "--json"])
    assert text_res.exit_code == json_res.exit_code
    payload = json.loads(json_res.output)
    assert f"Status: {payload['status']}" in text_res.output
    assert f"Reason: {payload['reason']}" in text_res.output
    assert f"Route assessment: {payload['route_assessment']}" in text_res.output
    assert f"Summary: {payload['summary']}" in text_res.output
    return text_res, json_res, payload


def test_nested_json_and_flat_env_produce_identical_results(tmp_path: Path) -> None:
    nested_file = tmp_path / "nested.env"
    flat_file = tmp_path / "flat.env"

    nested_before = _write_env(
        nested_file,
        [
            (
                'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_model":"openai-chat:gpt-4.1-mini",'
                '"generation_base_url":"http://127.0.0.1:8787/gateway/v1",'
                '"generation_headers":{"X-PowerContext-Turn":"Internal"}}\''
            ),
        ],
    )
    flat_before = _write_env(
        flat_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'',
        ],
    )

    nested_result = check_gateway_capture_loop(
        env_file=nested_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1/",
        gateway_capture="on",
    )
    flat_result = check_gateway_capture_loop(
        env_file=flat_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1/",
        gateway_capture="on",
    )

    assert nested_result == flat_result
    assert nested_result.to_json() == flat_result.to_json()
    assert format_text_report(nested_result) == format_text_report(flat_result)
    assert nested_result.status is CheckStatus.RULED_OUT
    assert nested_result.reason == "valid_internal_turn_header"
    assert nested_file.read_bytes() == nested_before
    assert flat_file.read_bytes() == flat_before


def test_conflicting_nested_json_and_flat_env_follow_core_precedence(tmp_path: Path) -> None:
    env_file = tmp_path / "conflict.env"
    _write_env(
        env_file,
        [
            # Nested JSON points to a non-gateway URL with a valid internal marker;
            # flat variables override both to point at the Gateway with an invalid turn header.
            (
                'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_model":"openai-chat:gpt-4.1-mini",'
                '"generation_base_url":"https://api.openai.com/v1",'
                '"generation_headers":{"X-PowerContext-Turn":"internal"}}\''
            ),
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'',
        ],
    )

    result = check_gateway_capture_loop(
        env_file=env_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )

    assert result.status is CheckStatus.INVALID_CONFIGURATION
    assert result.reason == "invalid_turn_header"
    assert result.core.generation_base_url == "http://127.0.0.1:8787/gateway/v1"
    assert result.core.turn_header is TurnHeaderStatus.INVALID


def test_env_file_vs_process_environment_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / "core.env"
    _write_env(
        env_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"internal"}\'',
        ],
    )
    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS", '{"X-PowerContext-Turn":"true"}')

    file_authoritative = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=False,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert file_authoritative.status is CheckStatus.RULED_OUT
    assert file_authoritative.core.config_source == "env_file"

    process_overrides = check_gateway_capture_loop(
        env_file=env_file,
        process_environment_overrides=True,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert process_overrides.status is CheckStatus.INVALID_CONFIGURATION
    assert process_overrides.reason == "invalid_turn_header"
    assert process_overrides.core.config_source == "env_file_with_process_overrides"


def test_generation_base_url_overrides_openai_base_url_and_fallback_works(tmp_path: Path) -> None:
    fallback_file = tmp_path / "openai_env.env"
    _write_env(
        fallback_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "OPENAI_BASE_URL=http://127.0.0.1:8787/gateway/v1/",
        ],
    )
    fallback_result = check_gateway_capture_loop(
        env_file=fallback_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert fallback_result.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert fallback_result.core.endpoint_source == "OPENAI_BASE_URL"

    override_file = tmp_path / "override.env"
    _write_env(
        override_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "OPENAI_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    override_result = check_gateway_capture_loop(
        env_file=override_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert override_result.status is CheckStatus.RULED_OUT
    assert override_result.reason == "verified_direct_route"
    assert override_result.core.endpoint_source == "inference.generation_base_url"


def test_endpoint_normalization_and_matching_semantics() -> None:
    a = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1", label="test")
    b = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1/", label="test")
    assert a == b
    assert a.canonical_url == "http://127.0.0.1:8787/gateway/v1"

    assert normalize_endpoint_url("HTTP://GATEWAY.EXAMPLE:80/gateway/v1/", label="test") == normalize_endpoint_url(
        "http://gateway.example/gateway/v1", label="test"
    )
    assert normalize_endpoint_url("HTTPS://Gateway.Example:443/gateway/v1", label="test") == normalize_endpoint_url(
        "https://gateway.example/gateway/v1/", label="test"
    )
    assert normalize_endpoint_url("http://[0:0:0:0:0:0:0:1]:8787/gateway/v1/", label="test") == normalize_endpoint_url(
        "http://[::1]:8787/gateway/v1", label="test"
    )

    # Path casing, double trailing slashes, and hostname vs IP are not falsely equated.
    assert normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1", label="test") != normalize_endpoint_url(
        "http://127.0.0.1:8787/Gateway/v1", label="test"
    )
    assert normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1", label="test") != normalize_endpoint_url(
        "http://127.0.0.1:8787/gateway/v1//", label="test"
    )
    assert normalize_endpoint_url("http://localhost:8787/gateway/v1", label="test") != normalize_endpoint_url(
        "http://127.0.0.1:8787/gateway/v1", label="test"
    )

    # Chat base URL matches full chat completions endpoint and listen origin, not responses endpoint.
    chat_request = a.with_path_suffix("/chat/completions")
    gw_chat = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1/chat/completions/", label="gw")
    gw_responses = normalize_endpoint_url("http://127.0.0.1:8787/gateway/v1/responses", label="gw")
    gw_root = normalize_endpoint_url("http://127.0.0.1:8787/", label="gw")
    assert endpoints_match(a, chat_request, gw_chat)
    assert endpoints_match(a, chat_request, gw_root)
    assert not endpoints_match(a, chat_request, gw_responses)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, TurnHeaderStatus.ABSENT),
        ({"Authorization": SecretStr("Bearer test")}, TurnHeaderStatus.ABSENT),
        ({"X-PowerContext-Turn": SecretStr("internal")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"x-powercontext-turn": SecretStr("Internal")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"X-POWERCONTEXT-TURN": SecretStr("INTERNAL")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"X-PowerContext-Turn": SecretStr("InTeRnAl")}, TurnHeaderStatus.VALID_INTERNAL),
        ({"X-PowerContext-Turn": SecretStr("true")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("user")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr(" internal")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("internal ")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("in ternal")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("internal,internal")}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("x" * 257)}, TurnHeaderStatus.INVALID),
        ({"X-PowerContext-Turn": SecretStr("\u0456nternal")}, TurnHeaderStatus.INVALID),
        (
            [("X-PowerContext-Turn", "internal"), ("x-powercontext-turn", "internal")],
            TurnHeaderStatus.INVALID,
        ),
        (
            [("X-PowerContext-Turn", "internal"), ("X-PowerContext-Turn", "user")],
            TurnHeaderStatus.INVALID,
        ),
    ],
)
def test_turn_header_validation_matches_gateway_ingress(
    headers: dict[str, SecretStr] | list[tuple[str, str]],
    expected: TurnHeaderStatus,
) -> None:
    assert validate_turn_header(headers) is expected


def test_six_core_scenarios_cli_text_json_agreement_and_files_unchanged(tmp_path: Path) -> None:
    # 1. Absent marker -> potential feedback loop
    absent_file = tmp_path / "1_absent.env"
    absent_bytes = _write_env(
        absent_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(absent_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1/",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 1
    assert payload["status"] == "potential_feedback_loop"
    assert payload["route_assessment"] == "matches_gateway"
    assert any("Scope" in action for action in payload["operator_actions"])
    assert any("cannot establish" in note for note in payload["limitations"])
    assert absent_file.read_bytes() == absent_bytes

    # 2. Valid marker (case-insensitive 'Internal') -> ruled out
    valid_file = tmp_path / "2_valid.env"
    valid_bytes = _write_env(
        valid_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"Internal"}\'',
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(valid_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1/chat/completions",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "valid_internal_turn_header"
    assert valid_file.read_bytes() == valid_bytes

    # 3. Invalid marker ('true') -> invalid_configuration (HTTP 400)
    invalid_file = tmp_path / "3_invalid.env"
    invalid_bytes = _write_env(
        invalid_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"true"}\'',
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(invalid_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "invalid_turn_header"
    assert "HTTP 400" in str(payload["summary"])
    assert invalid_file.read_bytes() == invalid_bytes

    # Invalid marker on a known Gateway route is still HTTP 400 even when capture is off.
    capture_off_invalid = check_gateway_capture_loop(
        env_file=invalid_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="off",
    )
    assert capture_off_invalid.status is CheckStatus.INVALID_CONFIGURATION
    assert capture_off_invalid.reason == "invalid_turn_header"

    # 4. Disabled capture -> ruled out
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(absent_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "off",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "capture_disabled"
    assert absent_file.read_bytes() == absent_bytes

    # 5. Verified direct route -> ruled out
    direct_file = tmp_path / "5_direct.env"
    direct_bytes = _write_env(
        direct_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(direct_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
        "--verified-direct-route",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "verified_direct_route"
    assert payload["route_assessment"] == "verified_direct"
    assert direct_file.read_bytes() == direct_bytes

    # 6. Unresolved proxy / different URL without direct verification -> insufficient_information
    proxy_file = tmp_path / "6_proxy.env"
    proxy_bytes = _write_env(
        proxy_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://llm-proxy.example/v1",
            "HTTPS_PROXY=http://proxy.internal:8080",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(proxy_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 3
    assert payload["status"] == "insufficient_information"
    assert payload["reason"] == "proxy_routing_unresolved"
    assert payload["route_assessment"] == "unresolved"
    assert "HTTPS_PROXY" in payload["core"]["proxy_env_vars"]
    assert "http://proxy.internal:8080" not in text_res.output
    assert proxy_file.read_bytes() == proxy_bytes


def test_different_urls_without_verification_and_unknown_capture_return_insufficient_information(
    tmp_path: Path,
) -> None:
    direct_url_file = tmp_path / "different.env"
    _write_env(
        direct_url_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    different = check_gateway_capture_loop(
        env_file=direct_url_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert different.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert different.reason == "unverified_different_endpoint"
    assert "Different URL strings alone cannot prove a direct route" in different.limitations[0]

    # Proxy env var prevents treating a route as verified direct when capture is on.
    proxy_direct = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://api.openai.com/v1",
            "HTTPS_PROXY": "http://proxy.internal:3128",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert proxy_direct.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert proxy_direct.reason == "proxy_routing_unresolved"

    # Unknown capture on a known Gateway route without internal marker -> insufficient_information.
    unknown_capture = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture=GatewayCaptureSetting.UNKNOWN,
    )
    assert unknown_capture.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert unknown_capture.reason == "unknown_gateway_capture"

    # Missing gateway URL -> insufficient_information.
    missing_gw = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url=None,
        gateway_capture="on",
    )
    assert missing_gw.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert missing_gw.reason == "missing_gateway_endpoint"

    # Missing generation model -> insufficient_information.
    missing_model = check_gateway_capture_loop(
        environment={},
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert missing_model.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert missing_model.reason == "missing_generation_model"

    # Unknown provider without explicit generation_base_url -> insufficient_information.
    unknown_provider = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "bedrock:anthropic.claude-sonnet"},
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert unknown_provider.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert unknown_provider.reason == "unknown_generation_endpoint"


def test_invalid_configuration_is_reported_separately_from_missing_information(tmp_path: Path) -> None:
    missing_file = tmp_path / "does_not_exist.env"
    res_missing = check_gateway_capture_loop(
        env_file=missing_file,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert res_missing.status is CheckStatus.INVALID_CONFIGURATION
    assert res_missing.reason == "core_configuration_error"

    bad_capture = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini"},
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="yes",
    )
    assert bad_capture.status is CheckStatus.INVALID_CONFIGURATION
    assert bad_capture.reason == "invalid_gateway_capture"

    bad_gw_url = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini"},
        gateway_url="ftp://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert bad_gw_url.status is CheckStatus.INVALID_CONFIGURATION
    assert bad_gw_url.reason == "invalid_gateway_url"

    contradictory = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1/",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert contradictory.status is CheckStatus.INVALID_CONFIGURATION
    assert contradictory.reason == "contradictory_direct_route_claim"
    assert contradictory.route_assessment is RouteAssessment.MATCHES_GATEWAY

    # --env-file and --no-env-file together produce structured invalid_configuration in both text and JSON.
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(missing_file),
        "--no-env-file",
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "conflicting_config_sources"


def test_secrets_are_never_exposed_in_text_json_or_errors(tmp_path: Path) -> None:
    secrets = [
        "sk-openai-secret-999",
        "Bearer-gw-secret-888",
        "core-bearer-secret-777",
        "db-password-secret-666",
        "proxy-pass-secret-555",
        "turn-secret-444",
        "url-pass-secret-333",
        "query-secret-222",
    ]

    # Case A: Normal check (loop / invalid turn / proxy) with secrets present in env file.
    env_file = tmp_path / "secrets.env"
    _write_env(
        env_file,
        [
            "POWERCONTEXT_SERVER_ACCESS_MODE=enforced",
            "POWERCONTEXT_SERVER_AUTH_TOKEN=core-bearer-secret-777",
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite",
            "POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///tmp/db-password-secret-666.db",
            "OPENAI_API_KEY=sk-openai-secret-999",
            "HTTPS_PROXY=http://proxyuser:proxy-pass-secret-555@proxy.internal:8080",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            (
                'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"Authorization":"Bearer Bearer-gw-secret-888",'
                '"X-PowerContext-Turn":"turn-secret-444"}\''
            ),
        ],
    )
    text_res, json_res, _ = _invoke_pair([
        "--env-file",
        str(env_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    for secret in secrets:
        assert secret not in text_res.output
        assert secret not in json_res.output

    # Case B: Embedded credentials in generation_base_url, gateway_url, and malformed JSON error.
    bad_url_file = tmp_path / "bad_url.env"
    _write_env(
        bad_url_file,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://user:url-pass-secret-333@127.0.0.1:8787/gateway/v1",
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(bad_url_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert payload["status"] == "invalid_configuration"
    assert "url-pass-secret-333" not in text_res.output
    assert "url-pass-secret-333" not in json_res.output

    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(env_file),
        "--gateway-url",
        "http://user:url-pass-secret-333@127.0.0.1:8787/gateway/v1?api_key=query-secret-222",
        "--gateway-capture",
        "on",
    ])
    assert payload["status"] == "invalid_configuration"
    assert "url-pass-secret-333" not in text_res.output
    assert "query-secret-222" not in text_res.output
    assert "url-pass-secret-333" not in json_res.output
    assert "query-secret-222" not in json_res.output

    broken_json_file = tmp_path / "broken_json.env"
    _write_env(
        broken_json_file,
        [
            'POWERCONTEXT_SERVER_INFERENCE=\'{"generation_headers":{"Authorization":"Bearer Bearer-gw-secret-888"}\'',
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(broken_json_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert payload["status"] == "invalid_configuration"
    assert "Bearer-gw-secret-888" not in text_res.output
    assert "Bearer-gw-secret-888" not in json_res.output


def test_offline_check_creates_no_database_and_supports_root_json_flag(tmp_path: Path) -> None:
    missing_db = tmp_path / "never_created" / "core.db"
    env_file = tmp_path / "offline.env"
    _write_env(
        env_file,
        [
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite",
            f"POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite:///{missing_db}",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-responses:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS=\'{"X-PowerContext-Turn":"internal"}\'',
        ],
    )

    result = CliRunner().invoke(
        create_cli(),
        [
            "--json",
            "config",
            "check-gateway-loop",
            "--env-file",
            str(env_file),
            "--gateway-url",
            "http://127.0.0.1:8787/gateway/v1/responses",
            "--gateway-capture",
            "on",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "valid_internal_turn_header"
    assert not missing_db.exists()
    assert not missing_db.parent.exists()


def test_file_mode_retains_inherited_provider_and_proxy_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inherited OPENAI_BASE_URL from process env applies when absent from core.env.
    core_env = tmp_path / "core.env"
    _write_env(
        core_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
        ],
    )
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8787/gateway/v1")

    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(core_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 1
    assert payload["status"] == "potential_feedback_loop"
    assert payload["reason"] == "gateway_capture_without_internal_turn_header"
    assert payload["core"]["generation_base_url"] == "http://127.0.0.1:8787/gateway/v1"
    assert payload["core"]["endpoint_source"] == "OPENAI_BASE_URL"

    # When core.env explicitly sets OPENAI_BASE_URL, file mode wins over process env;
    # --process-env-overrides flips precedence back to the process environment.
    file_override_env = tmp_path / "file_override.env"
    _write_env(
        file_override_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
            "OPENAI_BASE_URL=https://api.openai.com/v1",
        ],
    )
    file_wins = check_gateway_capture_loop(
        env_file=file_override_env,
        process_environment_overrides=False,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert file_wins.status is CheckStatus.RULED_OUT
    assert file_wins.reason == "verified_direct_route"
    assert file_wins.core.generation_base_url == "https://api.openai.com/v1"

    process_wins = check_gateway_capture_loop(
        env_file=file_override_env,
        process_environment_overrides=True,
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert process_wins.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert process_wins.core.generation_base_url == "http://127.0.0.1:8787/gateway/v1"

    # Inherited HTTPS_PROXY in process env prevents --verified-direct-route from returning 0 in file mode.
    monkeypatch.delenv("OPENAI_BASE_URL")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxyuser:inherited-proxy-secret@proxy.internal:8080")
    direct_env = tmp_path / "direct.env"
    _write_env(
        direct_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=https://api.openai.com/v1",
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(direct_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
        "--verified-direct-route",
    ])
    assert text_res.exit_code == 3
    assert payload["status"] == "insufficient_information"
    assert payload["reason"] == "proxy_routing_unresolved"
    assert payload["core"]["proxy_env_vars"] == ["HTTPS_PROXY"]
    assert "inherited-proxy-secret" not in text_res.output
    assert "inherited-proxy-secret" not in json_res.output


def test_openai_and_anthropic_sdk_custom_headers_precedence_and_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: Internal' alone rules out the capture loop (exit 0).
    sdk_valid_env = tmp_path / "sdk_valid.env"
    _write_env(
        sdk_valid_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: Internal'",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(sdk_valid_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 0
    assert payload["status"] == "ruled_out"
    assert payload["reason"] == "valid_internal_turn_header"
    assert payload["core"]["turn_header"] == "valid_internal"

    # Cross-check with real OpenAI SDK client.
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-PowerContext-Turn: Internal")
    sdk_headers = AsyncOpenAI(api_key="test")._build_headers(
        FinalRequestOptions(method="post", url="/chat/completions")
    )
    assert sdk_headers.get_list("x-powercontext-turn") == ["Internal"]
    monkeypatch.delenv("OPENAI_CUSTOM_HEADERS")

    # 2. OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: true' reports invalid_configuration (exit 2).
    sdk_invalid_env = tmp_path / "sdk_invalid.env"
    _write_env(
        sdk_invalid_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            "OPENAI_CUSTOM_HEADERS='X-PowerContext-Turn: true'",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(sdk_invalid_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "invalid_turn_header"
    assert payload["core"]["turn_header"] == "invalid"

    # 3. Dedicated generation_headers take case-insensitive precedence over OPENAI_CUSTOM_HEADERS.
    dedicated_wins_valid = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": '{"X-PowerContext-Turn":"internal"}',
            "OPENAI_CUSTOM_HEADERS": "x-powercontext-turn: true",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert dedicated_wins_valid.status is CheckStatus.RULED_OUT
    assert dedicated_wins_valid.core.turn_header is TurnHeaderStatus.VALID_INTERNAL

    dedicated_wins_invalid = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": '{"x-powercontext-turn":"true"}',
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: internal",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert dedicated_wins_invalid.status is CheckStatus.INVALID_CONFIGURATION
    assert dedicated_wins_invalid.reason == "invalid_turn_header"

    # Other dedicated headers do not suppress X-PowerContext-Turn from OPENAI_CUSTOM_HEADERS.
    other_dedicated_header = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": '{"Authorization":"Bearer token-secret"}',
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert other_dedicated_header.status is CheckStatus.RULED_OUT
    assert other_dedicated_header.core.turn_header is TurnHeaderStatus.VALID_INTERNAL

    # Multi-line OPENAI_CUSTOM_HEADERS uses last-wins case-insensitively, matching AsyncOpenAI.
    multiline_sdk = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: true\nx-powercontext-turn: Internal\nX-Extra: foo",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert multiline_sdk.status is CheckStatus.RULED_OUT
    assert multiline_sdk.core.turn_header is TurnHeaderStatus.VALID_INTERNAL

    # Header values in OPENAI_CUSTOM_HEADERS are never exposed in text or JSON output.
    secret_sdk_env = tmp_path / "sdk_secret.env"
    _write_env(
        secret_sdk_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            'OPENAI_CUSTOM_HEADERS="X-PowerContext-Turn: turn-env-secret-111\\nAuthorization: Bearer auth-env-secret-222"',
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(secret_sdk_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["reason"] == "invalid_turn_header"
    for secret in ("turn-env-secret-111", "auth-env-secret-222"):
        assert secret not in text_res.output
        assert secret not in json_res.output

    # Provider isolation: ANTHROPIC_CUSTOM_HEADERS applies to anthropic, not OPENAI_CUSTOM_HEADERS.
    anthropic_env_marker = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "anthropic:claude-sonnet-4-5",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "ANTHROPIC_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert anthropic_env_marker.status is CheckStatus.RULED_OUT
    assert anthropic_env_marker.core.turn_header is TurnHeaderStatus.VALID_INTERNAL

    wrong_provider_env_marker = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "anthropic:claude-sonnet-4-5",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert wrong_provider_env_marker.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert wrong_provider_env_marker.core.turn_header is TurnHeaderStatus.ABSENT


def test_matching_gateway_endpoint_with_active_proxy_is_unresolved_and_respects_no_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Equal generation and Gateway bases with HTTP_PROXY set and NO_PROXY covering only a different port
    # sends requests to the proxy listener -> insufficient_information (exit 3), not exit 1.
    proxy_env = tmp_path / "proxy_mismatch_port.env"
    _write_env(
        proxy_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
            "HTTP_PROXY=http://proxyuser:proxy-secret-999@127.0.0.1:9999",
            "NO_PROXY=127.0.0.1:9999",
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(proxy_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 3
    assert payload["status"] == "insufficient_information"
    assert payload["reason"] == "proxy_routing_unresolved"
    assert payload["route_assessment"] == "unresolved"
    assert payload["core"]["proxy_env_vars"] == ["HTTP_PROXY"]
    assert "different URL strings" not in payload["summary"]
    assert "proxy-secret-999" not in text_res.output
    assert "proxy-secret-999" not in json_res.output

    # Cross-check with real httpx2 client: NO_PROXY=127.0.0.1:9999 still proxies 127.0.0.1:8787.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1:9999")
    client = httpx2.AsyncClient()
    assert client._transport_for_url(httpx2.URL("http://127.0.0.1:8787/gateway/v1/chat/completions")) is not (
        client._transport
    )
    monkeypatch.delenv("HTTP_PROXY")
    monkeypatch.delenv("NO_PROXY")

    # Even with a valid or invalid X-PowerContext-Turn header, active proxy forwarding remains unresolved.
    for turn_value, expected_header in (
        ("internal", TurnHeaderStatus.VALID_INTERNAL),
        ("true", TurnHeaderStatus.INVALID),
    ):
        proxied_with_header = check_gateway_capture_loop(
            environment={
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS": f'{{"X-PowerContext-Turn":"{turn_value}"}}',
                "HTTP_PROXY": "http://127.0.0.1:9999",
                "NO_PROXY": "127.0.0.1:9999",
            },
            gateway_url="http://127.0.0.1:8787/gateway/v1",
            gateway_capture="on",
        )
        assert proxied_with_header.status is CheckStatus.INSUFFICIENT_INFORMATION
        assert proxied_with_header.reason == "proxy_routing_unresolved"
        assert proxied_with_header.route_assessment is RouteAssessment.UNRESOLVED
        assert proxied_with_header.core.turn_header is expected_header

    # When NO_PROXY covers the matching host/port (or wildcard *), httpx2 bypasses the proxy -> known Gateway route.
    for no_proxy_value in ("127.0.0.1:8787", "http://127.0.0.1:8787", "127.0.0.1", "*"):
        bypassed = check_gateway_capture_loop(
            environment={
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
                "HTTP_PROXY": "http://127.0.0.1:9999",
                "NO_PROXY": no_proxy_value,
            },
            gateway_url="http://127.0.0.1:8787/gateway/v1",
            gateway_capture="on",
        )
        assert bypassed.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
        assert bypassed.route_assessment is RouteAssessment.MATCHES_GATEWAY
        assert bypassed.core.proxy_env_vars == ()

    # Lowercase empty http_proxy clears uppercase HTTP_PROXY (matching urllib.request.getproxies_environment).
    cleared_proxy = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "HTTP_PROXY": "http://127.0.0.1:9999",
            "http_proxy": "",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert cleared_proxy.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert cleared_proxy.core.proxy_env_vars == ()

    # ALL_PROXY also makes matching http Gateway endpoint unresolved unless bypassed.
    all_proxy = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "ALL_PROXY": "http://127.0.0.1:9999",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert all_proxy.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert all_proxy.reason == "proxy_routing_unresolved"
    assert all_proxy.core.proxy_env_vars == ("ALL_PROXY",)

    # HTTPS_PROXY does not apply to an http:// Gateway endpoint.
    https_only = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "HTTPS_PROXY": "http://127.0.0.1:9999",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert https_only.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert https_only.core.proxy_env_vars == ()


@pytest.mark.parametrize(
    ("proxy_env", "target_url", "expected_proxied", "expected_proxy_vars"),
    [
        # `.localhost` matches subdomains only, NOT bare `localhost`, in httpx2.
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": ".localhost"},
            "http://localhost:8787/gateway/v1",
            True,
            ("HTTP_PROXY",),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": ".localhost"},
            "http://sub.localhost:8787/gateway/v1",
            False,
            (),
        ),
        # Bare `localhost` bypasses bare `localhost` only, NOT subdomains.
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "localhost"},
            "http://localhost:8787/gateway/v1",
            False,
            (),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "localhost"},
            "http://sub.localhost:8787/gateway/v1",
            True,
            ("HTTP_PROXY",),
        ),
        # Scheme-qualified NO_PROXY matches exact host + scheme only (not subdomains or other schemes).
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "http://example.internal"},
            "http://example.internal/gateway/v1",
            False,
            (),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "http://example.internal"},
            "http://sub.example.internal/gateway/v1",
            True,
            ("HTTP_PROXY",),
        ),
        (
            {
                "HTTP_PROXY": "http://127.0.0.1:9999",
                "HTTPS_PROXY": "http://127.0.0.1:9999",
                "NO_PROXY": "http://example.internal",
            },
            "https://example.internal/gateway/v1",
            True,
            ("HTTPS_PROXY",),
        ),
        (
            {"HTTPS_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "https://example.internal"},
            "https://example.internal/gateway/v1",
            False,
            (),
        ),
        (
            {"HTTPS_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "https://example.internal"},
            "https://sub.example.internal/gateway/v1",
            True,
            ("HTTPS_PROXY",),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "https://example.internal"},
            "http://example.internal/gateway/v1",
            True,
            ("HTTP_PROXY",),
        ),
        # Bare domain matches root and subdomains; leading dot matches subdomains only.
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "example.internal"},
            "http://example.internal/gateway/v1",
            False,
            (),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "example.internal"},
            "http://sub.example.internal/gateway/v1",
            False,
            (),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": ".example.internal"},
            "http://example.internal/gateway/v1",
            True,
            ("HTTP_PROXY",),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": ".example.internal"},
            "http://sub.example.internal/gateway/v1",
            False,
            (),
        ),
        # Scheme + port NO_PROXY distinguishes matching vs non-matching port.
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "http://example.internal:8787"},
            "http://example.internal:8787/gateway/v1",
            False,
            (),
        ),
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "NO_PROXY": "http://example.internal:8787"},
            "http://example.internal:8080/gateway/v1",
            True,
            ("HTTP_PROXY",),
        ),
        # CGI REQUEST_METHOD suppresses uppercase HTTP_PROXY while preserving lowercase http_proxy.
        (
            {"HTTP_PROXY": "http://127.0.0.1:9999", "REQUEST_METHOD": "GET"},
            "http://localhost:8787/gateway/v1",
            False,
            (),
        ),
        (
            {
                "HTTP_PROXY": "http://127.0.0.1:9999",
                "http_proxy": "http://127.0.0.1:9998",
                "REQUEST_METHOD": "GET",
            },
            "http://localhost:8787/gateway/v1",
            True,
            ("http_proxy",),
        ),
    ],
)
def test_no_proxy_localhost_and_scheme_qualified_rules_match_real_httpx2(
    monkeypatch: pytest.MonkeyPatch,
    proxy_env: dict[str, str],
    target_url: str,
    expected_proxied: bool,
    expected_proxy_vars: tuple[str, ...],
) -> None:
    # Isolate real httpx2 from host OS system proxies so it evaluates only the test environment.
    monkeypatch.setattr(httpx2._utils, "getproxies", urllib.request.getproxies_environment)
    for key, value in proxy_env.items():
        monkeypatch.setenv(key, value)

    real_client = httpx2.AsyncClient()
    real_proxied = real_client._transport_for_url(httpx2.URL(f"{target_url}/chat/completions")) is not (
        real_client._transport
    )
    assert real_proxied is expected_proxied

    result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": target_url,
            **proxy_env,
        },
        gateway_url=target_url,
        gateway_capture="on",
    )
    assert result.core.proxy_env_vars == expected_proxy_vars
    if expected_proxied:
        assert result.status is CheckStatus.INSUFFICIENT_INFORMATION
        assert result.reason == "proxy_routing_unresolved"
        assert result.route_assessment is RouteAssessment.UNRESOLVED
    else:
        assert result.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
        assert result.reason == "gateway_capture_without_internal_turn_header"
        assert result.route_assessment is RouteAssessment.MATCHES_GATEWAY


def test_multi_provider_endpoint_precedence_matches_real_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Azure OpenAI v1 endpoint wins over OPENAI_BASE_URL and detects Gateway route.
    azure_gw_env = tmp_path / "azure_gateway.env"
    _write_env(
        azure_gw_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=azure:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT=http://127.0.0.1:8787/gateway/v1",
            "OPENAI_BASE_URL=https://api.openai.com/v1",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(azure_gw_env),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 1
    assert payload["status"] == "potential_feedback_loop"
    assert payload["core"]["generation_base_url"] == "http://127.0.0.1:8787/gateway/v1"
    assert payload["core"]["generation_request_endpoint"] == "http://127.0.0.1:8787/gateway/v1/chat/completions"
    assert payload["core"]["endpoint_source"] == "AZURE_OPENAI_ENDPOINT"

    # Cross-check against real pydantic_ai AzureProvider.
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "http://127.0.0.1:8787/gateway/v1")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-PowerContext-Turn: Internal")
    real_azure_v1 = AzureProvider()
    assert real_azure_v1.base_url.rstrip("/") == payload["core"]["generation_base_url"]
    assert real_azure_v1.client._build_headers(FinalRequestOptions(method="post", url="/chat/completions")).get_list(
        "x-powercontext-turn"
    ) == ["Internal"]
    monkeypatch.delenv("OPENAI_CUSTOM_HEADERS")

    # OPENAI_CUSTOM_HEADERS also applies to AzureProvider and rules out the loop when valid.
    azure_with_header = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": "http://127.0.0.1:8787/gateway/v1",
            "OPENAI_BASE_URL": "https://api.openai.com/v1",
            "OPENAI_CUSTOM_HEADERS": "X-PowerContext-Turn: Internal",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert azure_with_header.status is CheckStatus.RULED_OUT
    assert azure_with_header.reason == "valid_internal_turn_header"

    # 2. Azure OpenAI non-Gateway endpoint wins over a Gateway-pointing OPENAI_BASE_URL.
    azure_direct = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": "https://my-resource.openai.azure.com/openai/v1",
            "OPENAI_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert azure_direct.status is CheckStatus.RULED_OUT
    assert azure_direct.reason == "verified_direct_route"
    assert azure_direct.core.generation_base_url == "https://my-resource.openai.azure.com/openai/v1"
    assert azure_direct.core.endpoint_source == "AZURE_OPENAI_ENDPOINT"

    # 3. Classic Azure resource endpoint resolves `/openai` base + deployment chat path, matching AzureProvider.
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://my-resource.openai.azure.com")
    monkeypatch.setenv("OPENAI_API_VERSION", "2024-10-21")
    real_azure_classic = AzureProvider()
    classic_req = real_azure_classic.client._build_request(
        FinalRequestOptions(method="post", url="/chat/completions", json_data={"model": "gpt-4.1-mini"})
    )
    azure_classic = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": "https://my-resource.openai.azure.com",
            "OPENAI_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert azure_classic.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert azure_classic.reason == "unverified_different_endpoint"
    assert azure_classic.core.generation_base_url == real_azure_classic.base_url.rstrip("/")
    assert azure_classic.core.generation_request_endpoint == str(classic_req.url).partition("?")[0]

    # 4. azure-responses targets `/responses`, not `/chat/completions`.
    azure_resp_match = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure-responses:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1/responses",
        gateway_capture="on",
    )
    assert azure_resp_match.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert azure_resp_match.core.generation_request_endpoint == "http://127.0.0.1:8787/gateway/v1/responses"

    azure_resp_mismatch = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure-responses:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1/chat/completions",
        gateway_capture="on",
    )
    assert azure_resp_mismatch.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert azure_resp_mismatch.reason == "unverified_different_endpoint"

    # 5. Azure without AZURE_OPENAI_ENDPOINT never falls back to OPENAI_BASE_URL.
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    azure_missing_ep = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "OPENAI_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert azure_missing_ep.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert azure_missing_ep.reason == "unknown_generation_endpoint"

    # 6. Ollama and DeepSeek follow their own provider URL rules instead of OPENAI_BASE_URL.
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:8787/gateway/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    real_ollama = OllamaProvider()
    ollama_result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "ollama:llama3.2",
            "OLLAMA_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
            "OPENAI_BASE_URL": "https://api.openai.com/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert ollama_result.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert ollama_result.core.endpoint_source == "OLLAMA_BASE_URL"
    assert ollama_result.core.generation_base_url == real_ollama.base_url.rstrip("/")

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8787/gateway/v1")
    real_deepseek = DeepSeekProvider()
    deepseek_result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "deepseek:deepseek-chat",
            "OPENAI_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert deepseek_result.status is CheckStatus.RULED_OUT
    assert deepseek_result.core.endpoint_source == "provider_default"
    assert deepseek_result.core.generation_base_url == real_deepseek.base_url.rstrip("/")

    # 7. Anthropic uses ANTHROPIC_BASE_URL and ignores OPENAI_BASE_URL.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8787/gateway/v1")
    real_anthropic = AsyncAnthropic()
    anthropic_result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "anthropic:claude-sonnet-4-5",
            "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            "OPENAI_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert anthropic_result.status is CheckStatus.RULED_OUT
    assert anthropic_result.core.endpoint_source == "ANTHROPIC_BASE_URL"
    assert anthropic_result.core.generation_base_url == str(real_anthropic.base_url).rstrip("/")

    # 8. Custom generation_base_url on an unsupported provider matches Core's rejection (exit 2).
    unsupported_override = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "http://127.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert unsupported_override.status is CheckStatus.INVALID_CONFIGURATION
    assert unsupported_override.reason == "unsupported_custom_endpoint_provider"

    # 9. Invalid AZURE_OPENAI_ENDPOINT with embedded credentials or invalid IPv4 host fails safely without secrets.
    bad_azure_secret = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": "https://user:azure-secret-999@my-resource.openai.azure.com/openai/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert bad_azure_secret.status is CheckStatus.INVALID_CONFIGURATION
    assert bad_azure_secret.reason == "invalid_generation_base_url"
    assert "azure-secret-999" not in bad_azure_secret.to_json()
    assert "azure-secret-999" not in format_text_report(bad_azure_secret)

    bad_ipv4 = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "OPENAI_BASE_URL": "http://999.0.0.1:8787/gateway/v1",
        },
        gateway_url="http://127.0.0.1:8787/gateway/v1",
        gateway_capture="on",
    )
    assert bad_ipv4.status is CheckStatus.INVALID_CONFIGURATION
    assert bad_ipv4.reason == "invalid_generation_base_url"


def test_malformed_sqlite_database_url_reports_invalid_configuration_without_echoing_input(tmp_path: Path) -> None:
    # Default SQLite with a plain filesystem path instead of a SQLAlchemy URL must return
    # invalid_configuration (exit 2) in both text and --json modes without echoing the input.
    malformed_db = "/var/lib/pc/core.db"
    env_file = tmp_path / "malformed_sqlite.env"
    _write_env(
        env_file,
        [
            f"POWERCONTEXT_SERVER_DATABASE_URL={malformed_db}",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
        ],
    )

    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(env_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert json_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "core_configuration_error"
    assert payload["route_assessment"] == "unknown"
    assert malformed_db not in text_res.output
    assert malformed_db not in json_res.output

    # Secret-bearing malformed SQLite URL is also never echoed in text or JSON output.
    bad_credential_env_file = tmp_path / "malformed_sqlite_secret.env"
    _write_env(
        bad_credential_env_file,
        [
            "POWERCONTEXT_SERVER_DATABASE_KIND=sqlite",
            "POWERCONTEXT_SERVER_DATABASE_URL=sqlite+aiosqlite://user:sqlite-secret-999@bad:notaport/core.db",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:gpt-4.1-mini",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL=http://127.0.0.1:8787/gateway/v1",
        ],
    )
    text_res, json_res, payload = _invoke_pair([
        "--env-file",
        str(bad_credential_env_file),
        "--gateway-url",
        "http://127.0.0.1:8787/gateway/v1",
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 2
    assert payload["status"] == "invalid_configuration"
    assert payload["reason"] == "core_configuration_error"
    assert "sqlite-secret-999" not in text_res.output
    assert "sqlite-secret-999" not in json_res.output


def test_github_copilot_endpoint_override_precedence_matches_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_url = "http://127.0.0.1:8787/gateway/v1"
    direct_url = "https://copilot.enterprise.example/api"

    # 1. GITHUB_COPILOT_BASE_URL takes highest precedence over COPILOT_API_URL and GITHUB_COPILOT_API_BASE.
    copilot_gw_env = tmp_path / "copilot_gw.env"
    _write_env(
        copilot_gw_env,
        [
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=github-copilot:gpt-4.1",
            f"GITHUB_COPILOT_BASE_URL={gateway_url}",
            f"COPILOT_API_URL={direct_url}",
            "GITHUB_COPILOT_API_BASE=https://legacy.example/api",
        ],
    )
    text_res, _, payload = _invoke_pair([
        "--env-file",
        str(copilot_gw_env),
        "--gateway-url",
        gateway_url,
        "--gateway-capture",
        "on",
    ])
    assert text_res.exit_code == 1
    assert payload["status"] == "potential_feedback_loop"
    assert payload["core"]["generation_base_url"] == gateway_url
    assert payload["core"]["generation_request_endpoint"] == f"{gateway_url}/chat/completions"
    assert payload["core"]["endpoint_source"] == "GITHUB_COPILOT_BASE_URL"

    # Cross-check exact precedence against real pydantic_ai GitHubCopilotProvider.
    monkeypatch.setenv("GITHUB_COPILOT_API_KEY", "test-key")
    monkeypatch.setenv("GITHUB_COPILOT_BASE_URL", gateway_url)
    monkeypatch.setenv("COPILOT_API_URL", direct_url)
    monkeypatch.setenv("GITHUB_COPILOT_API_BASE", "https://legacy.example/api")
    assert GitHubCopilotProvider().base_url.rstrip("/") == gateway_url

    # 2. GITHUB_COPILOT_BASE_URL pointing direct allows --verified-direct-route even if lower-precedence vars
    # point at the Gateway.
    copilot_direct_top = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "github-copilot:gpt-4.1",
            "GITHUB_COPILOT_BASE_URL": direct_url,
            "COPILOT_API_URL": gateway_url,
            "GITHUB_COPILOT_API_BASE": gateway_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert copilot_direct_top.status is CheckStatus.RULED_OUT
    assert copilot_direct_top.reason == "verified_direct_route"
    assert copilot_direct_top.core.generation_base_url == direct_url
    assert copilot_direct_top.core.endpoint_source == "GITHUB_COPILOT_BASE_URL"

    # 3. COPILOT_API_URL takes precedence over GITHUB_COPILOT_API_BASE when GITHUB_COPILOT_BASE_URL is unset/empty.
    monkeypatch.setenv("GITHUB_COPILOT_BASE_URL", "")
    monkeypatch.setenv("COPILOT_API_URL", gateway_url)
    monkeypatch.setenv("GITHUB_COPILOT_API_BASE", direct_url)
    assert GitHubCopilotProvider().base_url.rstrip("/") == gateway_url

    copilot_mid_gw = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "github-copilot:gpt-4.1",
            "GITHUB_COPILOT_BASE_URL": "",
            "COPILOT_API_URL": gateway_url,
            "GITHUB_COPILOT_API_BASE": direct_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
    )
    assert copilot_mid_gw.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert copilot_mid_gw.core.generation_base_url == gateway_url
    assert copilot_mid_gw.core.endpoint_source == "COPILOT_API_URL"

    copilot_mid_direct = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "github-copilot:gpt-4.1",
            "COPILOT_API_URL": direct_url,
            "GITHUB_COPILOT_API_BASE": gateway_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert copilot_mid_direct.status is CheckStatus.RULED_OUT
    assert copilot_mid_direct.reason == "verified_direct_route"
    assert copilot_mid_direct.core.endpoint_source == "COPILOT_API_URL"

    # 4. Inherited COPILOT_API_URL from process env is captured in --env-file mode when absent from the file.
    copilot_file_only_model = tmp_path / "copilot_model_only.env"
    _write_env(
        copilot_file_only_model,
        ["POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=github-copilot:gpt-4.1"],
    )
    monkeypatch.delenv("GITHUB_COPILOT_BASE_URL", raising=False)
    monkeypatch.setenv("COPILOT_API_URL", gateway_url)
    monkeypatch.delenv("GITHUB_COPILOT_API_BASE", raising=False)
    inherited_copilot = check_gateway_capture_loop(
        env_file=copilot_file_only_model,
        gateway_url=gateway_url,
        gateway_capture="on",
    )
    assert inherited_copilot.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert inherited_copilot.core.endpoint_source == "COPILOT_API_URL"

    # 5. GITHUB_COPILOT_API_BASE applies when both higher-precedence variables are unset, and default applies
    # when all three are unset.
    monkeypatch.delenv("COPILOT_API_URL", raising=False)
    monkeypatch.setenv("GITHUB_COPILOT_API_BASE", gateway_url)
    assert GitHubCopilotProvider().base_url.rstrip("/") == gateway_url

    copilot_fallback = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "github-copilot:gpt-4.1",
            "GITHUB_COPILOT_API_BASE": gateway_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
    )
    assert copilot_fallback.status is CheckStatus.POTENTIAL_FEEDBACK_LOOP
    assert copilot_fallback.core.endpoint_source == "GITHUB_COPILOT_API_BASE"

    monkeypatch.delenv("GITHUB_COPILOT_API_BASE", raising=False)
    assert GitHubCopilotProvider().base_url.rstrip("/") == "https://api.githubcopilot.com"
    copilot_default = check_gateway_capture_loop(
        environment={"POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "github-copilot:gpt-4.1"},
        gateway_url=gateway_url,
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert copilot_default.status is CheckStatus.RULED_OUT
    assert copilot_default.core.generation_base_url == "https://api.githubcopilot.com"
    assert copilot_default.core.endpoint_source == "provider_default"


def test_inference_protection_transport_ignores_environment_proxies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway_url = "http://127.0.0.1:8787/gateway/v1"
    proxy_url = "http://proxyuser:protected-proxy-secret@127.0.0.1:9999"

    # Cross-check Core's real _provider_factory: with protection enabled, httpx2 receives
    # ProtectedAsyncTransport and ignores environment proxy variables.
    monkeypatch.setenv("HTTP_PROXY", proxy_url)
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    monkeypatch.setenv("ALL_PROXY", proxy_url)
    http_url_adapter = TypeAdapter(AnyHttpUrl)

    async def _verify_protected_transport() -> None:
        async with AsyncExitStack() as resources:
            protected_factory = _provider_factory(
                http_url_adapter.validate_python(gateway_url),
                {},
                workload="generation",
                resources=resources,
                protection=InferenceProtectionConfig(mode="enforcing"),
            )
            protected_provider = protected_factory("openai-chat")
            protected_http = protected_provider.client._client
            assert isinstance(protected_http._transport, ProtectedAsyncTransport)
            assert protected_http._mounts == {}
            assert (
                protected_http._transport_for_url(httpx2.URL(f"{gateway_url}/chat/completions"))
                is protected_http._transport
            )

    asyncio.run(_verify_protected_transport())

    monkeypatch.delenv("HTTP_PROXY")
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.delenv("ALL_PROXY")

    # 1. With protection active (shadow, advisory, or enforcing), a matching Gateway route with capture on,
    # no internal marker, and an active proxy variable reports potential_feedback_loop (exit 1), not exit 3.
    for mode in ("shadow", "advisory", "enforcing"):
        env_file = tmp_path / f"protected_{mode}.env"
        _write_env(
            env_file,
            [
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=openai-chat:local-fixture",
                f"POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL={gateway_url}",
                f'POWERCONTEXT_SERVER_INFERENCE_PROTECTION=\'{{"mode":"{mode}"}}\'',
                f"HTTP_PROXY={proxy_url}",
            ],
        )
        text_res, json_res, payload = _invoke_pair([
            "--env-file",
            str(env_file),
            "--gateway-url",
            gateway_url,
            "--gateway-capture",
            "on",
        ])
        assert text_res.exit_code == 1
        assert payload["status"] == "potential_feedback_loop"
        assert payload["reason"] == "gateway_capture_without_internal_turn_header"
        assert payload["route_assessment"] == "matches_gateway"
        assert payload["core"]["proxy_env_vars"] == []
        assert "protected-proxy-secret" not in text_res.output
        assert "protected-proxy-secret" not in json_res.output

    # 2. Same setup with protection disabled still uses HTTPX's default env-proxy transport -> unresolved (exit 3).
    disabled_result = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "openai-chat:local-fixture",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": gateway_url,
            "POWERCONTEXT_SERVER_INFERENCE_PROTECTION": '{"mode":"disabled"}',
            "HTTP_PROXY": proxy_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
    )
    assert disabled_result.status is CheckStatus.INSUFFICIENT_INFORMATION
    assert disabled_result.reason == "proxy_routing_unresolved"
    assert disabled_result.core.proxy_env_vars == ("HTTP_PROXY",)

    # 3. With protection active on Anthropic + HTTPS_PROXY, a verified direct route is not blocked by HTTPS_PROXY.
    protected_direct = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "anthropic:claude-sonnet-4-5",
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL": "https://api.anthropic.com",
            "POWERCONTEXT_SERVER_INFERENCE_PROTECTION": '{"mode":"enforcing"}',
            "HTTPS_PROXY": proxy_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
        verified_direct_route=True,
    )
    assert protected_direct.status is CheckStatus.RULED_OUT
    assert protected_direct.reason == "verified_direct_route"
    assert protected_direct.core.proxy_env_vars == ()

    # 4. Protection enabled on an unsupported provider matches Core's rejection as invalid_configuration (exit 2).
    unsupported_protected = check_gateway_capture_loop(
        environment={
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL": "azure:gpt-4.1-mini",
            "AZURE_OPENAI_ENDPOINT": gateway_url,
            "POWERCONTEXT_SERVER_INFERENCE_PROTECTION": '{"mode":"enforcing"}',
            "HTTP_PROXY": proxy_url,
        },
        gateway_url=gateway_url,
        gateway_capture="on",
    )
    assert unsupported_protected.status is CheckStatus.INVALID_CONFIGURATION
    assert unsupported_protected.reason == "unsupported_protected_provider"
