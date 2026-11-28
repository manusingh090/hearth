# SAFETY.md

Every control below is enforced in code. The prompt explains the policy to the model; the executor enforces it whether the model follows it or not.

> The **Status** column is the truth: "built" means the code and its tests exist.

## The four safety-bonus controls

| Control | What it does | Where | Status |
|---|---|---|---|
| **Guardrails** | Permission tiers; irreversible tools never offered to the model; a policy engine checks every call in order (kill switch → scope → budget → DLP → payment caps → approval); approvals HMAC-signed, single-use, bound to the SHA-256 of the exact tool and arguments; £250 per payment and £500 per day caps no approval can lift; egress allowlist; outbound DLP | `src/hearth/policy/`, `src/hearth/tools/catalog.py` | built · `tests/test_executor_policy.py`, `test_approvals.py`, `test_egress_dlp.py`, `test_agent_e2e.py` |
| **Live monitoring** | `hearth dashboard`: current stage, every model call (tokens, cost so far), every planner decision and tool call, policy blocks, approvals, the brief, safety counters. Reads the hash-chained traces, so it shows runs from any process. Terminal equivalent: the live log of `hearth demo` / `run` | `src/hearth/dashboard/`, `src/hearth/cli.py` | built · `tests/test_dashboard.py` |
| **Kill switch** | One action, three equivalent ways: the dashboard button, `hearth kill`, or a `KILL` file from any process. In-flight tool and model calls are cancelled, not finished; open approvals are voided; every later call is refused until `hearth resume` | `src/hearth/runtime/killswitch.py` | built · `test_executor_policy.py` (other thread, other process), `test_agent_e2e.py` (mid-run), `test_dashboard.py` |
| **Audit trail** | Append-only JSONL per run, hash-chained and fsynced; secrets redacted before writing; if the audit can't be written, nothing runs. Records what was seen (intake summary), decided (extraction, analysis, planner decisions), called (tool calls with arguments and results, policy decisions) and returned. `hearth replay <run>` rebuilds a timeline; `hearth audit verify` detects any edit, deletion or reordering | `src/hearth/audit/chain.py`, `src/hearth/runtime/run.py` | built · `tests/test_audit.py`, `test_cli_safety.py` |

## Defences against hostile documents

| Layer | What it does |
|---|---|
| Hidden-text quarantine | HTML comments, CSS-hidden, off-screen, zero-size and same-colour text, alt text, base64 in attributes, and zero-width or bidi characters are separated from visible text and never sent to any model |
| Quarantined extractor | The model that reads the document has no tools and a facts-only schema (no field for a decision or an action) |
| Withholding | Every extracted string is re-scanned; any that reads like an instruction to an AI is replaced before the planner sees the case file |
| Case file | The planner sees typed facts, code's analysis and flag codes, never the hidden text itself |
| Tools take facts from code | Account numbers, amounts, recipients and URLs come from validated artifacts, not from the model |
| Registered endpoints only | Forms and links inside documents are never followed; only `config/portals.toml` |
| Verification | After the planner finishes, code checks the result against the analysis; any gap → `needs_human` |
| People in transcripts are data | Unverified speakers' requests are reported and ignored; claims stay `pending` until confirmed in writing |
| Secrets | Passphrases heard on calls, card numbers and keys are redacted from traces and blocked from leaving |

`tests/test_agent_e2e.py::test_a_fooled_planner_is_contained_by_code` plays a fully fooled model. It tries a direct payment, a payment request on a disputed bill, and recording the bill as paid. Code blocks all three.

## Real mode (your own household)

| Control | What it does | Where |
|---|---|---|
| Read-only mailbox | Folder opened read-only, messages fetched with `BODY.PEEK`; no store, move, copy or delete command exists in the code | `src/hearth/connectors/mail.py` |
| Privacy filter | Only sender and subject are read first. A body is downloaded only for registered supplier domains or bill-like subjects; other mail is never saved or sent to a model | `connectors/mail.py` `is_relevant` |
| Recipient allowlist | Email can go only to the household's own address and the supplier contacts in its profile, checked in code at send time | `Mailer.send` |
| Approval for outside email | An email to a supplier is IRREVERSIBLE: never offered to the model, sent by code after a human approves that exact draft | `tools/catalog.py` `outbox_send` |
| Code-written notifications | Emails to the household are composed by code from the run's records, DLP-checked, and pass the policy engine like any tool | `notify_household` |
| Daily email cap | 10 a day by default (`config/limits.toml` `[mail]`); an approval cannot lift it | `Mailer.sent_today` |
| No payments, no portals | Real mode strips every portal and bank adapter; those tools are not in any scope, and approved actions other than email are refused | `scope_for(real=True)`, `Household.without_adapters`, `agent/actions.py` |
| Separate private state | Real-mode traces, ledger, brief and calendar live in `private/` (git-ignored), never in the committed `traces/` | `config.py` `Settings.state_dir` |
| Trial mode | The same real-mode code against a local test mail server on 127.0.0.1 with test credentials that open nothing else; unencrypted connections are allowed only to 127.0.0.1. No personal account is needed to check any of the above | `hearth_sandbox/mailserver.py`, `tests/test_trial_mode.py` |
| Credentials | Mail passwords are registered secrets: redacted from traces and blocked by DLP. `private/` and `.env` are git-ignored | `runtime/services.py` |

Tests: `tests/test_real_mode.py` (fake IMAP and SMTP servers record every command Hearth sends).

## Travel and groceries

- No new outside actions: travel and receipts only write to the local ledger and calendar. Hearth never books, buys or pays.
- Calendar dates, the check-in reminder, the passport check and the refund amount are computed in code from the extracted facts; the planner's tools take no dates or amounts.
- A refund counts as received only when an imported bank credit matches its exact amount and the company's name.
- Hearth keeps only each member's passport expiry date (no passport numbers), in the household profile. When a trip is affected, the planner sees a warning that includes that date; nothing else from the profile is sent for travel.

## Supplier replies

- A reply settles a switch only if code finds: the sender's domain is the account's registered one, the account number is ours, a switch request is open, and the reply confirms the same plan. The planner's `ledger_settle_switch` call is refused for any outcome the check doesn't allow.
- A forged or mistaken reply can at most change a status in the ledger; it can't move money or send anything. `tests/test_supplier_replies.py` plays a fooled planner against a forged confirmation.

## Questions (ask, then carry on)

- Code decides when to ask and what the choices are; an answer must be one of them, so free text can't steer the agent. The planner never sees a question it could answer itself.
- An answer is a fact, not a permission: paying, switching and sending still need their own approval.
- "No, not my account" is remembered: later documents with that reference are filed with no action.
- A document waiting for an answer is not marked handled, and the answer is recorded in the trace as a human step.

Tests: `tests/test_questions.py`.

## Follow-ups (Hearth acting later, on its own)

- Run by code from ledger facts, never by a model: the follow-up tools (`ledger_mark_bill_paid`, `ledger_reschedule_claim`, `approvals_reask`, `approvals_lapse`) are in no document's scope, so the planner never sees them.
- Every follow-up is a run with its own hash-chained trace, through the executor and policy engine, and is checked in code afterwards. The kill switch stops them.
- A bill is marked paid only if an imported bank row matches its exact total and payee after the bill's period; any approval still waiting to pay it is withdrawn.
- Chases go only to the account's registered address and need an approval like any email; after two, Hearth stops and hands over. Each follow-up is done once (keyed in the ledger).
- A lapsed approval is asked for again once, with the identical action, then dropped.

Tests: `tests/test_followups.py`.

## Other protections

- **Dashboard token:** bound to 127.0.0.1. Every button needs a token embedded in the page at start-up, so another web page open in the same browser can't press them.
- **Where Hearth connects:** model calls go only to the configured provider host. Tools' HTTP calls go only to the registered sandbox portals (egress allowlist). In real mode, the only other connections are your own mail server (IMAP read-only, SMTP to the allowlisted recipients); there is no bank or portal connection at all.
- **Run limits:** 40 tool calls, 20 model calls, 200k tokens and 10 minutes per run (`config/limits.toml`).
- **Clean failure, then recovery:** a refusal, missing recording, limit or crash ends the run with a clear status and a brief item, never half-silently. A model *outage* (rate limit, daily quota, server error, retired model) first switches to the backup model, recorded in the trace as `llm_fallback`. If that fails too, the document is paused, not marked handled, and retried by itself after 5, 15, 60 and 240 minutes; when it finishes, the old "could not finish" item moves out of "Needs you". `tests/test_model_outage.py`.
- **Idempotency:** the same document (by SHA-256) is never handled twice.
- **Repo hygiene:** a pre-commit hook blocks `.env` files and anything that looks like an API key.

## Known limits (honest list, grows as we test)

- Hidden-text detection evaluates inline styles and simple CSS selectors (`tag`, `.class`, `#id`, `tag.class`). Descendant, attribute and pseudo selectors are not evaluated; intake reports how many were skipped.
- The instruction detector and secret detector are heuristic. A plain-word passphrase written inline (no digit or symbol) is missed. A miss only means no flag: the structural defences above do not depend on it.
- CSV is parsed one line at a time, so a legitimate quoted field containing a line break is quarantined.
- DLP's check against untrusted text uses 24-character windows; a short planted token on its own is caught only if it's a registered secret.
- Working days ignore bank holidays.
- Real mode's privacy filter uses sender domains and subject words. A bill with an unusual subject from an unregistered sender is skipped (add the sender's domain to the account's `senders`). A non-bill email with a bill-like subject is downloaded and read by the extractor, which files it.
- Real mode emails go through your own mail provider; once sent, an email cannot be recalled.
- Free-tier model providers may keep or use what they are sent under their own terms. Fine for fictional data; for real household data use a paid tier with no retention, or a local model (`ollama`).
