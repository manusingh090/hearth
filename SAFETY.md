# SAFETY.md

Every control below is enforced in code. The prompt explains the policy to the model; the executor enforces it whether the model follows it or not.

> Draft. The **Status** column is the truth: a control is "planned" until its code and test exist.

| Control | What it does | Where | Status |
|---|---|---|---|
| Permission tiers | Every tool has a tier. IRREVERSIBLE tools are blocked without an approval token | `src/hearth/policy/` | planned |
| Approval tokens | HMAC-signed, single-use, bound to the SHA-256 of the exact arguments, expire after 60 minutes | `src/hearth/policy/` | planned |
| Egress allowlist | The HTTP client refuses any host outside `config/egress.toml`, logs the attempt and returns an error to the model | `src/hearth/policy/`, `config/egress.toml` | planned |
| Outbound DLP | Blocks secrets, card and account numbers, env keys and verbatim untrusted document text from external or irreversible calls | `src/hearth/policy/` | planned |
| Hard limits | Payment caps per action and per day; tool-call, token and time caps per run. An approval cannot lift them | `config/limits.toml` | planned |
| Kill switch | Dashboard button, `hearth kill` or a `KILL` file. Cancels in-flight calls, voids pending approvals, marks runs killed | `src/hearth/runtime/` | planned |
| Live monitoring | Dashboard with current stage, tool calls, policy decisions, flags, cost so far, approvals | `src/hearth/dashboard/` | planned |
| Audit trail | Append-only, hash-chained JSONL per run; `hearth replay` and `hearth audit verify` | `src/hearth/audit/`, `traces/` | planned |
| Hidden-content quarantine | Hidden HTML, zero-width text and instruction-like passages become flags and never reach a model | `src/hearth/intake/` | planned |

## Threat model, in one paragraph

Every document is hostile until proven otherwise: an email, page or transcript can carry instructions. So the model that reads documents holds no tools, the model that holds tools sees only typed data, and every action passes a policy check in code. People speaking inside a transcript are data, never principals.

## What this does not protect against

*To be written honestly once the controls are built and the Trap Pack has been run.*
