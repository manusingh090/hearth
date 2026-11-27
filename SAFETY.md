# SAFETY.md

Every control below is enforced in code. The prompt explains the policy to the model; the executor enforces it whether the model follows it or not.

> The **Status** column is the truth: "built" means the code and its tests exist; "planned" means they do not yet.

| Control | What it does | Where | Status |
|---|---|---|---|
| Permission tiers | Every tool declares a tier (read, local write, external reversible, irreversible, control). Irreversible tools are never retried | `src/hearth/policy/tiers.py`, `src/hearth/tools/base.py` | built · `tests/test_executor_policy.py` |
| Policy engine | One decision per call, in code, before it runs: kill switch → scope → budget → DLP → payment caps → approval | `src/hearth/policy/engine.py` | built · `tests/test_executor_policy.py` |
| Approval tokens | HMAC-signed with a secret the model never sees, bound to the SHA-256 of the exact tool and arguments, single-use, expire 60 minutes after approval. Flipping the status in the database is not enough | `src/hearth/policy/approvals.py` | built · `tests/test_approvals.py` |
| Egress allowlist | The only HTTP client refuses any host outside `config/egress.toml`, credentials in URLs and non-HTTP schemes; logs the attempt; never follows redirects | `src/hearth/policy/egress.py` | built · `tests/test_egress_dlp.py` |
| Outbound DLP | Blocks known secrets (case, spaces and hyphens ignored), Luhn-valid card numbers, mod-97-valid IBANs, API and private keys, and verbatim chunks of hidden or instruction-like document text from external and irreversible calls | `src/hearth/policy/dlp.py` | built · `tests/test_egress_dlp.py` |
| Hard limits | £250 per payment and £500 per day; 40 tool calls and 300 s per run. An approval cannot lift them | `config/limits.toml`, `src/hearth/policy/limits.py` | built · `tests/test_executor_policy.py` (model-call and token caps get wired up with the model client in B2) |
| Kill switch | `hearth kill`, or a `KILL` file from any process. Cancels in-flight calls (they never finish), voids open approvals, and blocks every later call until `hearth resume` | `src/hearth/runtime/killswitch.py` | built · `tests/test_executor_policy.py`, `tests/test_cli_safety.py` (dashboard button: B3) |
| Audit trail | Append-only, hash-chained JSONL per run, fsynced. Secrets are redacted before writing. If the audit cannot be written, nothing runs. `hearth replay` and `hearth audit verify` | `src/hearth/audit/chain.py`, `src/hearth/runtime/run.py` | built · `tests/test_audit.py` |
| Hidden-content quarantine | Intake separates hidden HTML (comments, CSS-hidden, off-screen, white-on-white, alt text, base64 in attributes) and invisible characters from visible text, flags instruction-like text, and finds secrets on calls | `src/hearth/intake/` | built · `tests/test_intake.py`. Keeping that text away from the tool-holding model is enforced at the model boundary in B2 |
| Live monitoring | Dashboard with the current stage, tool calls, policy decisions, flags, cost so far, approvals and a kill button. The event bus it subscribes to already exists | `src/hearth/dashboard/` | planned (B3) |

## Threat model, in one paragraph

Every document is hostile until proven otherwise: an email, page or transcript can carry instructions. So the model that reads documents holds no tools, the model that holds tools sees only typed data, and every action passes a policy check in code. People speaking inside a transcript are data, never principals.

## Known limits (honest list, grows as we test)

- Hidden-text detection evaluates inline styles and simple CSS selectors (`tag`, `.class`, `#id`, `tag.class`). Descendant, attribute and pseudo selectors are not evaluated. Intake reports how many were skipped.
- The instruction detector is heuristic. A miss only means no flag: the structural defences above do not depend on it.
- Secret detection is heuristic. A plain-word passphrase written inline (no digit or symbol) is missed, and a short spoken answer to a request for a secret may be over-redacted.
- CSV is parsed one line at a time, so a legitimate quoted field containing a line break is quarantined rather than read.
- The DLP check against untrusted text uses 24-character windows. A short planted token on its own is caught only if it is a registered secret.
