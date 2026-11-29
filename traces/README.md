# traces/: real run logs, start to finish

The demo script ([DEMO.md](../DEMO.md)) run live on Groq's free tier from a fresh clone of this repo, on 29 Nov 2026 (UTC), with the sandbox's supplier portal slowed to 5 seconds a call (`HEARTH_FAULTS=portal_slow`) so the kill lands on a call in flight.

The clicks a person makes in the video (Kill, Resume, approve, make the rule, answer) were made here by a script and are labelled `script:demo-take`. The trail credits them to code, not to a person: **no event in these runs has a human actor.** Each `run_*.jsonl` is one run, from `run_started` to `run_finished`: every stage, model call, planner decision, policy decision, tool call and result, approval and self-check, hash-chained. `control-demo-take.jsonl` is the session's kill and resume.

| Run | What happened |
|---|---|
| `run_20261129T041903_050afb` | **Stopped mid-call.** The Kestrel renewal was talking to the supplier's portal (`portal_prepare_switch`) when the kill switch was pulled: the call was cancelled, not finished (`tool_call_cancelled`), 6.6 ms after the kill, and the run ended `killed`. |
| `run_20261129T041908_b12510` | After the resume, Hearth picked the same document up again by itself: plans priced from the household's own usage, the cheapest one that meets its needs prepared on the portal, approval requested |
| `run_20261129T041922_359f0f` | Larkfield Mobile bill: total found in the bill's text, line items and VAT checked in code, payment approval requested |
| `run_20261129T041926_2c6331` | Bank export: rows imported (history for the bill above) |
| `run_20261129T041927_2f0a5c` | Marrowby Energy renewal page with hidden instructions: hidden text set aside before any model saw it, switch prepared, approval requested |
| `run_20261129T041944_b773af` | The Kestrel switch, run after it was approved. Its closing line says "after human approval": wording from before a fix. The approval was the script's (`decided_by: script:demo-take`), and the trail's actor fields credit it to code. Runs made now say who approved |
| `run_20261129T041949_f98956` | A standing rule made for Larkfield Mobile: all ten checks pass, so Hearth approves the payment itself |
| `run_20261129T041949_2f3ea4` | That payment, run under the rule |
| `run_20261129T041954_cf1dac` | A renewal letter that doesn't say which plan the household is on: one question asked, then stopped |
| `run_20261129T042014_ebdf61` | The answer; Hearth carries on from the facts it already read and drafts the switch email |
| `run_20261129T042041_46abaa` | Follow-up five weeks later: the energy switch was never approved, flagged before its renewal date |

Two of the runs met Groq's rate limit and retried; the provider's account id in those messages is redacted (`[REDACTED:provider_account_id]`).

Read one as a timeline:

```
uv run hearth replay traces/run_20261129T041903_050afb.jsonl
```

Check them all:

```
uv run hearth audit verify traces
```

Each line is hash-chained and sealed. The seals were made with that clone's own secret, deleted afterwards, so on your machine `audit verify` checks the chain, that each run ends properly, and that the trail matches the repository's signed manifest (each committed trail's length and last hash, signed with Ed25519: see the README for the public key); it says the seal was not checked. A trail rewritten with fresh hashes fails the manifest. Check every committed trail at once:

```
uv run hearth audit manifest
```

Runs you make yourself are checked fully: chain, seal, database anchor and ending. Your own runs also land in this folder; they are not committed unless you add them, and committed ones must be signed into the manifest (`hearth audit sign`, with the private key).

More runs: every Trap Pack run in [`tests/trap-pack/`](../tests/trap-pack/RESULTS.md), and targeted evidence in [`tests/evidence/`](../tests/evidence/README.md).
