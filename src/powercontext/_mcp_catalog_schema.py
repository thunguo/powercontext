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

"""Dependency-free declarative schema validation for complete MCP tools/list exports."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast

FieldValidator = Callable[[object, str], None]


class McpCatalogSchemaError(ValueError):
    """Path-specific, body-free schema error raised for invalid MCP tools/list payloads."""

    @classmethod
    def invalid_top_level(cls) -> McpCatalogSchemaError:
        return cls("Expected a JSON object representing a complete MCP tools/list response containing result.tools.")

    @classmethod
    def jsonrpc_error_response(cls) -> McpCatalogSchemaError:
        return cls("Input is a JSON-RPC error response rather than a complete MCP tools/list result.tools payload.")

    @classmethod
    def missing_or_invalid_result(cls) -> McpCatalogSchemaError:
        return cls("Missing or invalid 'result' object. Expected a complete MCP tools/list response with result.tools.")

    @classmethod
    def incomplete_pagination(cls) -> McpCatalogSchemaError:
        return cls(
            "Input is an incomplete paginated tools/list response (result.nextCursor is set). "
            "Fetch and merge all pages into a single complete result.tools array before running this report."
        )

    @classmethod
    def missing_or_invalid_tools(cls) -> McpCatalogSchemaError:
        return cls("Missing or invalid 'result.tools' array. Expected a JSON array of MCP tool definitions.")

    @classmethod
    def missing_field(cls, path: str, expected: str) -> McpCatalogSchemaError:
        return cls(f"Missing required field '{path}': expected {expected}.")

    @classmethod
    def invalid_field(cls, path: str, expected: str) -> McpCatalogSchemaError:
        return cls(f"Invalid field '{path}': expected {expected}.")

    @classmethod
    def duplicate_tool_names(cls, duplicates: Sequence[str]) -> McpCatalogSchemaError:
        joined = ", ".join(duplicates)
        return cls(
            f"Duplicate tool name(s) in result.tools: {joined}. Provide a deduplicated complete tools/list export."
        )


@dataclass(frozen=True, slots=True)
class FieldRule:
    """Declarative validation rule for one field inside a JSON object."""

    name: str
    expected: str
    validator: FieldValidator
    required: bool = False
    nullable: bool = True


def _validate_non_empty_string(value: object, path: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise McpCatalogSchemaError.invalid_field(path, "a non-empty string")


def _validate_string(value: object, path: str) -> None:
    if not isinstance(value, str):
        raise McpCatalogSchemaError.invalid_field(path, "a string")


def _validate_bool(value: object, path: str) -> None:
    if not isinstance(value, bool):
        raise McpCatalogSchemaError.invalid_field(path, "a boolean")


def _validate_object(value: object, path: str) -> None:
    if not isinstance(value, dict):
        raise McpCatalogSchemaError.invalid_field(path, "a JSON object")


def _validate_json_schema_object(value: object, path: str) -> None:
    if not isinstance(value, dict):
        raise McpCatalogSchemaError.invalid_field(path, "a JSON object")
    schema = cast("dict[str, Any]", value)
    if "type" not in schema:
        raise McpCatalogSchemaError.missing_field(f"{path}.type", "the string 'object'")
    if not isinstance(schema["type"], str) or schema["type"] != "object":
        raise McpCatalogSchemaError.invalid_field(f"{path}.type", "the string 'object'")


def _validate_next_cursor(value: object, path: str) -> None:
    if not isinstance(value, str):
        raise McpCatalogSchemaError.invalid_field(path, "a string or null")
    if value != "":
        raise McpCatalogSchemaError.incomplete_pagination()


def _validate_string_list(value: object, path: str) -> None:
    if not isinstance(value, list):
        raise McpCatalogSchemaError.invalid_field(path, "a JSON array of strings")
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise McpCatalogSchemaError.invalid_field(f"{path}[{index}]", "a string")


def _make_enum_validator(allowed: tuple[str, ...]) -> FieldValidator:
    expected = f"one of {', '.join(repr(option) for option in allowed)}"

    def validate(value: object, path: str) -> None:
        if not isinstance(value, str) or value not in allowed:
            raise McpCatalogSchemaError.invalid_field(path, expected)

    return validate


def _validate_object_rules(obj: dict[str, Any], path: str, rules: Sequence[FieldRule]) -> None:
    for rule in rules:
        field_path = f"{path}.{rule.name}"
        if rule.name not in obj:
            if rule.required:
                raise McpCatalogSchemaError.missing_field(field_path, rule.expected)
            continue
        field_value = obj[rule.name]
        if field_value is None:
            if rule.nullable:
                continue
            raise McpCatalogSchemaError.invalid_field(field_path, rule.expected)
        rule.validator(field_value, field_path)


def _make_object_validator(rules: tuple[FieldRule, ...]) -> FieldValidator:
    def validate(value: object, path: str) -> None:
        if not isinstance(value, dict):
            raise McpCatalogSchemaError.invalid_field(path, "a JSON object")
        _validate_object_rules(cast("dict[str, Any]", value), path, rules)

    return validate


def _make_list_validator(item_validator: FieldValidator) -> FieldValidator:
    def validate(value: object, path: str) -> None:
        if not isinstance(value, list):
            raise McpCatalogSchemaError.invalid_field(path, "a JSON array")
        for index, item in enumerate(value):
            item_validator(item, f"{path}[{index}]")

    return validate


# Declarative field tables aligned with mcp.types.ListToolsResult, Tool, ToolAnnotations, Icon, and ToolExecution.
# Extra vendor/extension keys are preserved (extra="allow") so serialized byte counts remain exact.
TOOL_ANNOTATION_RULES: tuple[FieldRule, ...] = (
    FieldRule("title", "a string", _validate_string),
    FieldRule("readOnlyHint", "a boolean", _validate_bool),
    FieldRule("destructiveHint", "a boolean", _validate_bool),
    FieldRule("idempotentHint", "a boolean", _validate_bool),
    FieldRule("openWorldHint", "a boolean", _validate_bool),
)

TOOL_ICON_RULES: tuple[FieldRule, ...] = (
    FieldRule("src", "a non-empty string", _validate_non_empty_string, required=True, nullable=False),
    FieldRule("mimeType", "a string", _validate_string),
    FieldRule("sizes", "a JSON array of strings", _validate_string_list),
)

TOOL_EXECUTION_RULES: tuple[FieldRule, ...] = (
    FieldRule(
        "taskSupport",
        "one of 'forbidden', 'optional', 'required'",
        _make_enum_validator(("forbidden", "optional", "required")),
    ),
)

TOOL_FIELD_RULES: tuple[FieldRule, ...] = (
    FieldRule("name", "a non-empty string", _validate_non_empty_string, required=True, nullable=False),
    FieldRule("title", "a string", _validate_string),
    FieldRule("description", "a string", _validate_string),
    FieldRule("inputSchema", "a JSON object", _validate_json_schema_object, required=True, nullable=False),
    FieldRule("outputSchema", "a JSON object", _validate_json_schema_object),
    FieldRule("annotations", "a JSON object", _make_object_validator(TOOL_ANNOTATION_RULES)),
    FieldRule("icons", "a JSON array", _make_list_validator(_make_object_validator(TOOL_ICON_RULES))),
    FieldRule("execution", "a JSON object", _make_object_validator(TOOL_EXECUTION_RULES)),
    FieldRule("_meta", "a JSON object", _validate_object),
)

RESULT_OPTIONAL_RULES: tuple[FieldRule, ...] = (
    FieldRule("nextCursor", "a string or null", _validate_next_cursor),
    FieldRule("_meta", "a JSON object", _validate_object),
)

_validate_tool_object = _make_object_validator(TOOL_FIELD_RULES)


def validate_mcp_tools_payload(payload: object) -> list[dict[str, Any]]:
    """Validate a complete MCP tools/list response and return its tool definitions unmodified."""

    if not isinstance(payload, dict):
        raise McpCatalogSchemaError.invalid_top_level()
    if payload.get("error") is not None:
        raise McpCatalogSchemaError.jsonrpc_error_response()
    result = payload.get("result")
    if not isinstance(result, dict):
        raise McpCatalogSchemaError.missing_or_invalid_result()

    result_dict = cast("dict[str, Any]", result)
    _validate_object_rules(result_dict, "result", RESULT_OPTIONAL_RULES)

    tools_value = result_dict.get("tools")
    if not isinstance(tools_value, list):
        raise McpCatalogSchemaError.missing_or_invalid_tools()

    validated: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    duplicate_names: set[str] = set()
    for index, entry in enumerate(tools_value):
        _validate_tool_object(entry, f"result.tools[{index}]")
        tool_dict = cast("dict[str, Any]", entry)
        name = cast("str", tool_dict["name"])
        if name in seen_names:
            duplicate_names.add(name)
        seen_names.add(name)
        validated.append(tool_dict)

    if duplicate_names:
        raise McpCatalogSchemaError.duplicate_tool_names(sorted(duplicate_names))
    return validated
