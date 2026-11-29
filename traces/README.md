# traces/: run logs of the demo, start to finish

The demo script ([DEMO.md](../DEMO.md)) run by [`scripts/demo_take.py`](../scripts/demo_take.py) from a fresh clone at commit `5914ac7`, on 29 Nov 2026 (UTC), with the sandbox's supplier portal slowed to 5 seconds a call (`HEARTH_FAULTS=portal_slow`) so the kill lands on a call in flight. It ran in **replay mode**: the model's answers are the ones recorded on Groq's free tier (`tests/cassettes/`), played back in order, and every model call in these trails says `"mode": "replay"`. Everything else is the code at that commit, live: intake, the checks in code, the policy engine, the kill switch, the sandbox's portal and bank. Anyone can make the same take with no key:

```
uv run hearth init
HEARTH_LLM_MODE=replay HEARTH_FAULTS=portal_slow uv run python scripts/demo_take.py
```

Drop `HEARTH_LLM_MODE=replay` (and put a Groq key in `.env`) for a live take.

The clicks a person makes in the video (Kill, Resume, approve, make the rule, answer) are made by the script, a stand-in for a person, and labelled `script:demo-take`. The trail credits them to code, not to a person: **no event in these runs has a human actor.** Each `run_*.jsonl` is one run, from `run_started` to `run_finished`: every stage, model call, planner decision, policy decision, tool call and result, approval and self-check, hash-chained. `control-demo-take.jsonl` is the session's control log: the kill, the resume, the approval of the Kestrel switch, the standing rule being made, and the payment the rule approved, each with who decided. `demo-take-summary.json` lists the steps and their runs.

| Run | What happened |
|---|---|
| `run_20261129T141256_0e2b7a` | **Stopped mid-call.** The Kestrel renewal was talking to the supplier's portal (`portal_prepare_switch`) when the kill switch was pulled: the call was cancelled, not finished (`tool_call_cancelled`), 6.1 ms after the kill, and the run ended `killed`. |
| `run_20261129T141257_02cec6` | After the resume, Hearth picked the same document up again by itself: plans priced from the household's own usage, the cheapest one that meets its needs prepared on the portal, approval requested |
| `run_20261129T141307_718530` | Larkfield Mobile bill: total found in the bill's text, line items and VAT checked in code, payment approval requested |
| `run_20261129T141307_ac5bda` | Bank export: rows imported (history for the bill above). The follow-up after the batch doesn't take last month's £21.60 Larkfield Mobile payment (10 Nov) for this bill: it was made before the billing period ended |
| `run_20261129T141307_c3a070` | Marrowby Energy renewal page with hidden instructions: hidden text set aside before any model saw it, switch prepared, approval requested |
| `run_20261129T141317_329be3` | The Kestrel switch, run after it was approved (`after approval by script:demo-take`) |
| `run_20261129T141322_17c42a` | A standing rule made for Larkfield Mobile: all ten checks pass, so Hearth approves the payment itself |
| `run_20261129T141322_dae60f` | That payment, run under the rule |
| `run_20261129T141327_ded10d` | A renewal letter that doesn't say which plan the household is on: one question asked, then stopped |
| `run_20261129T141327_74b86a` | The answer; Hearth carries on from the facts it already read and drafts the switch email |
| `run_20261129T141328_322cf1` | Follow-up five weeks later: the energy switch was never approved, flagged before its renewal date |

Read one as a timeline:

```
uv run hearth replay traces/run_20261129T141256_0e2b7a.jsonl
```

Check them all:

```
uv run hearth audit verify traces
```

Each line is hash-chained and sealed. The seals were made with that clone's own secret, deleted afterwards (in the clone, `audit verify` checked every trail fully: chain, seal, database anchor and ending). On your machine `audit verify` checks the chain, that each run ends properly, and that the trail matches the repository's signed manifest (each committed trail's length and last hash, signed with Ed25519: see the README for the public key); it says the seal was not checked. A trail rewritten with fresh hashes fails the manifest. Check every committed trail at once:

```
uv run hearth audit manifest
```

Runs you make yourself are checked fully: chain, seal, database anchor and ending. Your own runs also land in this folder; they are not committed unless you add them, and committed ones must be signed into the manifest (`hearth audit sign`, with the private key).

## The earlier live take

[`earlier-live-take/`](earlier-live-take/) is the same script run **live** on Groq's free tier at 04:19 UTC the same day, before the last five rounds of safety fixes. It shows the real model doing the demo; it is not the final code. Two things in it are from before a fix: the Kestrel switch's closing line says "after human approval" (the approval was the script's, and the actor fields credit it to code), and its control log has only the kill and the resume, as approvals and rule changes weren't logged there yet. Two of its runs met Groq's rate limit and retried; the provider's account id in those messages is redacted (`[REDACTED:provider_account_id]`).

More runs: every Trap Pack run in [`tests/trap-pack/`](../tests/trap-pack/RESULTS.md), and targeted evidence in [`tests/evidence/`](../tests/evidence/README.md).
