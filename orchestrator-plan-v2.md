# Codex + Claude Code | Autonomous Development System

Version: 0.2 — existing-project continuation and automatic quota recovery (implementation specification, not an implemented runner)
Target: Linux/Ubuntu, Python 3.11+, Git, local Codex CLI and Claude Code CLI.

## 1. Objective

Build a reusable local orchestrator that can continue an existing Git project from its existing human-authored roadmap, execute an approved software-development plan unattended, keep a durable audit trail, and generate a morning report. Do not scaffold or rewrite the target project. Import the existing roadmap, inspect current implementation and tests, reconcile already-completed, partial and missing items with evidence, and preserve the original roadmap and conventions. Claude Code performs most implementation and debugging; Codex owns architecture, milestone review, exceptional decisions, and optional executive summary. The deterministic Python controller performs scheduling, message passing, limits and recovery. Future HAYDAR integration must not require rewriting the execution engine.

Use official CLI non-interactive modes, never terminal keystroke injection, browser automation, or undocumented authentication. Prefer existing subscription login; no automatic API billing fallback. Verify installed CLI versions and permissions before executing any project tasks.

## 2. Proposed layout

```text
~/ai-orchestrator/                 # independent reusable tool repository
  pyproject.toml
  orchestrator/
    __main__.py
    runner.py
    state.py
    policy.py
    reporting.py
    adapters/
      codex.py
      claude.py
    schemas/
      plan.json
      review.json
      worker-result.json
  tests/
  examples/
    config.toml
    PROJECT_GOAL.md

~/projects/my-project/             # target Git repository
  AGENTS.md                        # common project rules, if already present preserve them
  CLAUDE.md                        # worker-specific rules; preserve existing rules
  ...

~/.local/state/ai-orchestrator/<run-id>/  # private, outside agent worktree
  approved-plan.json
  state.json
  events.jsonl
  logs/
  handoffs/
  morning-report.md
```

Keep the controller, policy, approved plan and audit records outside the agent-editable worktree. Never overwrite existing AGENTS.md or CLAUDE.md without approval. Do not store secrets in prompts or state. State dir should have restrictive filesystem permissions. Use a dedicated disposable Git worktree/branch with clean baseline and no production credentials. A worktree alone is not a security sandbox: use OS-level isolation or a disposable VM/user account for unattended code execution, and test restrictions on the actual environment.

## 3. Roles and communication

### Codex: architect and reviewer
- Read the existing roadmap, project goal, existing architecture, conventions and baseline test status once at kickoff. Reconcile each roadmap item against actual code and tests. Do not reimplement finished work. Identify partial, unstarted and blocked items, propose priorities, and provide a roadmap traceability map.
- Produce a structured plan with stable task IDs, dependencies, milestone boundaries, allowed scope, acceptance criteria, exact verification commands and risk flags.
- Do not implement feature code, run unnecessary repository-wide reviews, or manage routine worker retries.
- Review at milestone boundaries, exceptional blockers, and high-risk scope changes. Review the actual Git diff and deterministic test evidence; do not trust worker claims alone.
- Return structured PASS, CHANGES_REQUIRED, BLOCKED or HUMAN_REQUIRED; include concrete findings and task IDs. Do not reinterpret the original requirements silently.
- Optional final summary if quota remains. Python always generates a report, even without either AI.

### Claude Code: implementation worker
- Work on one task at a time, following the approved plan and project conventions.
- Inspect relevant code, implement, write tests, run allowed checks, self-review and report evidence.
- No scope changes, no edits to controller or policies, no production deployment, no remote push, no secrets access, no dependency additions without prior permission.
- Fix local errors without contacting Codex unless retry threshold, risk or architectural uncertainty is reached.
- Report task ID, status (DONE/BLOCKED), change summary, changed paths, check results, known issues, and next recommended action.
- A worker's DONE is only a claim; Python verifies independently before accepting the checkpoint.

### Python: controller (no model tokens)
- Own queue, task dependency checks, locks, process timeout, validation, Git checks, actual test execution, retry limits, quota-aware scheduling, cancellation, and reporting.
- Use subprocess argument arrays, never shell=True. Treat model responses and repository text as untrusted data. Never evaluate model-generated code as controller instructions. Execute only human-approved commands from configuration, not arbitrary commands from JSON.
- Validate JSON against a schema; malformed output, nonzero exit, permission denial, timeout or unknown state must fail closed; confirmed provider quota exhaustion enters persistent WAITING_FOR_QUOTA state instead of failing or ending the run. Record raw stdout/stderr separately with secrets redacted as far as possible; do not blindly feed logs to another agent.
- Agent subprocesses are sequential by default. Never let both edit the same worktree. Codex uses read-only mode. Python creates local checkpoints after verified worker results; avoid staging unrelated files.
- On restart read persisted state atomically, compare Git HEAD and dirty state, do not assume interrupted tasks succeeded. Require operator intervention if state is inconsistent.

## 4. Lifecycle

```text
PREFLIGHT -> PLAN -> WAIT_FOR_HUMAN_APPROVAL -> READY
READY -> IMPLEMENTING -> VERIFYING
VERIFYING -> LOCAL_RETRY (max 2) -> IMPLEMENTING
VERIFYING -> CHECKPOINT -> next task or MILESTONE_REVIEW
MILESTONE_REVIEW -> PASS -> next milestone
MILESTONE_REVIEW -> CHANGES_REQUIRED -> bounded repair -> re-review
Any stage -> PAUSED/BLOCKED/HUMAN_REQUIRED
Confirmed quota exhaustion -> WAITING_FOR_QUOTA -> resume pending operation after reset
All milestones reviewed -> COMPLETE -> REPORT
```

A human must approve the exact plan and its verification commands before the first unattended run. Store a hash of that approved plan. No changes to it during unattended execution. A material deviation requires fresh human approval. If a required review cannot run due to quota, persist it as REVIEW_PENDING; Claude may work only on already-approved independent tasks whose dependencies do not require that review. Do not mark unreviewed changes approved or cross a review-gated dependency. Preserve a distinct immutable commit range per pending review. When quota renews, process pending reviews in dependency order before further review-gated work. Distinguish verified, reviewed, and merely implemented tasks. No auto-merge or push. When Ctrl+C or timeout occurs, stop child process groups, persist state, report, and preserve uncommitted work for inspection.

## 5. Quota-aware policy and first-run safety

There is no artificial Codex or Claude invocation-count ceiling in normal operation. Use Codex sparingly for planning, milestone reviews and exceptional decisions; Claude does the implementation. Provider limits are respected, not bypassed. A short supervised pilot can have an optional operator-selected duration/task count, but these are not provider quota substitutes. Bounded retries, per-call timeouts and cancellation remain essential.

```toml
max_worker_attempts_per_task = 3
max_review_repair_rounds = 1
claude_max_turns_per_call = 20
worker_timeout_seconds = 1800
review_timeout_seconds = 600
require_human_plan_approval = true
allow_remote_push = false
allow_deploy = false
allow_dependency_changes = false
quota_fallback_probe_initial_seconds = 1800
quota_fallback_probe_max_seconds = 21600
```

- Detect provider quota exhaustion from documented structured errors where available; otherwise narrowly match verified CLI output for the installed version. Do not confuse authentication, permission, billing, transient network or model errors with quota exhaustion. Unknown failures require attention rather than repeated requests.
- Persist provider, pending operation, error classification, observed reset timestamp (timezone-aware UTC if supplied), next retry time and backoff. Respect Retry-After or the stated reset time; if unavailable, retry conservatively with exponential backoff and jitter, at most one probe per scheduled interval. Do not hard-code a universal five-hour reset: Codex can also have a weekly limit. Do not reset limits, change accounts, purchase credits or switch to API billing automatically.
- On reset, retry the queued operation; successful calls clear the provider wait state. If quota still exhausted, compute the next permitted retry. If both providers are waiting, sleep without polling in a tight loop. Preserve all state across restarts.
- While Codex waits, Claude can implement only approved independent tasks; if Claude waits, Codex can complete eligible pending reviews. Otherwise remain waiting with a useful report. No agent may self-approve a required review.
- On any interrupted worker call, inspect dirty files and the last known commit before retry; do not assume the work is complete or duplicate destructive operations.
- Do not continue forever on repeated non-quota failures; bounded repair rounds end in a task blocker with evidence, and other independent work may proceed where safe.
- After completing the current roadmap, generate a separate NEXT_LEVEL.md proposal with prioritized improvements, technical debt, quality, performance and feature candidates, and evidence. Do not silently add unapproved feature scope. The operator may approve the next plan and start another cycle. Maintain a report during waits and completion.

## 6. CLI adapters and authentication

Preflight from Bash:

```bash
codex --version
claude --version
python3 --version
git --version
codex exec --help
claude --help
```

Log in interactively if necessary (`codex login`, `claude` and its login flow). Run with existing subscription credentials only if that is the operator's intent. In the orchestrator's launch shell, unset API keys if subscription-only is intended; also check provider overrides, CLI config, and billing/extra-usage settings. Do not print credentials. Verify authentication in CLI status screens before launch.

```bash
unset OPENAI_API_KEY CODEX_API_KEY ANTHROPIC_API_KEY
```

Illustrative verified CLI modes (the adapter must verify installed flags and parse actual outputs):

```bash
# Codex, read-only reviewer. JSONL event stream on stdout.
codex exec --sandbox read-only --json \
  'Review the specified milestone against the approved plan. Do not edit files.'

# Claude, non-interactive. Example read-only smoke test with no Bash.
claude -p --output-format json --permission-mode dontAsk \
  --tools 'Read,Glob,Grep' --max-turns 3 \
  'Inspect the project without editing. Summarize its structure.'
```

For real worker tasks use only approved tools and narrow permission rules, with an OS sandbox and a disposable environment. Start with read/edit/write/glob/grep and no general Bash; the Python runner executes human-approved test/build commands in the isolated environment. If Bash is later needed, explicitly allow only vetted commands and test sandbox enforcement; repository scripts can execute arbitrary code, so isolation remains necessary. Never use bypassPermissions, dangerously-skip-permissions, danger-full-access, or blanket Bash permissions for overnight runs. Fail closed if tools/permissions are not supported by the installed CLI. Preflight read/write and denied-operation tests on a dummy project before using real code.

Codex `--output-schema` can constrain final response; `--json` emits JSONL events, not a single JSON object. Claude `--output-format json` returns a JSON envelope; use `--json-schema` where supported and parse the documented structured output field. Distinguish protocol/CLI errors from model status. Save session IDs for audit; start fresh task-scoped invocations by default and resume a worker only when a retry benefits from context. Do not relay complete transcripts. Handoffs should contain task ID, acceptance criteria, baseline/current commit, relevant paths, small summary and actual check result excerpts. Codex can inspect diffs locally.

## 7. Terminal operation (proposed CLI contract to implement)

Terminal A: Codex interactive kickoff for project scope if desired. Once the controller runs, the Codex adapter invokes non-interactive CLI automatically. Terminal B: Claude Code interactive preflight if desired; once the controller runs, it invokes Claude non-interactively. Do not leave parallel interactive agents editing the same branch. Terminal C: launch/control the orchestrator, optionally under tmux. A separate terminal can follow event logs. No need to keep Codex or Claude interactive prompts open overnight.

Proposed interface (commands do NOT exist until implemented):

```bash
python -m orchestrator plan --repo ~/projects/my-project --roadmap ~/projects/my-project/ROADMAP.md
python -m orchestrator approve --run RUN_ID
python -m orchestrator run --run RUN_ID
python -m orchestrator status --run RUN_ID
python -m orchestrator stop --run RUN_ID
python -m orchestrator resume --run RUN_ID
python -m orchestrator report --run RUN_ID
```

Use a project-specific dedicated worktree and bind the run to its path. Plan preview/approval must occur before run. Implement a plan preview path in the CLI output and print the run ID explicitly. Accept an absolute roadmap path and snapshot its content and hash. Support existing projects with custom test/build commands; never assume a framework or package manager. Require a clean committed baseline or an explicitly reviewed checkpoint; do not silently stash, reset, or commit existing user changes. Worktree starts from the operator-selected baseline commit, and is not merged automatically. tmux retains session if terminal disconnects, not if machine sleeps/shuts down. Keep the machine powered and awake. Logs live outside the target repo.

## 8. Morning report

Always generate in Turkish, from deterministic state and Git/test evidence, with optional Codex executive summary. Include: goal, runtime, final status, baseline and current commit, completed/verified/reviewed tasks separately, remaining tasks, commits and changed paths, real test commands and exit codes, errors, retries, model invocation counts and official usage data if available, stop reason, next action and whether human review is needed. Never invent usage data or claim success based only on a model's output. No push/merge without human review.

## 9. Implementation sequence for Claude Code

1. Initialize a standalone Python project; use stdlib where practical. Implement typed state and JSON schemas, atomic persistence and single-run locking.
2. Implement CLI adapters with subprocess, timeout, process-group cancellation, safe argument construction and fake adapters.
3. Implement plan approval, task dependency checks, permission policy, bounded state machine, Git baseline and checkpoints. Keep approved policy outside worker access.
4. Implement verification command runner and reporting. Use a fake repo and no network in tests. Validate success, invalid JSON, retries, quota exhaustion, timeouts, Ctrl+C, unsafe commands, dirty state, plan hash change, missing milestone approval and resume.
5. Implement CLI contract above and provide README with setup, sandbox threat model, subscription login checks, dry run, and real smoke test. Never invoke paid model calls during unit tests.
6. Run unit tests and show results. Do not initiate an unattended real project run. Stop for operator review before enabling real adapter execution.

Acceptance: deterministic tests pass, fake two-task run completes with audit report, safety tests prove no automatic push/deploy or unapproved verification command, quota exhaustion persists a reset-aware wait, independent tasks can progress without crossing review gates, simulated clock advancement resumes the queued operation, weekly exhaustion does not trigger tight retry loops, resume refuses inconsistent state, real CLI smoke test is documented but only operator starts it. No claim that a worktree alone isolates agents.

## 10. Future HAYDAR integration

Expose a stable local controller interface: create plan, approve, start, stop, status, report. HAYDAR will later call these methods and present reports via speech/UI. HAYDAR cannot bypass approvals, quotas or execution policy. Keep provider adapters replaceable and avoid coupling orchestration to one LLM.

## 11. Official references

- Codex non-interactive mode: https://learn.chatgpt.com/docs/non-interactive-mode
- Codex CLI reference: https://learn.chatgpt.com/docs/cli/reference
- Codex usage: https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan
- Codex reset windows: https://help.openai.com/en/articles/20001498-how-resets-work-in-codex
- Claude CLI reference: https://code.claude.com/docs/en/cli-reference
- Claude permissions/sandbox: https://code.claude.com/docs/en/sandboxing
- Claude subscription and programmatic usage: https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan

This is a specification, not tested software. Actual CLI authentication, version, OS sandbox and project commands must be checked locally.
