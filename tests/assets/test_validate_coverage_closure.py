"""Tests for FR-7: Asset skill-opportunity closure & Wilson CIs on SkillOpportunityStat."""

from __future__ import annotations

import json
from pathlib import Path

from cisternal.assets.bundle import (
    AssetBundle,
    BundleMetadata,
    CommandAsset,
    McpAsset,
    SkillAsset,
)
from cisternal.assets.validate import (
    build_hermetic_tool_index,
    check_skill_opportunity_closure,
    validate_bundle_guidance,
)
from cisternal.usage.coverage import (
    SkillOpportunityReport,
    SkillOpportunityStat,
    mine_skill_opportunities,
)
from cisternal.usage.usage import wilson_confidence_interval


def _meta(name: str = "demo") -> BundleMetadata:
    return BundleMetadata(name=name, version="0.1.0")


def test_closure_passes_via_family_quoted_description_and_exempt() -> None:
    """Every canonical tool covered via (a) monitored family, (b) quote/desc, or (c) exempt."""
    bundle = AssetBundle(
        metadata=_meta("bathos"),
        commands=(
            CommandAsset(
                name="cmd_desc",
                description="Use this command when stepback-triage is needed.",
            ),
            CommandAsset(
                name="cmd_guard",
                description="Internal invariant guard command.",
            ),
        ),
        mcp_servers=(McpAsset(name="bathos", command=("bth",)),),
        families={
            "fam_covered": ("bathos/fam_tool",),
        },
        verbs={
            "cli": {
                "subcommands": {
                    "quoted": "bathos/quoted_tool",
                    "mcp_quoted": "bathos/mcp_quoted_tool",
                }
            }
        },
        skills=(
            SkillAsset(
                name="stepback-skill",
                description="Covers fam_covered and mentions `bathos/quoted_tool`.",
                body="Also calls `mcp__bathos__mcp_quoted_tool` when triage is needed.",
                covers_families=("fam_covered",),
                distinctive_strings=("stepback-triage",),
            ),
        ),
    )

    known, _ = build_hermetic_tool_index(bundle)
    assert known == {
        "bathos/fam_tool",
        "bathos/quoted_tool",
        "bathos/mcp_quoted_tool",
        "bathos/cmd_desc",
        "bathos/cmd_guard",
    }

    advisories = check_skill_opportunity_closure(
        bundle, guard_exempt_tools={"bathos/cmd_guard"}
    )
    assert advisories == []


def test_closure_flags_uncovered_and_unmonitored_family_tools() -> None:
    """A family covered only by an unmonitored skill (empty distinctive_strings) fails closure."""
    bundle = AssetBundle(
        metadata=_meta("bathos"),
        commands=(CommandAsset(name="orphan_cmd", description="No matching trigger."),),
        families={
            "unmonitored_fam": ("bathos/hidden_tool",),
        },
        verbs={
            "v": {"subcommands": {"sub": "bathos/verb_only_tool"}},
        },
        skills=(
            SkillAsset(
                name="unmonitored-skill",
                description="Covers unmonitored_fam but lacks distinctive_strings.",
                covers_families=("unmonitored_fam",),
                distinctive_strings=(),
            ),
        ),
    )

    advisories = check_skill_opportunity_closure(bundle)
    assert len(advisories) == 3
    joined = "\n".join(advisories)
    assert "bathos/hidden_tool" in joined
    assert "bathos/orphan_cmd" in joined
    assert "bathos/verb_only_tool" in joined


def test_validate_bundle_guidance_backward_compatible_defaults() -> None:
    """validate_bundle_guidance keeps 1-arg signature and routes closure to advisories."""
    bundle = AssetBundle(
        metadata=_meta("pkg"),
        commands=(CommandAsset(name="unlisted", description="Plain command"),),
    )
    warnings, advisories = validate_bundle_guidance(bundle)
    assert warnings == ()
    assert len(advisories) == 1
    assert "pkg/unlisted" in advisories[0]

    warnings2, advisories2 = validate_bundle_guidance(
        bundle, guard_exempt_tools=("pkg/unlisted",)
    )
    assert warnings2 == ()
    assert advisories2 == ()


def test_skill_opportunity_stat_wilson_ci_and_to_dict() -> None:
    """SkillOpportunityStat exposes Wilson CIs and SkillOpportunityReport.to_dict() includes them."""
    stat = SkillOpportunityStat(
        name="stepback-skill",
        opportunities=20,
        invoked=15,
        loaded_before_action=12,
        missed_opportunities=5,
        post_load_tool_calls=18,
    )
    expected_lba = wilson_confidence_interval(12, 20)
    expected_missed = wilson_confidence_interval(5, 20)
    assert stat.loaded_before_action_ci == expected_lba
    assert stat.missed_opportunity_ci == expected_missed

    zero_stat = SkillOpportunityStat(name="empty-skill")
    assert zero_stat.loaded_before_action_ci.lower == 0.0
    assert zero_stat.loaded_before_action_ci.upper == 0.0
    assert zero_stat.missed_opportunity_ci.lower == 0.0
    assert zero_stat.missed_opportunity_ci.upper == 0.0

    report = SkillOpportunityReport(
        skills={"stepback-skill": stat},
        unmonitored_skills=(),
    )
    d = report.to_dict()
    entry = d["skills"]["stepback-skill"]
    assert entry["loaded_before_action_ci"] == [
        round(expected_lba.lower, 4),
        round(expected_lba.upper, 4),
    ]
    assert entry["loaded_before_action_ci_formatted"] == expected_lba.format_pct()
    assert entry["missed_opportunity_ci"] == [
        round(expected_missed.lower, 4),
        round(expected_missed.upper, 4),
    ]
    assert entry["missed_opportunity_ci_formatted"] == expected_missed.format_pct()


def test_family_verb_skill_closure_and_wilson_opportunity(tmp_path: Path) -> None:
    """Combined FR-7 check: family/verb/command closure + mined Wilson opportunity CIs."""
    bundle = AssetBundle(
        metadata=_meta("bathos"),
        commands=(CommandAsset(name="guard_tool", description="Guard invariant"),),
        families={"stepback": ("bathos/stepback_trigger", "bathos/stepback_status")},
        verbs={"bth": {"subcommands": {"trigger": "bathos/stepback_trigger"}}},
        skills=(
            SkillAsset(
                name="bathos-step-back",
                description="Investigate stepback-hold situations.",
                covers_families=("stepback",),
                distinctive_strings=("stepback-hold",),
            ),
        ),
    )

    # Without exemption, guard_tool lacks closure; with exemption, closure is clean
    assert len(check_skill_opportunity_closure(bundle)) == 1
    assert (
        check_skill_opportunity_closure(bundle, guard_exempt_tools={"bathos/guard_tool"})
        == []
    )

    proj = tmp_path / "proj"
    proj.mkdir()
    transcript = proj / "session.jsonl"
    records = [
        {"type": "user", "message": {"content": "Check stepback-hold on campaign 1."}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Skill",
                        "input": {"skill": "bathos-step-back"},
                    }
                ]
            },
        },
        {"type": "user", "message": {"content": "Another stepback-hold check."}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "bth status"},
                    }
                ]
            },
        },
    ]
    transcript.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )

    report = mine_skill_opportunities(
        projects_dir=tmp_path,
        skills={"bathos-step-back": bundle.skills[0]},
    )
    stat = report.skills["bathos-step-back"]
    assert stat.opportunities == 2
    assert stat.loaded_before_action == 1
    assert stat.missed_opportunities == 1
    assert 0.0 < stat.loaded_before_action_ci.lower < stat.loaded_before_action_ci.upper < 1.0
    assert 0.0 < stat.missed_opportunity_ci.lower < stat.missed_opportunity_ci.upper < 1.0

    payload = report.to_dict()["skills"]["bathos-step-back"]
    assert "loaded_before_action_ci" in payload
    assert "missed_opportunity_ci" in payload
