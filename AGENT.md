# AGENT.md

**Track:** Life Admin · **Trigger:** a document lands in `inbox/`, plus a daily due-date sweep · **Result:** ledger updated, reminders set, switch prepared, approval queued, household brief written.

> Draft. The design is fixed; the code is being built. Sections are updated as each part lands.

## Pipeline

```
 trigger: file in inbox/  |  daily due-date sweep
   │
   ▼
 [1 Intake]    decode (charset fallback) · parse HTML/CSV/TXT/EML · hash for idempotency
   │           hidden text + instruction-like text → FLAGS (logged, never forwarded)
   ▼
 [2 Extract]   quarantined LLM, NO tools, strict JSON schema per doc type → typed facts
   ▼
 [3 Validate]  pure code: arithmetic, dates, tariff maths, dedupe, ledger cross-checks → findings
   ▼
 [4 Plan+Act]  planner LLM with tools; sees typed facts + findings + ledger, never raw document text
   │           every tool call ──► POLICY ENGINE (tiers · approval tokens · egress · DLP · limits · kill switch)
   ▼
 [5 Verify]    read sandbox state back, compare with the decision
   ▼
 [6 Report]    household brief · reminders · approval queue · hash-chained trace
```

## Models

| Role | Model | Why |
|---|---|---|
| Planner (holds tools) | `claude-opus-5-5`, effort `high` | Decides the actions. Never sees raw document text |
| Extractor (no tools) | `claude-opus-5-5`, effort `low`, structured outputs | Reads untrusted text and can only return a schema |

Both are set in `.env`. Hearth uses the Anthropic Python SDK and the Messages API with its own tool loop.

## Tools and permission tiers

| Tier | Tools | Rule |
|---|---|---|
| READ | `ledger.query`, `ledger.history`, `portal.get_offer`, `portal.get_draft` | Always allowed, logged |
| LOCAL_WRITE | `ledger.record_*`, `calendar.add_reminder`, `brief.add_item`, `outbox.draft_email` | Allowed, reversible, undo record kept |
| EXTERNAL_REVERSIBLE | `portal.prepare_switch`, `portal.cancel_draft` | Registered sandbox portals only, idempotency key |
| IRREVERSIBLE | `portal.confirm_switch`, `payments.pay`, `outbox.send` | Needs a single-use approval token bound to the exact arguments; hard caps; never retried |
| CONTROL | `run.escalate`, `approvals.request` | Always allowed |

Each document type gets only the tools it needs. A call-note run has no portal or payment tools.

## Decision log

- **Messages API with our own loop, not Managed Agents.** Guardrails, kill switch and egress control have to live in our own executor, and a judge should need nothing but an API key.
- **The LLM extracts, code computes.** Money and dates are never left to model arithmetic.
- **Dual-LLM split.** Untrusted text never reaches a model that holds tools.
- **No forms or links from documents.** Hearth only talks to portals registered in `config/portals.toml`.
