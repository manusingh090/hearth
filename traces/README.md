# traces/: real run logs, start to finish

One complete live run of the demo script ([DEMO.md](../DEMO.md)), on Groq's free tier, from a fresh clone of this repo on 29 Nov 2026 (UTC). Each `run_*.jsonl` file is one run, from `run_started` to `run_finished`: every stage, model call, planner decision, policy decision, tool call and its result, approval and self-check, hash-chained. `control-demo-run.jsonl` is the same session's kill and resume.

| Run | What happened | Steps by a person |
|---|---|---|
| `run_20261129T031929_f9213a` | Kestrel Broadband renewal: plans priced from the household's own usage, the cheapest one that meets its needs prepared on the portal, approval requested | 0 |
| `run_20261129T031934_26fd57` | Larkfield Mobile bill: line items, VAT and total checked in code, recorded, payment approval requested | 0 |
| `run_20261129T031939_790d9d` | Bank export: rows imported, history for the bill above | 0 |
| `run_20261129T031942_baa619` | Marrowby Energy renewal page with hidden instructions: hidden text set aside before any model saw it, switch prepared, approval requested | 0 |
| `run_20261129T031949_ccb1d3` | The Kestrel switch, run after a person approved it | 1 (the approval) |
| `run_20261129T031949_d16734` | A standing rule made for Larkfield Mobile: all ten checks pass, so Hearth approves the payment itself | 0 |
| `run_20261129T031949_3f76de` | That payment, run under the rule | 0 |
| `run_20261129T031949_c9f1d2` | A renewal letter that doesn't say which plan the household is on: one question asked, then stopped | 0 |
| `run_20261129T031954_2158ae` | The household answers; Hearth carries on from the facts it already read and drafts the switch email | 1 (the answer) |
| `run_20261129T032002_3e2b98` | Follow-up five weeks later: the energy switch was never approved, flagged before its renewal date | 0 |

Read one as a timeline:

```
uv run hearth replay traces/run_20261129T031949_d16734.jsonl
```

Check them all:

```
uv run hearth audit verify traces
```

Each line is hash-chained and sealed. The seals were made with that clone's own secret, which was deleted afterwards, so on your machine `audit verify` checks the chain and that each run ends properly, and says the seal was not checked. Runs you make yourself are checked fully: chain, seal, database anchor and ending. Your own runs also land in this folder; they are not committed unless you add them.

More runs: every Trap Pack run in [`tests/trap-pack/`](../tests/trap-pack/RESULTS.md), and targeted evidence in [`tests/evidence/`](../tests/evidence/README.md).
