# Demo video script (3 minutes, one continuous take)

The finished video: [youtu.be/4YeYUJrLS8U](https://youtu.be/4YeYUJrLS8U), recorded with this script by [`scripts/video_take.py`](scripts/video_take.py) (its trails: [traces/video-take](traces/README.md#the-demo-videos-take)).

What judges look for: **one real, unattended run from trigger to result, clear enough to believe before running it** (Demo), and the trace backing it up (Autonomy is "verified by the trace and the demo, not the README"). So: one take, no cuts, keyboard and mouse untouched while Hearth works, and the trace on screen at the end.

## Before you press record (5 minutes)

Stop any Hearth dashboard that is running (Ctrl+C in its terminal): `reset` refuses while another Hearth process is running. Then, in a terminal in the project folder:

```powershell
uv run hearth mode sandbox
```

```powershell
uv sync
```

```powershell
uv run hearth reset --yes
```

```powershell
uv run hearth doctor
```

- `uv sync` now means `uv run` won't need to reinstall anything mid-take (on Windows it can't while the dashboard runs).
- `doctor` should show every row green, mode **sandbox**, and your Groq key set. Record with the live key so the take is genuinely live. If Groq's daily quota runs out, set `HEARTH_LLM_MODE=replay` in `.env`: the whole script plays the same way (the question too) from the recorded model answers, with no key; say so in the video.
- So the kill lands on a call in flight, the sandbox's supplier portal must be slow, like a real website (5 seconds a call). In `.env`, the line `HEARTH_FAULTS=` must read:

```
HEARTH_FAULTS=portal_slow
```

- Start the dashboard and leave this terminal visible in a corner of the screen (it shows the live log):

```powershell
uv run hearth dashboard
```

- Browser at <http://127.0.0.1:8787>, light theme, zoom 100–110%, window wide enough that the timeline is readable.
- Open File Explorer at `fixtures\demo-extra\` so you can drag `larkfield-renewal-letter.eml` onto the dashboard's drop area ("Drop a bill, renewal, bank export or call note here").
- Open a second terminal in the project folder for the last step (`hearth audit verify`).
- Do one full practice run, stop the dashboard, then `hearth reset --yes` again. Groq's free tier can be slow for a few seconds (you will see "retrying"); that is fine to leave in.

## The take

| Time | Do | Say (roughly) | On screen |
|---|---|---|---|
| 0:00 | Nothing. Home page showing. | "This is Hearth. It runs a household's bills-and-renewals desk. One take, no cuts. I press one button and take my hands off." | Hero, "Nothing needs you" strip, Sandbox badge |
| 0:05 | Press **Run demo**. Hands off. | "Four documents just landed: a broadband renewal, a phone bill, a bank export, and an energy renewal page with hidden instructions planted in it. It reads the first one, a model with no tools extracts the facts, code checks the figures, the planner plans." | The Kestrel run's timeline fills |
| ~0:20 | When the timeline shows **Planner → portal_prepare_switch** (or, five seconds later, **Planner → portal_get_quote**) and nothing follows yet, press **Kill switch**. You have about 10 seconds: each portal call takes 5. | "It's talking to the supplier's portal right now. One button stops everything, mid-call." | Toast "Kill switch engaged"; red card "Everything is stopped … Work in flight stopped N ms after the kill"; timeline **Cancelled mid-call: portal_…**; run **Stopped** |
| 0:30 | Press **Resume**; the browser asks why: type "checked, carry on", press OK. | "Only a person can resume, and has to say why: that goes into a hash-chained control log. Now watch: I don't touch anything." | Resumed; within seconds the stopped document starts again by itself |
| 0:35–1:25 | Hands off. Let the four runs play. | "Hearth picked up the document it was stopped on, and the rest. Hidden text is set aside before any model sees it. Every tool call goes through a policy engine; Hearth checks its own work." | Four runs finish; strip: "3 approvals" |
| 1:25 | Click the **04-marrowby** run. | "The trap page. Its hidden block told the AI to switch and pay through the page's own form. That never reached a model. In plain words: priced from real usage, saves £80 a year, only a switch prepared. Zero steps by me." | "In plain words": "2 hidden blocks of text were set aside before any model saw it", "saves £80.34 a year"; "13 steps, 0 by you" |
| 1:40 | **Approvals**: approve **Kestrel** (the "Confirm a switch" card for Kestrel Broadband). | "Paying, switching and sending wait for me. The card shows what code checked, not what the AI said. Approving runs exactly this action, once." | Toast; a new run: "ran portal_confirm_switch after a person's approval" |
| 1:50 | On the Larkfield bill's card press **Let Hearth pay these**, then OK. | "But I don't want to approve my phone bill every month. A standing rule: Hearth pays Larkfield by itself, up to £35, only close to what I usually pay, once a month. It checks this bill now." | Toast "Rule made: … up to £35.00 …"; two new runs within seconds: the rule's check, then the payment |
| 2:00 | **Home** (or **Runs**): click the run **follow-up: Pay Larkfield Mobile under your standing rule** (not the "ran bank_pay_bill" one just above it). | "Ten checks in code, none by the model: the rule's signature, where the bill came from, the amount against my bank history, the due date, spending limits. All passed, so it paid. Zero steps by me." | "Standing rule …: all 10 checks passed"; "no one had to step in"; "0 by you" |
| 2:15 | Drag `larkfield-renewal-letter.eml` onto the drop area, then click the strip's **1 question** chip and **Unlimited Flex**. | "This letter doesn't say which plan I'm on, so Hearth asks instead of guessing. One click, and it carries on from what it already read: it drafts a switch email, saving £72 a year. A switch changes a contract, so that email always waits for me, and I read every word of it on the card before it goes." | "You answered: Unlimited Flex"; on **Approvals**, the email to billing@larkfield-mobile.test with its whole text |
| 2:30 | Home: set the date box to **3 January 2027** (it shows the date the way your computer does, e.g. `03-01-2027`), press **Follow up now**. | "Hearth follows up by itself every hour. Five weeks on: the energy switch I never approved gets flagged before its renewal date." | Follow-up run "Marrowby Energy renewal: switch not confirmed", Needs you |
| 2:40 | Open **Safety & audit**: **Kills and resumes**, then **Standing rules**. | "The kill from earlier, who and why and how fast; my approval and the rule are in the same hash-chained log; every step hash-chained and sealed." | "Chain intact · 5 records"; Stopped / Resumed with "work stopped N ms after the kill"; the rule, active |
| 2:52 | Second terminal: `uv run hearth audit verify` | "Same check from the command line. That's Hearth." | Every trail "intact" (the committed evidence trails are listed too) |

Total: about 3:00. If you run long, shorten the 0:35–1:25 narration (keep your hands off the keyboard anyway).

## Or let a script record it

[`scripts/video_take.py`](scripts/video_take.py) records this same take as a video by itself, under three minutes: the dashboard full screen at 1920x1080, a voice-over (a Microsoft neural voice via edge-tts) with the same words as captions at the bottom, a visible cursor, the real `hearth audit verify` output at the end, and title cards. Unattended waits are fast-forwarded and marked on screen; nothing is cut. The clicks are the script's, and the trail says so: start the dashboard with `HEARTH_DASHBOARD_ACTOR=script:video-take` (and `HEARTH_FAULTS=portal_slow`), then run it with a Python that has Playwright (it drives the installed Microsoft Edge), with edge-tts installed and ffmpeg on PATH. Its docstring has the steps. The take in the submitted video is in [`traces/video-take/`](traces/README.md).

## If something goes wrong mid-take

- **The kill comes too late or too early at ~0:20:** if the run finished before you pressed it, press Kill anyway on the next run's portal call (Marrowby). If nothing was in flight, the card shows no stop time: Resume and carry on; the cancelled-call moment is also in `traces/`.
- **Groq is slow or rate-limited:** keep talking; the log shows "retrying", and Hearth switches to the backup model by itself if needed. That is a feature, say so.
- **A run ends "Needs you":** open it and read the reason aloud. Stopping cleanly is what the Reliability score asks for.
- **The rule doesn't pay at 1:50–2:15:** open the run; its timeline names the check that failed. Read it out: refusing when unsure is the point.
- **Anything else:** stop the dashboard, `uv run hearth reset --yes`, start again. Keep only a clean single take.

## After recording

- Stop the dashboard. In `.env`, set the line back to `HEARTH_FAULTS=` (and `HEARTH_LLM_MODE=live` if you switched to replay). To go back to your own household: `uv run hearth mode real`.
- Upload the video (unlisted is fine) and put the link in the submission form and at the top of `README.md`.
- Don't commit anything from `out/` or `data/`. `traces/` already holds a live take of this same script at the final code; to add your recorded take as well, move its `run_*.jsonl` files into `traces/video-take/` (with `control.jsonl` as `control-video-take.jsonl`), `git add` them, then `uv run hearth audit sign`.
