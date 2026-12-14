# AI security audit in GitHub Actions

The `AI security audit` workflow reviews pull-request text diffs with your local
LiteLLM server. It runs on the self-hosted runner named by the required
`AI_SECURITY_RUNNER` variable. High and critical findings fail the check by default. Configuration,
API, invalid-response and incomplete-audit errors also fail, regardless of the
finding threshold.

## Runner prerequisites

- A Linux runner with Bash, Git, Python 3.9+ (standard library only), and GNU
  `base64`. No LiteLLM Python package, application dependencies or GPU is needed
  on the runner; inference happens on the server.
- Network access from the runner to your LiteLLM server, GitHub Actions,
  repository fetches and GitHub's API/artifact services.
- A LiteLLM proxy exposing OpenAI-compatible `POST /v1/chat/completions`
  with streaming (`"stream": true`, server-sent events). Requests are streamed
  so that a reasoning model can think for several minutes without hitting a
  proxy's total request timeout (LiteLLM answers HTTP 408 when its own
  timeout expires on a non-streamed request).
  The selected model must support JSON object output (`response_format:
  {"type":"json_object"}`), a 32,000-token output budget (`AI_SECURITY_MAX_TOKENS`;
  reasoning models spend part of it thinking), and a context window large
  enough for one batch: up to 120,000 bytes of diff plus up to 60,000 bytes of
  file context, the prompt and the output (roughly 50k tokens in, 32k out, so
  plan for a 128k-token window). With a smaller context window, lower `AI_SECURITY_BATCH_BYTES` and
  `AI_SECURITY_CONTEXT_BYTES`; requests that do not fit fail explicitly.

Prefer a dedicated, ephemeral, least-privilege runner. Do not give the audit
runner production access, package-signing keys or deployment credentials.
Self-hosted runners and network access to the model are sensitive resources.

## Configure LiteLLM credentials

In the repository, open **Settings > Secrets and variables > Actions**.
Organization-level secrets/variables restricted to this repository also work.

Under **Secrets**, create:

| Secret | Value |
| --- | --- |
| `LITELLM_BASE_URL` | API base URL reachable **from the runner**, e.g. `https://litellm.internal.example/v1`. Do not append `/chat/completions`. |
| `LITELLM_API_KEY` | A dedicated LiteLLM virtual key, usually `sk-...`, permitted to call only the chosen audit model. |

Under **Variables**, create:

| Variable | Value |
| --- | --- |
| `LITELLM_MODEL` | The exact model alias in your LiteLLM proxy's `model_list`, e.g. `security-auditor`. Not necessarily the upstream model ID. |
| `AI_SECURITY_RUNNER` | **Required.** Self-hosted runner label that can reach LiteLLM, e.g. `buildinator-group`. There is no default: an unset value fails the run (and so the required check) instead of picking an arbitrary runner. Do not use a runner that holds signing or deployment credentials. |
| `LITELLM_SEED` | Optional non-negative integer sent as `seed` for more repeatable output. Leave unset if the backend rejects `seed`. Requests always use `temperature: 0`. |
| `AI_SECURITY_CONTEXT_BYTES` | Optional, default `60000`. Budget for sending the full post-change version of modified files alongside the diff. Lower it (or set `0`) if your model's context window is small. |
| `AI_SECURITY_BATCH_BYTES` | Optional, default `120000`. Maximum diff bytes per model request. Larger PRs are split into several requests. |
| `AI_SECURITY_MAX_BATCHES` | Optional, default `8`. Maximum model requests per run; a PR needing more fails and must be split or reviewed manually. |
| `AI_SECURITY_MAX_TOKENS` | Optional, default `32000`. Output token budget per request, including any reasoning the model does before answering. |
| `AI_SECURITY_REQUEST_TIMEOUT` | Optional, default `900` seconds. Total time allowed for one streamed model request; the stream may also be silent for at most 300 seconds (prompt processing). The job times out after 120 minutes. |
| `AI_SECURITY_MIN_BLOCKING_CONFIDENCE` | Optional, default `7` (1-10). Findings below this confidence are reported but never block, so speculative findings cannot stop a merge. |
| `AI_SECURITY_MAX_VERIFICATIONS` | Optional, default `5`. Maximum blocking findings re-checked by the verification pass per run (each is one more model request). Any beyond the limit keep blocking. |
| `AI_SECURITY_VERIFY_CONTEXT_BYTES` | Optional, default `120000`. Budget of repository files sent with each verification request. |
| `AI_SECURITY_FAIL_ON` | Optional: `high` (default), `critical`, `medium`, `low`, or `none` (findings are advisory; operational errors still fail). |

Create the virtual key through your LiteLLM administrator/UI with a model
allowlist, budget and rate limit appropriate for CI. Do **not** put the LiteLLM
master/admin key in GitHub, source files, workflow YAML, PR comments or shell
commands saved in history. Rotate the virtual key by replacing the Actions
secret. No extra GitHub PAT is needed: the workflow uses its short-lived
`GITHUB_TOKEN` to fetch the PR and update its report comment.

Use HTTPS and a runner-trusted certificate. For an internal CA, install it in
the runner's system trust store; do not disable certificate verification.
HTTP is supported for a deliberately trusted, isolated network, but transmits
both source and API key unencrypted. `localhost` refers to the runner itself
(or its container), not a different LiteLLM machine.

Ensure LiteLLM routes this alias only to your approved **local** model. Disable
cloud fallbacks and external logging/callbacks for this route if code must stay
on premises; using a local proxy does not by itself guarantee local inference.
Review LiteLLM/model prompt logging and retention: the diff can contain sensitive
code or accidentally committed secrets.

## How the model reviews

The prompt casts the model as the application security lead reviewing the PR.
It is deliberately general, not specific to this repository, and gives the
model:

- a review method: identify trust boundaries, trace attacker-controlled data
  to where it is used, check removed lines as carefully as added ones, and
  report only issues with a concrete attack path;
- a checklist across languages and layers: injection, web (XSS, CSRF, SSRF),
  files and archives, deserialization, authentication and authorization,
  secrets, cryptography, C/C++ memory safety, availability, error handling,
  system privileges (sudoers, systemd, setuid) and CI/CD supply chain;
- a severity rubric (critical/high/medium/low), so the merge gate is applied
  consistently, and a confidence scale, with anything below 5 not reported;
- false-positive rules: no style, generic advice, untouched pre-existing
  issues, or test-only code.

Besides the diff, the model gets the full post-change version of each
modified file while it fits `AI_SECURITY_CONTEXT_BYTES` (per request), so it
can see how changed code is called and whether input was already validated.

### Large pull requests

Changed files are grouped in path order, so files in the same directory stay
together, into batches of at most `AI_SECURITY_BATCH_BYTES` of diff. Each batch
is a separate model request; findings from all batches are merged into one
report and one gate decision. Every changed text line is still reviewed, and
any failed batch fails the whole audit. Because the model sees each batch
alone, issues that span files in different batches can be missed; the report
says how many batches were used. A single file whose diff exceeds the batch
size, or a PR needing more than `AI_SECURITY_MAX_BATCHES` requests, fails and
needs manual review.

If a request stops because the model ran out of output tokens (finish
reason `length`), the batch is split in half and each half is sent
separately, down to a single file; retrying the same request would only hit
the same limit. A single file that still runs out fails the audit with the
token counts, so you can raise `AI_SECURITY_MAX_TOKENS` or review it manually.
While a request streams, the log reports progress every minute (characters
of reasoning and answer so far; the reasoning text itself is never logged or
stored). Each request logs its finish reason and prompt/completion token
counts, including reasoning tokens when the server reports them, and
failure messages include them.

### Optional repository notes

A repository may add `.github/security-audit-context.md` (up to 20 KB) with
facts the model cannot infer from a diff: what runs as root, which endpoints
are unauthenticated, where keys live, required crypto policies. If present,
it is appended to the prompt as trusted maintainer notes. It is read from the
base branch only, so a PR cannot change the rules used to review itself. No
notes file is needed; the audit works without one.

### What blocks a merge

A finding blocks only if its severity is at or above `AI_SECURITY_FAIL_ON`
**and** its confidence is at least `AI_SECURITY_MIN_BLOCKING_CONFIDENCE`.
Every other finding is still reported, marked "Does not block".

Each would-be blocking finding then goes through a **verification pass**. The
first review sees only one batch of the diff, so it can miss a caller that
validates input or middleware that enforces authentication. The verifier gets
the finding, its diff, and post-change files: the flagged file first; then,
for a pull request of up to 10 changed files, every other changed file, so a
cause in one file and its impact in another are seen together; then files
from the whole repository that mention the same code identifiers or quoted
literals (functions, classes, constants, route strings), code before
documentation. In larger pull requests, changed files are favoured only when
they match those terms. It answers:

- `confirmed`: the block stands, using the verifier's severity and confidence
  (so a confirmed downgrade below the threshold no longer blocks);
- `refuted`: the supplied code blocks the attack path; the finding stays in
  the report with the verifier's reason but does not block;
- `uncertain`: the evidence is not available; the original finding blocks.

If verification fails or the per-run limit is reached, the finding is marked
`unverified` and keeps blocking: an unavailable verifier can never let a merge
through. The report shows each verdict and its reason. Finding text is
untrusted model output and is only used as fixed-string search terms.

## Measuring the model

`.github/security-audit-eval/` holds small, realistic changes. Most contain
one planted vulnerability (shell/SQL injection, path traversal, unsafe YAML
and pickle, disabled TLS verification, hardcoded secrets, weak token RNG,
a removed auth check, JWT signature bypass, tar slip, Vue `v-html`, open
redirect, SSRF, `curl | sudo bash`, world-writable key directory,
`pull_request_target` running PR code, workflow script injection, wildcard
sudoers, C `strcpy` overflow, non-constant-time HMAC check). The rest are clean
changes that should not raise anything at medium or above. These fixtures
are never sent to the model by the PR audit; changes to them are listed as
not reviewed.

Score the configured model with the same prompt, request and validation code
the PR audit uses:

```sh
LITELLM_BASE_URL=https://litellm.internal.example/v1 \
LITELLM_API_KEY=... LITELLM_MODEL=security-auditor \
python3 -I .github/scripts/eval_ai_security_audit.py
```

Name case directories as arguments to run only those. It prints each case as
`caught`, `missed`, `clean` or `false alarm`, then the detection rate and
false-alarm count, and writes the full findings to
`ai-security-eval-results.json` (override with `AI_EVAL_OUTPUT`). A finding
counts as caught when it is on the expected file, within two lines of the
planted vulnerability, and at or above the expected severity. Re-run it when
changing the model, the LiteLLM route or the prompt, and compare the scores.
Add a case whenever the audit misses something real.

## Reusing in another repository

Copy these two files unchanged; nothing in them is specific to this
repository:

- `.github/workflows/ai-security-audit.yml`
- `.github/scripts/ai_security_audit.py`

Then configure the secrets `LITELLM_BASE_URL` and `LITELLM_API_KEY` and the
variables `AI_SECURITY_RUNNER` and `LITELLM_MODEL` (plus any `AI_SECURITY_*`
tuning such as `AI_SECURITY_REQUEST_TIMEOUT=1800`). Defining them once at
organisation level, restricted to selected repositories, avoids repeating this
per repository. Optionally add `.github/security-audit-context.md` with notes
about the repository, and follow "Rollout and reporting" below to merge the
workflow and require its status check.

The unit tests, the scoring script and cases, and this document are only
needed where the audit itself is maintained. Copies of the script drift as it
is improved, so update them together.

## Rollout and reporting

1. Merge this workflow and its scripts into the trusted target branch first.
   The workflow intentionally does not run audit tooling from the PR being
   reviewed, so its initial installation PR cannot fully test itself.
2. Set the secrets and model variable, then open or update a test PR targeting
   that branch. The workflow runs on opened, updated, reopened and ready PRs,
   and on edits that change the base branch, including drafts and forks. Title
   or description edits do not re-run the audit.
3. Read the **AI security audit** job summary and the updated bot comment on the
   PR. Download `report.json` and `report.md` from the run's audit artifact for
   the full report (retained for 14 days). Findings include severity, confidence,
   path, changed line, diff side, attack scenario and recommended fix. A
   finding on a changed line links to that line in the PR's **Files changed**
   view and embeds the surrounding code (three lines either side) from the
   reviewed commit; the job summary shows the same link as plain text. Findings
   outside the changed lines get no link, since their path is unchecked model
   output.
4. To actually prevent merging, configure a repository ruleset/branch-protection
   rule requiring the **AI security audit / changed code** status (from GitHub
   Actions). This status is posted explicitly to the PR head commit because
   `pull_request_target` runs in the base-branch context. A failing workflow alone
   does not prevent merges without this rule.

There is one bot comment per PR, updated on subsequent runs. Comments show the
reviewed head SHA; runs that observe a newer PR head skip stale comment updates.
GitHub API or reporting permission failures fail the job rather than hiding them.
If organization policy disallows `pull-requests: write` or `statuses: write`,
enable these permissions for this workflow through the repository/organization
administrators. A cancelled/timed-out run can leave the head status pending;
rerun the workflow rather than bypassing the required check.

The JSON report's status is `passed`, `blocked` (finding threshold reached) or
`error` (audit incomplete). With `none`, a `passed` report may still contain
findings. Treat all AI output as unverified, potentially attacker-influenced
advice, not an instruction to execute code or disclose credentials.

## Trust boundary and limitations

The workflow uses `pull_request_target` so it can use secrets and comment on fork
PRs. It checks out **only the trusted base SHA**, disables persisted checkout
credentials and submodules, and fetches PR objects strictly as data. It never
checks out, imports, installs, builds or runs code from the PR. Python runs in
isolated mode. Do not change this workflow to check out the PR head or execute a
PR-supplied script. Protect `.github/workflows/` and `.github/scripts/` with
required owner review in your repository governance.

Fork authors can nevertheless trigger model requests and submit prompt-injection
content. Apply GitHub approval policies where available and runner/network/model
quotas accordingly. The model receives no API key or GitHub token in its prompt,
has no tools, and its JSON findings are validated against actual changed lines.
These controls reduce impact but cannot guarantee resistance to prompt injection,
false positives or false negatives.

Coverage is the merge-base-to-head diff with five context lines, not the entire
repository or dependency graph. Renames are treated as removal/addition. Binary
files and submodule pointer updates (e.g. `houston-common`, shown as
`old..new` commits) are explicitly listed as **not reviewed**, not declared
safe; audit the submodule's own repository for that range separately. A path
that changes between a file and a submodule, non-UTF-8 text and diffs over the batch limits
fail and need manual review. No changed text is silently truncated; see
"Large pull requests" for how big diffs are split.

Each added/removed line sent to the model is prefixed with its anchor (`R12`
for new line 12, `L7` for old line 7) so the model does not have to count lines
from hunk headers. Removed-line findings use the LEFT side; added-line findings
use RIGHT. A finding whose location is not a changed line is kept, still counts
toward the blocking threshold, and is marked for manual verification. Invalid
JSON, schema violations or a non-`stop` finish reason are retried once; a second
failure fails the audit. The report shows at most 25 findings (most severe
first) and counts the rest; the gate considers all of them.

This is a supplementary review check, not a replacement for human review,
secret scanning, dependency checks, static analysis or runtime security testing.

## Local regression checks

The `AI security audit tests` workflow runs these credential-free tests on a
GitHub-hosted runner for PRs that change the audit script or workflows. Run
them locally with:

```sh
python3 -I -m unittest discover -s .github/scripts -p 'test_ai_security_audit.py'
```
