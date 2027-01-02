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

"""Offline, read-only check for potential Gateway capture feedback loops."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import httpx2
from pydantic import SecretStr, ValidationError
from pydantic_ai.models import parse_model_id
from pydantic_settings import SettingsError
from sqlalchemy.exc import ArgumentError

from powercontext.env_file import EnvironmentFileError
from powercontext.server.configuration import ServerConfigurationError, server_settings_context

CHECKED_ROUTE_BACKGROUND_GENERATION = "background_generation"
TURN_HEADER_NAME = "X-PowerContext-Turn"
_TURN_HEADER_CANONICAL = "x-powercontext-turn"
_MAX_URL_LENGTH = 2048
_MAX_TURN_HEADER_LENGTH = 256
_LIMITATION_SCOPE_ONLY = "This check applies only to the Core background generation route."
_LIMITATION_FINDING_SCOPE = "This finding applies only to the checked Core background generation route."
_GATEWAY_MODEL_PATHS = frozenset({
    "/gateway/v1",
    "/gateway/v1/chat/completions",
    "/gateway/v1/responses",
})
_RELEVANT_PROXY_SCHEMES = frozenset({"http", "https", "all", "no"})


@dataclass(frozen=True, slots=True)
class _ProviderSpec:
    """Endpoint and SDK header resolution metadata matching Core and `pydantic_ai` providers."""

    base_url_envs: tuple[str, ...] = ()
    default_base_url: str | None = None
    request_path: str | None = None
    custom_headers_env: str | None = None
    supports_custom_endpoint_override: bool = False


def _openai_sdk_provider(
    *,
    base_url_env: str | tuple[str, ...] | None = None,
    default_base_url: str | None = None,
    request_path: str = "/chat/completions",
    supports_custom_endpoint_override: bool = False,
) -> _ProviderSpec:
    base_url_envs = () if base_url_env is None else (base_url_env,) if isinstance(base_url_env, str) else base_url_env
    return _ProviderSpec(
        base_url_envs=base_url_envs,
        default_base_url=default_base_url,
        request_path=request_path,
        custom_headers_env="OPENAI_CUSTOM_HEADERS",
        supports_custom_endpoint_override=supports_custom_endpoint_override,
    )


_OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"

_PROVIDER_SPECS: dict[str, _ProviderSpec] = {
    # OpenAI and Anthropic support explicit Core generation_base_url / generation_headers overrides.
    "openai": _openai_sdk_provider(
        base_url_env="OPENAI_BASE_URL",
        default_base_url=_OPENAI_DEFAULT_BASE_URL,
        request_path="/responses",
        supports_custom_endpoint_override=True,
    ),
    "openai-chat": _openai_sdk_provider(
        base_url_env="OPENAI_BASE_URL",
        default_base_url=_OPENAI_DEFAULT_BASE_URL,
        supports_custom_endpoint_override=True,
    ),
    "openai-responses": _openai_sdk_provider(
        base_url_env="OPENAI_BASE_URL",
        default_base_url=_OPENAI_DEFAULT_BASE_URL,
        request_path="/responses",
        supports_custom_endpoint_override=True,
    ),
    "anthropic": _ProviderSpec(
        base_url_envs=("ANTHROPIC_BASE_URL",),
        default_base_url=_ANTHROPIC_DEFAULT_BASE_URL,
        request_path="/v1/messages",
        custom_headers_env="ANTHROPIC_CUSTOM_HEADERS",
        supports_custom_endpoint_override=True,
    ),
    # Azure OpenAI resolves AZURE_OPENAI_ENDPOINT (never OPENAI_BASE_URL) and uses AsyncOpenAI / AsyncAzureOpenAI.
    "azure": _openai_sdk_provider(base_url_env="AZURE_OPENAI_ENDPOINT"),
    "azure-responses": _openai_sdk_provider(base_url_env="AZURE_OPENAI_ENDPOINT", request_path="/responses"),
    # Providers whose base URL comes from their own environment variable (taking precedence over OPENAI_BASE_URL).
    "ollama": _openai_sdk_provider(base_url_env="OLLAMA_BASE_URL"),
    "vllm": _openai_sdk_provider(base_url_env="VLLM_BASE_URL"),
    "moonshotai": _openai_sdk_provider(
        base_url_env="MOONSHOTAI_BASE_URL", default_base_url="https://api.moonshot.ai/v1"
    ),
    "sambanova": _openai_sdk_provider(
        base_url_env="SAMBANOVA_BASE_URL", default_base_url="https://api.sambanova.ai/v1"
    ),
    "github-copilot": _openai_sdk_provider(
        base_url_env=("GITHUB_COPILOT_BASE_URL", "COPILOT_API_URL", "GITHUB_COPILOT_API_BASE"),
        default_base_url="https://api.githubcopilot.com",
    ),
    "system-one": _ProviderSpec(base_url_envs=("SYSTEM_ONE_BASE_URL",)),
    # Providers with fixed endpoints in Core or pydantic_ai (ignoring OPENAI_BASE_URL).
    "deepseek": _openai_sdk_provider(default_base_url="https://api.deepseek.com"),
    "qwen": _openai_sdk_provider(default_base_url="https://api.qwen.ai/compatible-mode/v1"),
    "kimi": _openai_sdk_provider(default_base_url="https://api.kimi.com/coding/v1"),
    "grok": _openai_sdk_provider(default_base_url="https://api.x.ai/v1", request_path="/responses"),
    "openai-codex": _openai_sdk_provider(
        default_base_url="https://chatgpt.com/backend-api/codex", request_path="/responses"
    ),
    "openrouter": _openai_sdk_provider(default_base_url="https://openrouter.ai/api/v1"),
    "cerebras": _openai_sdk_provider(default_base_url="https://api.cerebras.ai/v1"),
    "fireworks": _openai_sdk_provider(default_base_url="https://api.fireworks.ai/inference/v1"),
    "together": _openai_sdk_provider(default_base_url="https://api.together.xyz/v1"),
    "nebius": _openai_sdk_provider(default_base_url="https://api.studio.nebius.com/v1"),
    "ovhcloud": _openai_sdk_provider(default_base_url="https://oai.endpoints.kepler.ai.cloud.ovh.net/v1"),
    "alibaba": _openai_sdk_provider(default_base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    "crusoe": _openai_sdk_provider(default_base_url="https://api.inference.crusoecloud.com/v1"),
    "meta": _openai_sdk_provider(default_base_url="https://api.meta.ai/v1", request_path="/responses"),
    "vercel": _openai_sdk_provider(default_base_url="https://ai-gateway.vercel.sh/v1"),
    "zai": _openai_sdk_provider(default_base_url="https://api.z.ai/api/paas/v4"),
}

_RELEVANT_EXACT_ENV_VARS = frozenset(
    {"REQUEST_METHOD"}
    | {env_name for spec in _PROVIDER_SPECS.values() for env_name in spec.base_url_envs}
    | {spec.custom_headers_env for spec in _PROVIDER_SPECS.values() if spec.custom_headers_env is not None}
)


class CheckStatus(StrEnum):
    """Top-level outcome of a Gateway capture feedback loop check."""

    POTENTIAL_FEEDBACK_LOOP = "potential_feedback_loop"
    RULED_OUT = "ruled_out"
    INSUFFICIENT_INFORMATION = "insufficient_information"
    INVALID_CONFIGURATION = "invalid_configuration"


class GatewayCaptureSetting(StrEnum):
    """Operator-supplied Gateway capture setting (`PC_GATEWAY_SEDIMENT`)."""

    ON = "on"
    OFF = "off"
    UNKNOWN = "unknown"


class TurnHeaderStatus(StrEnum):
    """Validation result for `X-PowerContext-Turn`, matching `pc-gateway` ingress rules."""

    ABSENT = "absent"
    VALID_INTERNAL = "valid_internal"
    INVALID = "invalid"


class RouteAssessment(StrEnum):
    """Relationship between Core's background generation route and the supplied Gateway."""

    MATCHES_GATEWAY = "matches_gateway"
    VERIFIED_DIRECT = "verified_direct"
    UNRESOLVED = "unresolved"
    UNKNOWN = "unknown"


EXIT_CODES: dict[CheckStatus, int] = {
    CheckStatus.RULED_OUT: 0,
    CheckStatus.POTENTIAL_FEEDBACK_LOOP: 1,
    CheckStatus.INVALID_CONFIGURATION: 2,
    CheckStatus.INSUFFICIENT_INFORMATION: 3,
}


@dataclass(frozen=True, slots=True)
class NormalizedEndpoint:
    """Normalized HTTP(S) endpoint without credentials, query, fragment, or trailing slash."""

    scheme: str
    host: str
    port: int
    path: str

    @property
    def canonical_url(self) -> str:
        formatted_host = f"[{self.host}]" if ":" in self.host else self.host
        default_port = 80 if self.scheme == "http" else 443
        authority = formatted_host if self.port == default_port else f"{formatted_host}:{self.port}"
        return f"{self.scheme}://{authority}{self.path}"

    def with_path_suffix(self, suffix: str) -> NormalizedEndpoint:
        normalized_suffix = suffix.rstrip("/")
        if not normalized_suffix.startswith("/"):
            normalized_suffix = f"/{normalized_suffix}"
        return NormalizedEndpoint(
            scheme=self.scheme,
            host=self.host,
            port=self.port,
            path=f"{self.path}{normalized_suffix}",
        )


@dataclass(frozen=True, slots=True)
class CoreRouteSummary:
    """Non-secret summary of Core's resolved background generation route."""

    config_source: str
    generation_model: str | None = None
    generation_base_url: str | None = None
    generation_request_endpoint: str | None = None
    endpoint_source: str | None = None
    turn_header: TurnHeaderStatus | None = None
    proxy_env_vars: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GatewayTargetSummary:
    """Non-secret summary of the operator-supplied Gateway target."""

    endpoint: str | None = None
    capture: GatewayCaptureSetting = GatewayCaptureSetting.UNKNOWN


@dataclass(frozen=True, slots=True)
class GatewayLoopCheckResult:
    """Structured result shared identically by text and JSON outputs."""

    status: CheckStatus
    reason: str
    summary: str
    checked_route: str
    route_assessment: RouteAssessment
    core: CoreRouteSummary
    gateway: GatewayTargetSummary
    operator_actions: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "summary": self.summary,
            "checked_route": self.checked_route,
            "route_assessment": self.route_assessment.value,
            "core": {
                "config_source": self.core.config_source,
                "generation_model": self.core.generation_model,
                "generation_base_url": self.core.generation_base_url,
                "generation_request_endpoint": self.core.generation_request_endpoint,
                "endpoint_source": self.core.endpoint_source,
                "turn_header": None if self.core.turn_header is None else self.core.turn_header.value,
                "proxy_env_vars": list(self.core.proxy_env_vars),
            },
            "gateway": {
                "endpoint": self.gateway.endpoint,
                "capture": self.gateway.capture.value,
            },
            "operator_actions": list(self.operator_actions),
            "limitations": list(self.limitations),
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), indent=2)


@dataclass(frozen=True, slots=True)
class _ResolvedCoreRoute:
    """Internal resolved Core background generation route passed to route classification."""

    base_endpoint: NormalizedEndpoint | None
    request_endpoint: NormalizedEndpoint | None
    turn_header: TurnHeaderStatus
    proxy_vars: tuple[str, ...]
    summary: CoreRouteSummary


def _result(
    *,
    status: CheckStatus,
    reason: str,
    summary: str,
    route_assessment: RouteAssessment,
    core: CoreRouteSummary,
    gateway: GatewayTargetSummary,
    operator_actions: tuple[str, ...] = (),
    limitations: tuple[str, ...] = (_LIMITATION_FINDING_SCOPE,),
) -> GatewayLoopCheckResult:
    return GatewayLoopCheckResult(
        status=status,
        reason=reason,
        summary=summary,
        checked_route=CHECKED_ROUTE_BACKGROUND_GENERATION,
        route_assessment=route_assessment,
        core=core,
        gateway=gateway,
        operator_actions=operator_actions,
        limitations=limitations,
    )


def conflicting_config_sources_result(
    *,
    summary: str,
    action: str,
    config_source: str = "invalid",
) -> GatewayLoopCheckResult:
    """Build a structured `invalid_configuration` result for mutually exclusive config source flags."""

    return _result(
        status=CheckStatus.INVALID_CONFIGURATION,
        reason="conflicting_config_sources",
        summary=summary,
        route_assessment=RouteAssessment.UNKNOWN,
        core=CoreRouteSummary(config_source=config_source),
        gateway=GatewayTargetSummary(),
        operator_actions=(action,),
        limitations=(_LIMITATION_SCOPE_ONLY,),
    )


# ---------------------------------------------------------------------------
# Endpoint normalization, matching, and `X-PowerContext-Turn` validation
# ---------------------------------------------------------------------------


def normalize_endpoint_url(raw_url: str, *, label: str) -> NormalizedEndpoint:
    """Validate and normalize an HTTP(S) URL without exposing raw values or credentials."""

    candidate = raw_url.strip()
    if not candidate or len(candidate) > _MAX_URL_LENGTH:
        raise ValueError(f"{label} must be a non-empty HTTP(S) URL")  # noqa: TRY003
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in candidate):
        raise ValueError(f"{label} must not contain whitespace or control characters")  # noqa: TRY003
    try:
        parts = urlsplit(candidate)
    except ValueError as error:
        raise ValueError(f"{label} is not a valid HTTP(S) URL") from error  # noqa: TRY003
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"{label} must use http or https")  # noqa: TRY003
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError(f"{label} must not contain embedded credentials, query, or fragment")  # noqa: TRY003
    if not parts.hostname:
        raise ValueError(f"{label} must include a hostname")  # noqa: TRY003
    try:
        explicit_port = parts.port
    except ValueError as error:
        raise ValueError(f"{label} has an invalid port") from error  # noqa: TRY003
    if explicit_port == 0:
        raise ValueError(f"{label} port must be between 1 and 65535")  # noqa: TRY003
    port = explicit_port if explicit_port is not None else (80 if scheme == "http" else 443)
    host = parts.hostname.lower()
    with suppress(ValueError):
        host = str(ip_address(host))
    path = parts.path[:-1] if parts.path.endswith("/") and not parts.path.endswith("//") else parts.path
    normalized = NormalizedEndpoint(scheme=scheme, host=host, port=port, path=path)
    try:
        httpx2.URL(normalized.canonical_url)
    except httpx2.InvalidURL as error:
        raise ValueError(f"{label} is not a valid HTTP(S) URL") from error  # noqa: TRY003
    return normalized


def _is_valid_gateway_id(value: str) -> bool:
    """Match `pc-gateway-app` `valid_id`: 1..=256 ASCII graphic bytes (`0x21..=0x7E`)."""

    return 1 <= len(value) <= _MAX_TURN_HEADER_LENGTH and all(0x21 <= ord(ch) <= 0x7E for ch in value)


def validate_turn_header(
    headers: Mapping[str, str | SecretStr] | Sequence[tuple[str, str | SecretStr]],
) -> TurnHeaderStatus:
    """Validate `X-PowerContext-Turn` identically to `pc-gateway-app` `internal_turn`."""

    items: Iterable[tuple[str, str | SecretStr]] = (
        cast("Mapping[str, str | SecretStr]", headers).items() if isinstance(headers, Mapping) else headers
    )
    matched: list[str] = []
    for name, value in items:
        if name.isascii() and name.lower() == _TURN_HEADER_CANONICAL:
            raw = value.get_secret_value() if isinstance(value, SecretStr) else value
            matched.append(raw)
    if not matched:
        return TurnHeaderStatus.ABSENT
    if len(matched) > 1:
        return TurnHeaderStatus.INVALID
    value = matched[0]
    if not _is_valid_gateway_id(value):
        return TurnHeaderStatus.INVALID
    if value.lower() == "internal":
        return TurnHeaderStatus.VALID_INTERNAL
    return TurnHeaderStatus.INVALID


def parse_gateway_capture(value: str | GatewayCaptureSetting | None) -> GatewayCaptureSetting:
    """Parse the operator-supplied Gateway capture setting without echoing invalid input."""

    if value is None:
        return GatewayCaptureSetting.UNKNOWN
    if isinstance(value, GatewayCaptureSetting):
        return value
    normalized = value.strip().lower()
    if normalized == "on":
        return GatewayCaptureSetting.ON
    if normalized == "off":
        return GatewayCaptureSetting.OFF
    if normalized == "unknown":
        return GatewayCaptureSetting.UNKNOWN
    raise ValueError("Gateway capture setting must be one of: on, off, unknown")  # noqa: TRY003


def endpoints_match(
    core_base: NormalizedEndpoint,
    core_request: NormalizedEndpoint | None,
    gateway: NormalizedEndpoint,
) -> bool:
    """Return whether Core's background generation route matches the supplied Gateway endpoint."""

    if core_base == gateway:
        return True
    if core_request is not None and core_request == gateway:
        return True
    return (
        gateway.path == ""
        and (gateway.scheme, gateway.host, gateway.port) == (core_base.scheme, core_base.host, core_base.port)
        and core_base.path in _GATEWAY_MODEL_PATHS
    )


# ---------------------------------------------------------------------------
# Provider and endpoint resolution (Core `server_settings_context` + `pydantic_ai`)
# ---------------------------------------------------------------------------


def _snapshot_relevant_env(env: Mapping[str, str]) -> dict[str, str]:
    """Capture only the non-Core provider and proxy variables relevant to route analysis."""

    snapshot: dict[str, str] = {}
    for name, value in env.items():
        if name in _RELEVANT_EXACT_ENV_VARS or (
            len(name) > 5
            and name[-6] == "_"
            and name[-5:].lower() == "proxy"
            and name[:-6].lower() in _RELEVANT_PROXY_SCHEMES
        ):
            snapshot[name] = value
    return snapshot


def _parse_sdk_custom_headers(raw: str | None) -> dict[str, str]:
    """Parse newline-delimited SDK custom headers matching OpenAI/Anthropic SDK behavior."""

    if raw is None:
        return {}
    merged: dict[str, tuple[str, str]] = {}
    for line in raw.split("\n"):
        colon = line.find(":")
        if colon >= 0:
            name = line[:colon].strip()
            value = line[colon + 1 :].strip()
            merged[name.lower()] = (name, value)
    return dict(merged.values())


def _effective_generation_headers(
    generation_model: str | None,
    generation_headers: Mapping[str, SecretStr],
    effective_env: Mapping[str, str],
) -> list[tuple[str, str | SecretStr]]:
    """Combine provider SDK custom-header env vars with dedicated generation headers."""

    provider, _ = parse_model_id(generation_model) if generation_model else (None, "")
    spec = _PROVIDER_SPECS.get(provider or "")
    sdk_env_name = None if spec is None else spec.custom_headers_env
    sdk_headers = _parse_sdk_custom_headers(effective_env.get(sdk_env_name) if sdk_env_name is not None else None)
    explicit_lower = {name.lower() for name in generation_headers}
    effective: list[tuple[str, str | SecretStr]] = [
        (name, value) for name, value in sdk_headers.items() if name.lower() not in explicit_lower
    ]
    effective.extend(generation_headers.items())
    return effective


def _resolve_azure_endpoint(
    raw_endpoint: str,
    *,
    provider: str,
    model_id: str,
) -> tuple[NormalizedEndpoint, NormalizedEndpoint]:
    """Resolve Azure OpenAI base URL and request endpoint matching `pydantic_ai.providers.azure.AzureProvider`."""

    normalized = normalize_endpoint_url(raw_endpoint, label="Core background generation base URL")
    request_suffix = "/responses" if provider == "azure-responses" else "/chat/completions"
    if normalized.path.endswith("/v1"):
        return normalized, normalized.with_path_suffix(request_suffix)
    if normalized.host.endswith(".models.ai.azure.com"):
        v1_base = normalized.with_path_suffix("/v1")
        return v1_base, v1_base.with_path_suffix(request_suffix)
    # Classic Azure resource endpoint (`AsyncAzureOpenAI`): base is `<endpoint>/openai`,
    # chat completions include `/deployments/<model>/chat/completions`, responses use `/openai/responses`.
    classic_base = normalized.with_path_suffix("/openai")
    if provider == "azure-responses":
        return classic_base, classic_base.with_path_suffix("/responses")
    deployment_path = f"/deployments/{model_id}/chat/completions" if model_id else "/chat/completions"
    return classic_base, classic_base.with_path_suffix(deployment_path)


def _resolve_generation_endpoint(
    generation_model: str,
    generation_base_url: str | None,
    effective_env: Mapping[str, str],
) -> tuple[NormalizedEndpoint | None, NormalizedEndpoint | None, str]:
    """Resolve Core's effective generation base URL, request endpoint, and source label."""

    provider, model_id = parse_model_id(generation_model)
    spec = _PROVIDER_SPECS.get(provider or "")

    if generation_base_url is not None:
        normalized_base = normalize_endpoint_url(generation_base_url, label="Core background generation base URL")
        request_endpoint = (
            normalized_base.with_path_suffix(spec.request_path)
            if spec is not None and spec.request_path is not None
            else None
        )
        return normalized_base, request_endpoint, "inference.generation_base_url"

    if spec is None:
        return None, None, "unknown"

    if provider in {"azure", "azure-responses"}:
        azure_raw = effective_env.get("AZURE_OPENAI_ENDPOINT", "").strip()
        if not azure_raw:
            return None, None, "unknown"
        base, request = _resolve_azure_endpoint(azure_raw, provider=provider, model_id=model_id)
        return base, request, "AZURE_OPENAI_ENDPOINT"

    raw_base_url: str | None = None
    source = "unknown"
    for env_name in spec.base_url_envs:
        env_base = effective_env.get(env_name, "").strip()
        if env_base:
            raw_base_url = env_base
            source = env_name
            break
    if raw_base_url is None and spec.default_base_url is not None:
        raw_base_url = spec.default_base_url
        source = "provider_default"
    if raw_base_url is None:
        return None, None, "unknown"

    normalized_base = normalize_endpoint_url(raw_base_url, label="Core background generation base URL")
    request_endpoint = normalized_base.with_path_suffix(spec.request_path) if spec.request_path is not None else None
    return normalized_base, request_endpoint, source


def _sanitize_configuration_error(error: ServerConfigurationError) -> str:
    """Produce a secret-free diagnostic for a Core configuration loading failure."""

    cause = error.cause
    if isinstance(cause, ValidationError):
        details: list[str] = []
        for problem in cause.errors(include_url=False, include_context=False, include_input=False):
            location = ".".join(str(part) for part in problem.get("loc", ()))
            message = str(problem.get("msg", "validation error"))
            details.append(f"{location}: {message}" if location else message)
        return f"Invalid Core configuration ({'; '.join(details)})" if details else "Invalid Core configuration"
    if isinstance(cause, EnvironmentFileError):
        return f"Invalid Core environment file: {cause}"
    if isinstance(cause, FileNotFoundError):
        return "Core environment file not found"
    if isinstance(cause, OSError):
        return f"Cannot read Core environment file: {cause.strerror or type(cause).__name__}"
    if isinstance(cause, SettingsError):
        return "Failed to parse Core environment settings; verify JSON syntax and field types"
    return "Invalid Core configuration"


# ---------------------------------------------------------------------------
# Outbound proxy classification (`httpx2` + `urllib.request.getproxies_environment`)
# ---------------------------------------------------------------------------


def _is_ipv4_hostname(hostname: str) -> bool:
    try:
        IPv4Address(hostname.split("/")[0])
    except ValueError:
        return False
    return True


def _is_ipv6_hostname(hostname: str) -> bool:
    try:
        IPv6Address(hostname.split("/")[0])
    except ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class _ProxyPattern:
    """Match URLs with the same rules and specificity order as `httpx2._utils.URLPattern`."""

    scheme: str
    host: str
    port: int | None
    host_regex: re.Pattern[str] | None

    @classmethod
    def parse(cls, pattern: str) -> _ProxyPattern:
        if pattern and ":" not in pattern:
            raise ValueError(f"Invalid proxy pattern: {pattern}")  # noqa: TRY003
        url = httpx2.URL(pattern)
        scheme = "" if url.scheme == "all" else url.scheme
        host = "" if url.host == "*" else url.host
        if not url.host or url.host == "*":
            host_regex: re.Pattern[str] | None = None
        elif url.host.startswith("*."):
            domain = re.escape(url.host[2:])
            host_regex = re.compile(rf"^.+\.{domain}$")
        elif url.host.startswith("*"):
            domain = re.escape(url.host[1:])
            host_regex = re.compile(rf"^(.+\.)?{domain}$")
        else:
            domain = re.escape(url.host)
            host_regex = re.compile(rf"^{domain}$")
        return cls(scheme=scheme, host=host, port=url.port, host_regex=host_regex)

    @property
    def priority(self) -> tuple[int, int, int]:
        port_priority = 0 if self.port is not None else 1
        host_priority = -len(self.host)
        scheme_priority = -len(self.scheme)
        return (port_priority, host_priority, scheme_priority)

    def matches(self, other: httpx2.URL) -> bool:
        if self.scheme and self.scheme != other.scheme:
            return False
        if self.host and self.host_regex is not None and not self.host_regex.match(other.host):
            return False
        return self.port is None or self.port == other.port


def _parse_proxy_environment(effective_env: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Parse proxy values and winning variable names matching `urllib.request.getproxies_environment`."""

    proxies: dict[str, str] = {}
    sources: dict[str, str] = {}
    entries: list[tuple[str, str, str]] = []
    for name, raw_value in effective_env.items():
        if len(name) > 5 and name[-6] == "_" and name[-5:].lower() == "proxy":
            scheme = name[:-6].lower()
            if scheme in _RELEVANT_PROXY_SCHEMES:
                value = raw_value.strip()
                entries.append((name, value, scheme))
                if value:
                    proxies[scheme] = value
                    sources[scheme] = name
    if "REQUEST_METHOD" in effective_env:
        proxies.pop("http", None)
        sources.pop("http", None)
    for name, value, scheme in entries:
        if name[-6:] == "_proxy":
            if value:
                proxies[scheme] = value
                sources[scheme] = name
            else:
                proxies.pop(scheme, None)
                sources.pop(scheme, None)
    return proxies, sources


def _no_proxy_mount_key(hostname: str) -> str:
    """Convert one `NO_PROXY` token into its `httpx2` mount key."""

    if "://" in hostname:
        return hostname
    if _is_ipv4_hostname(hostname):
        return f"all://{hostname}"
    if _is_ipv6_hostname(hostname):
        if "/" in hostname:
            addr, _, subnet = hostname.partition("/")
            return f"all://[{addr}]/{subnet}"
        return f"all://[{hostname}]"
    if hostname.lower() == "localhost":
        return f"all://{hostname}"
    return f"all://*{hostname}"


def _detect_active_proxy_env_vars(
    effective_env: Mapping[str, str],
    endpoint: NormalizedEndpoint,
) -> tuple[str, ...]:
    """Return active outbound proxy env var names (never values) for `endpoint`, matching `httpx2`."""

    proxies, sources = _parse_proxy_environment(effective_env)
    if endpoint.scheme not in proxies and "all" not in proxies:
        return ()

    mounts: dict[str, str | None] = {
        f"{scheme}://": sources[scheme] for scheme in ("http", "https", "all") if scheme in proxies
    }
    for raw_host in proxies.get("no", "").split(","):
        hostname = raw_host.strip()
        if hostname == "*":
            return ()
        if hostname:
            mounts[_no_proxy_mount_key(hostname)] = None

    parsed_mounts: list[tuple[_ProxyPattern, str | None]] = []
    for pattern_str, source_var in mounts.items():
        try:
            pattern = _ProxyPattern.parse(pattern_str)
        except (httpx2.InvalidURL, ValueError):
            # Ignore unparseable NO_PROXY entries so malformed bypass rules never mask an active proxy.
            continue
        parsed_mounts.append((pattern, source_var))
    parsed_mounts.sort(key=lambda item: item[0].priority)

    target_url = httpx2.URL(endpoint.canonical_url)
    for pattern, source_var in parsed_mounts:
        if pattern.matches(target_url):
            return () if source_var is None else (source_var,)
    return ()


# ---------------------------------------------------------------------------
# Route loading and classification
# ---------------------------------------------------------------------------


def _config_source_label(
    *,
    env_file: Path | None,
    environment: Mapping[str, str] | None,
    process_environment_overrides: bool,
) -> str:
    if env_file is not None:
        return "env_file_with_process_overrides" if process_environment_overrides else "env_file"
    if environment is not None:
        return "environment_mapping"
    return "process_environment"


def _load_core_route(
    *,
    config_source: str,
    env_file: Path | None,
    environment: Mapping[str, str] | None,
    process_environment_overrides: bool,
    gateway_summary: GatewayTargetSummary,
) -> _ResolvedCoreRoute | GatewayLoopCheckResult:
    empty_core = CoreRouteSummary(config_source=config_source)
    try:
        with server_settings_context(
            env_file=env_file,
            environment=environment,
            process_environment_overrides=process_environment_overrides,
        ) as settings:
            inference = settings.inference
            effective_env: Mapping[str, str] = _snapshot_relevant_env(os.environ)
    except (ServerConfigurationError, ArgumentError) as error:
        summary = (
            _sanitize_configuration_error(error)
            if isinstance(error, ServerConfigurationError)
            else "Invalid Core configuration (database.url: invalid database URL)"
        )
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="core_configuration_error",
            summary=summary,
            route_assessment=RouteAssessment.UNKNOWN,
            core=empty_core,
            gateway=gateway_summary,
            operator_actions=("Fix the Core configuration error and re-run the check.",),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    effective_headers = _effective_generation_headers(
        inference.generation_model,
        inference.generation_headers,
        effective_env,
    )
    turn_header_status = validate_turn_header(effective_headers)

    if inference.generation_model is None:
        return _result(
            status=CheckStatus.INSUFFICIENT_INFORMATION,
            reason="missing_generation_model",
            summary=(
                "Insufficient information: no Core background generation model is configured in the loaded settings."
            ),
            route_assessment=RouteAssessment.UNKNOWN,
            core=CoreRouteSummary(
                config_source=config_source,
                generation_model=None,
                endpoint_source=None,
                turn_header=turn_header_status,
            ),
            gateway=gateway_summary,
            operator_actions=(
                "Verify whether background generation is intentionally disabled for this Core deployment, "
                "or pass the environment file / process environment that configures "
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL.",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    provider, _ = parse_model_id(inference.generation_model)
    spec = _PROVIDER_SPECS.get(provider or "")
    has_custom_override = inference.generation_base_url is not None or bool(inference.generation_headers)
    protection_enabled = inference.protection.mode != "disabled"
    if has_custom_override and (spec is None or not spec.supports_custom_endpoint_override):
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="unsupported_custom_endpoint_provider",
            summary=(
                "Invalid Core configuration: custom generation endpoints and headers require an OpenAI- or "
                "Anthropic-compatible model identifier (openai, openai-chat, openai-responses, or anthropic)."
            ),
            route_assessment=RouteAssessment.UNKNOWN,
            core=CoreRouteSummary(
                config_source=config_source,
                generation_model=inference.generation_model,
                endpoint_source="inference.generation_base_url" if inference.generation_base_url is not None else None,
                turn_header=turn_header_status,
            ),
            gateway=gateway_summary,
            operator_actions=(
                "Remove POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL / "
                "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS or use a supported OpenAI- or "
                "Anthropic-compatible generation model identifier.",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )
    if protection_enabled and (spec is None or not spec.supports_custom_endpoint_override):
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="unsupported_protected_provider",
            summary=(
                "Invalid Core configuration: inference protection requires an OpenAI- or "
                "Anthropic-compatible model identifier (openai, openai-chat, openai-responses, or anthropic)."
            ),
            route_assessment=RouteAssessment.UNKNOWN,
            core=CoreRouteSummary(
                config_source=config_source,
                generation_model=inference.generation_model,
                endpoint_source="inference.generation_base_url" if inference.generation_base_url is not None else None,
                turn_header=turn_header_status,
            ),
            gateway=gateway_summary,
            operator_actions=(
                "Disable inference protection or use a supported OpenAI- or Anthropic-compatible "
                "generation model identifier.",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    raw_generation_base_url = None if inference.generation_base_url is None else str(inference.generation_base_url)
    try:
        core_base, core_request, endpoint_source = _resolve_generation_endpoint(
            inference.generation_model,
            raw_generation_base_url,
            effective_env,
        )
    except ValueError as error:
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="invalid_generation_base_url",
            summary=f"Invalid Core configuration: {error}.",
            route_assessment=RouteAssessment.UNKNOWN,
            core=CoreRouteSummary(
                config_source=config_source,
                generation_model=inference.generation_model,
                endpoint_source="inference.generation_base_url"
                if raw_generation_base_url is not None
                else "provider_env",
                turn_header=turn_header_status,
            ),
            gateway=gateway_summary,
            operator_actions=(
                "Configure POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL (or provider base URL) "
                "as a valid HTTP(S) URL without embedded credentials, query, or fragment.",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    # When inference protection is active, Core injects `ProtectedAsyncTransport` into
    # `httpx2.AsyncClient(transport=...)`, so HTTPX disables environment proxy mounts.
    uses_protected_transport = protection_enabled and spec is not None and spec.supports_custom_endpoint_override
    proxy_vars = (
        () if core_base is None or uses_protected_transport else _detect_active_proxy_env_vars(effective_env, core_base)
    )
    core_summary = CoreRouteSummary(
        config_source=config_source,
        generation_model=inference.generation_model,
        generation_base_url=None if core_base is None else core_base.canonical_url,
        generation_request_endpoint=None if core_request is None else core_request.canonical_url,
        endpoint_source=endpoint_source,
        turn_header=turn_header_status,
        proxy_env_vars=proxy_vars,
    )
    return _ResolvedCoreRoute(
        base_endpoint=core_base,
        request_endpoint=core_request,
        turn_header=turn_header_status,
        proxy_vars=proxy_vars,
        summary=core_summary,
    )


def _classify_matched_gateway_route(
    *,
    route: _ResolvedCoreRoute,
    gateway_summary: GatewayTargetSummary,
    capture: GatewayCaptureSetting,
    verified_direct_route: bool,
) -> GatewayLoopCheckResult:
    if verified_direct_route:
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="contradictory_direct_route_claim",
            summary=(
                "Invalid input: --verified-direct-route conflicts with Core's effective background "
                "generation endpoint, which matches the supplied Gateway URL."
            ),
            route_assessment=RouteAssessment.MATCHES_GATEWAY,
            core=route.summary,
            gateway=gateway_summary,
            operator_actions=(
                "Remove --verified-direct-route when inspecting a Gateway-routed configuration, "
                "or verify that Core points directly to the model provider.",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    if route.turn_header is TurnHeaderStatus.INVALID:
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="invalid_turn_header",
            summary=(
                "Invalid configuration on a known Gateway route: X-PowerContext-Turn has an invalid value. "
                "Gateway only accepts a single ASCII case-insensitive 'internal' value and rejects other "
                "values with HTTP 400 (invalid_turn_header)."
            ),
            route_assessment=RouteAssessment.MATCHES_GATEWAY,
            core=route.summary,
            gateway=gateway_summary,
            operator_actions=(
                "Set X-PowerContext-Turn to 'internal' (single ASCII case-insensitive value with no "
                "spaces or duplicates) in POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS (and fix or "
                "remove any invalid X-PowerContext-Turn entry in provider SDK custom headers such as "
                "OPENAI_CUSTOM_HEADERS or ANTHROPIC_CUSTOM_HEADERS).",
            ),
        )

    if route.turn_header is TurnHeaderStatus.VALID_INTERNAL:
        return _result(
            status=CheckStatus.RULED_OUT,
            reason="valid_internal_turn_header",
            summary=(
                "Capture path ruled out for the checked background generation route: Core sends a valid "
                "X-PowerContext-Turn: internal header, so the Gateway skips capture for these requests."
            ),
            route_assessment=RouteAssessment.MATCHES_GATEWAY,
            core=route.summary,
            gateway=gateway_summary,
            limitations=(
                "This finding applies only to the checked Core background generation route and does not "
                "cover other routes, workloads, or clients.",
                "Offline configuration inspection does not verify runtime proxy header modifications or "
                "live Gateway process state.",
            ),
        )

    if capture is GatewayCaptureSetting.OFF:
        return _result(
            status=CheckStatus.RULED_OUT,
            reason="capture_disabled",
            summary=(
                "Capture path ruled out for the checked background generation route: Gateway capture "
                "(PC_GATEWAY_SEDIMENT) is explicitly disabled."
            ),
            route_assessment=RouteAssessment.MATCHES_GATEWAY,
            core=route.summary,
            gateway=gateway_summary,
            limitations=(
                "This finding applies only to the checked Core background generation route and the "
                "supplied Gateway capture setting (PC_GATEWAY_SEDIMENT=off).",
                "If PC_GATEWAY_SEDIMENT=on is enabled later without X-PowerContext-Turn: internal, re-run this check.",
            ),
        )

    if capture is GatewayCaptureSetting.ON:
        return _result(
            status=CheckStatus.POTENTIAL_FEEDBACK_LOOP,
            reason="gateway_capture_without_internal_turn_header",
            summary=(
                "Potential capture feedback loop: Core background generation reaches the supplied Gateway "
                "with capture enabled and X-PowerContext-Turn absent."
            ),
            route_assessment=RouteAssessment.MATCHES_GATEWAY,
            core=route.summary,
            gateway=gateway_summary,
            operator_actions=(
                "Verify the target Scope that receives Gateway captures (for example "
                "X-PowerContext-Scope-ID or PC_GATEWAY_DEFAULT_SCOPE) and whether Core background "
                "generation processes that Scope.",
                "Add X-PowerContext-Turn: internal to POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS, "
                "disable Gateway capture (PC_GATEWAY_SEDIMENT=off), or route Core background generation "
                "directly to the model provider.",
            ),
            limitations=(
                "This offline configuration check cannot establish that a feedback loop actually occurred at runtime.",
                _LIMITATION_FINDING_SCOPE,
            ),
        )

    return _result(
        status=CheckStatus.INSUFFICIENT_INFORMATION,
        reason="unknown_gateway_capture",
        summary=(
            "Insufficient information: Core background generation reaches the supplied Gateway without "
            "X-PowerContext-Turn: internal, but the Gateway capture setting (PC_GATEWAY_SEDIMENT) is unknown."
        ),
        route_assessment=RouteAssessment.MATCHES_GATEWAY,
        core=route.summary,
        gateway=gateway_summary,
        operator_actions=(
            "Verify whether PC_GATEWAY_SEDIMENT=on is set on the standalone Gateway and re-run with "
            "--gateway-capture on or --gateway-capture off.",
            "If capture is enabled, add X-PowerContext-Turn: internal to "
            "POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS and verify the target Scope.",
        ),
    )


def _classify_unresolved_route(
    *,
    route: _ResolvedCoreRoute,
    gateway_summary: GatewayTargetSummary,
    capture: GatewayCaptureSetting,
    matches_gateway: bool,
    verified_direct_route: bool,
) -> GatewayLoopCheckResult:
    proxy_vars = route.proxy_vars

    if verified_direct_route and not proxy_vars:
        return _result(
            status=CheckStatus.RULED_OUT,
            reason="verified_direct_route",
            summary=(
                "Capture path ruled out for the checked background generation route: Core targets a different "
                "endpoint and the operator verified that this route goes directly to the model provider "
                "without reaching the Gateway."
            ),
            route_assessment=RouteAssessment.VERIFIED_DIRECT,
            core=route.summary,
            gateway=gateway_summary,
            limitations=(
                "This finding applies only to the checked Core background generation route and relies on the "
                "operator's direct-route verification.",
                "Offline configuration inspection does not probe DNS, reverse proxies, tunnels, or network paths.",
            ),
        )

    if capture is GatewayCaptureSetting.OFF:
        unresolved_note = (
            "Outbound proxy environment variables are active for Core's endpoint, so offline inspection "
            "cannot verify proxy forwarding; verify routing if another Gateway instance has capture enabled."
            if proxy_vars
            else (
                "Core's endpoint differs from the supplied Gateway URL and was not verified direct; "
                "verify routing if another Gateway instance has capture enabled."
            )
        )
        return _result(
            status=CheckStatus.RULED_OUT,
            reason="capture_disabled",
            summary=(
                "Capture path ruled out for the checked background generation route: Gateway capture "
                "(PC_GATEWAY_SEDIMENT) is explicitly disabled on the supplied Gateway."
            ),
            route_assessment=RouteAssessment.UNRESOLVED,
            core=route.summary,
            gateway=gateway_summary,
            limitations=(
                "This finding applies only to the checked Core background generation route and the "
                "supplied Gateway capture setting (PC_GATEWAY_SEDIMENT=off).",
                unresolved_note,
            ),
        )

    if verified_direct_route and proxy_vars:
        proxy_list = ", ".join(proxy_vars)
        return _result(
            status=CheckStatus.INSUFFICIENT_INFORMATION,
            reason="proxy_routing_unresolved",
            summary=(
                "Insufficient information: outbound proxy environment variables are active for Core's "
                f"background generation endpoint ({proxy_list}), so offline inspection cannot confirm a direct route."
            ),
            route_assessment=RouteAssessment.UNRESOLVED,
            core=route.summary,
            gateway=gateway_summary,
            operator_actions=(
                f"Verify how outbound proxy routing ({proxy_list}) and NO_PROXY handle Core's "
                "background generation endpoint and confirm traffic cannot reach the Gateway.",
                "Remove the outbound proxy or bypass the endpoint via NO_PROXY before treating this route as direct.",
            ),
            limitations=(
                "Offline configuration inspection cannot evaluate proxy forwarding or network routing rules.",
                _LIMITATION_FINDING_SCOPE,
            ),
        )

    actions: list[str] = []
    if proxy_vars and matches_gateway:
        proxy_list = ", ".join(proxy_vars)
        reason = "proxy_routing_unresolved"
        summary = (
            "Insufficient information: outbound proxy environment variables are active for Core's "
            f"background generation endpoint ({proxy_list}), so requests are sent to the proxy rather "
            "than directly to the supplied Gateway and offline inspection cannot determine how the proxy "
            "forwards them."
        )
        actions.append(
            f"Verify how outbound proxy routing ({proxy_list}) and NO_PROXY handle Core's background "
            "generation endpoint and whether the proxy forwards requests to the supplied Gateway."
        )
    elif proxy_vars:
        proxy_list = ", ".join(proxy_vars)
        reason = "proxy_routing_unresolved"
        summary = (
            "Insufficient information: outbound proxy environment variables are active for Core's "
            f"background generation endpoint ({proxy_list}) and different URL strings alone cannot prove "
            "a direct route, so offline inspection cannot determine whether Core background generation "
            "bypasses the supplied Gateway."
        )
        actions.append(
            f"Verify outbound proxy routing ({proxy_list}), reverse proxies, DNS aliases, tunnels, and "
            "port forwards to determine whether Core background generation reaches the Gateway."
        )
    else:
        reason = "unverified_different_endpoint"
        summary = (
            "Insufficient information: different URL strings alone cannot prove a direct route, so offline "
            "inspection cannot determine whether Core background generation bypasses the supplied Gateway."
        )
        actions.append(
            "Verify the actual network path (reverse proxies, ingress, DNS aliases, tunnels, or port "
            "forwards) from Core's background generation endpoint to confirm whether it reaches the Gateway."
        )

    if capture is GatewayCaptureSetting.UNKNOWN:
        actions.append(
            "Verify whether PC_GATEWAY_SEDIMENT=on is set on the Gateway and re-run with "
            "--gateway-capture on or --gateway-capture off."
        )
    if route.turn_header is TurnHeaderStatus.INVALID:
        actions.append(
            "X-PowerContext-Turn is configured with an invalid value; if this route reaches the Gateway, "
            "the Gateway will reject requests with HTTP 400 (invalid_turn_header)."
        )
    elif route.turn_header is TurnHeaderStatus.VALID_INTERNAL:
        actions.append(
            "Core configures X-PowerContext-Turn: internal; if traffic passes through a proxy to the "
            "Gateway, verify that the proxy preserves the X-PowerContext-Turn header unchanged."
        )
    if proxy_vars and matches_gateway:
        actions.append(
            "If Core should reach the Gateway without this proxy, exclude the endpoint via NO_PROXY or "
            "unset the proxy variable and re-run this check."
        )
    else:
        actions.append(
            "If you confirm the route goes directly to the model provider without reaching the Gateway, "
            "re-run with --verified-direct-route."
        )
    actions.append(
        "If the route reaches the Gateway with capture enabled, configure X-PowerContext-Turn: internal "
        "in POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS or set PC_GATEWAY_SEDIMENT=off."
    )
    limitation_note = (
        "Offline configuration inspection cannot evaluate outbound proxy forwarding, header rewriting, "
        "or network routing rules."
        if proxy_vars and matches_gateway
        else (
            "Different URL strings alone cannot prove a direct route; offline configuration inspection "
            "cannot resolve DNS, reverse proxies, tunnels, or outbound proxy forwarding."
        )
    )
    return _result(
        status=CheckStatus.INSUFFICIENT_INFORMATION,
        reason=reason,
        summary=summary,
        route_assessment=RouteAssessment.UNRESOLVED,
        core=route.summary,
        gateway=gateway_summary,
        operator_actions=tuple(actions),
        limitations=(limitation_note, _LIMITATION_FINDING_SCOPE),
    )


def check_gateway_capture_loop(
    *,
    env_file: Path | None = None,
    environment: Mapping[str, str] | None = None,
    process_environment_overrides: bool = False,
    gateway_url: str | None = None,
    gateway_capture: str | GatewayCaptureSetting | None = None,
    verified_direct_route: bool = False,
) -> GatewayLoopCheckResult:
    """Inspect Core settings offline for a potential Gateway capture feedback loop."""

    config_source = _config_source_label(
        env_file=env_file,
        environment=environment,
        process_environment_overrides=process_environment_overrides,
    )
    empty_core = CoreRouteSummary(config_source=config_source)

    if env_file is not None and environment is not None:
        return conflicting_config_sources_result(
            summary="Invalid input: env_file and environment are mutually exclusive.",
            action="Provide either an environment file or an environment mapping, not both.",
            config_source=config_source,
        )

    try:
        capture = parse_gateway_capture(gateway_capture)
    except ValueError as error:
        return _result(
            status=CheckStatus.INVALID_CONFIGURATION,
            reason="invalid_gateway_capture",
            summary=f"Invalid input: {error}.",
            route_assessment=RouteAssessment.UNKNOWN,
            core=empty_core,
            gateway=GatewayTargetSummary(),
            operator_actions=("Pass --gateway-capture with one of: on, off, or unknown.",),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    normalized_gateway: NormalizedEndpoint | None = None
    if gateway_url is not None:
        try:
            normalized_gateway = normalize_endpoint_url(gateway_url, label="Gateway URL")
        except ValueError as error:
            return _result(
                status=CheckStatus.INVALID_CONFIGURATION,
                reason="invalid_gateway_url",
                summary=f"Invalid input: {error}.",
                route_assessment=RouteAssessment.UNKNOWN,
                core=empty_core,
                gateway=GatewayTargetSummary(endpoint=None, capture=capture),
                operator_actions=(
                    "Supply a valid Gateway HTTP(S) URL without credentials, query, or fragment "
                    "(for example http://127.0.0.1:8787/gateway/v1).",
                ),
                limitations=(_LIMITATION_SCOPE_ONLY,),
            )

    gateway_summary = GatewayTargetSummary(
        endpoint=None if normalized_gateway is None else normalized_gateway.canonical_url,
        capture=capture,
    )
    loaded = _load_core_route(
        config_source=config_source,
        env_file=env_file,
        environment=environment,
        process_environment_overrides=process_environment_overrides,
        gateway_summary=gateway_summary,
    )
    if isinstance(loaded, GatewayLoopCheckResult):
        return loaded

    if normalized_gateway is None:
        return _result(
            status=CheckStatus.INSUFFICIENT_INFORMATION,
            reason="missing_gateway_endpoint",
            summary="Insufficient information: no Gateway model endpoint was supplied for comparison.",
            route_assessment=RouteAssessment.UNKNOWN,
            core=loaded.summary,
            gateway=gateway_summary,
            operator_actions=(
                "Supply --gateway-url with the standalone Gateway model endpoint "
                "(for example http://127.0.0.1:8787/gateway/v1) and --gateway-capture (on or off).",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    if loaded.base_endpoint is None:
        return _result(
            status=CheckStatus.INSUFFICIENT_INFORMATION,
            reason="unknown_generation_endpoint",
            summary=(
                "Insufficient information: Core's background generation provider does not expose a "
                "statically known HTTP endpoint without POWERCONTEXT_SERVER_INFERENCE_GENERATION_BASE_URL."
            ),
            route_assessment=RouteAssessment.UNKNOWN,
            core=loaded.summary,
            gateway=gateway_summary,
            operator_actions=(
                "Verify which upstream endpoint Core's background generation provider uses and whether "
                "its traffic reaches the supplied Gateway.",
                "If Core routes through the Gateway with capture enabled, configure "
                "X-PowerContext-Turn: internal in POWERCONTEXT_SERVER_INFERENCE_GENERATION_HEADERS.",
            ),
            limitations=(_LIMITATION_SCOPE_ONLY,),
        )

    matches_gateway = endpoints_match(loaded.base_endpoint, loaded.request_endpoint, normalized_gateway)
    if matches_gateway and not loaded.proxy_vars:
        return _classify_matched_gateway_route(
            route=loaded,
            gateway_summary=gateway_summary,
            capture=capture,
            verified_direct_route=verified_direct_route,
        )
    return _classify_unresolved_route(
        route=loaded,
        gateway_summary=gateway_summary,
        capture=capture,
        matches_gateway=matches_gateway,
        verified_direct_route=verified_direct_route,
    )


# ---------------------------------------------------------------------------
# Terminal presentation
# ---------------------------------------------------------------------------


def format_text_report(result: GatewayLoopCheckResult) -> str:
    """Format a check result as a terminal summary matching the JSON payload fields."""

    base_url = result.core.generation_base_url or "unknown"
    if result.core.generation_base_url is not None and result.core.endpoint_source is not None:
        base_url = f"{base_url} ({result.core.endpoint_source})"
    lines = [
        f"Status: {result.status.value}",
        f"Reason: {result.reason}",
        f"Checked route: {result.checked_route}",
        f"Route assessment: {result.route_assessment.value}",
        f"Summary: {result.summary}",
        "",
        "Core configuration:",
        f"  Config source: {result.core.config_source}",
        f"  Generation model: {result.core.generation_model or 'not configured'}",
        f"  Generation base URL: {base_url}",
        f"  Generation endpoint: {result.core.generation_request_endpoint or 'unknown'}",
        f"  {TURN_HEADER_NAME}: {result.core.turn_header.value if result.core.turn_header is not None else 'unknown'}",
        f"  Proxy env vars: {', '.join(result.core.proxy_env_vars) if result.core.proxy_env_vars else 'none'}",
        "",
        "Gateway target:",
        f"  Endpoint: {result.gateway.endpoint or 'not supplied'}",
        f"  Capture (PC_GATEWAY_SEDIMENT): {result.gateway.capture.value}",
    ]
    if result.operator_actions:
        lines.append("")
        lines.append("Operator verification / next steps:")
        lines.extend(f"  - {action}" for action in result.operator_actions)
    if result.limitations:
        lines.append("")
        lines.append("Limitations:")
        lines.extend(f"  - {limitation}" for limitation in result.limitations)
    return "\n".join(lines)


__all__ = [
    "CHECKED_ROUTE_BACKGROUND_GENERATION",
    "EXIT_CODES",
    "TURN_HEADER_NAME",
    "CheckStatus",
    "CoreRouteSummary",
    "GatewayCaptureSetting",
    "GatewayLoopCheckResult",
    "GatewayTargetSummary",
    "NormalizedEndpoint",
    "RouteAssessment",
    "TurnHeaderStatus",
    "check_gateway_capture_loop",
    "conflicting_config_sources_result",
    "endpoints_match",
    "format_text_report",
    "normalize_endpoint_url",
    "parse_gateway_capture",
    "validate_turn_header",
]
