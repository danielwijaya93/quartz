"""Typed wire and message contracts shared across providers and the core agent loop."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

__all__ = [
    "ChatMessage",
    "ToolCallAccumulator",
    "ToolCallDict",
    "ToolCallFunction",
    "ToolDef",
    "ToolFunctionSchema",
]


class ToolCallFunction(TypedDict):
    name: str
    arguments: str


class ToolCallDict(TypedDict):
    id: str
    type: Literal["function"]
    function: ToolCallFunction
    thought_signature: NotRequired[str]


class ToolFunctionSchema(TypedDict):
    name: str
    description: NotRequired[str]
    parameters: NotRequired[dict[str, Any]]


class ToolDef(TypedDict):
    type: Literal["function"]
    function: ToolFunctionSchema


class ChatMessage(TypedDict, total=False):
    role: str
    content: str | list[Any] | None
    tool_calls: list[ToolCallDict]
    tool_call_id: str
    reasoning: str
    reasoning_content: str
    reasoning_details: list[dict[str, Any]]


class ToolCallAccumulator(TypedDict):
    id: str
    name: str
    arguments: str
    meta: dict[str, str]
