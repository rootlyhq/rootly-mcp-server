"""search_tools ranking accuracy on two fixed query sets.

A ranking change that lowers these scores makes tools harder to find; raise
the floors when a change improves them.
"""

import importlib.util
from pathlib import Path

import pytest

from rootly_mcp_server.server import create_rootly_mcp_server
from rootly_mcp_server.tool_search import _Catalog

_DIR = Path(__file__).parent / "search_eval"


def _cases(name: str) -> list[tuple[str, list[str]]]:
    spec = importlib.util.spec_from_file_location(name, _DIR / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CASES


async def _positions(cases):
    server = create_rootly_mcp_server(hosted=True, enable_write_tools=True)
    catalog = _Catalog()
    names = {tool.name for tool in await server.list_tools(run_middleware=False)}
    positions = []
    for query, expected in cases:
        assert set(expected) <= names, (query, set(expected) - names)
        found = [tool.name for tool in await catalog.search(server, query, 8)]
        positions.append(next((i for i, n in enumerate(found) if n in expected), None))
    return positions


def _within(positions, k):
    return sum(1 for p in positions if p is not None and p < k)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "top1", "top3"),
    [
        ("agent_queries", 73, 85),
        ("task_queries", 91, 97),
    ],
)
async def test_search_ranks_the_right_tool_high(monkeypatch, name, top1, top3):
    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test_token")
    positions = await _positions(_cases(name))

    assert _within(positions, 1) >= top1, f"{name}: top-1 {_within(positions, 1)}/{len(positions)}"
    assert _within(positions, 3) >= top3, f"{name}: top-3 {_within(positions, 3)}/{len(positions)}"
