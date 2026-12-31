---
title: 'Staying promoted: demotion, coverage and health for the shadow ladder'
description: 'Design for detecting when a promoted shadow feature goes bad: abstain and override events, a coverage floor, a demotion gate, and a health report scoped to the time since promotion.'
status: approved
task_id: 261230_shadow-staying-promoted
date: '261230'
backlog_ids: ''
adversarial_review: 'dsp_a07cf033964d9f17: two rounds, all findings applied; last edits checked in the code review'
---

# Staying promoted: demotion, coverage and health for the shadow ladder

Backlog 7609. Approved by the owner on 2026-12-30; the decisions are in section 7. Extends
`261109_shadow-development.md`.

## 1. Problem

The shadow ladder decides when a feature may be promoted. Nothing in it notices when a promoted feature goes bad.
Three gaps:

1. **No demotion rule.** `cisternal shadow check` only answers "may this be promoted?".
2. **No coverage figure.** A feature can pass its gate by giving verdicts only on easy cases.
3. **No view since promotion.** Scores mix records from before and after promotion, so old successes hide new failures.

## 2. What exists today

Each line is *verified*: probed, or read in the code on origin/main 3d86778 or in a project that uses the ladder, on
2026-12-30. Details from private projects are left out of this public copy.

- V1. Scoring is cumulative. In a probe with 40 correct verdicts before promotion and 8 wrong ones after it,
  `shadow score` reported precision 0.71 and "Precision > BaseRate: Yes". Since promotion it was 0 of 8.
- V2. Records with an unknown event name are ignored: 30 `shadow.abstain` events changed no count and no exit code. New
  event types are therefore safe for older readers.
- V3. The mode-state schema is strict: an extra `[demotion]` table makes `shadow check` exit 3.
- V4. A project may treat a mode file that does not validate as stage `off`. **If it adds the new tables before upgrading
  cisternal, that silently switches the feature off.**
- V5. Every existing mode file found in the consuming projects validates against this schema. They use eight different
  combinations of settings.
- V6. A promoted feature can have its `feature_version` pin moved while it stays promoted. Earlier verdicts then stop
  counting, and the ladder has no rule for this case.
- V7. One consumer already records abstentions, overrides and restores itself, with a coverage floor and demotion on a few
  restores or overrides. It keeps the limits in TOML comments, because cisternal rejects unknown keys, and counts all
  overrides, because no promotion date is stored.
- V8. A staged rollout elsewhere uses a demotion threshold below its promotion threshold and its own minimum sample. That
  gap stops a feature flapping between stages.
- V9. After promotion, new labels are rare. Rules based on rates alone would seldom have enough of them.
- V10. A promoted feature can run a newer version than the one its mode file pins. `shadow check` drops those verdicts
  without a word and still answers "promotion permitted" from the old version alone. **The version in use is not the
  version that was proven, and nothing says so.**

*Unverified*
- U1. How often owners would record an override. Only the consumer in V7 has a way to do it today.

## 3. Goals and non-goals

Goals
- G1. A pre-registered rule says when a promoted feature should go back down, and a command checks it.
- G2. A feature that avoids hard cases cannot pass its gate unnoticed.
- G3. Rates, coverage and counts after promotion use only records, labels included, made after promotion.
- G4. Existing mode files keep validating and give the same results.

Non-goals
- Changing a stage automatically. Stage changes stay explicit commits, as in spec 261109.
- Health of strategies that give no verdicts (item counts between sweeps, bytes held). These stay in the skill.
- Alerts or scheduled runs. A project calls the command from its own CI or session close-out.
- Moving other staged rollouts (V8) onto this ladder.

## 4. Design

### 4.1 Two new events

- `emit_abstain(feature, subject_key, *, reasons, stage, feature_version, **extra)` writes `shadow.abstain`: the feature
  looked at this subject and gave no verdict.
- `emit_override(feature, subject_key, *, kind, reason, actor, feature_version=None, **extra)` writes `shadow.override`.
  `kind` is `override` (a person rejected the outcome) or `restore` (an applied action was undone).
- `cisternal shadow override <feature> <subject_key> --kind override|restore --reason TEXT --actor NAME
  [--records-dir DIR]` writes the same event from a shell and exits 1 if it was not written.

The emit functions follow `emit_verdict`: non-blocking, never raise, return whether the record was queued.

### 4.2 Mode-state additions, all optional

```toml
[ladder]
current_stage  = "advisory"
stage_since    = "2027-01-15T00:00:00Z"  # set in every commit that changes the stage
proven_version = "4"                     # version that passed `check`; set when promoting or re-proving

[scoring]
records_abstentions = true               # the feature emits shadow.abstain
stratum_field       = "project"          # a field of the event itself, passed as an extra field

[promotion]
min_coverage = 0.5

[demotion]                               # fixed before promotion; every limit is optional
fallback_stage  = "shadow"
restores        = 1                      # fires at this many; integer, 1 or more
overrides       = 2
min_labels      = 15                     # required with a rate limit
min_precision   = 0.75
max_fp_rate     = 0.10
min_coverage    = 0.4
threshold_basis = "..."
```

**Checked when the file is loaded** (exit 3): key names, types and ranges only. `stage_since` is a string or a TOML
datetime.

**Checked only by `health`, and only at `advisory` or `enforce`** (exit 3 there):
- `stage_since`, when present, is a valid date and time with a timezone.
- `[demotion]` needs `stage_since`, a non-empty `threshold_basis` and at least one limit. It also needs `proven_version`
  when `[promotion] feature_version` is set, so that editing the pin alone can never clear the version rule.
- A rate limit needs `min_labels`, 1 or more.
- `fallback_stage` is below `current_stage`.
- `min_precision`, `max_fp_rate` and `min_coverage` are not stricter than their `[promotion]` counterparts, where those
  exist. Other keys are not compared.

These are kept out of loading because a project may turn a file that does not load into `off` (V4): a mistake in the demotion
settings must not stop the feature. At `off` or `shadow` they are not checked, so a file can carry its rules before
promotion and after demotion.

### 4.3 Coverage and abstentions

After version filtering, a subject's latest verdict or abstention decides its state. A subject whose latest record is an
abstention is not in the confusion counts or in `min_verdicts`. Coverage = subjects with a verdict / all subjects with
either; with no subjects it is undefined.

- **`check` and `health`** read `records_abstentions`. If it is not true, coverage is "not recorded", never 100%, and a
  `[promotion] min_coverage` blocks with `coverage_not_recorded`. If there are abstentions but no
  subject with a verdict, `check` exits 1 with `all_abstained`, before the refusals for zero verdicts or labels and with or
  without `min_coverage`.
- **`score`** reads no mode file. It prints "not recorded" when there are no abstentions, and otherwise the figure.

### 4.4 `cisternal shadow health <feature>`

A new read-only command, so the exit codes of `check` keep their meaning.

**What it counts**

| Input | Counted when |
|---|---|
| Verdicts, abstentions | made since `stage_since`, and by the proven version if one is known |
| Labels, for rates | the label chosen by today's rules (allowed sources, then provenance, then time) was itself made since `stage_since` (D1: new labels). Its time is `ruled_at` when present, else the record's time: `import-labels` stamps records at import, which would make old rulings look new |
| Overrides, restores | made since `stage_since`, any version; one per subject and kind, so a repeated log counts once |

The proven version is `[ladder] proven_version`; if that is absent, `[promotion] feature_version`; if both are absent,
versions are not filtered and the version rule is "not evaluated". Overrides ignore the version on purpose: an action taken
by version 4 and undone under version 5 still counts.

**Rules.** All are evaluated and all that fire are listed.
- `unproven_version:5/proven:4`: the newest verdict or abstention, by time, comes from a version other than the proven
  one. Uses all of them, so it works without `stage_since`. Counts per version are printed. Once `proven_version` is set,
  changing `feature_version` alone does not clear it; setting `proven_version` does, in a commit made after `check` passes, as with promotion (D4).
- `restores:n/limit`, `overrides:n/limit`: count at or above the limit.
- `precision:x/limit`, `fp_rate:x/limit`: the point estimate is worse than the limit. Evaluated only when that rate's own
  denominator (predicted positives; labelled negatives) is at least `min_labels`.
- `coverage:x/limit`: below `[demotion] min_coverage`.

A rule that lacks its data is listed as "not evaluated" with the reason, for example `precision: 3/15 labels`. It is never
reported as passed.

**Exit code: the first line that applies**

| Order | Condition | Exit |
|---|---|---|
| 1 | The file does not load | 3 |
| 2 | Stage is `off` or `shadow` (`not_promoted`) | 2 |
| 3 | A `health` check of 4.2 fails | 3 |
| 4 | Any rule fired | 1 |
| 5 | No `[demotion]` table (`no_demotion_rules`), or no counted verdict, abstention, override or restore (`no_records`) | 2 |
| 6 | Otherwise: no rule fired. The output still lists what was not evaluated | 0 |

The output also gives counts, coverage, rates with Wilson intervals, and the same figures per stratum (D3: shown only).
`shadow check` additionally reports how many verdicts it dropped because of their version.

**Starting over.** The window restarts only when someone edits `stage_since`: on every stage change, and when the owner
decides that a fixed version has answered earlier overrides.

## 5. Risks

- **R1. Silent switch-off (V4).** New tables on an old cisternal can turn a feature off. Order of work: release cisternal,
  raise each project's minimum version, then add tables. The skill says so. Projects should treat an unreadable mode file of
  a promoted feature as an error.
- **R2. Labels after promotion are biased.** People see the verdict before they label, and mostly label the cases they
  dispute. Precision since promotion can look too low or too high. The report states this; blind ruling packets are the
  better source.
- **R3. Missing overrides look like health.** If a project never emits overrides, the count is 0. The report prints whether
  any override event has ever been recorded for the feature.
- **R4. Small numbers.** One or two events decide a demotion. That is intended for costly mistakes; limits are per feature.
- **R5. A wrong `proven_version`.** It is trusted, as `current_stage` is today. The skill asks for the `check` output in the
  same commit.

## 6. Acceptance

All use committed fixtures; none reads another project's live records.

- AC1. 20 TP and 20 TN before `stage_since`, 8 FP after it with new labels: `min_precision = 0.75` with `min_labels = 8`
  exits 1; with `min_labels = 15` it exits 0 and lists precision as not evaluated, 8/15. `score` counts are unchanged.
- AC2. One restore fires `restores = 1`, with no verdicts and with a different or missing version. A restore before
  `stage_since` counts for nothing. The same override logged twice counts once.
- AC3. 10 verdicts and 30 abstentions give coverage 0.25 and block a promotion `min_coverage = 0.5`. A verdict followed by
  an abstention on the same subject counts as an abstention.
- AC4. Without `records_abstentions`, `check` reports coverage "not recorded" and `min_coverage` blocks.
- AC5. Invented mode files, one for each combination of settings in V5, load as before, and `check` on fixture records gives
  the same exit code and reasons. New JSON keys are allowed.
- AC6. New verdicts on subjects that only have older labels do not count towards `min_labels`. Neither does an old ruling
  imported after `stage_since`.
- AC7. `health` exits 2 at `shadow`, without `[demotion]`, and with no counted records.
- AC8. The limits that V7 keeps in comments (restores, overrides, coverage floor) can be expressed as settings.
- AC9. A fixture shaped like V10 (pin 4, newest verdict or abstention 5, no `stage_since`) exits 1 as unproven. Changing only
  `feature_version` to 5 while `proven_version` is 4 still exits 1; setting `proven_version` to 5 clears it.
- AC10. `[demotion]` without `stage_since` loads, `check` works, and `health` exits 3 at `advisory` and 2 at `shadow`.
  The same holds for a `stage_since` without a timezone, and for `[demotion]` with a pinned version and no
  `proven_version`.
- AC11. Abstentions with no verdict make `check` exit 1 with `all_abstained`, with or without labels.
- AC12. `cisternal shadow override` writes a record that `health` counts, and exits 1 when nothing was written.

## 7. Owner decisions (2026-12-30)

- **D1. Triggers:** override and restore counts, plus rates once there are enough new labels. Below that, rates are "not
  evaluated". Rejected: counts only.
- **D2. Effect:** report only. `health` exits 1 with reasons and a person commits the stage change. Rejected: an opt-in
  `effective_stage()` that stops callers at once.
- **D3. Weak stratum:** shown separately, never blocks or demotes. Rejected: a per-stratum gate.
- **D4. New version of a promoted feature:** it keeps its stage, and `health` exits 1 as unproven until the new version
  has passed `check` and is recorded as `proven_version`. Rejected: automatic return to `shadow`.

## 8. Work after approval

1. Done: owner approval, 2026-12-30.
2. Implement in cisternal: events and coverage; schema and `health`; skill text. One PR, then a release.
3. Follow-ups in the consuming projects are tracked there.
