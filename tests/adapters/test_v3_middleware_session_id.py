"""Tests for CisternalMiddleware session_id_var & arg_shape wiring (FR-6)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import fastmcp
from fastmcp.server.middleware.middleware import MiddlewareContext
import pytest

from cisternal import init, workspace_root_context
from cisternal.adapters import v3_middleware as v3_middleware_mod
from cisternal.adapters.base import PassthroughAdapter
from cisternal.adapters.v3_middleware import CisternalMiddleware
from cisternal.telemetry import pipeline as pipeline_module
from cisternal.telemetry import self_obs as self_obs_module
from cisternal.telemetry.codepath import codepath
from cisternal.telemetry.context import _set_git_state, session_id_var
from cisternal.telemetry.exporter import ShadowExporter


@pytest.fixture(autouse=True)
def cleanup_pipeline():
    yield
    import threading

    for t in threading.enumerate():
        if t.name == "cisternal-git-state-capture" and t.is_alive():
            t.join(timeout=5.0)
    if pipeline_module._global_pipeline is not None:
        pipeline_module._global_pipeline.shutdown()
        pipeline_module._global_pipeline = None
    _set_git_state(None)
    with self_obs_module._heartbeat_lock:
        self_obs_module._heartbeat_thread = None
        self_obs_module._heartbeat_owner = None
        self_obs_module._last_stat = {
            "mtime": None,
            "size": None,
            "ts": None,
            "last_growth_ts": None,
        }
        self_obs_module._jsonl_path = None


def _make_context(
    *,
    name: str = "stepback_status",
    arguments: dict[str, Any] | None = None,
    meta: Any = None,
    fastmcp_meta: Any = None,
) -> MiddlewareContext[Any]:
    msg = SimpleNamespace(name=name, arguments=arguments, meta=meta)
    fctx = (
        SimpleNamespace(request_context=SimpleNamespace(meta=fastmcp_meta))
        if fastmcp_meta is not None
        else None
    )
    return MiddlewareContext(message=msg, fastmcp_context=fctx)


@pytest.mark.asyncio
async def test_session_id_var_set_precedence_and_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_meta.sessionId takes precedence over CISTERNAL_SESSION_ID, then None."""
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)
    monkeypatch.setenv("CISTERNAL_SESSION_ID", "env-session-fallback")

    observed: list[str | None] = []

    async def call_next(_ctx: Any) -> dict[str, Any]:
        observed.append(session_id_var.get())
        codepath("stepback.status.checked", regime="stepback")
        return {"ok": True}

    mw = CisternalMiddleware()

    # 1) Client-supplied _meta.sessionId on message.meta wins over env var.
    ctx1 = _make_context(
        arguments={"campaign_id": "secret-campaign", "verbose": True, "note": None},
        meta={"sessionId": "client-meta-session"},
    )
    assert session_id_var.get() is None
    await mw.on_call_tool(ctx1, call_next)
    assert session_id_var.get() is None

    # 2) fastmcp_context.request_context.meta.model_extra fallback works.
    ctx2 = _make_context(
        arguments={"dry_run": False},
        fastmcp_meta=SimpleNamespace(model_extra={"sessionId": "fastmcp-meta-session"}),
    )
    await mw.on_call_tool(ctx2, call_next)

    # 3) Env var CISTERNAL_SESSION_ID fallback when _meta absent.
    ctx3 = _make_context(arguments={})
    await mw.on_call_tool(ctx3, call_next)

    # 4) None fallback when both _meta and env var are absent/blank, even on plain Mock().
    monkeypatch.delenv("CISTERNAL_SESSION_ID", raising=False)
    mock_ctx = Mock()
    mock_ctx.message = Mock()
    mock_ctx.message.name = "stepback_status"
    mock_ctx.message.arguments = {"x": 1}
    await mw.on_call_tool(mock_ctx, call_next)

    assert observed == [
        "client-meta-session",
        "fastmcp-meta-session",
        "env-session-fallback",
        None,
    ]
    assert session_id_var.get() is None

    pipeline = pipeline_module.get_pipeline()
    assert pipeline is not None
    pipeline.shutdown(timeout=2.0)
    pipeline_module._global_pipeline = None

    starts = [r for r in shadow.records if r.name == "mcp.call_start"]
    shapes = [r for r in shadow.records if r.name == "mcp.tool_shape"]
    hits = [r for r in shadow.records if r.name == "codepath.hit"]
    ends = [r for r in shadow.records if r.name == "mcp.call_end"]

    assert [r.session_id for r in starts] == observed
    assert [r.session_id for r in shapes] == observed
    assert [r.session_id for r in hits] == observed
    assert [r.session_id for r in ends] == observed

    # Verify arg_shape was attached to both mcp.call_start and mcp.tool_shape without raw values.
    first_shape = starts[0].fields["arg_shape"]
    assert first_shape["present_keys"] == ["campaign_id", "verbose"]
    assert first_shape["null_keys"] == ["note"]
    assert first_shape["bool_flags"] == {"verbose": True}
    assert "secret-campaign" not in json.dumps(starts[0].fields)
    assert shapes[0].fields["arg_shape"] == first_shape
    assert starts[0].mcp_request_id == shapes[0].mcp_request_id


@pytest.mark.asyncio
async def test_session_id_var_set_and_token_reset_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-context ValueError on session_id_var.reset is swallowed safely."""
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    real_tokens: list[Any] = []
    reset_calls: list[Any] = []

    class _RaisingResetVar:
        def set(self, value: str | None) -> Any:
            tok = session_id_var.set(value)
            real_tokens.append(tok)
            return tok

        def reset(self, token: Any) -> None:
            reset_calls.append(token)
            raise ValueError("Token was created in a different Context")

    monkeypatch.setattr(v3_middleware_mod, "session_id_var", _RaisingResetVar())

    observed: list[str | None] = []

    async def call_next(_ctx: Any) -> dict[str, Any]:
        observed.append(session_id_var.get())
        return {"status": "ok"}

    mw = CisternalMiddleware()
    ctx = _make_context(meta={"sessionId": "sess-cross-ctx"})
    try:
        result = await mw.on_call_tool(ctx, call_next)
    finally:
        for tok in reversed(real_tokens):
            session_id_var.reset(tok)

    assert observed == ["sess-cross-ctx"]
    assert len(reset_calls) == 1
    assert result["ok"] is True
    assert result["status"] == "ok"


@pytest.mark.asyncio
async def test_fastmcp_server_propagates_meta_session_id(tmp_path: Path) -> None:
    """Real FastMCP server + PassthroughAdapter propagates _meta.sessionId."""
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    server = fastmcp.FastMCP("session-test")
    server.add_middleware(CisternalMiddleware(adapter=PassthroughAdapter(), reraise=True))

    observed: list[str | None] = []

    @server.tool
    def echo_flag(flag: bool) -> dict[str, Any]:
        observed.append(session_id_var.get())
        return {"flag": flag}

    async with fastmcp.Client(server) as client:
        await client.call_tool(
            "echo_flag", {"flag": True}, meta={"sessionId": "real-fastmcp-sid"}
        )

    assert observed == ["real-fastmcp-sid"]
    assert session_id_var.get() is None


@pytest.mark.asyncio
async def test_middleware_tool_shape_cwd_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CisternalMiddleware populates mcp.tool_shape cwd from workspace_root_var or os.getcwd()."""
    shadow = ShadowExporter()
    init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=60.0)

    default_dir = tmp_path / "default_cwd"
    default_dir.mkdir()
    ws_dir = tmp_path / "bound_ws"
    ws_dir.mkdir()
    monkeypatch.chdir(default_dir)

    async def call_next(_ctx: Any) -> dict[str, Any]:
        return {"ok": True}

    mw = CisternalMiddleware()
    ctx = _make_context(arguments={"flag": True})

    # 1) Unbound workspace_root_var falls back to os.getcwd().
    await mw.on_call_tool(ctx, call_next)

    # 2) Bound workspace_root_context takes precedence over os.getcwd().
    with workspace_root_context(ws_dir):
        await mw.on_call_tool(ctx, call_next)

    pipeline = pipeline_module.get_pipeline()
    assert pipeline is not None
    pipeline.shutdown(timeout=2.0)
    pipeline_module._global_pipeline = None

    shapes = [r for r in shadow.records if r.name == "mcp.tool_shape"]
    assert len(shapes) == 2
    assert shapes[0].fields["cwd"] == str(default_dir)
    assert shapes[1].fields["cwd"] == str(ws_dir)
