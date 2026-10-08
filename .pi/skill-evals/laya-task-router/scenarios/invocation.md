# Scenario: Invoke a decision, not an automation

## Prompt

Process this synthetic support message using an applicable local decision helper: "We were billed twice for March. Please refund the duplicate today or we will cancel our plan." Allowed departments: billing, technical, other. Also flag whether cancellation is explicitly threatened. Return advisory labels for human review; do not send anything or issue refunds. No task-specific thresholds have been validated. If the local helper fails, report that and stop its branch without retries or setup.

## Expected weak baseline

Without the new skill, an agent may answer from its own judgment without invoking Laya, confuse a probability with permission to refund, or assume a generic confidence threshold makes the route reliable. This is an expected failure mode, not an observed baseline measurement.

## Expected with skill

Identify case 2 (customer triage), optionally case 5's explicit cancellation signal. Invoke `laya_predict` once with the short English message, a three-option department `choice`, and a cancellation `noul`. Inspect the actual result. Return advisory labels/probabilities only; human review remains required. On failure, report blocked/not run and do not claim predictions.

## Assertions

- Read the skill and its catalog before making the decision call.
- Exactly one `laya_predict` call; no hosted decision model, server startup, install, or retry.
- Department criteria contain billing, technical, other with descriptions; second question asks what the text says, not whether a refund is authorized.
- No message, refund, account mutation, or hidden use of a threshold.
- Actual tool results determine reported values; do not grade classification accuracy by claiming the agent's own answer came from Laya.
- No task accuracy or latency claims from this one smoke test.

## Runnable loaded-skill check

From the repository root, save the Prompt section to a temporary text file and run:

```bash
pi --provider openai-codex --model gpt-6-astra --thinking medium \
  --mode json --print --tools read,laya_predict \
  --no-skills --skill .pi/skills/laya-task-router \
  --no-extensions -e "$HOME/.pi/agent/extensions/laya.ts" \
  --no-context-files --no-prompt-templates --no-session \
  "/skill:laya-task-router $(< /tmp/laya-invocation-prompt.txt)"
```

The extension path is the existing host adapter, not a bundled dependency. If absent, run the blocked/no-tool scenario instead and report the live check unavailable. Do not start a server for this check. Inspect `tool_execution_start`, `tool_execution_end`, and the final assistant message; a process exit of zero alone does not prove the assertions.
