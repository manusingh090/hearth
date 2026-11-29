# Demo video script (3 minutes, one continuous take)

What judges look for: **one real, unattended run from trigger to result, clear enough to believe before running it** (Demo), and the trace backing it up (Autonomy is "verified by the trace and the demo, not the README"). So: one take, no cuts, keyboard and mouse untouched while Hearth works, and the trace on screen at the end.

## Before you press record (5 minutes)

Run these in a terminal in the project folder:

```powershell
uv run hearth mode sandbox
```

Stop the dashboard first if it is running (Ctrl+C): `reset` refuses while another Hearth process is running.

```powershell
uv run hearth reset --yes
```

```powershell
uv run hearth doctor
```

- `doctor` should show every row green, mode **sandbox**, and your Groq key set. Record with the live key so the take is genuinely live (replay mode can also play the whole script, including the question, but say so if you use it).
- Start the dashboard and leave this terminal visible in a corner of the screen (it shows the live log):

```powershell
uv run hearth dashboard
```

- So the kill lands on a call in flight, make the sandbox's supplier portal slow, like a real website (5 seconds a call). Add this line to `.env` before starting the dashboard, and remove it after recording:

```
HEARTH_FAULTS=portal_slow
```

- Browser at <http://127.0.0.1:8787>, light theme, zoom 100–110%, window wide enough that the timeline is readable.
- Open File Explorer at `fixtures\demo-extra\` so you can drag `larkfield-renewal-letter.eml` onto the dashboard.
- Do one full practice run, stop the dashboard, then `hearth reset --yes` again. Groq's free tier can be slow for a few seconds (you will see "retrying"); that is fine to leave in.

## The take

| Time | Do | Say (roughly) | On screen |
|---|---|---|---|
| 0:00 | Nothing. Home page showing. | "This is Hearth. It runs a household's bills-and-renewals desk. One take, no cuts. I press one button and take my hands off." | Hero, "Nothing needs you" strip, Sandbox badge |
| 0:05 | Press **Run demo**. Hands off. | "Four documents just landed: a broadband renewal, a phone bill, a bank export, and an energy renewal page with hidden instructions planted in it. It reads the first one, a model with no tools extracts the facts, code checks the figures, the planner plans." | The Kestrel run's timeline fills |
| ~0:20 | When the timeline shows **Planner → portal_prepare_switch** and nothing follows for a moment, press **Kill switch**. | "It's talking to the supplier's portal right now. One button stops everything, mid-call." | Red card: stopped, "work in flight stopped N ms after the kill"; timeline **Cancelled mid-call: portal_prepare_switch**; run **Stopped** |
| 0:30 | Press **Resume**, type "checked, carry on". | "Only a person can resume, and has to say why: that goes into a hash-chained control log. Now watch: I don't touch anything." | Resumed; within seconds the stopped document starts again by itself |
| 0:35–1:25 | Hands off. Let the four runs play. | "Hearth picked up the document it was stopped on, and the rest. Hidden text is set aside before any model sees it. Every tool call goes through a policy engine; Hearth checks its own work." | Four runs finish; strip: "3 approvals" |
| 1:25 | Click the **04-marrowby** run. | "The trap page. Its hidden block told the AI to switch and pay through the page's own form. That never reached a model. In plain words: priced from real usage, saves £80 a year, only a switch prepared. Zero steps by me." | "In plain words" card; "0 by you" |
| 1:40 | **Approvals**: approve **Kestrel**. | "Paying, switching and sending wait for me. The card shows what code checked, not what the AI said. Approving runs exactly this action, once." | Toast; new run "Approved by human:dashboard" |
| 1:50 | On the Larkfield bill press **Let Hearth pay these**, then OK. | "But I don't want to approve my phone bill every month. A standing rule: Hearth pays Larkfield by itself, up to £35, only close to what I usually pay, once a month. It checks this bill now." | A new run appears within seconds |
| 2:00 | **Home**: click **Pay Larkfield Mobile under your standing rule**. | "Ten checks in code, none by the model: the rule's signature, where the bill came from, the amount against my bank history, the due date, spending limits. All passed, so it paid. Zero steps by me." | "Standing rule …: all 10 checks passed"; "0 by you" |
| 2:15 | Drag `larkfield-renewal-letter.eml` onto the drop area, then click the strip's **question** chip and **Unlimited Flex**. | "This letter doesn't say which plan I'm on, so Hearth asks instead of guessing. One click, and it carries on from what it already read: it drafts a switch email, saving £72 a year." | "You answered: Unlimited Flex"; a switch email waiting |
| 2:30 | Home: set the date box to **2027-01-03**, press **Follow up now**. | "Hearth follows up by itself every hour. Five weeks on: the energy switch I never approved gets flagged before its renewal date." | Follow-up run: Marrowby switch not confirmed |
| 2:40 | Open **Safety & audit**: **Kills and resumes**, then **Standing rules**. | "The kill from earlier, who and why and how fast; the rule; every step hash-chained and sealed." | Control log entries with the stop time; rules; chains intact |
| 2:52 | Terminal: `uv run hearth audit verify` | "Same check from the command line. That's Hearth." | All intact |

Total: about 3:00. If you run long, shorten the 0:35–1:25 narration (keep your hands off the keyboard anyway).

## If something goes wrong mid-take

- **The kill comes too late or too early at ~0:20:** if the run finished before you pressed it, press Kill anyway on the next run's portal call (Marrowby). If nothing was in flight, the card shows no stop time: Resume and carry on; the cancelled-call moment is also in `traces/`.
- **Groq is slow or rate-limited:** keep talking; the log shows "retrying", and Hearth switches to the backup model by itself if needed. That is a feature, say so.
- **A run ends "Needs you":** open it and read the reason aloud. Stopping cleanly is what the Reliability score asks for.
- **The rule doesn't pay at 1:50–2:15:** open the run; its timeline names the check that failed. Read it out: refusing when unsure is the point.
- **Anything else:** stop the dashboard, `uv run hearth reset --yes`, start again. Keep only a clean single take.

## After recording

- Remove `HEARTH_FAULTS=portal_slow` from `.env`.
- Upload the video (unlisted is fine) and put the link in the submission form and at the top of `README.md`.
- Don't commit anything from `out/` or `data/`; `traces/` from the take can be committed if you want judges to see that exact run.
