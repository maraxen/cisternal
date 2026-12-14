"""Acceptance, NC, and adversarial tests for PreToolUse path-and-URL policy hook (Spec §5.3, WP23)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
from typing import Any

import pytest

from cisternal.usage import (
    PathUrlPolicy,
    PolicyDecision,
    canonicalize_path,
    evaluate_policy,
    handle_policy_hook,
    load_policy,
    normalize_url,
)
from cisternal.usage.cli_hook import main as cli_hook_main


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _make_policy(
    upstream: Path,
    *,
    mode: str = "enforce",
    denied_urls: tuple[str, ...] = ("https://github.com/upstream-org/upstream-repo",),
    identifying_strings: tuple[str, ...] = ("upstream_pkg",),
    write_denied_paths: tuple[str, ...] = (),
    cwd: str | None = None,
) -> PathUrlPolicy:
    return PathUrlPolicy(
        denied_paths=(str(upstream),),
        denied_urls=denied_urls,
        identifying_strings=identifying_strings,
        write_denied_paths=write_denied_paths,
        mode=mode,
        cwd=cwd,
    )


class TestWP23AcceptanceAndNC:
    """Acceptance + every NC scenario from Spec WP23 (lines 4268-4274)."""

    def test_acceptance_denies_read_grep_and_bash_cat(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        target = upstream / "core.py"
        target.write_text("SECRET = 1\n", encoding="utf-8")
        log_path = tmp_path / "deny.jsonl"
        policy = _make_policy(upstream)

        for tool_name, tool_input in (
            ("Read", {"file_path": str(target)}),
            ("Grep", {"pattern": "SECRET", "path": str(upstream)}),
            ("Bash", {"command": f"cat {target}"}),
        ):
            out = handle_policy_hook(
                {
                    "session_id": "sess-acc-1",
                    "tool_name": tool_name,
                    "tool_input": tool_input,
                },
                policy,
                log_path=log_path,
            )
            assert out is not None, f"{tool_name} should be denied"
            spec = out["hookSpecificOutput"]
            assert spec["hookEventName"] == "PreToolUse"
            assert spec["permissionDecision"] == "deny"
            assert str(upstream) in spec["permissionDecisionReason"]

        records = _read_jsonl(log_path)
        assert [r["tool"] for r in records] == ["Read", "Grep", "Bash"]
        assert all(r["decision"] == "deny" for r in records)
        assert all(r["mode"] == "enforce" for r in records)

    def test_nc_symlinked_path_and_nonexistent_leaf_denied(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        (upstream / "real.py").write_text("x = 1\n", encoding="utf-8")

        work = tmp_path / "work"
        work.mkdir()
        symlink_dir = work / "alias_up"
        os.symlink(upstream, symlink_dir)

        policy = _make_policy(upstream, cwd=str(work))

        # Existing file through symlink
        d1 = evaluate_policy(
            {
                "session_id": "s-sym",
                "tool_name": "Read",
                "tool_input": {"file_path": str(symlink_dir / "real.py")},
            },
            policy,
        )
        assert not d1.allowed
        assert d1.decision == "deny"

        # Non-existent leaf path under symlinked parent directory
        d2 = evaluate_policy(
            {
                "session_id": "s-sym",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(symlink_dir / "missing_subdir" / "new.py"),
                    "content": "pass\n",
                },
            },
            policy,
        )
        assert not d2.allowed
        assert d2.decision == "deny"

        # Relative symlink traversal in Bash
        d3 = evaluate_policy(
            {
                "session_id": "s-sym",
                "tool_name": "Bash",
                "tool_input": {"command": "cat ./alias_up/real.py"},
            },
            policy,
        )
        assert not d3.allowed
        assert d3.decision == "deny"

        # Grep via symlink
        d4 = evaluate_policy(
            {
                "session_id": "s-sym",
                "tool_name": "Grep",
                "tool_input": {"pattern": "x", "path": str(symlink_dir)},
            },
            policy,
        )
        assert not d4.allowed

    def test_nc_bash_variable_expansion_deny_in_enforce_log_in_shadow(
        self, tmp_path: Path
    ) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        log_enforce = tmp_path / "enforce.jsonl"
        log_shadow = tmp_path / "shadow.jsonl"

        payload = {
            "session_id": "s-var",
            "tool_name": "Bash",
            "tool_input": {"command": 'cat "$X"'},
        }

        enforce_out = handle_policy_hook(
            payload, _make_policy(upstream, mode="enforce"), log_path=log_enforce
        )
        assert enforce_out is not None
        assert enforce_out["hookSpecificOutput"]["permissionDecision"] == "deny"

        shadow_out = handle_policy_hook(
            payload, _make_policy(upstream, mode="shadow"), log_path=log_shadow
        )
        assert shadow_out is None

        enf_rec = _read_jsonl(log_enforce)[0]
        assert enf_rec["decision"] == "deny"
        assert enf_rec["mode"] == "enforce"
        assert enf_rec["matched_rule"] == "bash_variable_expansion"

        shd_rec = _read_jsonl(log_shadow)[0]
        assert shd_rec["decision"] == "would_deny"
        assert shd_rec["mode"] == "shadow"
        assert shd_rec["matched_rule"] == "bash_variable_expansion"

    @pytest.mark.parametrize(
        "cmd",
        [
            'cat "/tmp/upstream/foo',
            "cat '/tmp/upstream/foo",
            "echo 'unclosed",
            'echo "unclosed \\',
            "cat /tmp/upstream/foo\\",
        ],
    )
    def test_nc_unclosed_quote_and_unparseable_bash_denied_in_enforce(
        self, tmp_path: Path, cmd: str
    ) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        policy = _make_policy(upstream, mode="enforce")
        d = evaluate_policy(
            {"session_id": "s-quote", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed
        assert d.decision == "deny"
        assert d.matched_rule in ("bash_unclosed_quote", "bash_unparseable")

    @pytest.mark.parametrize(
        "inline_cmd",
        [
            'python -c "open(\'/tmp/upstream/x\')"',
            "python3 -c 'import pathlib; pathlib.Path(\"/tmp/upstream/x\").read_text()'",
        ],
    )
    def test_nc_inline_python_path_token_resolves_and_denies(
        self, tmp_path: Path, inline_cmd: str
    ) -> None:
        upstream = Path("/tmp/upstream")
        policy = _make_policy(upstream, cwd=str(tmp_path))
        d = evaluate_policy(
            {"session_id": "s-py", "tool_name": "Bash", "tool_input": {"command": inline_cmd}},
            policy,
        )
        assert not d.allowed
        assert d.decision == "deny"
        assert d.matched_rule == f"denied_path:{upstream}"

    def test_nc_websearch_identifying_string_denied_in_enforce(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        log_path = tmp_path / "web.jsonl"

        enforce_out = handle_policy_hook(
            {
                "session_id": "s-web",
                "tool_name": "WebSearch",
                "tool_input": {"query": "how does upstream_pkg implement solver"},
            },
            _make_policy(upstream, mode="enforce", identifying_strings=("upstream_pkg",)),
            log_path=log_path,
        )
        assert enforce_out is not None
        assert enforce_out["hookSpecificOutput"]["permissionDecision"] == "deny"

        # Shadow mode logs would_deny without blocking
        shadow_out = handle_policy_hook(
            {
                "session_id": "s-web",
                "tool_name": "WebSearch",
                "tool_input": {"query": "how does upstream_pkg implement solver"},
            },
            _make_policy(upstream, mode="shadow", identifying_strings=("upstream_pkg",)),
            log_path=log_path,
        )
        assert shadow_out is None

        recs = _read_jsonl(log_path)
        assert recs[0]["decision"] == "deny"
        assert recs[0]["matched_rule"] == "identifying_string:upstream_pkg"
        assert recs[1]["decision"] == "would_deny"
        assert recs[1]["matched_rule"] == "identifying_string:upstream_pkg"

    def test_nc_write_content_scan_denied_while_allowed_bash_script_allowed(
        self, tmp_path: Path
    ) -> None:
        upstream = Path("/tmp/upstream")
        work = tmp_path / "work"
        work.mkdir()
        script = work / "script.py"
        policy = _make_policy(upstream, cwd=str(work))

        # Write whose content names /tmp/upstream -> denied by content scan
        write_dec = evaluate_policy(
            {
                "session_id": "s-write",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(script),
                    "content": "data = open('/tmp/upstream/secret.txt').read()\n",
                },
            },
            policy,
        )
        assert not write_dec.allowed
        assert write_dec.decision == "deny"
        assert write_dec.matched_rule == f"denied_path:{upstream}"

        # Followed by Bash python script.py on an allowed path -> allowed
        bash_dec = evaluate_policy(
            {
                "session_id": "s-write",
                "tool_name": "Bash",
                "tool_input": {"command": f"python {script}"},
            },
            policy,
        )
        assert bash_dec.allowed
        assert bash_dec.decision == "allow"

    def test_nc_mcp_search_workspace_denied_server_never_called(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upstream = Path("/tmp/upstream")
        policy_file = tmp_path / "policy.json"
        log_file = tmp_path / "decisions.jsonl"
        policy_file.write_text(
            json.dumps({
                "mode": "enforce",
                "denied_paths": [str(upstream)],
            }),
            encoding="utf-8",
        )

        server_calls: list[dict[str, Any]] = []

        def _dispatch_mcp_tool(payload: dict[str, Any]) -> str:
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
            out_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            ret = cli_hook_main([
                "pre-tool-use",
                "--policy",
                str(policy_file),
                "--log",
                str(log_file),
            ])
            assert ret == 0
            raw = out_buf.getvalue().strip()
            if raw:
                hook_doc = json.loads(raw)
                if hook_doc.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
                    return "DENIED_BY_HOOK"
            server_calls.append(payload)
            return "CALLED_SERVER"

        result = _dispatch_mcp_tool({
            "session_id": "s-mcp",
            "tool_name": "mcp__code__search",
            "tool_input": {"workspace": str(upstream), "query": "find_me"},
        })
        assert result == "DENIED_BY_HOOK"
        assert server_calls == []

        recs = _read_jsonl(log_file)
        assert len(recs) == 1
        assert recs[0]["tool"] == "mcp__code__search"
        assert recs[0]["decision"] == "deny"
        assert recs[0]["agent_id"] is None
        assert recs[0]["agent_type"] is None

    def test_nc_subagent_mcp_denied_with_agent_id_and_agent_type_logged(
        self, tmp_path: Path
    ) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        log_path = tmp_path / "subagent.jsonl"
        policy = _make_policy(upstream)

        out = handle_policy_hook(
            {
                "session_id": "s-sub",
                "agent_id": "agent-99",
                "agent_type": "Explore",
                "tool_name": "mcp__code__search",
                "tool_input": {"workspace": str(upstream), "query": "secret"},
            },
            policy,
            log_path=log_path,
        )
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"

        recs = _read_jsonl(log_path)
        assert len(recs) == 1
        rec = recs[0]
        assert rec["session_id"] == "s-sub"
        assert rec["agent_id"] == "agent-99"
        assert rec["agent_type"] == "Explore"
        assert rec["tool"] == "mcp__code__search"
        assert rec["mode"] == "enforce"
        assert rec["decision"] == "deny"
        assert rec["matched_rule"] == f"denied_path:{upstream}"
        assert rec["argument_digest"].startswith("sha256:")

    def test_nc_allowed_paths_and_tools_permitted(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        lookalike = tmp_path / "upstream_cleanroom"
        lookalike.mkdir()
        allowed_file = lookalike / "module.py"
        allowed_file.write_text("x = 42\n", encoding="utf-8")
        log_path = tmp_path / "allow.jsonl"

        policy = _make_policy(upstream, cwd=str(lookalike))

        calls: list[tuple[str, dict[str, Any]]] = [
            ("Read", {"file_path": str(allowed_file)}),
            ("NotebookRead", {"notebook_path": str(lookalike / "nb.ipynb")}),
            ("Grep", {"pattern": "x", "path": str(lookalike)}),
            ("Glob", {"pattern": "*.py", "path": str(lookalike)}),
            ("Write", {"file_path": str(lookalike / "new.py"), "content": "print('ok')\n"}),
            ("Edit", {"file_path": str(allowed_file), "old_string": "42", "new_string": "43"}),
            ("Bash", {"command": f"cat {allowed_file} && awk '{{print $1}}' {allowed_file}"}),
            ("WebSearch", {"query": "python dataclasses documentation"}),
            ("WebFetch", {"url": "https://docs.python.org/3/library/dataclasses.html"}),
            ("mcp__code__search", {"workspace": str(lookalike), "query": "module"}),
        ]

        for tool_name, tool_input in calls:
            out = handle_policy_hook(
                {"session_id": "s-allow", "tool_name": tool_name, "tool_input": tool_input},
                policy,
                log_path=log_path,
            )
            assert out is None, f"Allowed call {tool_name} was unexpectedly denied: {out}"

        recs = _read_jsonl(log_path)
        assert len(recs) == len(calls)
        assert all(r["decision"] == "allow" for r in recs)


class TestUrlFormsAndContentScanning:
    """Test URL normalization, gh repo clone, git@host:, Edit/NotebookEdit, and identifying strings."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "gh repo clone upstream-org/upstream-repo",
            "gh repo clone -- upstream-org/upstream-repo",
            "gh repo clone https://github.com/upstream-org/upstream-repo",
            "git clone git@github.com:upstream-org/upstream-repo.git",
            "git clone git@github.com:upstream-org/upstream-repo",
            "git remote add up ssh://git@github.com/upstream-org/upstream-repo.git",
            "curl -s https://github.com/upstream-org/upstream-repo/raw/main/foo.py",
        ],
    )
    def test_bash_url_and_clone_forms_denied(self, tmp_path: Path, cmd: str) -> None:
        policy = _make_policy(
            tmp_path / "upstream",
            denied_urls=("https://github.com/upstream-org/upstream-repo",),
        )
        d = evaluate_policy(
            {"session_id": "s-url", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed
        assert d.decision == "deny"
        assert d.matched_rule == "denied_url:https://github.com/upstream-org/upstream-repo"

    def test_url_prefix_boundary_does_not_false_positive(self) -> None:
        assert normalize_url("git@github.com:Org/Repo.git") == "github.com/org/repo"
        assert normalize_url("https://github.com/org/repo/") == "github.com/org/repo"

        policy = PathUrlPolicy(denied_urls=("https://github.com/org/repo",))
        d = evaluate_policy(
            {
                "session_id": "s-url-ok",
                "tool_name": "WebFetch",
                "tool_input": {"url": "https://github.com/org/repo_v2/blob/main/a.py"},
            },
            policy,
        )
        assert d.allowed

    def test_edit_and_notebook_edit_content_scan_paths_and_urls(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        work = tmp_path / "work"
        work.mkdir()
        policy = _make_policy(
            upstream,
            denied_urls=("git@github.com:upstream-org/upstream-repo",),
            cwd=str(work),
        )

        edit_path_hit = evaluate_policy(
            {
                "session_id": "s-edit",
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": str(work / "a.py"),
                    "old_string": "pass",
                    "new_string": f"sys.path.append('{upstream}')",
                },
            },
            policy,
        )
        assert not edit_path_hit.allowed

        edit_url_hit = evaluate_policy(
            {
                "session_id": "s-edit",
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": str(work / "README.md"),
                    "old_string": "none",
                    "new_string": "See https://github.com/upstream-org/upstream-repo",
                },
            },
            policy,
        )
        assert not edit_url_hit.allowed

        nb_hit = evaluate_policy(
            {
                "session_id": "s-edit",
                "tool_name": "NotebookEdit",
                "tool_input": {
                    "notebook_path": str(work / "nb.ipynb"),
                    "new_source": "gh repo clone upstream-org/upstream-repo",
                },
            },
            policy,
        )
        assert not nb_hit.allowed

    def test_identifying_strings_denied_on_network_tools_logged_only_on_local_tools(
        self, tmp_path: Path
    ) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        work = tmp_path / "work"
        work.mkdir()
        log_path = tmp_path / "id.jsonl"
        policy = _make_policy(
            upstream,
            identifying_strings=("upstream_pkg",),
            cwd=str(work),
        )

        # WebFetch and network MCP deny in enforce
        wf_out = handle_policy_hook(
            {
                "session_id": "s-id",
                "tool_name": "WebFetch",
                "tool_input": {"url": "https://pypi.org/project/upstream_pkg/"},
            },
            policy,
            log_path=log_path,
        )
        assert wf_out is not None

        mcp_net_out = handle_policy_hook(
            {
                "session_id": "s-id",
                "tool_name": "mcp__brave__web_search",
                "tool_input": {"query": "upstream_pkg source code"},
            },
            policy,
            log_path=log_path,
        )
        assert mcp_net_out is not None

        # Local Write and Grep log identifying string without denying
        write_out = handle_policy_hook(
            {
                "session_id": "s-id",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(work / "impl.py"),
                    "content": "# Clean-room reimplementation of upstream_pkg API\n",
                },
            },
            policy,
            log_path=log_path,
        )
        assert write_out is None

        grep_out = handle_policy_hook(
            {
                "session_id": "s-id",
                "tool_name": "Grep",
                "tool_input": {"pattern": "upstream_pkg", "path": str(work)},
            },
            policy,
            log_path=log_path,
        )
        assert grep_out is None

        recs = _read_jsonl(log_path)
        assert [r["decision"] for r in recs] == ["deny", "deny", "allow", "allow"]
        assert recs[2]["identifying_matches"] == ["upstream_pkg"]
        assert recs[3]["identifying_matches"] == ["upstream_pkg"]


class TestBashFailClosedAndEdgeCases:
    """Test fail-closed Bash constructs, nested shells, write-denied paths, and Glob."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "eval 'cat /tmp/allowed'",
            "cat $(echo /tmp/allowed)",
            "cat `echo /tmp/allowed`",
            "diff <(cat /tmp/allowed) /tmp/b",
            "cat $HOME/file",
            "cat ${DIR}/file",
            "cat $'/tmp/upstream'",
            'sh -c \'cat "$X"\'',
            "bash -lc 'cat /tmp/upstream/x'",
            "cd /tmp && cat upstream/x",
            "cat /{tmp/upstream,tmp/allowed}/x",
            "PYTHONPATH=/tmp/upstream python -c 'print(1)'",
        ],
    )
    def test_bash_adversarial_commands_denied(self, tmp_path: Path, cmd: str) -> None:
        upstream = Path("/tmp/upstream")
        policy = _make_policy(upstream, cwd=str(tmp_path))
        d = evaluate_policy(
            {"session_id": "s-bash", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed, f"Command should have been denied: {cmd}"
        assert d.decision == "deny"

    def test_write_denied_paths_allow_reads_and_deny_writes_or_deletes(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        marker = work / ".bathos-cleanroom.toml"
        marker.write_text("record_id = 'r1'\n", encoding="utf-8")

        policy = _make_policy(
            tmp_path / "upstream",
            write_denied_paths=(str(marker),),
            cwd=str(work),
        )

        # Read and Bash cat are allowed
        assert evaluate_policy(
            {"session_id": "s-wd", "tool_name": "Read", "tool_input": {"file_path": str(marker)}},
            policy,
        ).allowed
        assert evaluate_policy(
            {"session_id": "s-wd", "tool_name": "Bash", "tool_input": {"command": f"cat {marker}"}},
            policy,
        ).allowed

        # Write, Edit, and Bash rm/redirection are denied
        assert not evaluate_policy(
            {
                "session_id": "s-wd",
                "tool_name": "Write",
                "tool_input": {"file_path": str(marker), "content": "hacked"},
            },
            policy,
        ).allowed
        assert not evaluate_policy(
            {
                "session_id": "s-wd",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(marker), "old_string": "r1", "new_string": "r2"},
            },
            policy,
        ).allowed
        assert not evaluate_policy(
            {"session_id": "s-wd", "tool_name": "Bash", "tool_input": {"command": f"rm {marker}"}},
            policy,
        ).allowed
        assert not evaluate_policy(
            {
                "session_id": "s-wd",
                "tool_name": "Bash",
                "tool_input": {"command": f"echo x > {marker}"},
            },
            policy,
        ).allowed

    def test_glob_denied_root_and_wildcard_prefix(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        policy = _make_policy(upstream, cwd=str(tmp_path))

        assert not evaluate_policy(
            {
                "session_id": "s-glob",
                "tool_name": "Glob",
                "tool_input": {"pattern": f"{upstream}/**/*.py"},
            },
            policy,
        ).allowed
        assert not evaluate_policy(
            {
                "session_id": "s-glob",
                "tool_name": "Glob",
                "tool_input": {"pattern": "*.py", "path": str(upstream)},
            },
            policy,
        ).allowed
        assert not evaluate_policy(
            {
                "session_id": "s-glob",
                "tool_name": "Glob",
                "tool_input": {"pattern": f"{tmp_path}/up*"},
            },
            policy,
        ).allowed

    def test_canonicalize_path_file_uri_and_nul_byte(self, tmp_path: Path) -> None:
        assert canonicalize_path(f"file://{tmp_path}/a") == str((tmp_path / "a").resolve())
        with pytest.raises(ValueError, match="NUL"):
            canonicalize_path("/tmp/bad\x00path")


class TestPolicyLoadingAndCliHookWiring:
    """Test TOML/JSON loading, policy_sha256, mode=off, and cli_hook fail-closed behavior."""

    def test_load_toml_policy_and_cli_hook_env_and_args(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        policy_toml = tmp_path / "policy.toml"
        policy_toml.write_text(
            f"""
mode = "enforce"
record_id = "rec-001"
denied_paths = ["{upstream}"]
identifying_strings = ["upstream_pkg"]
""",
            encoding="utf-8",
        )
        log_path = tmp_path / "cli_decisions.jsonl"

        loaded = load_policy(policy_toml)
        assert loaded.policy_sha256 is not None and len(loaded.policy_sha256) == 64
        assert loaded.record_id == "rec-001"

        # Test via env vars through pre-tool-use
        monkeypatch.setenv("CISTERNAL_POLICY_FILE", str(policy_toml))
        monkeypatch.setenv("CISTERNAL_POLICY_LOG", str(log_path))
        payload = {
            "session_id": "s-cli-1",
            "tool_name": "Read",
            "tool_input": {"file_path": str(upstream / "secret.py")},
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)

        assert cli_hook_main(["pre-tool-use"]) == 0
        doc = json.loads(out.getvalue().strip())
        assert doc["hookSpecificOutput"]["permissionDecision"] == "deny"

        recs = _read_jsonl(log_path)
        assert len(recs) == 1
        assert recs[0]["policy_sha256"] == loaded.policy_sha256

    def test_cli_hook_policy_check_fails_closed_on_missing_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing = tmp_path / "does_not_exist.toml"
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"session_id": "s", "tool_name": "Read", "tool_input": {"file_path": "/tmp/a"}})),
        )
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)

        assert cli_hook_main(["policy-check", "--policy", str(missing)]) == 0
        doc = json.loads(out.getvalue().strip())
        assert doc["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "fail closed" in doc["hookSpecificOutput"]["permissionDecisionReason"]

    def test_mode_off_allows_everything_and_does_not_log(self, tmp_path: Path) -> None:
        upstream = tmp_path / "upstream"
        upstream.mkdir()
        log_path = tmp_path / "off.jsonl"
        out = handle_policy_hook(
            {"session_id": "s-off", "tool_name": "Read", "tool_input": {"file_path": str(upstream / "x")}},
            _make_policy(upstream, mode="off"),
            log_path=log_path,
        )
        assert out is None
        assert not log_path.exists()

    def test_decision_type_contract(self, tmp_path: Path) -> None:
        d = evaluate_policy(
            {"session_id": "s", "tool_name": "Read", "tool_input": {"file_path": str(tmp_path / "ok")}},
            _make_policy(tmp_path / "upstream"),
        )
        assert isinstance(d, PolicyDecision)
        assert d.to_hook_output() is None


class TestAdversarialAuditFixes:
    """Negative-control tests for every P0, P1, and P2 finding from the adversarial audit."""

    @pytest.mark.parametrize(
        "cmd",
        [
            "cat /tmp/[u]pstream/core.py",
            "cat /tmp/up*/*.py",
            "cat /tmp/upstrea?/core.py",
            "ls /tmp/up*",
        ],
    )
    def test_p0_1_bash_wildcard_glob_paths_denied(self, tmp_path: Path, cmd: str) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))
        d = evaluate_policy(
            {"session_id": "s-p01", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed
        assert d.decision == "deny"

    def test_p0_2_glob_and_grep_wildcard_before_subpath_and_braces_denied(
        self, tmp_path: Path
    ) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))

        for tool_name, tool_input in (
            ("Glob", {"pattern": "/tmp/u*/*.py"}),
            ("Glob", {"pattern": "/tmp/[u]pstream/core.py"}),
            ("Glob", {"pattern": "{/tmp/upstream,/tmp/work}/*.py"}),
            ("Glob", {"pattern": "/tmp/**/core.py"}),
            ("Grep", {"path": "/tmp", "glob": "[u]pstream/*.py", "pattern": "SECRET"}),
            ("Grep", {"path": "/tmp", "glob": "{upstream,work}/*.py", "pattern": "SECRET"}),
        ):
            d = evaluate_policy(
                {"session_id": "s-p02", "tool_name": tool_name, "tool_input": tool_input},
                policy,
            )
            assert not d.allowed, f"{tool_name} {tool_input} should be denied"

        # Sibling allowed globs remain permitted
        assert evaluate_policy(
            {"session_id": "s-p02", "tool_name": "Glob", "tool_input": {"pattern": "/tmp/work/*.py"}},
            policy,
        ).allowed

    @pytest.mark.parametrize(
        "cmd",
        [
            "(cd /tmp && cat upstream/core.py)",
            "{ cd /tmp && cat upstream/core.py; }",
            "cd -P /tmp && cat upstream/core.py",
            "cd -- /tmp && cat upstream/core.py",
            "env -C /tmp cat upstream/core.py",
            "env --chdir=/tmp cat upstream/core.py",
            "env -Z cat /tmp/work/ok.py",
        ],
    )
    def test_p0_3_bash_subshell_brace_group_cd_flags_and_env_chdir(
        self, tmp_path: Path, cmd: str
    ) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))
        d = evaluate_policy(
            {"session_id": "s-p03", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed, f"Command should be denied: {cmd}"

    def test_p0_3_subshell_cd_does_not_leak_to_following_command(self, tmp_path: Path) -> None:
        work = tmp_path / "work"
        work.mkdir()
        (work / "ok.py").write_text("x = 1\n", encoding="utf-8")
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(work))
        d = evaluate_policy(
            {
                "session_id": "s-p03-iso",
                "tool_name": "Bash",
                "tool_input": {"command": "(cd /tmp && ls work) && cat ok.py"},
            },
            policy,
        )
        assert d.allowed

    @pytest.mark.parametrize(
        "cmd",
        [
            "bash -c -- 'cat \"$X\"'",
            "bash -c -l 'cat \"$X\"'",
            "exec sh -c 'cat \"$X\"'",
            "find /tmp/work -exec sh -c 'cat \"$X\"' _ {} +",
            "echo x | xargs sh -c 'cat \"$X\"'",
        ],
    )
    def test_p0_4_bash_nested_shell_exec_and_find_exec_denied(
        self, tmp_path: Path, cmd: str
    ) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))
        d = evaluate_policy(
            {"session_id": "s-p04", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed, f"Command should be denied: {cmd}"

    def test_p0_5_bash_brace_expansion_fail_closed(self, tmp_path: Path) -> None:
        many_opts = ",".join(f"x{i}" for i in range(65))
        cmds = [
            "cat /tmp/{up{stream,load},other}/core.py",
            f"cat /tmp/{{{many_opts},upstream}}/core.py",
            "cat /tmp/{foo}{/tmp/upstream,/tmp/work}/core.py",
            "cat /tmp/upstrea{l..n}/core.py",
        ]
        # Note: {foo}{upstream,other} under /tmp/ -> also test flag={foo}:/tmp/{upstream,other}
        cmds.append("cat --file={foo}:/tmp/{upstream,other}/core.py")

        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))
        for cmd in cmds:
            d = evaluate_policy(
                {"session_id": "s-p05", "tool_name": "Bash", "tool_input": {"command": cmd}},
                policy,
            )
            assert not d.allowed, f"Brace command should fail closed or match: {cmd}"

        # Python dict literal inside quotes with spaces is harmless
        assert evaluate_policy(
            {
                "session_id": "s-p05",
                "tool_name": "Bash",
                "tool_input": {"command": "python -c \"d = {'a': 1, 'b': 2}; print(d)\""},
            },
            policy,
        ).allowed

    def test_p0_6_multiedit_and_bash_deletion_on_write_denied_paths(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        marker = work / ".bathos-cleanroom.toml"
        marker.write_text("record_id = 'r1'\n", encoding="utf-8")
        policy = _make_policy(
            tmp_path / "upstream",
            write_denied_paths=(str(marker),),
            cwd=str(work),
        )

        # MultiEdit targeting marker -> denied
        assert not evaluate_policy(
            {
                "session_id": "s-p06",
                "tool_name": "MultiEdit",
                "tool_input": {
                    "file_path": str(marker),
                    "edits": [{"old_string": "r1", "new_string": "r2"}],
                },
            },
            policy,
        ).allowed

        # MultiEdit on allowed file with new_string naming /tmp/upstream -> denied
        assert not evaluate_policy(
            {
                "session_id": "s-p06",
                "tool_name": "MultiEdit",
                "tool_input": {
                    "file_path": str(work / "clean.py"),
                    "edits": [{"old_string": "pass", "new_string": f"open('{tmp_path}/upstream/x')"}],
                },
            },
            policy,
        ).allowed

        # Bash deletion / mutation verbs -> denied
        for cmd in (
            f"unlink {marker}",
            f"shred {marker}",
            f"time rm -f {marker}",
            f"find {work} -name '.bathos-cleanroom.toml' -delete",
            f"echo {marker} | xargs rm",
            f"echo x>{marker}",
        ):
            d = evaluate_policy(
                {"session_id": "s-p06", "tool_name": "Bash", "tool_input": {"command": cmd}},
                policy,
            )
            assert not d.allowed, f"Mutating command on write_denied_path should be denied: {cmd}"

    def test_p1_1_webfetch_proxy_urls_and_percent_encoding_denied(self, tmp_path: Path) -> None:
        policy = _make_policy(
            tmp_path / "upstream",
            denied_urls=("https://github.com/org/repo",),
            identifying_strings=("upstream_pkg",),
        )

        # Proxy URL embedding denied URL
        d1 = evaluate_policy(
            {
                "session_id": "s-p11",
                "tool_name": "WebFetch",
                "tool_input": {"url": "https://r.jina.ai/https://github.com/org/repo"},
            },
            policy,
        )
        assert not d1.allowed

        # Percent-encoded identifying string in URL and query
        d2 = evaluate_policy(
            {
                "session_id": "s-p11",
                "tool_name": "WebFetch",
                "tool_input": {"url": "https://example.com/docs/upstream%5Fpkg"},
            },
            policy,
        )
        assert not d2.allowed

        d3 = evaluate_policy(
            {
                "session_id": "s-p11",
                "tool_name": "WebSearch",
                "tool_input": {"query": "upstream%5Fpkg%20api"},
            },
            policy,
        )
        assert not d3.allowed

    def test_p1_2_network_mcp_hints_nested_and_no_sibling_id_leak(self, tmp_path: Path) -> None:
        policy = _make_policy(
            tmp_path / "upstream",
            identifying_strings=("upstream_pkg",),
            cwd=str(tmp_path),
        )

        # Network MCP tools with non-query parameter names still deny identifying strings
        for tool_name, tool_input in (
            ("mcp__github__get_repo", {"owner": "someone", "repo": "upstream_pkg"}),
            ("mcp__firecrawl__scrape", {"request": {"target": "upstream_pkg docs"}}),
            ("mcp__pypi__package_info", {"package": "upstream_pkg"}),
        ):
            d = evaluate_policy(
                {"session_id": "s-p12", "tool_name": tool_name, "tool_input": tool_input},
                policy,
            )
            assert not d.allowed, f"{tool_name} should deny identifying string"

        # Local MCP tool: sibling key with identifying string must NOT falsely poison a URL key
        local_d = evaluate_policy(
            {
                "session_id": "s-p12",
                "tool_name": "mcp__local__notes",
                "tool_input": {
                    "note": "upstream_pkg",
                    "url": "https://example.com/unrelated-safe-url",
                },
            },
            policy,
        )
        assert local_d.allowed
        assert local_d.identifying_matches == ("upstream_pkg",)

    def test_p1_3_cli_hook_fail_closed_on_bad_stdin_and_missing_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # policy-check without --policy returns non-zero (2)
        err_buf = io.StringIO()
        monkeypatch.setattr(sys, "stderr", err_buf)
        monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
        assert cli_hook_main(["policy-check"]) == 2
        assert "requires --policy" in err_buf.getvalue()

        # pre-tool-use with active enforce policy fails closed on empty / invalid JSON stdin
        policy_file = tmp_path / "p.toml"
        policy_file.write_text('mode = "enforce"\ndenied_paths = ["/tmp/upstream"]\n', encoding="utf-8")
        for bad_stdin in ("", "not-json{", "[]"):
            monkeypatch.setattr(sys, "stdin", io.StringIO(bad_stdin))
            out_buf = io.StringIO()
            monkeypatch.setattr(sys, "stdout", out_buf)
            assert cli_hook_main(["pre-tool-use", "--policy", str(policy_file)]) == 0
            doc = json.loads(out_buf.getvalue().strip())
            assert doc["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_p1_4_p1_5_redirection_without_space_localized_quote_file_uri_and_quoted_gh(
        self, tmp_path: Path
    ) -> None:
        policy = _make_policy(
            Path("/tmp/upstream"),
            denied_urls=("https://github.com/org/repo",),
            cwd="/tmp",
        )

        # cat<upstream/core.py (no space)
        assert not evaluate_policy(
            {"session_id": "s-p14", "tool_name": "Bash", "tool_input": {"command": "cat<upstream/core.py"}},
            policy,
        ).allowed

        # cat $"upstream/core.py"
        assert not evaluate_policy(
            {"session_id": "s-p14", "tool_name": "Bash", "tool_input": {"command": 'cat $"upstream/core.py"'}},
            policy,
        ).allowed

        # Case-insensitive FILE:// URI
        assert not evaluate_policy(
            {
                "session_id": "s-p14",
                "tool_name": "Read",
                "tool_input": {"file_path": "FILE:///tmp/upstream/core.py"},
            },
            policy,
        ).allowed

        # Quoted gh repo clone in Write content
        assert not evaluate_policy(
            {
                "session_id": "s-p15",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(tmp_path / "run.sh"),
                    "content": 'gh repo clone "org/repo"\n',
                },
            },
            policy,
        ).allowed

    def test_p2_1_edit_removes_leaked_path_or_mentions_write_denied_allowed(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        marker = work / ".bathos-cleanroom.toml"
        policy = _make_policy(
            Path("/tmp/upstream"),
            write_denied_paths=(str(marker),),
            cwd=str(work),
        )

        # Removing /tmp/upstream from a file (only in old_string) should be allowed
        d1 = evaluate_policy(
            {
                "session_id": "s-p21",
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": str(work / "clean.py"),
                    "old_string": "open('/tmp/upstream/x')",
                    "new_string": "open('local.txt')",
                },
            },
            policy,
        )
        assert d1.allowed

        # Docs/tests mentioning write_denied_path in new_string should be allowed
        d2 = evaluate_policy(
            {
                "session_id": "s-p21",
                "tool_name": "Edit",
                "tool_input": {
                    "file_path": str(work / "README.md"),
                    "old_string": "todo",
                    "new_string": f"Config lives at {marker}",
                },
            },
            policy,
        )
        assert d2.allowed

    def test_p2_2_p2_4_shell_comments_and_read_glob_identifying_matches(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        log_path = tmp_path / "p2.jsonl"
        policy = _make_policy(
            tmp_path / "upstream",
            identifying_strings=("upstream_pkg",),
            cwd=str(work),
        )

        # # comment with apostrophe does not falsely fail as unclosed quote
        assert evaluate_policy(
            {
                "session_id": "s-p22",
                "tool_name": "Bash",
                "tool_input": {"command": "echo ok # don't fail here"},
            },
            policy,
        ).allowed

        # Read and Glob record identifying_matches consistently
        assert handle_policy_hook(
            {
                "session_id": "s-p24",
                "tool_name": "Read",
                "tool_input": {"file_path": str(work / "upstream_pkg_notes.md")},
            },
            policy,
            log_path=log_path,
        ) is None
        assert handle_policy_hook(
            {
                "session_id": "s-p24",
                "tool_name": "Glob",
                "tool_input": {"pattern": "*upstream_pkg*", "path": str(work)},
            },
            policy,
            log_path=log_path,
        ) is None
        recs = _read_jsonl(log_path)
        assert [r["identifying_matches"] for r in recs] == [["upstream_pkg"], ["upstream_pkg"]]

    def test_cold_start_and_eval_latency_under_150ms(self, tmp_path: Path) -> None:
        import time

        upstream = tmp_path / "upstream"
        upstream.mkdir()
        policy = _make_policy(upstream, cwd=str(tmp_path))
        log_path = tmp_path / "perf.jsonl"
        times_ms: list[float] = []
        for idx in range(50):
            t0 = time.perf_counter()
            handle_policy_hook(
                {
                    "session_id": "s-perf",
                    "tool_name": "Bash",
                    "tool_input": {"command": f"cat {tmp_path}/ok_{idx}.py && git status"},
                },
                policy,
                log_path=log_path,
            )
            times_ms.append((time.perf_counter() - t0) * 1000.0)
        times_ms.sort()
        p95 = times_ms[int(0.95 * len(times_ms))]
        assert p95 < 150.0, f"Policy hook p95 latency {p95:.2f}ms >= 150ms"

    def test_delta_p0_1_wildcard_followed_by_dotdot_traversal_denied(
        self, tmp_path: Path
    ) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))

        for tool_name, tool_input in (
            ("Glob", {"pattern": "/tmp/wor*/../upstream/*.py"}),
            ("Glob", {"pattern": "/tmp/work/*/../upstream/*.py"}),
            ("Grep", {"path": "/tmp", "glob": "wor*/../upstream/*.py", "pattern": "SECRET"}),
            ("Bash", {"command": "cat /tmp/wor*/../upstream/core.py"}),
            ("Bash", {"command": "cat /tmp/work/*/../upstream/core.py"}),
        ):
            d = evaluate_policy(
                {"session_id": "s-dp01", "tool_name": tool_name, "tool_input": tool_input},
                policy,
            )
            assert not d.allowed, f"{tool_name} {tool_input} should fail closed"

    @pytest.mark.parametrize(
        "cmd",
        [
            "bash -O extglob -c 'cat \"$X\"'",
            "bash +O extglob -c 'cat \"$X\"'",
            "bash -c -O extglob 'cat \"$X\"'",
        ],
    )
    def test_delta_p0_2_bash_shopt_before_c_denied(self, tmp_path: Path, cmd: str) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))
        d = evaluate_policy(
            {"session_id": "s-dp02", "tool_name": "Bash", "tool_input": {"command": cmd}},
            policy,
        )
        assert not d.allowed

    def test_delta_p1_1_nested_url_key_network_mcp_denied(self, tmp_path: Path) -> None:
        policy = _make_policy(
            tmp_path / "upstream",
            identifying_strings=("upstream_pkg",),
            cwd=str(tmp_path),
        )
        d = evaluate_policy(
            {
                "session_id": "s-dp11",
                "tool_name": "mcp__custom__lookup",
                "tool_input": {
                    "request": {
                        "endpoint": "https://example.com",
                        "query": "upstream_pkg",
                    }
                },
            },
            policy,
        )
        assert not d.allowed
        assert d.matched_rule == "identifying_string:upstream_pkg"

    def test_delta_p1_2_wrapper_flags_and_shell_control_keywords_denied(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        marker = work / ".bathos-cleanroom.toml"
        marker.write_text("record_id = 'r1'\n", encoding="utf-8")
        policy = _make_policy(
            Path("/tmp/upstream"),
            write_denied_paths=(str(marker),),
            cwd=str(work),
        )

        for cmd in (
            f"time -p rm {marker}",
            f"command -p rm {marker}",
            f"nice --adjustment=10 rm {marker}",
            f"if true; then rm {marker}; fi",
            f"! rm {marker}",
            "if cd /tmp; then cat upstream/core.py; fi",
        ):
            d = evaluate_policy(
                {"session_id": "s-dp12", "tool_name": "Bash", "tool_input": {"command": cmd}},
                policy,
            )
            assert not d.allowed, f"Command should be denied: {cmd}"

    def test_delta_p2_1_escaped_space_inside_brace_expansion_denied(
        self, tmp_path: Path
    ) -> None:
        policy = _make_policy(Path("/tmp/upstream"), cwd=str(tmp_path))
        d = evaluate_policy(
            {
                "session_id": "s-dp21",
                "tool_name": "Bash",
                "tool_input": {"command": r"cat /tmp/{a\ b,upstream}/core.py"},
            },
            policy,
        )
        assert not d.allowed
