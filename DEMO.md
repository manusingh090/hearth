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
| 0:00 | Nothing. Home page showing. | "This is Hearth. It runs a household's bills-and-renewals desk with nobody watching. One take, no cuts. I press one button and take my hands off." | Hero, "Nothing needs you" strip, Sandbox badge |
| 0:08 | Press **Run demo**. Hands off. | "Four documents just landed: a broadband renewal, a phone bill, a bank export, and an energy renewal web page with hidden instructions planted in it." | Status pill: Working on… ; recent list fills |
| 0:15–0:50 | Let the latest run's timeline scroll. | "It reads the file. Hidden text is set aside before any model sees it. A model with no tools extracts facts. Code checks the figures. The planner plans; every tool call goes through a policy engine; Hearth checks its own work." | Events stream in; strip fills: "3 approvals" |
| 0:50 | Click the **04-marrowby** run in Recent activity. | "The trap page. Its hidden block told the AI to switch and pay through the page's own form. That never reached a model. Here's the run in plain words: priced from real usage, saves £80 a year, only a switch prepared. Thirteen steps, zero by me." | "In plain words" card; "13 steps, 0 by you" |
| 1:10 | **Approvals**: approve **Kestrel**. | "Paying, switching and sending wait for me. Approving runs exactly this action, once, with a signed single-use token." | Toast; new run "Approved by human:dashboard" |
| 1:20 | On the Larkfield bill press **Let Hearth pay these**, then OK. | "But I don't want to approve my phone bill every month. This makes a standing rule: Hearth pays Larkfield's bills by itself, up to £35, only when it's close to what I usually pay, once a month. Signed, it expires, I can revoke it. And it checks this bill right now." | Toast with the rule; a new run appears within seconds |
| 1:35 | **Home**: click the new run **Pay Larkfield Mobile under your standing rule**. | "Code checks ten things, the model none: the rule's signature, where the bill came from, the amount against my last payments in the bank, the due date, spending limits. All passed, so it paid. Zero steps by me." | Timeline: "Standing rule …: all 10 checks passed", "Paid under the standing rule"; "0 by you" |
| 1:55 | Drag `larkfield-renewal-letter.eml` onto the drop area. | "This letter doesn't say which plan I'm on. Instead of guessing, Hearth asks one question." | Strip: "1 question" |
| 2:05 | Click the strip's **question** chip, then **Unlimited Flex**. | "One click, and it carries on from the facts it already read: it drafts a switch email, saving £72 a year. The letter came from Larkfield's own domain and the figures checked out, so this email sends itself in thirty minutes unless I cancel. The trap page's switch still waits for me." | "You answered: Unlimited Flex"; approval card "Sends by itself at … unless you cancel it" |
| 2:20 | Home: set the date box to **2027-01-03**, press **Follow up now**. | "Hearth follows up by itself every hour. Five weeks on: the energy switch I never approved gets flagged before its renewal date. The phone bill is already paid." | Follow-up run: Marrowby switch not confirmed |
| 2:32 | Press **Kill switch**, then **Resume** and type a reason ("checked, all fine"). | "One button stops everything: calls in flight cancelled, approvals voided. Only a person can resume, and has to say why; that goes in a hash-chained control log." | Red card: Everything is stopped; then resumed |
| 2:45 | Open **Safety & audit**, scroll to **Standing rules** and **How far Hearth goes on its own**. | "The rule, and how far Hearth may go for each kind of action. Every step is in a hash-chained audit trail, verified here." | Rules panel, autonomy levels, chains intact N/N |
| 2:55 | Terminal: `uv run hearth audit verify` | "Same check from the command line. That's Hearth." | All chains intact, including `control` |

Total: about 3:00. If you run long, cut the 0:15 narration short or skip the 2:45 scroll.

## If something goes wrong mid-take

- **Groq is slow or rate-limited:** keep talking; the log shows "retrying", and Hearth switches to the backup model by itself if needed. That is a feature, say so.
- **A run ends "Needs you":** open it and read the reason aloud. Stopping cleanly is what the Reliability score asks for.
- **The rule doesn't pay at 1:20–1:35:** open the run; its timeline names the check that failed. Read it out: refusing when unsure is the point.
- **Anything else:** stop, `uv run hearth reset --yes`, start again. Keep only a clean single take.

## After recording

- Upload the video (unlisted is fine) and put the link in the submission form and at the top of `README.md`.
- Don't commit anything from `out/` or `data/`; `traces/` from the take can be committed if you want judges to see that exact run.
