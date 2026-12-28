# Review rules

How a pull request in this repo is reviewed: by the automatic review (`.github/workflows/claude-code-review.yml`; with the `roles` module on, the role reviewer in `roles.yml` instead) and by people. The tech lead (the repo owner) keeps this file; the hub kit wrote the first version.

## Passes, in this order

1. **Correctness.** Bugs, broken edge cases, wrong error handling where outside data enters.
2. **Security.** Secrets or tokens in the diff, injection, missing authorization checks, new network calls or permissions.
3. **Intent.** The change does what its PR (and `docs/changes/<…>/spec.md` and `plan.md`, when they exist) says; nothing more. A departure from `plan.md` is explained in the PR.
4. **Design.** Blocking: business logic in a view, template or migration; an invariant that code outside its owner can break; a hard-wired external dependency (HTTP, clock, LLM SDK) inside domain code; a copied business rule; a guard that hides a crash instead of fixing its cause; a speculative abstraction with one implementation.
5. **Tests.** A permanent test catches a harmful breakage that no other test or check would notice. See [Tests that stay](https://github.com/gavrilovdm/hub/blob/main/engineering/tests.md) and the repo's `## What must not break`. Important findings include a dangerous place without a test, a weakened or deleted test whose breakage harms, a mark on a dangerous requirement, and an added permanent test that breaks the rule. For the added test, name the test or check that already catches the breakage, or say why the breakage harms nobody.
6. **Docs.** `AGENTS.md` matches what changed (commands, structure, "Things agents get wrong").

## Severity

- **Important:** would ship a bug, a security hole or data loss, or breaks a blocking rule above. Each finding names `file:line`, the rule and the fix. An open Important finding on the PR's head fails the review check, so the PR cannot merge: fix it and push, or resolve its inline thread to reject it and re-run only the `findings` job (re-running the review job reviews again).
- **Nit:** everything else (naming, style, small refactors). At most 5 per review; past that, say "more nits skipped".

## Rounds

- First review: report every Important finding you see, in this one review. There is no cap on their number; none is held for a later round. When the PR or its spec claims how a platform, tool or library behaves, check the claim against that tool's documented behaviour in this first review; a wrong claim is an Important finding, never a nit.
- Follow-up review (you reviewed this PR before): start with "Prior findings", each one fixed, not fixed, or answered (accept a reasoned answer or say why not). Then raise a new Important finding only on lines changed since your previous review, or for a correctness or security defect or a plan/spec mismatch you missed on code you already saw; mark that one "missed earlier".
- From the third review on: put a new disagreement that one more round will not settle under "Owner decision needed" with the options, instead of another changes-needed for it.

## Skip

Generated code, lockfiles, vendored code, build output (`dist/`, `build/`), and anything CI already enforces (formatting, lint, types).

## Approval

A review never approves or merges by itself: findings inform the person who merges. A review by the agent that wrote the change does not count as a review.

## Repo-specific

- **Secrets.** A `cpx_...` key, an OAuth token of either upstream, or anything from `~/.llm-proxy/` in the diff, a log line, an error text or a test fixture is Important.
- **Consumers.** A changed expectation in `tests/consumer-contracts.test.ts` is Important unless the PR links the task in the consumer's repo.
- **Formats others read.** The `usage project=… model=… in=… out=…` log line and the span attributes change only when the PR says so.
- **Exposure.** Listening on anything but `127.0.0.1`, or prompt text in spans without `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true`, is Important.
- **Public repo.** Text quoted from the private hub, full model output in a workflow log, or a role job that can start from a fork is Important.
