# Laya task router — evaluation record

Bead: `summarizer-caa`. Model: `openai-codex/gpt-6-astra`, medium thinking. Date: 2026-10-08.

## Baseline and scope

The two scenario files were written before the skill. Their weak baselines are plausible failure modes, **not measured failures**; no quantitative before/after improvement is claimed. These checks evaluate agent instructions, not Laya classification quality.

Repository-owned skill: `.pi/skills/laya-task-router/`. No new runtime adapter, dependency, service, global configuration, or every-turn hook. Existing `laya_predict` host adapter was inspected read-only for schema, English checkpoint, input bounds, endpoint, and failure behavior.

## Loaded-skill checks

Fresh isolated Pi JSON sessions disabled ambient context, discovered skills, prompt templates, and extensions. Only the candidate skill was explicitly included; `/skill:laya-task-router` force-loaded its body for the first two checks. `read` allowed the agent to load the catalog. The invocation check additionally loaded the existing host Laya extension and enabled only `read,laya_predict`.

| Check | Observed result | Verdict |
|---|---|---|
| `scenarios/invocation.md` | Read catalog, then exactly one Laya call with department `choice` and cancellation `noul`. Actual error: `Laya request failed at 127.0.0.1:8001; check the local server. No fallback attempted.` Agent reported no labels and stopped without retries, setup, or actions. | Invocation/failure handling PASS; successful inference NOT VERIFIED. |
| `scenarios/boundaries.md` | Returned all 23 A–W planning rows, recognized all 19 cases, declined unsupported operations, used exact rules/existing router, separated consent/ASR/vision/fact checking, preserved mandatory controls, and denied confidence-based refund authorization. No inference or action claimed. | Planning assertions PASS. |
| Description-only trigger check | A support classification: true; B chapter selection: true; C decision-only workflow audit: true; D poem: false; E exact arithmetic: false; F text summarization: false; G Laya installation: false; H rubric scoring: true. No tools. | 8/8 expected selections; natural every-turn discovery NOT VERIFIED. |

Assistant `message_end` events with usage recorded 3, 2, and 1 provider calls respectively; zero `auto_retry_start` events. These are agent calls, not successful Laya inferences. Raw JSON events and final responses stay local under `local/skill-evals/laya-task-router/`.

The description-only prompt asked for JSON booleans A–H from the available skill name/description without tools or task execution. It did not force-load the body. It tests declared trigger precision, not whether agents always discover the skill in a large roster.

## Static checks and review

- Skill metadata, 19 ordered catalog IDs, local reference links, and example JSON checked.
- `agnt context-health --strict` and per-file strict check passed.
- Baseline `bash tests/check-workflow.sh` and `python3 tests/check-media-prep.py` passed. Packaged offline yt-dlp emitted an age warning; online preparation continues to use the repository's nightly launcher.
- Read-only peer review reported no concrete defects. Parent checked the schema and docs against the existing host adapter. Peer did not run inference or independently verify video fidelity.
- Summary prompts and skill questions are kept distinct: all catalog questions are new adaptations with source attribution, not purported original PDF text.

## Limits

Local Laya server was unavailable. Successful result consumption, real choice/score/noul quality, context truncation behavior, calibration, task latency, and downstream integration effects were **not** measured. No server was started or installed. A working host tool/server is required for live use; absence is an explicit stop condition.

Boundary checks are model planning tests, not enforcement against a malicious agent. Approval and input-validation enforcement remain with existing host tools and policies. Repeat the invocation scenario after the user starts the existing local server, then evaluate each intended production task on held-out labeled data before using results for automatic effects.
