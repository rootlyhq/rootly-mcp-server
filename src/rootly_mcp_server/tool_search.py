"""``search_tools`` and ``call_tool``: reach every Rootly tool without listing them all.

The full tool list costs a client ~200k tokens on every conversation. By
default a connection lists the core tools plus these two; any other tool is
found with ``search_tools`` and run with ``call_tool`` (or by its name). A
read-only connection searches and calls read-only tools only.
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, Any

from fastmcp.server.context import Context
from fastmcp.server.transforms.search.base import (
    serialize_tools_for_output_markdown,
)
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult
from mcp.types import ToolAnnotations
from pydantic import Field

from . import toolsets
from .confirmation import TOKEN_ARG
from .exceptions import GuidedToolError
from .tool_ranking import ToolRanker

if TYPE_CHECKING:
    from fastmcp import FastMCP

SEARCH_TOOL = "search_tools"
CALL_TOOL = "call_tool"
DISCOVERY_TOOLS = frozenset({SEARCH_TOOL, CALL_TOOL})
DEFAULT_RESULTS = 8
MAX_RESULTS = 20

_SUMMARY_CHARS = 600

_SEARCH_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
# call_tool can run any tool the connection allows, writes and deletes included.
_CALL_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)


def _read_only(tool: Tool) -> bool:
    return bool(tool.annotations is not None and tool.annotations.read_only_hint)


def _ranking_entry(tool: Tool) -> tuple[str, str, list[str], list[str]]:
    route = getattr(tool, "_route", None)
    extra = [getattr(route, "path", ""), *(getattr(route, "tags", None) or [])] if route else []
    fields = list((tool.parameters or {}).get("properties", {}))
    return tool.name, (tool.description or "")[:_SUMMARY_CHARS], extra, fields


def _readonly_connection() -> bool:
    selection = toolsets.requested_selection.get()
    return selection is not None and selection.readonly


class _Catalog:
    """The tools ``search_tools`` ranks, indexed once per distinct tool set."""

    def __init__(self) -> None:
        self._key: tuple[str, ...] | None = None
        self._ranker = ToolRanker([])
        self._tools: list[Tool] = []

    async def tools(self, mcp: FastMCP, *, readonly: bool | None = None) -> list[Tool]:
        listed = await mcp.list_tools(run_middleware=False)
        if readonly is None:
            readonly = _readonly_connection()
        return sorted(
            (
                tool
                for tool in listed
                if tool.name not in DISCOVERY_TOOLS and (not readonly or _read_only(tool))
            ),
            key=lambda tool: tool.name,
        )

    async def search(self, mcp: FastMCP, query: str, limit: int) -> list[Tool]:
        return (await self.rank(await self.tools(mcp), query))[:limit]

    async def rank(self, tools: Sequence[Tool], query: str) -> list[Tool]:
        """Every tool that matches ``query``, best first; an exact name leads."""
        ordered = sorted(tools, key=lambda tool: tool.name)
        key = tuple(tool.name for tool in ordered)
        if key != self._key:
            self._ranker = ToolRanker([_ranking_entry(tool) for tool in ordered])
            self._key, self._tools = key, ordered
        exact = [tool for tool in self._tools if tool.name == query.strip()]
        ranked = [self._tools[i] for i in self._ranker.rank(query, len(self._tools))]
        return exact + [tool for tool in ranked if tool not in exact]


_code_mode_catalog = _Catalog()


async def rank_tools(tools: Sequence[Tool], query: str) -> list[Tool]:
    """Code Mode's tool_search ranking: the same ranker search_tools uses."""
    return await _code_mode_catalog.rank(tools, query)


def _render(tools: Sequence[Tool]) -> str:
    if not tools:
        return "No tools matched. Try other words, such as the resource name (incident, alert, schedule)."
    footer = (
        f"\n\nRun one with {CALL_TOOL}(name=..., arguments={{...}}), passing the "
        "parameters listed above."
    )
    return serialize_tools_for_output_markdown(tools) + footer


def register_tool_search(mcp: FastMCP) -> None:
    catalog = _Catalog()

    @mcp.tool(name=SEARCH_TOOL, annotations=_SEARCH_ANNOTATIONS)
    async def search_tools(
        query: Annotated[
            str,
            Field(
                description=(
                    "What you want to do or read, in plain words, e.g. 'post an update "
                    "to a status page' or 'list incident feedback'."
                )
            ),
        ],
        limit: Annotated[
            int,
            Field(ge=1, le=MAX_RESULTS, description="How many tools to return."),
        ] = DEFAULT_RESULTS,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> str:
        """Find Rootly tools that are not listed on this connection.

        Only the core tools are listed by default. Every other Rootly API
        operation (status pages, communications, retrospectives, catalogs,
        workflows, on-call configuration and more) is a tool you can find here
        by describing the task. Returns each match's name, description and
        parameters; run it with call_tool.
        """
        return _render(await catalog.search(ctx.fastmcp, query, limit))

    @mcp.tool(name=CALL_TOOL, annotations=_CALL_ANNOTATIONS)
    async def call_tool(
        name: Annotated[str, Field(description="The exact tool name from search_tools.")],
        arguments: Annotated[
            dict[str, Any] | None,
            Field(description="The tool's parameters, as search_tools listed them."),
        ] = None,
        confirmation_token: Annotated[
            str | None,
            Field(
                description=(
                    "Only when a write asked for confirmation: the token it returned, "
                    "after the user agreed."
                )
            ),
        ] = None,
        ctx: Context = None,  # type: ignore[assignment]
    ) -> ToolResult:
        """Run a Rootly tool found with search_tools, by its exact name."""
        if name in DISCOVERY_TOOLS:
            raise GuidedToolError(f"{name} is called directly, not through {CALL_TOOL}.")
        names = [tool.name for tool in await catalog.tools(ctx.fastmcp)]
        if name not in names and _readonly_connection():
            if any(tool.name == name for tool in await catalog.tools(ctx.fastmcp, readonly=False)):
                raise GuidedToolError(
                    f"{name} is not available here: it writes, and this connection is "
                    "read-only. Remove readonly=true from the server URL (or the "
                    "X-MCP-Readonly header) and reconnect to use it."
                )
        if name not in names:
            close = difflib.get_close_matches(name, names, n=3)
            hint = f" Did you mean {', '.join(close)}?" if close else ""
            raise GuidedToolError(
                f"No tool named {name!r} on this connection.{hint} Use {SEARCH_TOOL} "
                "to find the right one."
            )
        arguments = dict(arguments or {})
        if confirmation_token:
            arguments[TOKEN_ARG] = confirmation_token
        return await ctx.fastmcp.call_tool(name, arguments)
