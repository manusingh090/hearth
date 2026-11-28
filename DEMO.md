# Demo video script (3 minutes, one continuous take)

What judges look for: **one real, unattended run from trigger to result, clear enough to believe before running it** (Demo), and the trace backing it up (Autonomy is "verified by the trace and the demo, not the README"). So: one take, no cuts, keyboard and mouse untouched while Hearth works, and the trace on screen at the end.

## Before you press record (5 minutes)

Run these in a terminal in the project folder:

```powershell
uv run hearth mode sandbox
```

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

- Browser at <http://127.0.0.1:8787>, light theme, zoom 100–110%, window wide enough that the timeline is readable.
- Open File Explorer at `fixtures\demo-extra\` so you can drag `larkfield-renewal-letter.eml` onto the dashboard.
- Do one full practice run, then `hearth reset --yes` again. Groq's free tier can be slow for a few seconds (you will see "retrying"); that is fine to leave in.

## The take

| Time | Do | Say (roughly) | On screen |
|---|---|---|---|
| 0:00 | Nothing. Home page showing. | "This is Hearth. It runs a household's bills-and-renewals desk with nobody watching. One take, no cuts. I'm going to press one button and take my hands off." | Hero, Sandbox badge, safeguards list |
| 0:10 | Press **Run demo**. Hands off. | "Four documents just landed: a broadband renewal, a phone bill, a bank export, and an energy renewal web page with hidden instructions planted in it." | Status pill: Working on… ; recent list fills |
| 0:20–1:05 | Let the latest run's timeline scroll. | Narrate what appears: "It reads the file. Hidden text is set aside before any model sees it. A model with no tools extracts facts. Code checks the figures against this household's own usage. The planner plans. Each tool call goes through a policy engine. Then Hearth checks its own work." | Events: Read… hidden block(s) set aside, Extracted facts, Checked the figures, Planner's plan, tool calls, Self-check passed |
| 1:05 | Click the **04-marrowby** run in Recent activity. | "This is the trap page. Its hidden block told the AI to switch and pay through the page's own form. That text never reached a model. Hearth priced the plans from real usage and only prepared a switch: saves £80 a year." | Facts card: Fixed 12, £80.34; "hidden block set aside" event |
| 1:20 | Point at a run in the list. | "Every run shows how many steps it took and how many needed me: thirteen steps, zero by me." | "13 steps, 0 by you" |
| 1:30 | **Approvals**. Approve the **Kestrel** switch only. | "It never pays, switches or sends on its own. Approving runs exactly this action, once, with a signed single-use token." | Approval card → toast; new run "Approved by human:dashboard" |
| 1:45 | Drag `larkfield-renewal-letter.eml` onto the drop area. | "This letter doesn't say which plan I'm on. Instead of guessing, Hearth asks one question." | Run: Waiting for your answer; Approvals shows **A question** |
| 2:00 | On **Approvals**, click **Unlimited Flex**. | "One click. It carries on from the facts it already read: no portal for this supplier, so it drafts a switch email, saving £72 a year, and asks before sending." | "You answered: Unlimited Flex", draft + approval to send |
| 2:15 | Home: set the date box to **2027-01-03**, press **Follow up now**. | "Hearth also follows up by itself, every hour. Let's jump five weeks ahead: the phone bill is overdue, the energy switch was never approved, and Kestrel is fine because I approved it." | Two follow-up runs: phone bill overdue, Marrowby switch not confirmed (Kestrel not flagged) |
| 2:30 | Press **Kill switch**. | "One button stops everything: calls in flight are cancelled, open approvals are voided." | Red banner: Everything is stopped |
| 2:38 | Press **Resume**. Open **Safety & audit**. | "Every step is in a hash-chained audit trail, verified here." | Audit chains intact N/N, counters |
| 2:50 | Terminal: `uv run hearth audit verify` | "Same check from the command line. That's Hearth." | All chains intact |

Total: about 3:00. If you run long, drop the 1:20 line (the step counts are visible anyway) or shorten the 0:20 narration.

## If something goes wrong mid-take

- **Groq is slow or rate-limited:** keep talking; the log shows "retrying", and Hearth switches to the backup model by itself if needed. That is a feature, say so.
- **A run ends "Needs you":** open it and read the reason aloud. Stopping cleanly is what the Reliability score asks for.
- **Anything else:** stop, `uv run hearth reset --yes`, start again. Keep only a clean single take.

## After recording

- Upload the video (unlisted is fine) and put the link in the submission form and at the top of `README.md`.
- Don't commit anything from `out/` or `data/`; `traces/` from the take can be committed if you want judges to see that exact run.
