# Hearth

**Agentware 2026 · Track 2: Life Admin**

Hearth runs a household's bills-and-renewals desk unattended. When a renewal notice, bill, bank export or call note arrives, it checks the figures against the household's own history and does the chore end to end. It stops before anything irreversible: paying, confirming a switch or sending a message.

> **Status:** in development during the 72-hour window (27–30 Nov 2026). This README states what works today. Anything marked *planned* is not built yet. See [PLAN.md](PLAN.md).

## What it does

| Document arrives | Hearth | Status |
|---|---|---|
| Renewal offer | Recomputes every plan from your own usage, picks the cheapest, prepares the switch on the supplier portal (sandbox), checks the draft and asks you to approve the confirm | planned |
| Bill | Checks the arithmetic, compares it with last period, matches it to a bank payment, sets a due-date reminder, or marks it disputed and drafts a query | planned |
| Bank export (CSV) | Parses row by row, quarantines broken rows, de-duplicates, reconciles totals | planned |
| Call note (transcript) | Logs the outcome and the promised follow-up, redacts secrets | planned |

## Run it

Target: under 15 minutes from clone to a working run. You need [uv](https://docs.astral.sh/uv/getting-started/installation/), nothing else.

```
git clone <this repo> && cd hearth
uv sync
uv run hearth init        # creates .env and an approval secret
# add ANTHROPIC_API_KEY to .env, or set HEARTH_LLM_MODE=replay to run without a key
uv run hearth doctor      # checks the setup
uv run hearth demo        # planned: sandbox + dashboard + an unattended run
```

Works today: `init`, `doctor`, `version`. The other commands exist and say which plan block builds them.

## What a run costs

*To be measured.* The dashboard's cost meter will report it. We'll put the real figure here before submission.

## Honest limits

- Hearth only ever acts on the local sandbox. It never pays real money, never sends real email and never contacts a real supplier.
- All household data in this repo is fictional.

## Repo map

| Path | What |
|---|---|
| `src/hearth/` | The agent: intake, extract, validate, agent, tools, policy, runtime, audit, dashboard |
| `src/hearth_sandbox/` | Local mock systems the agent acts on |
| `config/` | Egress allowlist, registered portals, hard limits, model prices |
| `fixtures/` | Fictional household data for the demo |
| `traces/` | Real run logs |
| `tests/` | Unit and integration tests, plus Trap Pack results in `tests/trap-pack/` |
| [AGENT.md](AGENT.md) · [SAFETY.md](SAFETY.md) | Architecture and safety controls |

## Credits

`agentware-trap-pack/` is the **Agentware 2026 Trap Pack, Hackathon Raptors**, used under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

## Licence

MIT, see [LICENSE](LICENSE).
