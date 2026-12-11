"""Tests for request-scoped MCP workspace context and WorkspaceContextMiddleware."""

from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import fastmcp
import mcp.types as mt
import pytest
from fastmcp.server.middleware.middleware import MiddlewareContext
from mcp.shared.exceptions import ErrorData, MCPDeprecationWarning, MCPError, NoBackChannelError

from cisternal import (
    AmbiguousWorkspaceRootError,
    clear_registry,
    init,
    resolve_workspace_root,
    tool,
    wire,
    workspace_root_context,
)
from cisternal.adapters.base import PassthroughAdapter
from cisternal.adapters.v3_middleware import CisternalMiddleware
from cisternal.adapters.workspace_middleware import WorkspaceContextMiddleware
from cisternal.telemetry.exporter import ShadowExporter
from cisternal.telemetry.pipeline import shutdown_pipeline as _top_shutdown_pipeline
import cisternal.telemetry.pipeline as _top_pipeline_mod
import cisternal.telemetry.self_obs as _top_self_obs_mod
from cisternal.workspace import (
    parse_file_root_uri,
    workspace_root_source_var,
    workspace_root_var,
    workspace_roots_var,
)


@pytest.fixture(autouse=True)
def _clean_workspace_vars():
    tok1 = workspace_root_var.set(None)
    tok2 = workspace_root_source_var.set(None)
    tok3 = workspace_roots_var.set(())
    yield
    workspace_roots_var.reset(tok3)
    workspace_root_source_var.reset(tok2)
    workspace_root_var.reset(tok1)


@pytest.fixture(autouse=True)
def _clean_telemetry():
    yield
    _top_shutdown_pipeline()
    with _top_self_obs_mod._heartbeat_lock:
        _top_self_obs_mod._heartbeat_thread = None
        _top_self_obs_mod._last_stat = {
            "mtime": None,
            "size": None,
            "ts": None,
            "last_growth_ts": None,
        }
        _top_self_obs_mod._jsonl_path = None

    pm = sys.modules.get("cisternal.telemetry.pipeline")
    if pm is not None and pm is not _top_pipeline_mod:
        pm.shutdown_pipeline()


# ---------------------------------------------------------------------------
# AC-1: Precedence, Overridability, Sentinels, and Existence Checks
# ---------------------------------------------------------------------------


class TestResolveWorkspaceRootPrecedence:
    def test_precedence_chain(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        d_exp = tmp_path / "explicit"
        d_ctx_exp = tmp_path / "ctx_explicit"
        d_pinned = tmp_path / "pinned"
        d_mcp = tmp_path / "mcp"
        d_env = tmp_path / "env"
        for d in (d_exp, d_ctx_exp, d_pinned, d_mcp, d_env):
            d.mkdir()

        monkeypatch.setenv("TEST_PINNED_ROOT", str(d_pinned))
        monkeypatch.setenv("TEST_ENV_ROOT", str(d_env))

        # 1. explicit beats everything
        with workspace_root_context(d_ctx_exp, source="explicit_arg"):
            assert (
                resolve_workspace_root(
                    d_exp,
                    pinned_env_vars=("TEST_PINNED_ROOT",),
                    env_vars=("TEST_ENV_ROOT",),
                )
                == d_exp
            )
            # 2. explicit_arg beats pinned_env_vars
            assert (
                resolve_workspace_root(
                    pinned_env_vars=("TEST_PINNED_ROOT",),
                    env_vars=("TEST_ENV_ROOT",),
                )
                == d_ctx_exp
            )

        # 3. pinned_env_vars beats mcp_root and ambiguous_mcp_roots
        with workspace_root_context(d_mcp, source="mcp_root"):
            assert (
                resolve_workspace_root(
                    pinned_env_vars=("TEST_PINNED_ROOT",),
                    env_vars=("TEST_ENV_ROOT",),
                )
                == d_pinned
            )
            # 4. mcp_root beats env_vars when pinned is unset
            assert resolve_workspace_root(env_vars=("TEST_ENV_ROOT",)) == d_mcp

        # 5. pinned_env_vars rescues ambiguous_mcp_roots; env_vars does NOT
        t_root = workspace_root_var.set(None)
        t_src = workspace_root_source_var.set("ambiguous_mcp_roots")
        t_roots = workspace_roots_var.set((d_mcp, d_env))
        try:
            assert (
                resolve_workspace_root(
                    pinned_env_vars=("TEST_PINNED_ROOT",),
                    env_vars=("TEST_ENV_ROOT",),
                )
                == d_pinned
            )
            with pytest.raises(AmbiguousWorkspaceRootError) as exc_info:
                resolve_workspace_root(env_vars=("TEST_ENV_ROOT",), fallback_cwd=True)
            assert exc_info.value.roots == (d_mcp, d_env)
            assert "project_root" in str(exc_info.value)
        finally:
            workspace_roots_var.reset(t_roots)
            workspace_root_source_var.reset(t_src)
            workspace_root_var.reset(t_root)

        # 6. env_vars beats Path.cwd() when source is None or roots_unavailable
        assert resolve_workspace_root(env_vars=("TEST_ENV_ROOT",)) == d_env
        with workspace_root_context(None, source="roots_unavailable"):
            assert resolve_workspace_root(env_vars=("TEST_ENV_ROOT",)) == d_env

    def test_mcp_fail_closed_vs_cli_cwd_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        # CLI (source is None): falls back to Path.cwd() if fallback_cwd=True
        assert resolve_workspace_root(fallback_cwd=True) == tmp_path
        assert resolve_workspace_root(fallback_cwd=False) is None

        # Inside MCP middleware when roots unavailable/missing/error: fail closed
        for src in ("no_mcp_roots", "roots_unavailable", "roots_error"):
            with workspace_root_context(None, source=src):
                assert resolve_workspace_root(fallback_cwd=True) is None
                assert (
                    resolve_workspace_root(fallback_cwd=True, allow_mcp_cwd_fallback=True)
                    == tmp_path
                )

    def test_existence_and_dir_checks(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist"
        file_path = tmp_path / "afile.txt"
        file_path.write_text("hi", encoding="utf-8")

        assert resolve_workspace_root(missing) == missing
        with pytest.raises(FileNotFoundError):
            resolve_workspace_root(missing, require_exists=True)
        with pytest.raises(FileNotFoundError):
            resolve_workspace_root(missing, require_dir=True)
        assert resolve_workspace_root(file_path, require_exists=True) == file_path
        with pytest.raises(NotADirectoryError):
            resolve_workspace_root(file_path, require_dir=True)

    def test_workspace_root_context_nested_and_none(self, tmp_path: Path) -> None:
        outer = tmp_path / "outer"
        inner = tmp_path / "inner"
        with workspace_root_context(outer):
            assert resolve_workspace_root() == outer
            with workspace_root_context(inner):
                assert resolve_workspace_root() == inner
            assert resolve_workspace_root() == outer
            with workspace_root_context(None):
                assert workspace_root_var.get() is None
                assert workspace_root_source_var.get() is None
            assert resolve_workspace_root() == outer
        assert workspace_root_var.get() is None
        assert workspace_root_source_var.get() is None


# ---------------------------------------------------------------------------
# NC-3: URI Parsing, Sentinels, Type Errors, Non-Existent Host Roots
# ---------------------------------------------------------------------------


class TestUriAndSentinelSafety:
    @pytest.mark.parametrize(
        "bad_uri",
        [
            None,
            b"file:///tmp",
            "",
            "   ",
            "file:///a/%00bad",
            "file:///a/\x00bad",
            "file:///repo?x=1",
            "file:///repo#frag",
            "file:relative/path",
            "file://otherhost/path",
            "file:////unc/share",
            "https://example.com/repo",
        ],
    )
    def test_parse_file_root_uri_rejects_unsafe(self, bad_uri: Any) -> None:
        assert parse_file_root_uri(bad_uri) is None

    def test_parse_file_root_uri_non_str_raising_object(self) -> None:
        class _BadStr:
            def __str__(self) -> str:
                raise RuntimeError("boom")

        assert parse_file_root_uri(_BadStr()) is None

    def test_parse_file_root_uri_localhost_and_normpath(self, tmp_path: Path) -> None:
        sub = tmp_path / "a" / "b"
        sub.mkdir(parents=True)
        uri = f"file://LOCALHOST{tmp_path}/a/x/../b"
        assert parse_file_root_uri(uri) == sub
        assert parse_file_root_uri(uri, resolve=True) == sub.resolve()

    def test_sentinel_and_type_validation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        for sentinel in (None, "", "   ", ".", "./", ".\\", Path("")):
            assert resolve_workspace_root(sentinel) == tmp_path

        for bad_type in (False, True, 0, 123, ["a"], b"/tmp"):
            with pytest.raises(TypeError):
                resolve_workspace_root(bad_type)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="NUL"):
            resolve_workspace_root("/tmp/bad\x00path")


# ---------------------------------------------------------------------------
# AC-2, AC-3, NC-1, NC-2: Live FastMCP Integration & Middleware Contracts
# ---------------------------------------------------------------------------


def _build_workspace_server(*mw_kwargs: Any, **kw: Any) -> fastmcp.FastMCP:
    server = fastmcp.FastMCP("ws-test")
    server.add_middleware(WorkspaceContextMiddleware(**kw))

    @server.tool
    async def inspect_ws(
        project_root: str = "",
        working_dir: str = ".",
        workspace: str = "",
        delay_s: float = 0.0,
    ) -> dict[str, Any]:
        if delay_s > 0:
            await asyncio.sleep(delay_s)
        root = resolve_workspace_root(fallback_cwd=True)
        return {
            "resolved": str(root) if root is not None else None,
            "var": str(workspace_root_var.get()) if workspace_root_var.get() else None,
            "source": workspace_root_source_var.get(),
            "roots": [str(r) for r in workspace_roots_var.get()],
        }

    return server


class TestWorkspaceContextMiddlewareLiveFastMCP:
    @pytest.mark.asyncio
    async def test_legacy_single_root_and_working_dir_dot_sentinel(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        server = _build_workspace_server(arg_names=("working_dir", "project_root"))

        # working_dir="." (maraxiom style) must NOT clobber single mcp_root;
        # workspace="bathos" (non-absolute slug) must also be ignored.
        async with fastmcp.Client(server, roots=[repo.as_uri()], mode="legacy") as client:
            res = await client.call_tool("inspect_ws", {"working_dir": ".", "workspace": "bathos"})
            assert res.data["resolved"] == str(repo.resolve())
            assert res.data["source"] == "mcp_root"
            assert res.data["roots"] == [str(repo.resolve())]

    @pytest.mark.asyncio
    async def test_concurrent_isolation_legacy_clients_and_sync_shim(self, tmp_path: Path) -> None:
        r1 = (tmp_path / "r1").resolve()
        r2 = (tmp_path / "r2").resolve()
        r3 = (tmp_path / "r3").resolve()
        for r in (r1, r2, r3):
            r.mkdir()

        clear_registry(name="ws_sync_test")
        try:
            server = fastmcp.FastMCP("ws-sync-wired")
            server.add_middleware(WorkspaceContextMiddleware())

            @tool(registry="ws_sync_test")
            def sync_ws_tool(project_root: str = "") -> dict[str, Any]:
                # Synchronous tool invoked via cisternal.registration.shim.dispatch()
                resolved = resolve_workspace_root(fallback_cwd=True)
                return {
                    "resolved": str(resolved) if resolved else None,
                    "source": workspace_root_source_var.get(),
                }

            @server.tool
            async def async_ws_tool(
                project_root: str = "", delay_s: float = 0.02
            ) -> dict[str, Any]:
                await asyncio.sleep(delay_s)
                resolved = resolve_workspace_root(fallback_cwd=True)
                return {
                    "resolved": str(resolved) if resolved else None,
                    "source": workspace_root_source_var.get(),
                }

            wire(server, registry="ws_sync_test")

            async def call_with_root(root_uri: str | None, explicit: str, delay: float) -> Any:
                async with fastmcp.Client(
                    server,
                    roots=[root_uri] if root_uri else None,
                    mode="legacy",
                ) as client:
                    if explicit:
                        return (
                            await client.call_tool(
                                "async_ws_tool", {"project_root": explicit, "delay_s": delay}
                            )
                        ).data
                    return (await client.call_tool("async_ws_tool", {"delay_s": delay})).data

            async def call_sync(root_uri: str) -> Any:
                async with fastmcp.Client(server, roots=[root_uri], mode="legacy") as client:
                    return (await client.call_tool("sync_ws_tool", {})).data

            out1, out2, out3, out_sync = await asyncio.gather(
                call_with_root(r1.as_uri(), "", 0.03),
                call_with_root(r2.as_uri(), str(r3), 0.01),
                call_with_root(r2.as_uri(), "", 0.02),
                call_sync(r1.as_uri()),
            )
            assert out1 == {"resolved": str(r1), "source": "mcp_root"}
            assert out2 == {"resolved": str(r3), "source": "explicit_arg"}
            assert out3 == {"resolved": str(r2), "source": "mcp_root"}
            assert out_sync == {"resolved": str(r1), "source": "mcp_root"}
        finally:
            clear_registry(name="ws_sync_test")

    @pytest.mark.asyncio
    async def test_nc1_ambiguous_roots_fail_closed_and_symlink_dedup(self, tmp_path: Path) -> None:
        r1 = (tmp_path / "r1").resolve()
        r2 = (tmp_path / "r2").resolve()
        r1.mkdir()
        r2.mkdir()
        link = tmp_path / "r1_link"
        os.symlink(r1, link)

        server = fastmcp.FastMCP("ws-ambig")
        server.add_middleware(WorkspaceContextMiddleware())

        @server.tool
        async def check_ambig(project_root: str = "") -> dict[str, Any]:
            src = workspace_root_source_var.get()
            roots = [str(p) for p in workspace_roots_var.get()]
            try:
                resolved = str(resolve_workspace_root(fallback_cwd=True))
                err = None
            except AmbiguousWorkspaceRootError as exc:
                resolved = None
                err = [str(p) for p in exc.roots]
            return {"source": src, "roots": roots, "resolved": resolved, "err": err}

        # 2 distinct roots -> fail-closed AmbiguousWorkspaceRootError
        async with fastmcp.Client(
            server, roots=[r1.as_uri(), r2.as_uri()], mode="legacy"
        ) as client:
            res = await client.call_tool("check_ambig", {})
            assert res.data == {
                "source": "ambiguous_mcp_roots",
                "roots": [str(r1), str(r2)],
                "resolved": None,
                "err": [str(r1), str(r2)],
            }
            # Explicit override still succeeds
            res_exp = await client.call_tool("check_ambig", {"project_root": str(r2)})
            assert res_exp.data["source"] == "explicit_arg"
            assert res_exp.data["resolved"] == str(r2)

        # Canonical symlink deduplication -> 1 root ("mcp_root")
        async with fastmcp.Client(
            server, roots=[r1.as_uri(), link.as_uri()], mode="legacy"
        ) as client:
            res_dedup = await client.call_tool("check_ambig", {})
            assert res_dedup.data == {
                "source": "mcp_root",
                "roots": [str(r1)],
                "resolved": str(r1),
                "err": None,
            }

    @pytest.mark.asyncio
    async def test_nc2_modern_2026_07_28_short_circuits_without_warning(
        self, tmp_path: Path
    ) -> None:
        r1 = (tmp_path / "r1").resolve()
        r1.mkdir()
        server = _build_workspace_server()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            # Default mode="auto" negotiates 2026-07-28 where list_roots is deprecated
            async with fastmcp.Client(server, roots=[r1.as_uri()], mode="auto") as client:
                res = await client.call_tool("inspect_ws", {})
                assert res.data == {
                    "resolved": None,
                    "var": None,
                    "source": "roots_unavailable",
                    "roots": [],
                }
        deprecation_warnings = [w for w in caught if issubclass(w.category, MCPDeprecationWarning)]
        assert deprecation_warnings == []

    @pytest.mark.asyncio
    async def test_nc2_concurrent_warning_filter_not_mutated_across_await(
        self, tmp_path: Path
    ) -> None:
        r1 = (tmp_path / "r1").resolve()
        r1.mkdir()
        filters_before = list(warnings.filters)

        mw = WorkspaceContextMiddleware(roots_timeout_s=0.5)

        class _SlowSession:
            protocol_version = "2025-11-25"

            def check_client_capability(self, _cap: Any) -> bool:
                return True

            def list_roots(self) -> Any:
                # Matches @deprecated on ServerSession.list_roots: warning is emitted
                # synchronously when the coroutine is created, not across await.
                warnings.warn("deprecated", MCPDeprecationWarning, stacklevel=2)

                async def _inner() -> mt.ListRootsResult:
                    await asyncio.sleep(0.03)
                    return mt.ListRootsResult(roots=[mt.Root(uri=r1.as_uri())])  # type: ignore[arg-type]

                return _inner()

        ctx = Mock()
        ctx.message = Mock()
        ctx.message.name = "tool"
        ctx.message.arguments = {}
        ctx.fastmcp_context = Mock()
        ctx.fastmcp_context.session = _SlowSession()

        observed_filter_snapshots: list[list[Any]] = []

        async def call_next(_ctx: Any) -> str:
            observed_filter_snapshots.append(list(warnings.filters))
            return str(workspace_root_var.get())

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            snapshot_baseline = list(warnings.filters)
            results = await asyncio.gather(*(mw.on_call_tool(ctx, call_next) for _ in range(5)))

        assert results == [str(r1)] * 5
        assert all(snap == snapshot_baseline for snap in observed_filter_snapshots)
        assert [w for w in caught if issubclass(w.category, MCPDeprecationWarning)] == []
        assert warnings.filters == filters_before


# ---------------------------------------------------------------------------
# Unit Edge Cases for WorkspaceContextMiddleware (Timeouts, Errors, Cancels)
# ---------------------------------------------------------------------------


class TestWorkspaceMiddlewareEdgeCases:
    def _make_ctx(
        self,
        *,
        arguments: dict[str, Any] | None = None,
        session: Any = None,
        no_fctx: bool = False,
    ) -> MiddlewareContext:
        msg = Mock()
        msg.name = "tool_x"
        msg.arguments = arguments if arguments is not None else {}
        if no_fctx:
            return MiddlewareContext(message=msg, fastmcp_context=None)
        fctx = Mock()
        fctx.session = session
        return MiddlewareContext(message=msg, fastmcp_context=fctx)

    @pytest.mark.asyncio
    async def test_mixed_file_uri_and_missing_host_root(self, tmp_path: Path) -> None:
        r1 = (tmp_path / "r1").resolve()
        r1.mkdir()
        missing = tmp_path / "missing_on_linux"

        # Mixed local + remote file:// fails closed as ambiguous_mcp_roots
        sess_mixed = Mock()
        sess_mixed.protocol_version = "2025-11-25"
        sess_mixed.check_client_capability.return_value = True

        async def list_mixed() -> Any:
            return Mock(roots=[Mock(uri=r1.as_uri()), Mock(uri="file://otherhost/repo")])

        sess_mixed.list_roots = list_mixed
        mw = WorkspaceContextMiddleware()

        async def inspect_next(_c: Any) -> tuple[Any, Any]:
            return workspace_root_var.get(), workspace_root_source_var.get()

        root, src = await mw.on_call_tool(self._make_ctx(session=sess_mixed), inspect_next)
        assert (root, src) == (None, "ambiguous_mcp_roots")

        # Non-existent host dir -> roots_unavailable when require_root_exists=True
        sess_missing = Mock()
        sess_missing.protocol_version = "2025-11-25"
        sess_missing.check_client_capability.return_value = True

        async def list_missing() -> Any:
            return Mock(roots=[Mock(uri=missing.as_uri())])

        sess_missing.list_roots = list_missing
        root_m, src_m = await mw.on_call_tool(self._make_ctx(session=sess_missing), inspect_next)
        assert (root_m, src_m) == (None, "roots_unavailable")

        # Allowed when require_root_exists=False
        mw_relaxed = WorkspaceContextMiddleware(require_root_exists=False)
        root_r, src_r = await mw_relaxed.on_call_tool(
            self._make_ctx(session=sess_missing), inspect_next
        )
        assert (root_r, src_r) == (missing.resolve(), "mcp_root")

    @pytest.mark.asyncio
    async def test_timeout_no_backchannel_mcp_error_and_no_roots(self, tmp_path: Path) -> None:
        async def inspect_next(_c: Any) -> tuple[Any, Any]:
            return workspace_root_var.get(), workspace_root_source_var.get()

        # Timeout
        sess_slow = Mock()
        sess_slow.protocol_version = "2025-11-25"
        sess_slow.check_client_capability.return_value = True

        async def list_slow() -> Any:
            await asyncio.sleep(0.5)
            return Mock(roots=[])

        sess_slow.list_roots = list_slow
        mw_fast = WorkspaceContextMiddleware(roots_timeout_s=0.02)
        assert await mw_fast.on_call_tool(self._make_ctx(session=sess_slow), inspect_next) == (
            None,
            "roots_error",
        )

        # NoBackChannelError -> roots_unavailable
        sess_nbc = Mock()
        sess_nbc.protocol_version = "2025-11-25"
        sess_nbc.check_client_capability.return_value = True

        async def list_nbc() -> Any:
            raise NoBackChannelError("no backchannel")

        sess_nbc.list_roots = list_nbc
        mw = WorkspaceContextMiddleware()
        assert await mw.on_call_tool(self._make_ctx(session=sess_nbc), inspect_next) == (
            None,
            "roots_unavailable",
        )

        # MCPError -> roots_error
        sess_mcp_err = Mock()
        sess_mcp_err.protocol_version = "2025-11-25"
        sess_mcp_err.check_client_capability.return_value = True

        async def list_mcp_err() -> Any:
            raise MCPError(ErrorData(code=-32601, message="unsupported"))

        sess_mcp_err.list_roots = list_mcp_err
        assert await mw.on_call_tool(self._make_ctx(session=sess_mcp_err), inspect_next) == (
            None,
            "roots_error",
        )

        # Empty roots -> no_mcp_roots
        sess_empty = Mock()
        sess_empty.protocol_version = "2025-11-25"
        sess_empty.check_client_capability.return_value = True

        async def list_empty() -> Any:
            return Mock(roots=[])

        sess_empty.list_roots = list_empty
        assert await mw.on_call_tool(self._make_ctx(session=sess_empty), inspect_next) == (
            None,
            "no_mcp_roots",
        )

        # Missing capability -> roots_unavailable
        sess_nocap = Mock()
        sess_nocap.protocol_version = "2025-11-25"
        sess_nocap.check_client_capability.return_value = False
        assert await mw.on_call_tool(self._make_ctx(session=sess_nocap), inspect_next) == (
            None,
            "roots_unavailable",
        )

        # Missing fastmcp_context -> roots_unavailable
        assert await mw.on_call_tool(self._make_ctx(no_fctx=True), inspect_next) == (
            None,
            "roots_unavailable",
        )

    @pytest.mark.asyncio
    async def test_ac3_exception_and_cancelled_error_reset_tokens(self, tmp_path: Path) -> None:
        r1 = (tmp_path / "r1").resolve()
        r1.mkdir()
        mw = WorkspaceContextMiddleware()
        ctx = self._make_ctx(arguments={"project_root": str(r1)})

        async def raise_runtime(_c: Any) -> Any:
            assert workspace_root_var.get() == r1
            raise RuntimeError("tool boom")

        with pytest.raises(RuntimeError, match="tool boom"):
            await mw.on_call_tool(ctx, raise_runtime)
        assert workspace_root_var.get() is None
        assert workspace_root_source_var.get() is None
        assert workspace_roots_var.get() == ()

        async def raise_cancel(_c: Any) -> Any:
            assert workspace_root_var.get() == r1
            raise asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await mw.on_call_tool(ctx, raise_cancel)
        assert workspace_root_var.get() is None
        assert workspace_root_source_var.get() is None
        assert workspace_roots_var.get() == ()

    @pytest.mark.asyncio
    async def test_nested_prebound_and_non_middleware_preservation(self, tmp_path: Path) -> None:
        r1 = (tmp_path / "r1").resolve()
        r2 = (tmp_path / "r2").resolve()
        r1.mkdir()
        r2.mkdir()
        mw = WorkspaceContextMiddleware()

        called_list_roots = False
        sess = Mock()
        sess.protocol_version = "2025-11-25"
        sess.check_client_capability.return_value = True

        async def list_roots_spy() -> Any:
            nonlocal called_list_roots
            called_list_roots = True
            return Mock(roots=[Mock(uri=r2.as_uri())])

        sess.list_roots = list_roots_spy

        async def inspect_next(_c: Any) -> tuple[Any, Any]:
            return workspace_root_var.get(), workspace_root_source_var.get()

        # Pre-bound with source="mcp_root": inner call without explicit arg preserves outer
        # without issuing list_roots()
        with workspace_root_context(r1, source="mcp_root"):
            out = await mw.on_call_tool(self._make_ctx(session=sess), inspect_next)
            assert out == (r1, "mcp_root")
            assert called_list_roots is False
            # Explicit arg in inner call DOES override temporarily and resets cleanly
            out_exp = await mw.on_call_tool(
                self._make_ctx(arguments={"project_root": str(r2)}, session=sess),
                inspect_next,
            )
            assert out_exp == (r2, "explicit_arg")
            assert workspace_root_var.get() == r1

        # Pre-existing non-middleware scope (workspace_root_var set, source is None)
        # preserved when list_roots() is unavailable
        tok = workspace_root_var.set(r1)
        try:
            out_pre = await mw.on_call_tool(self._make_ctx(no_fctx=True), inspect_next)
            assert out_pre == (r1, None)
            assert workspace_root_var.get() == r1
            assert workspace_root_source_var.get() is None
        finally:
            workspace_root_var.reset(tok)

    @pytest.mark.asyncio
    async def test_require_unambiguous_root_false(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing"
        r2 = (tmp_path / "r2").resolve()
        r2.mkdir()
        sess = Mock()
        sess.protocol_version = "2025-11-25"
        sess.check_client_capability.return_value = True

        async def list_two() -> Any:
            return Mock(roots=[Mock(uri=missing.as_uri()), Mock(uri=r2.as_uri())])

        sess.list_roots = list_two
        mw = WorkspaceContextMiddleware(require_unambiguous_root=False, require_root_exists=True)

        async def inspect_next(_c: Any) -> tuple[Any, Any, Any]:
            return (
                workspace_root_var.get(),
                workspace_root_source_var.get(),
                workspace_roots_var.get(),
            )

        assert await mw.on_call_tool(self._make_ctx(session=sess), inspect_next) == (
            r2,
            "mcp_root",
            (r2,),
        )


# ---------------------------------------------------------------------------
# NC-5: Import Isolation, CisternalMiddleware Integration & Timing Order
# ---------------------------------------------------------------------------


class TestImportIsolationAndCisternalMiddleware:
    def test_nc5_fastmcp_free_import_and_lazy_middleware(self) -> None:
        code = (
            "import sys; sys.modules['fastmcp'] = None; "
            "import cisternal; "
            "assert 'cisternal.adapters.workspace_middleware' not in sys.modules; "
            "assert cisternal.resolve_workspace_root is not None; "
            "assert cisternal.workspace_root_context is not None; "
            "assert cisternal.AmbiguousWorkspaceRootError is not None; "
            "assert 'WorkspaceContextMiddleware' in cisternal.__all__; "
            "assert 'WorkspaceContextMiddleware' in dir(cisternal); "
            "import cisternal.adapters; "
            "assert 'cisternal.adapters.workspace_middleware' not in sys.modules; "
            "import cisternal.registration.cwd_lint"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr

        import ast
        import cisternal.workspace as ws_mod

        tree = ast.parse(Path(ws_mod.__file__).read_text(encoding="utf-8"))
        imported_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_modules.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_modules.add(node.module)
        assert imported_modules <= {
            "__future__",
            "collections.abc",
            "contextlib",
            "contextvars",
            "errno",
            "os",
            "pathlib",
            "typing",
            "urllib.parse",
            "urllib.request",
        }

    def test_lazy_attribute_resolves_workspace_context_middleware(self) -> None:
        fresh_cisternal = importlib.import_module("cisternal")
        fresh_ws_mod = importlib.import_module("cisternal.adapters.workspace_middleware")
        assert fresh_cisternal.WorkspaceContextMiddleware is fresh_ws_mod.WorkspaceContextMiddleware

    @pytest.mark.asyncio
    async def test_nc5_cisternal_middleware_workspace_context_before_t0_and_emit_start(
        self, tmp_path: Path
    ) -> None:
        r1 = (tmp_path / "r1").resolve()
        r1.mkdir()

        observed_in_emit_start: list[Path | None] = []

        class _SpyAdapter(PassthroughAdapter):
            def emit_start(self, tool: str, arg_keys: list[str], request_id: str) -> None:
                observed_in_emit_start.append(workspace_root_var.get())
                super().emit_start(tool, arg_keys, request_id)

        shadow = ShadowExporter()
        init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=0.05)

        sess = Mock()
        sess.protocol_version = "2025-11-25"
        sess.check_client_capability.return_value = True

        async def slow_roots() -> Any:
            await asyncio.sleep(0.08)
            return Mock(roots=[Mock(uri=r1.as_uri())])

        sess.list_roots = slow_roots

        msg = Mock()
        msg.name = "spy_tool"
        msg.arguments = {}
        fctx = Mock()
        fctx.session = sess
        ctx = MiddlewareContext(message=msg, fastmcp_context=fctx)

        async def call_next(_c: Any) -> str:
            return "done"

        mw = CisternalMiddleware(adapter=_SpyAdapter(), reraise=True, workspace_context=True)
        result = await mw.on_call_tool(ctx, call_next)
        assert result == "done"
        assert observed_in_emit_start == [r1]

        await asyncio.sleep(0.1)
        end_records = [r for r in shadow.records if r.name == "mcp.call_end"]
        assert len(end_records) == 1
        # duration_ms must NOT include the 80ms list_roots() RPC latency
        assert end_records[0].fields["duration_ms"] < 50.0
        # Reset after call
        assert workspace_root_var.get() is None

    @pytest.mark.asyncio
    async def test_nc5_standalone_ordering_with_cisternal_middleware_on_real_server(
        self, tmp_path: Path
    ) -> None:
        r1 = (tmp_path / "r1").resolve()
        r1.mkdir()
        shadow = ShadowExporter()
        init(log_dir=tmp_path, exporters=[shadow], heartbeat_interval=0.05)

        server = fastmcp.FastMCP("paired-mw")
        server.add_middleware(WorkspaceContextMiddleware())
        server.add_middleware(CisternalMiddleware(adapter=PassthroughAdapter(), reraise=True))

        @server.tool
        async def ping_ws(project_root: str = "") -> str:
            root = resolve_workspace_root(fallback_cwd=True)
            return str(root)

        async with fastmcp.Client(server, roots=[r1.as_uri()], mode="legacy") as client:
            res = await client.call_tool("ping_ws", {})
            assert res.data == str(r1)

        await asyncio.sleep(0.1)
        assert any(r.name == "mcp.call_end" for r in shadow.records)
