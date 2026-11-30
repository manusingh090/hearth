# Using Hearth for your own household

Out of the box Hearth runs in **sandbox mode**: a fictional household, fake supplier portals, a fake bank and a fake mail server. **Real mode** points it at your own life:

| | Sandbox mode | Real mode |
|---|---|---|
| Household | The fictional Fenwick household | Yours, from `private/household/profile.toml` (never committed) |
| Where documents come from | Files in `inbox/`, the demo | Your mailbox (read-only), plus files you drop in `inbox/` or the dashboard |
| Renewal with a cheaper plan | Prepares the switch on the fake portal | Drafts an email to the supplier asking for the switch. It is sent only after you approve that exact email |
| Bill that checks out | Can ask to pay it from the fake bank | Never pays. It adds a reminder to your calendar and emails it to you |
| Telling you | Dashboard and `out/brief.md` | The same, and an email to you with calendar invites (`.ics`) for each reminder |
| Date | Can be pinned (`HEARTH_TODAY`) | Always the real date |

The demo and the Trap Pack only run in sandbox mode, so they can never touch your real household.

## Try it first, with no account: trial mode

```
uv run hearth mode trial
uv run hearth dashboard
```

No key needed: with `HEARTH_LLM_MODE=replay` in `.env`, trial mode plays back responses recorded live for its four sample emails (including the question and its answer).

Trial mode is real mode with the fictional household and a **local test mail server** (IMAP and SMTP on 127.0.0.1) that Hearth starts itself. The same mail code reads it, read-only, through the same privacy filter, and sends through the same allowlist and approvals. The test mailbox starts with four sample emails (`fixtures/trial-mail/`): a broadband renewal, a phone bill, a renewal letter that doesn't say which plan you are on, and a private email from a friend that Hearth must not open.

- The dashboard shows a **TRIAL** badge; the mailbox is checked every minute.
- `uv run hearth testmail sent` lists everything Hearth sent (notifications to the household with calendar invites, and supplier emails you approved). The files are in `private/trial/test-mail/sent/`.
- `uv run hearth testmail add some-email.eml` delivers another email, as if it had just arrived. Like a real receiving server, the test server stamps its own `Authentication-Results` (any header in the file claiming to be the test server's is removed): it counts as unauthenticated, so Hearth does nothing by itself with it, unless you add `--genuine` to stand in for an email whose DKIM and SPF a real server checked. The sample emails are loaded as genuine.
- `private/trial/test-mail/commands.log` records every command Hearth sent to the server: you will find EXAMINE and BODY.PEEK, and never STORE, COPY, MOVE or EXPUNGE.
- Your own real-mode settings and household are not touched. `uv run hearth mode sandbox` (or `real`) switches back.

## Set it up (about 10 minutes)

1. **Your household.** Run:

   ```
   uv run hearth setup
   ```

   It asks for the household's name and currency, then each bill or contract: the supplier's name as it appears on the bill, your account number, and the supplier's email address. If their bills come from a different domain (a billing service, for example), add it when asked. Hearth only opens emails from these domains, or with a bill-like subject. The answers are saved in `private/household/profile.toml`. Edit that file whenever you like. If your bank shows a supplier under another name ("LARKFIELD MOB"), add it to that account as `bank_names = ["LARKFIELD MOB"]`: Hearth marks a bill paid only by a bank line that names the supplier exactly, and asks you about anything else.

2. **An app password for your mailbox.** Hearth signs in to your mailbox with an app password, not your normal password. For Gmail:
   - Turn on 2-Step Verification for your Google account if it is not on already.
   - Go to <https://myaccount.google.com/apppasswords> **while signed in to the mailbox Hearth will read** (the address in `HEARTH_IMAP_USER`), create a password named "Hearth" and copy the 16 characters. An app password made on another Google account is refused with `Invalid credentials`. The spaces Google shows can stay.
   - Put it in `.env` yourself, as `HEARTH_IMAP_PASSWORD=...`, or type it into `hearth setup` (the input is hidden). It stays in `.env`, which is never committed. A running dashboard or `hearth watch` looks in `.env` every 30 seconds until the mailbox is set up, so no restart is needed.

   Other providers that support app passwords over IMAP and SMTP (Yahoo, Zoho, Fastmail, many work accounts) work the same way. Set `HEARTH_IMAP_HOST` and `HEARTH_SMTP_HOST` in `.env`. Providers that only allow OAuth sign-in (such as personal Outlook.com accounts) are not supported yet.

3. **Check it:**

   ```
   uv run hearth doctor
   ```

   In real mode it also signs in to your mailbox and to the sending server and straight back out, reading and sending nothing. A password your provider refuses shows up here as `sign-in refused`, and a network that blocks the mail ports as `could not reach`.

4. **Try it with one email.** From your own address, forward one bill to the mailbox Hearth reads, keeping `Fwd:` at the start of the subject, then run `uv run hearth mail`. A forward from your own address is always read; everything else that isn't from a supplier or bill-like is counted and left unopened. You should see the bill read and checked, and get an email with a reminder and a calendar invite. `uv run hearth mail` again says `Checked 0 new email(s)`: Hearth reads only mail it hasn't seen.

**Not Gmail?** Hearth trusts only the `Authentication-Results` header your own receiving server adds to each message (it decides whether an email really came from your supplier before any standing rule can act on it). For Gmail that server is `mx.google.com` and nothing needs setting. For another provider, open one of your emails' original headers, find the topmost `Authentication-Results:` line, and put the name right after the colon in `.env` as `HEARTH_MAIL_AUTHSERV_ID`. Without it, every email simply waits for you.

## Run it

| Command | What happens |
|---|---|
| `uv run hearth dashboard` | The dashboard shows a red **REAL** badge. It checks your mailbox every 10 minutes (`HEARTH_MAIL_POLL_MINUTES`) and handles what it finds. **Check mail now** checks straight away |
| `uv run hearth mail` | Check the mailbox once and handle new bills and renewals, with a live log |
| `uv run hearth watch` | Keep running in a terminal: check the mailbox on a timer and watch `inbox/` |
| `uv run hearth questions` · `hearth answer <id> "<choice>"` | When a bill or letter is unclear, Hearth asks one question (also by email to you); answer it and Hearth finishes the job |
| `uv run hearth tick` | Follow up now on bills, claims, renewals and approvals (the dashboard and `watch` do this every hour) |
| `uv run hearth approvals` · `hearth approve <id>` | See what is waiting for you. Approving a supplier email sends exactly that email |
| `uv run hearth mode sandbox` · `hearth mode real` | Switch back and forth |

You can also drop PDF bills, saved emails (`.eml`) and bank exports (`.csv`) straight into `inbox/` or onto the dashboard.

## What Hearth can and cannot do with your mail

- **Read-only.** The folder is opened read-only and messages are fetched with `BODY.PEEK`. Nothing is marked read, moved, flagged or deleted.
- **Private mail stays private.** For each new message Hearth first reads only the sender and the subject. It downloads the body only if the sender's domain belongs to one of your suppliers, or the subject looks like a bill, renewal or statement. Other emails are counted and skipped. They are never saved and never sent to a model.
- **Only new mail.** The first check looks back 14 days. After that, Hearth only reads mail that arrived after the last message it saw.
- **Who it can write to.** In code, only your own address and the supplier addresses in your profile. Anything else is refused before sending.
- **Approval first.** An email to a supplier needs your approval of that exact text. The approval is single-use and expires. Emails to you need no approval: they are written by Hearth's code from the run's results, never by the model.
- **A daily cap.** At most 10 emails a day (`config/limits.toml`, `[mail] max_per_day`). An approval cannot lift it.
- **Your records stay private.** In real mode the run traces, ledger, brief and calendar are kept in `private/` (git-ignored), apart from the sandbox's, so they are never committed and never mixed with the fictional household.
- **No payments, ever.** Real mode has no bank connection. The payment tools are not even offered to the model.
- **The kill switch** stops mail checks and sending along with everything else.
- **Your password** is held in memory like the model key. It is redacted from every trace and blocked from leaving in any tool call.

## Even more private: give Hearth a mailbox of its own

You do not have to let Hearth near your personal inbox at all.

1. Create a new mailbox just for Hearth (for example a second Gmail account), turn on 2-step verification there and make an app password for it.
2. In your personal mail, add a filter that forwards your suppliers' mail to it (or forward bills by hand when you want Hearth to deal with one).
3. Run `hearth setup` with the new mailbox's address and app password.
4. In `.env`, set `HEARTH_HOUSEHOLD_EMAIL` to **your own** address (setup puts the new mailbox's address there). The two addresses do different jobs:

   | `.env` | Which address | What Hearth does with it |
   |---|---|---|
   | `HEARTH_IMAP_USER` | Hearth's mailbox | Reads it (read-only) and sends from it |
   | `HEARTH_HOUSEHOLD_EMAIL` | Your own address | Emails you reminders and questions there; a `Fwd:` from it is always read |

Hearth then only ever sees what you chose to send it. Mail forwarded from your own address with a subject starting `Fwd:` or `FW:` is always read, even if the supplier is not in your profile yet. A forwarded email is never acted on by a standing rule, because its sender is you, not the supplier: it always waits for you.

**Calendar.** Every reminder and trip is an `.ics` invite attached to Hearth's email to you; one tap adds it to Google, Apple or Outlook calendar. Hearth does not ask for access to your calendar.

## Privacy: what the model provider sees

To read a bill, Hearth sends its visible text to the model provider you chose. Hidden text, passwords and other people's emails are not sent. The planner model sees codes, money, dates, short names and Hearth's own analysis, never the document's sentences.

Free tiers (Groq, Gemini) may keep or use what they are sent under their own terms. For a real household, prefer a paid tier with no data retention, or run a local model with `HEARTH_LLM_PROVIDER=ollama` so nothing leaves your machine.

## Honest limits

- Switching a plan in real mode means *asking* the supplier by email. Hearth reminds you a week before the renewal date to check they replied. It cannot log in to a supplier's website.
- A scanned PDF with no text layer cannot be read; Hearth files it under "Needs you".
- The mail code is tested with Python's standard IMAP and SMTP clients against Hearth's local test mail server (`tests/test_trial_mode.py`), and was run live against Gmail on 30 Nov 2026. A separate Hearth mailbox was used, and a water bill was forwarded to it from the household's own address. `hearth mail` checked 40 new emails and opened only the forward; the other 39 were left unread and never sent to a model. It read the bill (INR 600, due 15 Dec), recorded it, set a reminder 3 days before, and emailed it to the household with a calendar invite. Its audit trail verified: chain, seal, database anchor and ending. That run's trace stays in `private/` because it holds a real household's mail. Other providers (Yahoo, Zoho, Fastmail) have not been tried yet, so read the log of your first `hearth mail` there.
- On one network Gmail's sending server dropped the first connection; Hearth now tries a connection that times out once more (nothing has been sent at that point).
- Bank holidays are not counted when working out working days.
