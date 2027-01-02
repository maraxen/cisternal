"""Shared markdown formatters for asset emitters."""

from __future__ import annotations

import json

import yaml

from cisternal.assets.bundle import AgentAsset, CommandAsset, SkillAsset


def _yaml_scalar(value: object) -> str:
    """Render ``value`` as a YAML frontmatter scalar, quoting only if unsafe.

    Bug (cisternal/fix-description-yaml-escaping): the export formatters used
    to interpolate field values directly into unquoted YAML plain scalars.
    Plain scalars have real syntax rules -- e.g. `` #`` starts a comment
    (silently truncating everything after it) and ``: `` is a hard parse
    error -- so values containing either broke YAML parsing while looking
    fine to a human `cat`-ing the file.

    Safety is determined by round-tripping ``value`` through the real YAML
    parser rather than hand-enumerating unsafe productions: a first attempt
    at this used a hand-rolled set of indicator-char/whitespace/``: ``/`` #``
    checks, which missed YAML 1.1 productions PyYAML's default resolver
    still treats as non-string (sexagesimal ints like ``"16:9"`` -> ``969``,
    hex like ``"0x1A"`` -> ``26``, binary like ``"0b1010"`` -> ``10``). Using
    ``yaml.safe_load`` as ground truth subsumes every case the heuristic was
    trying to enumerate (and any future YAML 1.1 resolver production we
    haven't thought of): ``value`` is safe to leave bare iff parsing it back
    yields the identical string (same value AND type -- an int/list/bool
    result is never equal to the original str). Already-safe strings render
    byte-identical to before; unsafe ones get a JSON string literal (also
    valid YAML 1.2 double-quoted scalar syntax, so this needs no separate
    YAML-emitting dependency -- ``ensure_ascii=False`` keeps astral-plane
    Unicode, e.g. emoji, as a single escape/codepoint rather than a split
    UTF-16 surrogate pair that YAML's escape scanner won't recombine).
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        return str(value)
    try:
        safe = yaml.safe_load(f"k: {value}") == {"k": value}
    except Exception:
        safe = False
    if safe:
        return value
    return json.dumps(value, ensure_ascii=False)




def format_agent_markdown(agent: AgentAsset) -> str:
    """Render an agent file. Callers leave out an agent whose limits the surface cannot carry first.

    ``tools`` is written as a list; ``tools: []`` only when the source declared an
    empty list (Copilot reads that as no tools). ``disallowedTools`` is written
    only when set. ``permissionMode`` is never written: no surface that writes
    agent files carries it.
    """
    lines = ["---", f"name: {_yaml_scalar(agent.name)}"]
    if agent.description:
        lines.append(f"description: {_yaml_scalar(agent.description)}")
    if agent.tools:
        lines.append("tools:")
        for tool in agent.tools:
            lines.append(f"  - {_yaml_scalar(tool)}")
    elif agent.no_tools:
        lines.append("tools: []")
    if agent.disallowed_tools:
        lines.append("disallowedTools:")
        for tool in agent.disallowed_tools:
            lines.append(f"  - {_yaml_scalar(tool)}")
    if agent.model:
        lines.append(f"model: {_yaml_scalar(agent.model)}")
    lines.append("---")
    body = agent.body or ""
    if body and not body.startswith("\n"):
        lines.append("")
    return "\n".join(lines) + body


def _yaml_list(key: str, items: tuple[str, ...]) -> list[str]:
    if not items:
        return []
    return [f"{key}:", *(f"  - {_yaml_scalar(item)}" for item in items)]


def format_skill_markdown(skill: SkillAsset) -> str:
    """Render a SKILL.md frontmatter block from the documented Claude Code keys.

    Key order follows the docs table. Keys at their absent value are omitted.
    ``triggers`` is never written: Claude Code ignores it, so its phrases are
    folded into ``when_to_use``.
    """
    lines = ["---", f"name: {_yaml_scalar(skill.name)}"]
    if skill.description:
        lines.append(f"description: {_yaml_scalar(skill.description)}")
    when_to_use = skill.effective_when_to_use
    if when_to_use:
        lines.append(f"when_to_use: {_yaml_scalar(when_to_use)}")
    lines.extend(_yaml_list("paths", skill.paths))
    if skill.argument_hint:
        lines.append(f"argument-hint: {_yaml_scalar(skill.argument_hint)}")
    lines.extend(_yaml_list("arguments", skill.arguments))
    if skill.disable_model_invocation:
        lines.append("disable-model-invocation: true")
    if not skill.user_invocable:
        lines.append("user-invocable: false")
    lines.extend(_yaml_list("allowed-tools", skill.allowed_tools))
    lines.extend(_yaml_list("disallowed-tools", skill.disallowed_tools))
    for key, value in (
        ("model", skill.model),
        ("effort", skill.effort),
        ("context", skill.context),
        ("agent", skill.agent),
        ("shell", skill.shell),
        ("license", skill.license),
        ("compatibility", skill.compatibility),
    ):
        if value:
            lines.append(f"{key}: {_yaml_scalar(value)}")
    lines.append("---")
    body = skill.body or ""
    if body and not body.startswith("\n"):
        lines.append("")
    return "\n".join(lines) + body


def format_command_markdown(command: CommandAsset) -> str:
    lines = ["---", f"name: {_yaml_scalar(command.name)}"]
    if command.description:
        lines.append(f"description: {_yaml_scalar(command.description)}")
    lines.append("---")
    body = command.body or ""
    if body and not body.startswith("\n"):
        lines.append("")
    return "\n".join(lines) + body



