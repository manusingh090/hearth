# AGENT.md

**Track:** Life Admin · **Trigger:** a document lands in `inbox/` (watched by `hearth dashboard` or `hearth watch`), `hearth run <file>`, or, in real mode, a bill or renewal arrives in the household's mailbox (checked read-only on a timer) · **Result:** ledger updated, reminders set, switch prepared, approval queued, household brief written, every step in a hash-chained trace.

**Stack:** Python 3.11+ (managed with `uv`); a Typer command line (`hearth`); a FastAPI dashboard served by Uvicorn on 127.0.0.1; SQLite for the ledger, approvals, rules and audit anchors; Pydantic for every model output and tool argument; httpx for the model provider and the sandbox; append-only JSONL audit trails (SHA-256 chain, HMAC seal) and an Ed25519-signed manifest of the committed ones (`cryptography`). Models: Groq's free tier by default (`openai/gpt-oss-120b`), or Anthropic, Gemini or local Ollama.

## Start here (15 minutes)

Three files hold the safety-critical logic; everything else feeds them or reports on them.

1. [`src/hearth/policy/engine.py`](src/hearth/policy/engine.py): the policy engine. Every tool call is checked here in order: kill switch, scope, budget, outbound DLP, payment caps, signed single-use approval.
2. [`src/hearth/runtime/executor.py`](src/hearth/runtime/executor.py): the only path from a model's tool call to an action: argument validation, the policy decision, the kill switch, timeouts, retries, tripwires, and the audit record of each step.
3. [`src/hearth/agent/autopilot.py`](src/hearth/agent/autopilot.py): when Hearth may act without a person (standing rules): ten checks in code, then the same approval path a person uses.

Then: [`agent/runner.py`](src/hearth/agent/runner.py) (one document, intake to report), [`tools/`](src/hearth/tools/) (one module per area, each returning its tools), [`validate/`](src/hearth/validate/) (the figures, in code), and the tests named in [SAFETY.md](SAFETY.md). [PLAN.md](PLAN.md) is the original build plan, kept as history.

## Pipeline

```
 trigger: file in inbox/
   │
   ▼
 [1 Intake]    code: decode (distrusting declared charsets) · parse HTML/CSV/TXT/EML/JSON
   │           split visible from hidden text · flag instruction-like text · find secrets
   ▼
 [2 Extract]   quarantined model, NO tools → typed facts (strict schema, no "decision" fields)
   │           strings that read like instructions are withheld; bank CSVs skip the model
   ▼
 [3 Validate]  code: plan costs from the household's own usage, requirements, bill arithmetic
   │           and VAT, payment matching, bank-row checks, working-day follow-ups → action
   ▼
 [3b Ask]     code: unclear (current plan unknown, account number not on file)? ask ONE
   │           question with fixed choices, pause; the answer resumes from the saved facts
   ▼
 [4 Plan+Act]  planner model with tools; sees the case file only (typed facts, code's analysis,
   │           flag codes without hidden text). Every call → executor → POLICY ENGINE
   ▼
 [5 Verify]    code: reads ledger, approvals and sandbox back; compares with the analysis
   ▼
 [5b Rules]    code: a payment a standing rule covers (10 checks: signature, provenance,
   │           ledger, amount vs bank history, due date, cycle, spending limits) is
   │           approved as rule:<id> and run like a person's approval; else it waits
   ▼
 [6 Report]    status (done / awaiting_approval / needs_human / failed / killed) · brief · trace

 later: a human (or a standing rule, or an L1 undo window nobody cancelled) approves → code
   runs exactly the approved action → policy engine checks again
 later still, every hour and after every batch: [Follow-ups] code finds what is due in the
   ledger (paid in the bank, due, overdue, unanswered claim, unconfirmed switch, lapsed
   approval) → a fixed playbook per item → executor → POLICY ENGINE → verify → brief
```

## Models

Provider-neutral (`src/hearth/llm/`). Default: **Groq free tier** through its OpenAI-compatible endpoint. Also Gemini, local Ollama, any OpenAI-compatible endpoint, or Anthropic. At start-up Hearth asks the provider which models the key can use and picks the configured one, or the closest current one.

| Role | Default (Groq) | Holds tools? |
|---|---|---|
| Extractor | `openai/gpt-oss-20b`, low reasoning effort, JSON mode | No |
| Planner | `openai/gpt-oss-120b`, medium reasoning effort | Yes, through the executor only |

Two planner modes, same tools and policy. **batch** (default on Groq): the model returns the whole plan as JSON; code runs the steps in order, later steps use earlier results through `{{id.field}}` references, and a failed step sends the results back for a revised plan (at most two). **loop**: the classic tool-use loop. Batch needs 1–2 planner calls per document instead of about 7, which is what makes free-tier token limits workable. Measured in Trap Pack run #3: 1.6–6.2K tokens and 3–7 tool calls per household document, 39 model calls for all 20 files.

Replay mode plays recorded responses (per document, in order) with no key. Every live run is recorded to `out/cassettes/`.

## Tools and permission tiers

| Tier | Tools | Rule (code) |
|---|---|---|
| READ | `portal_get_account`, `portal_get_quote` | Retried twice on network errors |
| LOCAL_WRITE | `ledger_record_renewal/bill/claim`, `ledger_import_transactions`, `ledger_settle_switch`, `trip_record`, `ledger_record_refund`, `ledger_record_receipt`, `calendar_add_reminder`, `brief_add`, `outbox_draft_email`; code only: `ledger_mark_bill_paid`, `ledger_reschedule_claim`, `ledger_mark_refund_received` | Facts come from validated artifacts; the email recipient is the account's registered contact; drafts are DLP-checked; a switch is settled only as the reply analysis allows; a bill is marked paid only if the bank shows it |
| EXTERNAL_REVERSIBLE | `portal_prepare_switch`, `portal_cancel_quote`, `notify_household` | Registered sandbox portals only; only eligible, non-current plans. `notify_household` (real mode) is run by code, never offered to the model, and writes only to the household |
| CONTROL | `request_switch_approval`, `request_payment_approval`, `request_send_approval`, `finish_run`; code only: `approvals_reask`, `approvals_lapse` | Payment can only be requested when code says the bill is payable, for the validated total; a lapsed approval is asked for again once, with the identical action |
| IRREVERSIBLE | `portal_confirm_switch`, `bank_pay_bill`, `outbox_send` | **Never offered to the model.** Run by code after a human approves (or a standing rule, at autonomy level L2); single-use token bound to the exact arguments; payment caps; checked by the kill switch right before an email leaves; never sent twice |

Each document type gets only its tools (`tools/catalog.py` `SCOPES`). In real mode the portal and payment tools are removed from every scope; a renewal with a saving takes the `switch_by_email` branch (draft to the supplier, then an approval to send it). A document that matches no household account gets only "record it" and "tell the household".

## Decision log

- **The model decides, code computes and enforces.** The planner chooses and sequences the actions. Money, dates, eligibility, permissions and limits are code.
- **Dual-model split.** The model that reads untrusted text has no tools. The model with tools gets no free text from the document: codes, money, dates, and short names and references (at most 80 characters, each scanned and withheld if it reads like an instruction). The document's sentences, the extractor's summary and its doubts are withheld (`agent/case.py`).
- **Irreversible tools are not in the model's toolbox at all.** The planner can only ask. This is stronger than "the model has the tool but policy blocks it".
- **Close the loop.** A switch asked for by email stays open until the supplier replies; code accepts the reply only from the registered address, about an open request, for the same plan, and the planner can only record what that check allows.
- **Ask, don't guess.** When the figures can't be settled without the household (which plan they are on, whether an unknown account number is theirs), code asks one question with fixed choices and pauses. The answer is applied in code to the saved facts, so the model never reads the document twice, and a confirmed account number is remembered.
- **Outages are expected, not exceptional.** Free tiers rate-limit. A down model switches to the backup model in the open (`llm_fallback` in the trace); if both are down the document is paused and retried on a schedule, then handed to a person.
- **Follow-ups are code, not model.** What is due is a fact in the ledger, so code decides and runs fixed playbooks through the same executor, policy and audit trail. They cost nothing, replay identically, and a bill paid in the bank withdraws its own payment approval so it can never be paid twice.
- **Autonomy is granted, not assumed.** Each action has a level (`config/autonomy.toml`); code floors stop the file from loosening payments or switches below "under a standing rule". A rule is the household's signed, capped, expiring permission; code, not the model, decides whether a bill fits it, and any doubt (origin, amount, history, limits) hands it back to a person.
- **The kill switch is not an exception you can catch.** It derives from `BaseException`, is checked again at the last moment before an email leaves, and is pulled automatically by tripwires (leak, unknown host, loop, token runaway, a payment matching no bill). Only a person resumes it, with a reason that goes into a hash-chained control log.
- **Verify after acting.** "The model says it's done" is checked against the ledger, the approval store and the sandbox.
- **Own tool loop, not a framework.** Every call must pass through the policy engine and kill switch.
- **Free model by default.** Judges and users shouldn't need a paid key; the OpenAI-compatible format covers the most providers with one adapter.
- **Plan-then-execute on free tiers.** Fewer, smaller calls; a predictable order of steps; recovery by re-planning with the real results.
- **Real mode asks by email, never pays.** Real suppliers have no API Hearth can drive safely, so the switch becomes an approved email and a reminder to check the reply. The mailbox is read-only and filtered before anything reaches a model.
- **The dashboard reads the audit trail.** Monitoring can't drift from what happened, and it sees runs from any process.
