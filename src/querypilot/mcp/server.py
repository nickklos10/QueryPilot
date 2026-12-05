from __future__ import annotations

import inspect
import threading
from typing import Any

from querypilot import QueryPilot
from querypilot.adapters.toolkit import (
    READ_ONLY_ANNOTATIONS,
    QueryPilotTool,
    QueryPilotToolkit,
)
from querypilot.core.network import loopback_host
from querypilot.integrations.functions import tool_function


def create_mcp_server(
    querypilot: QueryPilot,
    *,
    fastmcp_cls: type | None = None,
    name: str = "QueryPilot",
    **toolkit_options: Any,
):
    """Build an MCP server exposing QueryPilot's read-only tools.

    Works with mcp 2.x (``MCPServer``) and 1.x (``FastMCP``). Every tool is annotated
    read-only and returns errors as ``{"ok": False, "error", "hints"}`` instead of raising.

    When ``querypilot.identities`` gives identities bearer tokens, HTTP clients
    must send one (``Authorization: Bearer ...``) and each tool call runs as that
    identity: its access policy, attributes and database role, with its name as
    the audit actor. Over stdio the server acts for the client it was built for
    (``querypilot mcp --user NAME``).
    """
    server_cls = fastmcp_cls or _load_server_cls()
    toolkit = querypilot.toolkit(**toolkit_options)
    kwargs: dict[str, Any] = {"instructions": toolkit.instructions()}
    if _accepts(server_cls, "stateless_http"):
        # mcp 1.x configures HTTP behaviour on the constructor; 2.x moved it to run().
        kwargs.update(stateless_http=True, json_response=True)
    registry = querypilot.identities
    if registry is not None and any(settings.token for settings in registry.settings.values()):
        kwargs.update(_token_auth(registry))
        toolkit = _CallerToolkit(querypilot, toolkit, toolkit_options)
    server = server_cls(name, **kwargs)

    for tool in toolkit.tools:
        options = {
            "name": tool.name,
            "title": tool.title,
            "description": tool.description,
            "annotations": _annotations(tool),
        }
        # Older mcp 1.x releases predate some of these keywords.
        options = {key: value for key, value in options.items() if _accepts(server.tool, key)}
        server.tool(**options)(_compact_tool_function(toolkit, tool))
    return server


class _IdentityTokenVerifier:
    """Accept the bearer tokens of ``identities`` in querypilot.yaml; the identity is the client id."""

    def __init__(self, registry: Any) -> None:
        self.registry = registry

    async def verify_token(self, token: str) -> Any:
        from mcp.server.auth.provider import AccessToken

        identity = self.registry.by_token(token)
        if identity is None:
            return None
        return AccessToken(token=token, client_id=identity.name, scopes=[], subject=identity.name)


def _token_auth(registry: Any) -> dict[str, Any]:
    from mcp.server.auth.settings import AuthSettings

    # Static tokens, not an OAuth server: these URLs only fill the resource metadata,
    # and the tokens carry no audience to check against them.
    settings: dict[str, Any] = {"issuer_url": "http://127.0.0.1", "resource_server_url": "http://127.0.0.1/mcp"}
    if "validate_token_resource" in AuthSettings.model_fields:
        settings["validate_token_resource"] = False
    return {"token_verifier": _IdentityTokenVerifier(registry), "auth": AuthSettings(**settings)}


class _CallerToolkit:
    """Dispatch each tool call to a toolkit acting for the caller whose token the request carried."""

    def __init__(self, querypilot: QueryPilot, toolkit: QueryPilotToolkit, options: dict[str, Any]) -> None:
        self._querypilot = querypilot
        self._options = options
        self.tools = toolkit.tools
        self._toolkits: dict[str, QueryPilotToolkit] = {}
        self._lock = threading.Lock()

    def dispatch(self, name: str, arguments: Any) -> dict[str, Any]:
        from mcp.server.auth.middleware.auth_context import get_access_token

        access = get_access_token()
        if access is None:
            # stdio (no HTTP auth): the caller the server was built for (``--user``).
            key, client = "", self._querypilot
        else:
            identity = self._querypilot.identities.get(access.client_id)
            key, client = access.client_id, None
        with self._lock:
            toolkit = self._toolkits.get(key)
            if toolkit is None:
                toolkit = (client or self._querypilot.as_user(identity)).toolkit(**self._options)
                self._toolkits[key] = toolkit
        return toolkit.dispatch(name, arguments)


def _compact_tool_function(toolkit: QueryPilotToolkit, tool: QueryPilotTool) -> Any:
    # Return compact JSON text: MCP pretty-prints dict results, which can double the
    # tokens a result costs against client output caps.
    function = tool_function(toolkit, tool, as_json=True)
    signature = inspect.signature(function)
    function.__signature__ = signature.replace(return_annotation=str)
    function.__annotations__ = {**function.__annotations__, "return": str}
    return function


def run_mcp_server(server: Any, transport: str = "stdio", *, host: str | None = None, port: int | None = None) -> None:
    """Run a server from :func:`create_mcp_server`, stateless with JSON responses over HTTP."""
    if transport == "stdio":
        server.run(transport="stdio")
        return
    options: dict[str, Any] = {"host": loopback_host(host if host is not None else "127.0.0.1")}
    http_runner = getattr(server, "run_streamable_http_async", None)
    if transport == "streamable-http" and http_runner is not None and _accepts(http_runner, "stateless_http"):
        options.update(stateless_http=True, json_response=True)
    if port is not None:
        options["port"] = port
    if options and not _accepts(server.run, "host"):
        # mcp 1.x reads these from constructor settings instead of run().
        for key, value in options.items():
            setattr(server.settings, key, value)
        options = {}
    server.run(transport=transport, **options)


def _annotations(tool: QueryPilotTool) -> Any:
    try:
        from mcp.types import ToolAnnotations
    except ImportError:
        return {"title": tool.title, **READ_ONLY_ANNOTATIONS}
    return ToolAnnotations(title=tool.title, **READ_ONLY_ANNOTATIONS)


def _accepts(callable_: Any, parameter: str) -> bool:
    try:
        parameters = inspect.signature(callable_).parameters
    except (TypeError, ValueError):
        return False
    return parameter in parameters or any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()
    )


def _load_server_cls() -> type:
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:
        pass
    else:
        return MCPServer
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise ImportError('Install the MCP extra to run the server: pip install "querypilot[mcp]"') from exc
    return FastMCP
