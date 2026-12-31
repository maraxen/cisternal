# Antigravity agent `tools` names (debt 2954)

Date: 2026-12-31. Tool: agy 1.6.7. Probes ran offline, with `env -i HOME=<empty temp dir> PATH=... TERM=dumb`.
No model session was started and no login was attempted.

## Question

Which names does agy accept in an agent's `tools` list, and does an unknown name ignore the limit,
reject the agent, or widen access?

## Evidence

1. **Validator probe (`agy plugin validate --json`).** Three throwaway plugins, each with one agent.
   - `tools` as a YAML list with `view_file`: one agent counted, no finding about the tool name.
   - `tools` as a YAML list with `NotARealTool`: one agent counted, no finding. An unknown name is
     accepted silently.
   - `tools` as a string (`"Read, Bash"`): error "cannot unmarshal !!str into []string. The loader
     skips this agent". So a string form drops the agent.
   Conclusion: the validator accepts any name in a list. Acceptance is not proof that a name limits
   anything.

2. **Binary strings (agy 1.6.7).** The binary contains runtime tool names: `view_file`, `run_command`,
   `search_web`, `read_url_content`, `list_dir`, `command_status`, `write_to_file`, `edit_file`. They
   appear as Go source paths (for example, a tool implementation file per name) and as handler names.
   Nothing in the strings ties these names to the agent `tools` frontmatter field, and no sample
   agent shows how a limit is enforced. A model session would be needed to see enforcement, and that
   is not permitted here.

## Decision

No `tools` name is translated (`_AGY_AGENT_TOOLS` is empty in `src/cisternal/export/antigravity.py`).
An agent with a tool limit is left out with a warning and is never exported with wider access (owner
decision B). An agent with no tool limit is exported without a `tools` key. The export never writes a
`model` key.

## Not verified

- Whether a name from item 2 limits an agent at run time. Enforcement was not observed.
- Whether an agy version after 1.6.7 changes the `tools` behaviour.
