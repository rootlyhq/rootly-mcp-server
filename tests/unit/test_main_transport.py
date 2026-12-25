"""Tests for CLI transport normalization and config propagation in __main__."""

import argparse
import logging
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from starlette.requests import Request

from rootly_mcp_server.__main__ import (
    _get_sorted_tool_names,
    _uvicorn_access_log_enabled,
    get_server,
    main,
    normalize_transport,
    resolve_requested_hosted_tool_profile,
    run_dual_http_server,
    run_profiled_streamable_http_server,
    streamable_http_stateless_enabled,
)
from rootly_mcp_server.exceptions import RootlyConfigurationError
from rootly_mcp_server.sse_removal import SSEGoneMiddleware


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("stdio", "stdio"),
        ("streamable-http", "streamable-http"),
        ("streamable", "streamable-http"),
        ("http", "streamable-http"),
        ("both", "both"),
        ("dual", "both"),
        ("dual-http", "both"),
        ("streamable+sse", "both"),
        ("sse+streamable", "both"),
    ],
)
def test_normalize_transport_supported_aliases(value: str, expected: str):
    assert normalize_transport(value) == expected


def test_normalize_transport_rejects_invalid_value():
    with pytest.raises(argparse.ArgumentTypeError):
        normalize_transport("invalid-transport")


def test_get_server_passes_write_tool_env_flag():
    with patch.dict(
        "os.environ",
        {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "true"},
        clear=True,
    ):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            get_server()

    assert mock_create.call_args is not None
    assert mock_create.call_args.kwargs["enable_write_tools"] is True


@pytest.mark.parametrize(
    ("flag", "env", "expected"),
    [
        # Regression for #149: env var must take effect when the flag is absent.
        (None, "false", False),
        (None, "true", True),
        (None, None, True),  # nothing set -> full access preserved
        (False, None, False),  # --no-enable-write-tools honored
        (False, "true", False),  # explicit flag wins over env
    ],
)
def test_main_write_tools_respects_flag_then_env(flag, env, expected):
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="stdio",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=False,
        enable_code_mode=False,
        enable_write_tools=flag,
        enabled_tools=None,
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    server = SimpleNamespace(run=Mock())
    environ = {"ROOTLY_API_TOKEN": "x" * 40}  # stdio path requires a valid-length token
    if env is not None:
        environ["ROOTLY_MCP_ENABLE_WRITE_TOOLS"] = env

    with patch.dict("os.environ", environ, clear=True):
        with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
            with patch("rootly_mcp_server.__main__.setup_logging"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server",
                    return_value=server,
                ) as mock_create:
                    main()

    assert mock_create.call_args.kwargs["enable_write_tools"] is expected


@pytest.mark.parametrize(
    ("flag", "env", "expected"),
    [
        (None, "false", False),  # #149 2nd bug: env=false must apply on hosted too
        (False, None, False),  # #149 2nd bug: --no-enable-write-tools honored on hosted
        (None, None, True),  # hosted default preserved: full access
    ],
)
def test_main_write_tools_hosted_path_respects_flag_then_env(flag, env, expected):
    # The resolution is transport-independent; this guards the hosted streamable
    # path specifically (where --no-enable-write-tools + no env was previously
    # ignored via `False or write_tools_enabled_from_env(default=hosted_mode)`).
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="streamable-http",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=True,
        enable_code_mode=False,
        enable_write_tools=flag,
        enabled_tools=None,
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    environ = {} if env is None else {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": env}

    with patch.dict("os.environ", environ, clear=True):
        with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
            with patch("rootly_mcp_server.__main__.setup_logging"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server",
                    return_value=SimpleNamespace(),
                ) as mock_create:
                    with patch(
                        "rootly_mcp_server.__main__.get_hosted_auth_middleware",
                        return_value=[],
                    ):
                        with patch(
                            "rootly_mcp_server.__main__.run_profiled_streamable_http_server"
                        ):
                            main()

    # every profile server is built with the resolved value
    assert mock_create.call_args.kwargs["enable_write_tools"] is expected


def test_get_server_passes_enabled_tools_env_flag():
    with patch.dict(
        "os.environ",
        {"ROOTLY_MCP_ENABLED_TOOLS": "list_incidents,getIncident"},
        clear=True,
    ):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            get_server()

    assert mock_create.call_args is not None
    assert mock_create.call_args.kwargs["enabled_tools"] == {"list_incidents", "getIncident"}


def test_get_server_defaults_self_hosted_to_all_tools():
    with patch.dict("os.environ", {}, clear=True):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            get_server()

    assert mock_create.call_args is not None
    assert mock_create.call_args.kwargs["hosted"] is False
    assert mock_create.call_args.kwargs["enable_write_tools"] is True


def test_get_server_keeps_hosted_default_write_surface():
    with patch.dict("os.environ", {"ROOTLY_HOSTED": "true"}, clear=True):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            get_server()

    assert mock_create.call_args is not None
    assert mock_create.call_args.kwargs["hosted"] is True
    assert mock_create.call_args.kwargs["enable_write_tools"] is True
    assert mock_create.call_args.kwargs["enabled_tools"] is None


def _run_main_capture_write_flag(extra_argv, env):
    """Invoke main() through the --list-tools early-return and return the
    enable_write_tools kwarg passed to create_rootly_mcp_server."""
    env = {"ROOTLY_API_TOKEN": "test-token-0123456789abcdef", **env}
    argv = ["rootly-mcp-server", "--list-tools", *extra_argv]
    with (
        patch.dict("os.environ", env, clear=True),
        # Mock setup_logging so invoking main() doesn't mutate global logging
        # config and leak into other tests.
        patch("rootly_mcp_server.__main__.setup_logging"),
        patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create,
        patch(
            "rootly_mcp_server.__main__._get_sorted_tool_names",
            new=AsyncMock(return_value=[]),
        ),
        patch("sys.argv", argv),
    ):
        main()
    assert mock_create.call_args is not None
    return mock_create.call_args.kwargs["enable_write_tools"]


def test_main_env_false_enables_read_only_without_flag():
    # Regression: ROOTLY_MCP_ENABLE_WRITE_TOOLS=false must restrict to read-only
    # even when --no-enable-write-tools is absent. Previously the env var was
    # ignored because `args.enable_write_tools or <env>` short-circuited on the
    # flag's True default.
    assert _run_main_capture_write_flag([], {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "false"}) is False


def test_main_flag_forces_read_only_over_env_true():
    # An explicit --no-enable-write-tools wins over ROOTLY_MCP_ENABLE_WRITE_TOOLS=true.
    assert (
        _run_main_capture_write_flag(
            ["--no-enable-write-tools"], {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "true"}
        )
        is False
    )


def test_main_defaults_to_write_enabled():
    # Full access by default when neither the flag nor the env var is set.
    assert _run_main_capture_write_flag([], {}) is True


def test_main_env_true_enables_write_tools():
    assert _run_main_capture_write_flag([], {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "true"}) is True


def test_main_flag_forces_read_only_without_env():
    # An explicit --no-enable-write-tools wins even when the env var is unset,
    # independent of any env-derived default.
    assert _run_main_capture_write_flag(["--no-enable-write-tools"], {}) is False


def test_main_hosted_env_false_enables_read_only():
    # In hosted mode the env var is still honored: read-only when it is false.
    # Locks in the env fallback default (write-enabled) not being tied to
    # hosted_mode.
    assert (
        _run_main_capture_write_flag(["--hosted"], {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "false"})
        is False
    )


def test_get_server_applies_slim_hosted_profile_from_env():
    with patch.dict(
        "os.environ",
        {"ROOTLY_HOSTED": "true", "ROOTLY_MCP_HOSTED_TOOL_PROFILE": "slim"},
        clear=True,
    ):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            get_server()

    assert mock_create.call_args is not None
    assert mock_create.call_args.kwargs["enabled_tools"] is not None


def test_resolve_requested_hosted_tool_profile_prefers_query_param():
    profile = resolve_requested_hosted_tool_profile(
        query_params={"tool_profile": "slim"},
        headers={"x-rootly-tool-profile": "full"},
    )

    assert profile == "slim"


def test_resolve_requested_hosted_tool_profile_uses_header_fallback():
    profile = resolve_requested_hosted_tool_profile(
        query_params={},
        headers={"x-rootly-tool-profile": "all"},
    )

    assert profile == "full"


def test_resolve_requested_hosted_tool_profile_falls_back_to_default_on_unknown_value():
    profile = resolve_requested_hosted_tool_profile(
        query_params={"tool_profile": "unexpected"},
        headers={},
        default="slim",
    )

    assert profile == "slim"


def test_streamable_http_defaults_hosted_mode_to_stateless_when_unset():
    with patch.dict("os.environ", {}, clear=True):
        assert streamable_http_stateless_enabled(hosted=True, fastmcp_stateless_http=False) is True
        assert (
            streamable_http_stateless_enabled(hosted=False, fastmcp_stateless_http=False) is False
        )


def test_streamable_http_respects_explicit_fastmcp_setting():
    with patch.dict("os.environ", {"FASTMCP_STATELESS_HTTP": "false"}, clear=True):
        assert streamable_http_stateless_enabled(hosted=True, fastmcp_stateless_http=False) is False

    with patch.dict("os.environ", {"FASTMCP_STATELESS_HTTP": "true"}, clear=True):
        assert streamable_http_stateless_enabled(hosted=False, fastmcp_stateless_http=True) is True


@pytest.mark.asyncio
async def test_get_sorted_tool_names_returns_sorted_names():
    server = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=[
                SimpleNamespace(name="getIncident"),
                SimpleNamespace(name="createIncident"),
                SimpleNamespace(name="listTeams"),
            ]
        )
    )

    names = await _get_sorted_tool_names(server)

    assert names == ["createIncident", "getIncident", "listTeams"]


def test_main_list_tools_prints_effective_tool_names_and_exits(capsys):
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="stdio",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=False,
        enable_code_mode=False,
        enable_write_tools=False,
        enabled_tools=None,
        list_tools=True,
        code_mode_path=None,
        host=False,
    )
    fake_server = object()

    def fake_asyncio_run(coro):
        coro.close()
        return ["get_server_version", "list_incidents"]

    with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
        with patch("rootly_mcp_server.__main__.setup_logging"):
            with patch("rootly_mcp_server.__main__.check_api_token"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server", return_value=fake_server
                ):
                    with patch(
                        "rootly_mcp_server.__main__.asyncio.run",
                        side_effect=fake_asyncio_run,
                    ) as mock_run:
                        main()

    assert mock_run.call_count == 1
    assert capsys.readouterr().out.splitlines() == ["get_server_version", "list_incidents"]


def test_main_hosted_streamable_http_passes_stateless_default():
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="streamable-http",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=True,
        enable_code_mode=False,
        enable_write_tools=True,
        enabled_tools=None,
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    main_server = SimpleNamespace()
    slim_server = SimpleNamespace()

    with patch.dict("os.environ", {}, clear=True):
        with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
            with patch("rootly_mcp_server.__main__.setup_logging"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server",
                    side_effect=[main_server, slim_server],
                ):
                    with patch(
                        "rootly_mcp_server.__main__.get_hosted_auth_middleware", return_value=[]
                    ):
                        with patch(
                            "rootly_mcp_server.__main__.run_profiled_streamable_http_server"
                        ) as mock_run:
                            main()

    mock_run.assert_called_once()
    assert mock_run.call_args.kwargs["server"] is main_server
    assert mock_run.call_args.kwargs["profiled_servers"] == {
        "full": main_server,
        "slim": slim_server,
    }
    assert mock_run.call_args.kwargs["default_tool_profile"] == "full"


def test_main_hosted_streamable_http_uses_slim_as_default_when_requested_by_env():
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="streamable-http",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=True,
        enable_code_mode=False,
        enable_write_tools=True,
        enabled_tools=None,
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    slim_server = SimpleNamespace()
    full_server = SimpleNamespace()

    with patch.dict("os.environ", {"ROOTLY_MCP_HOSTED_TOOL_PROFILE": "slim"}, clear=True):
        with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
            with patch("rootly_mcp_server.__main__.setup_logging"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server",
                    side_effect=[slim_server, full_server],
                ):
                    with patch(
                        "rootly_mcp_server.__main__.get_hosted_auth_middleware", return_value=[]
                    ):
                        with patch(
                            "rootly_mcp_server.__main__.run_profiled_streamable_http_server"
                        ) as mock_run:
                            main()

    mock_run.assert_called_once()
    assert mock_run.call_args.kwargs["server"] is slim_server
    assert mock_run.call_args.kwargs["profiled_servers"] == {
        "slim": slim_server,
        "full": full_server,
    }
    assert mock_run.call_args.kwargs["default_tool_profile"] == "slim"


def test_main_hosted_streamable_http_with_explicit_enabled_tools_skips_profiled_servers():
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="streamable-http",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=True,
        enable_code_mode=False,
        enable_write_tools=True,
        enabled_tools="listTeams",
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    main_server = SimpleNamespace(run=Mock())

    with patch.dict("os.environ", {}, clear=True):
        with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
            with patch("rootly_mcp_server.__main__.setup_logging"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server",
                    return_value=main_server,
                ) as mock_create:
                    with patch(
                        "rootly_mcp_server.__main__.get_hosted_auth_middleware", return_value=[]
                    ):
                        with patch(
                            "rootly_mcp_server.__main__.run_profiled_streamable_http_server"
                        ) as mock_profiled_run:
                            main()

    mock_create.assert_called_once()
    mock_profiled_run.assert_not_called()
    main_server.run.assert_called_once()
    assert main_server.run.call_args.kwargs["transport"] == "streamable-http"
    assert main_server.run.call_args.kwargs["stateless_http"] is True
    # Only the 410 for the removed SSE paths; no hosted auth here.
    assert [m.cls for m in main_server.run.call_args.kwargs["middleware"]] == [SSEGoneMiddleware]


def test_main_instruments_main_and_code_mode_servers_with_posthog():
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="both",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=True,
        enable_code_mode=True,
        enable_write_tools=True,
        enabled_tools=None,
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    main_server = SimpleNamespace()
    slim_server = SimpleNamespace()
    code_mode_server = SimpleNamespace()
    slim_code_mode_server = SimpleNamespace()

    posthog_client = object()

    with patch.dict("os.environ", {}, clear=True):
        with patch("rootly_mcp_server.__main__.parse_args", return_value=args):
            with patch("rootly_mcp_server.__main__.setup_logging"):
                with patch(
                    "rootly_mcp_server.__main__.create_rootly_mcp_server",
                    side_effect=[main_server, slim_server],
                ):
                    with patch(
                        "rootly_mcp_server.__main__.create_rootly_codemode_server",
                        side_effect=[code_mode_server, slim_code_mode_server],
                    ):
                        with patch("rootly_mcp_server.__main__.run_dual_http_server"):
                            with patch(
                                "rootly_mcp_server.__main__.build_posthog_client",
                                return_value=posthog_client,
                            ):
                                with patch(
                                    "rootly_mcp_server.__main__.maybe_enable_posthog_mcp_analytics"
                                ) as mock_instrument:
                                    main()

    instrumented = [call.args[:2] for call in mock_instrument.call_args_list]
    assert instrumented == [
        (main_server, posthog_client),
        (slim_server, posthog_client),
        (code_mode_server, posthog_client),
        (slim_code_mode_server, posthog_client),
    ]


@pytest.mark.asyncio
async def test_run_profiled_streamable_http_server_routes_requests_by_profile():
    captured: dict[str, Any] = {}
    fake_apps: dict[str, Any] = {}

    class FakeSessionManager:
        def __init__(self, app, event_store, retry_interval, json_response, stateless):
            self.app = app
            self.event_store = event_store
            self.retry_interval = retry_interval
            self.json_response = json_response
            self.stateless = stateless

        class _RunContext:
            async def __aenter__(self):
                return None

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def run(self):
            return self._RunContext()

    class FakeASGIApp:
        def __init__(self, session_manager):
            self.session_manager = session_manager
            self.calls: list[str] = []
            fake_apps[session_manager.app] = self

        async def __call__(self, scope, receive, send):
            self.calls.append(scope["query_string"].decode())

    def fake_create_base_app(*, routes, middleware, debug, lifespan):
        captured["routes"] = routes
        captured["middleware"] = middleware
        captured["debug"] = debug
        captured["lifespan"] = lifespan
        return SimpleNamespace(state=SimpleNamespace())

    class FakeConfig:
        def __init__(self, app, **kwargs):
            captured["app"] = app
            captured["config_kwargs"] = kwargs

    class FakeServerRunner:
        def __init__(self, config):
            self.config = config

        def run(self):
            captured["server_run_called"] = True

    fake_fastmcp = cast(Any, ModuleType("fastmcp"))
    fake_fastmcp.settings = SimpleNamespace(
        streamable_http_path="/mcp",
        sse_path="/sse",
        message_path="/messages/",
        stateless_http=False,
        json_response=False,
        debug=False,
        host="127.0.0.1",
        port=8000,
        log_level="INFO",
    )
    fake_fastmcp_http = cast(Any, ModuleType("fastmcp.server.http"))
    fake_fastmcp_http.StreamableHTTPASGIApp = FakeASGIApp
    fake_fastmcp_http.create_base_app = fake_create_base_app
    fake_streamable_manager = cast(Any, ModuleType("mcp.server.streamable_http_manager"))
    fake_streamable_manager.StreamableHTTPSessionManager = FakeSessionManager
    fake_uvicorn = cast(Any, ModuleType("uvicorn"))
    fake_uvicorn.Config = FakeConfig
    fake_uvicorn.Server = FakeServerRunner

    full_server = SimpleNamespace(_mcp_server="full-server", _get_additional_http_routes=lambda: [])
    slim_server = SimpleNamespace(_mcp_server="slim-server", _get_additional_http_routes=lambda: [])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        return None

    with patch.dict(
        "sys.modules",
        {
            "fastmcp": fake_fastmcp,
            "fastmcp.server.http": fake_fastmcp_http,
            "mcp.server.streamable_http_manager": fake_streamable_manager,
            "uvicorn": fake_uvicorn,
        },
        clear=False,
    ):
        run_profiled_streamable_http_server(
            server=full_server,
            log_level="ERROR",
            middleware=[],
            profiled_servers={"full": full_server, "slim": slim_server},
            default_tool_profile="full",
        )

    assert captured["server_run_called"] is True
    # log_level="ERROR" above, so uvicorn's per-request access log is off.
    assert captured["config_kwargs"]["access_log"] is False
    route = cast(Any, captured["routes"][0])

    full_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"",
            "headers": [],
        },
        receive=receive,
        send=send,
    )
    slim_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"tool_profile=slim",
            "headers": [],
        },
        receive=receive,
        send=send,
    )
    header_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"",
            "headers": [(b"x-rootly-tool-profile", b"slim")],
        },
        receive=receive,
        send=send,
    )
    unknown_request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"tool_profile=unexpected",
            "headers": [],
        },
        receive=receive,
        send=send,
    )

    await route.endpoint(full_request)
    await route.endpoint(slim_request)
    await route.endpoint(header_request)
    await route.endpoint(unknown_request)

    assert fake_apps["full-server"].calls == ["", "tool_profile=unexpected"]
    assert fake_apps["slim-server"].calls == ["tool_profile=slim", ""]


@pytest.mark.unit
class TestHttpxRequestLoggingIsQuiet:
    """httpx2 logs one INFO line per outbound request.

    In production that was a quarter of everything this service shipped to
    Datadog, duplicating upstream failures the transport already logs with more
    context. Every outbound client is httpx2, which logs under its own name.
    These tests restore the level afterwards, since setup_logging mutates
    global logging state.
    """

    @staticmethod
    def _run(level):
        from rootly_mcp_server.__main__ import setup_logging

        touched = [logging.getLogger(n) for n in ("httpx2", "rootly_mcp_server", "mcp")]
        previous = [lg.level for lg in touched]
        try:
            setup_logging(level)
            return logging.getLogger("httpx2").level
        finally:
            for lg, prev in zip(touched, previous, strict=True):
                lg.setLevel(prev)

    def test_info_logging_silences_per_request_lines(self):
        assert self._run("INFO") == logging.WARNING

    def test_warning_logging_also_silences_them(self):
        assert self._run("WARNING") == logging.WARNING

    def test_debug_logging_keeps_them(self):
        # Someone who asked for DEBUG wants to see every request.
        assert self._run("DEBUG") != logging.WARNING

    def test_our_own_loggers_are_untouched(self):
        # The reduction must not come at the cost of our own diagnostics.
        from rootly_mcp_server.__main__ import setup_logging

        touched = [logging.getLogger(n) for n in ("httpx2", "rootly_mcp_server", "mcp")]
        previous = [lg.level for lg in touched]
        try:
            setup_logging("INFO")
            assert logging.getLogger("rootly_mcp_server").level == logging.INFO
        finally:
            for lg, prev in zip(touched, previous, strict=True):
                lg.setLevel(prev)


class TestUvicornAccessLogIsQuiet:
    """uvicorn logs one line per inbound request.

    The platform router already logs every request with more detail, so
    the duplicate is dropped unless debugging is explicitly requested.
    """

    @pytest.mark.parametrize("level", ["INFO", "info", "WARNING", "ERROR", "CRITICAL"])
    def test_access_log_is_off_at_and_above_info(self, level: str):
        assert _uvicorn_access_log_enabled(level) is False

    @pytest.mark.parametrize("level", ["DEBUG", "debug"])
    def test_access_log_is_kept_when_debugging(self, level: str):
        assert _uvicorn_access_log_enabled(level) is True

    def test_unparseable_level_keeps_the_access_log(self):
        # Losing request visibility is worse than an extra line, so an
        # unrecognised level must not silently disable the access log.
        assert _uvicorn_access_log_enabled("not-a-level") is True

    def test_error_visibility_does_not_depend_on_the_access_log(self):
        # The access log only carries completed-request lines. Levels at
        # WARNING and above still propagate, which is what error logging
        # in the transport relies on.
        assert _uvicorn_access_log_enabled("INFO") is False
        assert logging.getLogger("uvicorn.error").isEnabledFor(logging.WARNING)


def test_dual_http_server_disables_the_uvicorn_access_log():
    """The container runs ROOTLY_TRANSPORT=both, so this is the production path.

    Its uvicorn.Config was previously exercised by no test at all — the
    function is only ever patched out — so the access-log setting here is
    pinned explicitly.
    """
    captured: dict[str, Any] = {}

    class FakeSessionManager:
        def __init__(self, *args, **kwargs):
            pass

        class _RunContext:
            async def __aenter__(self):
                return None

            async def __aexit__(self, exc_type, exc, tb):
                return False

        def run(self):
            return self._RunContext()

    class FakeASGIApp:
        def __init__(self, session_manager):
            self.session_manager = session_manager

        async def __call__(self, scope, receive, send):
            return None

    class FakeSseTransport:
        def __init__(self, message_path):
            self.message_path = message_path

        async def handle_post_message(self, scope, receive, send):
            return None

    def fake_create_base_app(*, routes, middleware, debug, lifespan):
        captured["routes"] = routes
        return SimpleNamespace(state=SimpleNamespace())

    class FakeConfig:
        def __init__(self, app, **kwargs):
            captured["config_kwargs"] = kwargs

    class FakeServerRunner:
        def __init__(self, config):
            self.config = config

        def run(self):
            captured["server_run_called"] = True

    fake_fastmcp = cast(Any, ModuleType("fastmcp"))
    fake_fastmcp.settings = SimpleNamespace(
        streamable_http_path="/mcp",
        sse_path="/sse",
        message_path="/messages/",
        stateless_http=False,
        json_response=False,
        debug=False,
        host="127.0.0.1",
        port=8000,
        log_level="INFO",
    )
    fake_fastmcp_http = cast(Any, ModuleType("fastmcp.server.http"))
    fake_fastmcp_http.StreamableHTTPASGIApp = FakeASGIApp
    fake_fastmcp_http.create_base_app = fake_create_base_app
    fake_sse = cast(Any, ModuleType("mcp.server.sse"))
    fake_sse.SseServerTransport = FakeSseTransport
    fake_streamable_manager = cast(Any, ModuleType("mcp.server.streamable_http_manager"))
    fake_streamable_manager.StreamableHTTPSessionManager = FakeSessionManager
    fake_uvicorn = cast(Any, ModuleType("uvicorn"))
    fake_uvicorn.Config = FakeConfig
    fake_uvicorn.Server = FakeServerRunner

    server = SimpleNamespace(
        name="test-server",
        _mcp_server="main-server",
        _get_additional_http_routes=lambda: [],
    )

    with patch.dict(
        "sys.modules",
        {
            "fastmcp": fake_fastmcp,
            "fastmcp.server.http": fake_fastmcp_http,
            "mcp.server.sse": fake_sse,
            "mcp.server.streamable_http_manager": fake_streamable_manager,
            "uvicorn": fake_uvicorn,
        },
        clear=False,
    ):
        run_dual_http_server(server=server, log_level="INFO", middleware=[])

    assert captured["server_run_called"] is True
    assert captured["config_kwargs"]["access_log"] is False


def _capture_dual_http_app(**kwargs: Any) -> Any:
    """Build the real dual-transport ASGI app, stopping short of uvicorn."""
    captured: dict[str, Any] = {}

    class FakeConfig:
        def __init__(self, app, **_kwargs):
            captured["app"] = app

    class FakeServerRunner:
        def __init__(self, config):
            pass

        def run(self):
            return None

    fake_uvicorn = cast(Any, ModuleType("uvicorn"))
    fake_uvicorn.Config = FakeConfig
    fake_uvicorn.Server = FakeServerRunner
    with patch.dict("sys.modules", {"uvicorn": fake_uvicorn}, clear=False):
        run_dual_http_server(log_level="INFO", middleware=[], **kwargs)
    return captured["app"]


async def _post_then_disconnect(app: Any, path: str) -> list[dict[str, Any]]:
    """POST a 2026-07-28 request whose client hangs up halfway through the body."""
    chunks: list[dict[str, Any]] = [
        {"type": "http.request", "body": b'{"jsonrpc": "2.0", "id": 1, ', "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return chunks.pop(0) if chunks else {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:8000"),
            (b"content-type", b"application/json"),
            (b"accept", b"application/json, text/event-stream"),
            (b"mcp-protocol-version", b"2026-07-28"),
            (b"content-length", b"4096"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    async with app.router.lifespan_context(app):
        await app(scope, receive, send)
    return sent


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/mcp-codemode"])
async def test_dual_http_client_disconnect_mid_body_is_not_an_error(path, caplog):
    """A client hanging up mid-body is not a server error.

    Before 2.4.0, mcp 2.x's modern-protocol handler let starlette's
    ClientDisconnect escape, which uvicorn logged as "Exception in ASGI
    application" with a traceback. mcp 2.4.0 catches it and answers 400.
    """
    from fastmcp import FastMCP

    app = _capture_dual_http_app(
        server=FastMCP("disconnect-test"),
        code_mode_server=FastMCP("disconnect-test-code-mode"),
        code_mode_path="/mcp-codemode",
    )

    with caplog.at_level(logging.DEBUG):
        sent = await _post_then_disconnect(app, path)

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("Client disconnected" in r.getMessage() for r in caplog.records)
    # mcp >= 2.4.0 writes a 400 for wrapping middleware; older versions write
    # nothing. The 200 is the empty trailer the endpoint always returns.
    # uvicorn drops both once the client is gone.
    statuses = [m.get("status") for m in sent if m["type"] == "http.response.start"]
    assert statuses in ([], [200], [400, 200])


@pytest.mark.parametrize(
    ("enabled_tools", "expect_feedback"),
    [
        (None, True),
        ("list_incidents", False),
        ("list_incidents,send_feedback", True),
    ],
    ids=["no-list", "list-without-feedback", "list-with-feedback"],
)
def test_main_feedback_respects_an_explicit_tool_list(enabled_tools, expect_feedback):
    args = SimpleNamespace(
        swagger_path=None,
        log_level="ERROR",
        name="Rootly",
        transport="stdio",
        debug=False,
        base_url=None,
        allowed_paths=None,
        hosted=False,
        enable_code_mode=False,
        enable_write_tools=False,
        enabled_tools=enabled_tools,
        list_tools=False,
        code_mode_path=None,
        host=False,
    )
    server = SimpleNamespace(run=Mock())

    with patch.dict(
        "os.environ", {"ROOTLY_API_TOKEN": "x" * 40, "ROOTLY_MCP_ENABLE_CODE_MODE": "false"}
    ):
        with (
            patch("rootly_mcp_server.__main__.parse_args", return_value=args),
            patch("rootly_mcp_server.__main__.setup_logging"),
            patch("rootly_mcp_server.__main__.create_rootly_mcp_server", return_value=server),
            patch("rootly_mcp_server.__main__.build_posthog_client", return_value=Mock()),
            patch("rootly_mcp_server.__main__.maybe_enable_posthog_mcp_analytics") as enable,
        ):
            main()

    assert enable.call_args.kwargs["collect_feedback"] is expect_feedback


@pytest.mark.parametrize("value", ["sse", " SSE "])
def test_get_server_refuses_the_removed_sse_transport(value):
    # A removed setting fails loudly; an unknown one still falls back to stdio.
    with patch.dict("os.environ", {"ROOTLY_TRANSPORT": value}, clear=True):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            with pytest.raises(RootlyConfigurationError, match="was removed"):
                get_server()

    mock_create.assert_not_called()


def test_get_server_falls_back_to_stdio_for_an_unknown_transport():
    with patch.dict("os.environ", {"ROOTLY_TRANSPORT": "carrier-pigeon"}, clear=True):
        with patch("rootly_mcp_server.__main__.create_rootly_mcp_server") as mock_create:
            get_server()

    assert mock_create.call_args.kwargs["transport"] == "stdio"
