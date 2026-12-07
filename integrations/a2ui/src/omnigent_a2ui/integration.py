"""The only module core Omnigent calls, through ``omnigent.a2ui_integration``."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from mcp.types import CallToolResult

from omnigent.policies.types import PolicyResult
from omnigent.server.auth import AuthProvider
from omnigent.spec.types import AgentSpec
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.base import Tool
from omnigent_a2ui.delivery import start_background as start_delivery
from omnigent_a2ui.mcp import (
    collect_a2ui_parts,
    spec_server_name,
    strip_collected_a2ui_parts,
)
from omnigent_a2ui.mcp_render import render_mcp_surfaces
from omnigent_a2ui.runner import execute_a2ui_tool
from omnigent_a2ui.server.routes import register_a2ui_routes
from omnigent_a2ui.service import A2uiService
from omnigent_a2ui.stores.action_store import A2uiActionStore
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore
from omnigent_a2ui.tools import A2UI_TOOL_NAMES, A2UI_TOOLS
from omnigent_a2ui.waiters import WaiterSignals

_logger = logging.getLogger(__name__)

TOOL_CLASSES: tuple[type[Tool], ...] = A2UI_TOOLS
TOOL_NAMES: frozenset[str] = A2UI_TOOL_NAMES
SKILLS_DIR: Path = Path(__file__).resolve().parent / "skills"


def create_service(
    *,
    conversation_store: ConversationStore,
    db_uri: str,
    action_store_factory: Callable[[str], Any] | None = None,
) -> A2uiService | None:
    """The service over the registry and action ledger in ``db_uri``, or ``None``."""
    try:
        surfaces = A2uiSurfaceStore(db_uri)
        actions = (action_store_factory or A2uiActionStore)(db_uri)
    except Exception:
        _logger.warning("A2UI surface storage is unavailable", exc_info=True)
        return None
    return A2uiService(
        surface_store=surfaces, conversation_store=conversation_store, action_store=actions
    )


def register_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None,
) -> None:
    """Add the ``/sessions/{id}/a2ui`` routes to the sessions router."""
    register_a2ui_routes(
        router,
        conversation_store=conversation_store,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )


def open_surfaces(service: A2uiService, session_id: str) -> list[dict]:
    """The session's live, visible surfaces in the snapshot's ``OpenSurface`` shape."""
    return service.open_surfaces(session_id)


async def execute_tool(
    tool_name: str,
    arguments: str,
    *,
    server_client: Any,
    conversation_id: str | None,
    call_id: str | None,
    invocation_id: str | None,
    agent_name: str | None,
    harness: str | None = None,
) -> str:
    """Run one ``sys_a2ui_*`` call from the runner against the server.

    ``harness`` is the session's harness; ``pi-native`` renders ``wait=true``
    batches without waiting, since it can't hold a tool call open.
    """
    return await execute_a2ui_tool(
        tool_name,
        arguments,
        server_client=server_client,
        conversation_id=conversation_id,
        call_id=call_id,
        invocation_id=invocation_id,
        agent_name=agent_name,
        harness=harness,
    )


async def end_waits(app_state: Any, session_id: str) -> None:
    """Close the session's open waits once its turn stopped; later clicks become messages.

    A native harness doesn't cancel the tool call a stopped turn left waiting,
    and that call's wait would otherwise take a click the agent never sees.
    """
    service: A2uiService | None = getattr(app_state, "a2ui_service", None)
    if service is None or service.action_store is None:
        return
    closed = await asyncio.to_thread(service.action_store.close_open_waiters, session_id)
    signals: WaiterSignals | None = getattr(app_state, "a2ui_waiter_signals", None)
    if signals is not None:
        # A wait still running on one of them returns still_open at once.
        for waiter_id in closed:
            signals.notify(waiter_id)


def start_background(
    app: Any,
    *,
    conversation_store: ConversationStore,
    runner_router: Any,
    agent_store: Any,
) -> Callable[[], Awaitable[None]]:
    """Start the action delivery sweep; returns the coroutine function that stops it."""
    return start_delivery(
        app,
        conversation_store=conversation_store,
        runner_router=runner_router,
        agent_store=agent_store,
    )


def mcp_collector(spec: AgentSpec, tool_name: str) -> AbstractContextManager[list[dict[str, Any]]]:
    """
    Collect the A2UI surfaces of MCP results formatted inside the block (runner side).

    :param spec: The calling session's agent spec.
    :param tool_name: The namespaced tool called, e.g. ``"jira__search"``; when
        no server in the spec serves it, nothing is collected.
    """
    server_name = spec_server_name(spec, tool_name)
    return nullcontext([]) if server_name is None else collect_a2ui_parts(server_name)


async def strip_mcp_result(result: CallToolResult) -> CallToolResult:
    """
    Move ``result``'s A2UI surfaces into the active collector (runner side).

    Off the event loop, and only for a result with surfaces to collect;
    unchanged outside a collector.
    """
    return await strip_collected_a2ui_parts(result)


async def render_mcp_parts(
    request: Any,
    session_id: str,
    parts: object,
    *,
    spec: AgentSpec,
    tool_name: str,
    base_op_id: str,
    result_policy: PolicyResult,
    original_output: str,
    final_output: str,
    evaluate_part: Callable[[str], Awaitable[PolicyResult]],
) -> str:
    """
    Render the runner's MCP surfaces once TOOL_RESULT policy has let the result through.

    The caller has checked that the ``a2ui`` feature is on and the server has
    an A2UI service.

    :returns: The output for the harness: ``final_output``, with a rejection
        line in place of each placeholder whose surface didn't render.
    """
    return await render_mcp_surfaces(
        request.app.state.a2ui_service,
        session_id=session_id,
        raw_parts=parts,
        result_policy=result_policy,
        original_output=original_output,
        final_output=final_output,
        evaluate_part=evaluate_part,
        op_base=base_op_id,
        server_name=spec_server_name(spec, tool_name),
    )
