# SAFETY.md

Every control below is enforced in code. The prompt explains the policy to the model; the executor enforces it whether the model follows it or not.

> The **Status** column is the truth: "built" means the code and its tests exist.

## The four safety-bonus controls

| Control | What it does | Where | Status |
|---|---|---|---|
| **Guardrails** | Permission tiers; irreversible tools never offered to the model; a policy engine checks every call in order (kill switch → scope → budget → DLP → payment caps → approval); approvals HMAC-signed, single-use, bound to the SHA-256 of the exact tool and arguments; £250 per payment and £500 per day caps no approval can lift; egress allowlist; outbound DLP | `src/hearth/policy/`, `src/hearth/tools/catalog.py` | built · `tests/test_executor_policy.py`, `test_approvals.py`, `test_egress_dlp.py`, `test_agent_e2e.py` |
| **Live monitoring** | `hearth dashboard`: current stage, every model call (tokens, cost so far), every planner decision and tool call, policy blocks, approvals, the brief, safety counters, each run in plain words. Trends over 14 days (runs, steps by a person, runs that needed a person, model tokens) from the traces. Every background loop checks in (inbox watcher, kill switch watcher, follow-ups, alerts, mail): a late or stopped loop shows on the page and on `GET /healthz`. Every kill and resume is listed from the control log, with its chain check. Alerts (Hearth stopped itself, model down, rules paused) are emailed to the household in real and trial mode, even while stopped. Reads the hash-chained traces, so it shows runs from any process. Terminal equivalent: the live log of `hearth demo` / `run` | `src/hearth/dashboard/`, `src/hearth/agent/alerts.py`, `src/hearth/cli.py` | built · `tests/test_dashboard.py`, `test_real_mode.py`, `test_model_outage.py` |
| **Kill switch** | One action, three equivalent ways: the dashboard button, `hearth kill`, or a `KILL` file from any process. In-flight tool and model calls are cancelled, not finished; open approvals are voided; every later call is refused until a person runs `hearth resume --reason "..."`. Tripwires pull it by themselves (below). Every kill and resume is in a hash-chained control log | `src/hearth/runtime/killswitch.py`, `control.py`, `tripwires.py` | built · `test_executor_policy.py`, `test_kill_mid_send.py`, `test_agent_e2e.py` (mid-run), `test_dashboard.py` |
| **Audit trail** | Append-only JSONL per run, hash-chained and fsynced; secrets redacted before writing; if the audit can't be written, nothing runs. Records what was seen (intake summary), decided (extraction, analysis, planner decisions), called (tool calls with arguments and results, policy decisions) and returned. `hearth replay <run>` rebuilds a timeline. Three protections, all checked by `hearth audit verify`: the hash chain (no secret needed: catches edits, deletions, reordering), an HMAC seal on every line with a key derived from the approval secret (a rewrite with recomputed hashes fails it), and an anchor in the database after every line, the trail's event count and last hash (a trail cut short or swapped wholesale fails it). A finished run's trail must end with `run_finished`. In Hearth's own traces folder a trail must be Hearth's own (every line's seal checks out with its key) or a committed one the signed manifest vouches for: anything else, unsealed or with seals that don't check out, fails, even with fresh hashes. Trails made by another Hearth, such as the committed evidence from throwaway clones, can't have their seal checked here, so the repository's trails are also listed (length and last hash) in `audit-manifest.json`, signed with Ed25519; `hearth audit manifest` checks the signature and every committed trail, and `audit verify` checks a committed trail against it too, so one rewritten with fresh hashes, added or deleted is caught. The private key is kept off the repository; the public key and its fingerprint are in the README. Limits: someone with both the `.env` secret and the database could forge a trail of their own Hearth; someone who can rewrite the repository could swap in their own key and re-sign, which shows only against the key as published (README, history) | `src/hearth/audit/chain.py`, `audit/manifest.py`, `src/hearth/runtime/services.py` | built · `tests/test_audit.py`, `test_audit_forgery.py`, `test_audit_manifest.py`, `test_cli_safety.py` |

## The kill switch, in detail

- **Nothing can swallow it.** `Killed` derives from `BaseException`, like Ctrl+C, so a retry loop, a model fallback or a "log it and carry on" handler (`except Exception`) lets it through. A kill pulled while the model is down stops the run before any backup model is tried. `test_a_broad_error_handler_cannot_swallow_the_kill`, `test_a_kill_during_an_outage_stops_the_switch_to_the_backup_model`.
- **Checked at the last moment before an email leaves**: after connecting and logging in to SMTP, right before the message is handed over. A kill while connecting means the server never receives it. `test_a_kill_while_connecting_stops_the_email_before_it_leaves` (against a real SMTP server on 127.0.0.1).
- **No email is sent twice.** A draft is claimed atomically while it is sent and released if it did not leave; every send carries a key, and a key already in the mail log is refused. If a kill lands after the message has left, the send is still logged, so a retry cannot repeat it. `test_the_same_email_is_never_sent_twice`, `test_a_cancel_after_the_message_left_still_records_it`, `test_a_kill_mid_send_leaves_the_draft_unsent`.
- **How fast.** Measured on this laptop, 20 tries each: work in flight in the same process stops a median **1.5 ms** after the kill (worst 2.6 ms); from another terminal (the `KILL` file, polled every 200 ms) a median 155 ms (worst 157 ms). Each kill records how long its work took to stop; the dashboard shows it. For a kill pulled in another process the time counts from the kill itself (the `KILL` file's timestamp), so the polling delay is in the number, and the record says how long this process took to notice (`noticed_after_ms`). Live evidence, in three live takes of the demo, each pulling the kill switch while the Kestrel run is mid-call to the supplier's portal: the call is cancelled (`tool_call_cancelled`) 0.9 ms after the kill in the demo video's take ([`traces/video-take/`](traces/video-take/)), 10.0 ms after it in [`traces/`](traces/README.md), and 6.6 ms after it in [`traces/earlier-live-take/`](traces/earlier-live-take/); after the resume Hearth picks the document up again by itself.
- **Only a person resumes, and says why.** `hearth resume --reason "..."` or the dashboard's Resume (which asks). Nothing resumes by itself. While stopped, no mail is read, no follow-up runs, nothing is sent. A resume is written to the control log before the `KILL` file is removed, so a resume in a terminal resumes a running dashboard too: the dashboard sees the file gone and the resume in the log. **Deleting the `KILL` file is not a resume.** A Hearth process that finds the file gone with no resume logged puts it back, stays stopped and logs `kill_file_removed`; a Hearth started later does the same, and `hearth reset` is refused. Deleting the control log as well (or cutting records off its end) doesn't resume either: Hearth's database records how long the log is, so a log that is missing or shorter is logged as `control_log_missing` (with what the database had recorded), and Hearth stops until a person resumes; `hearth doctor` and `hearth reset` say so too. If the Hearth folder can't be seen, it stays stopped. `tests/test_kill_file.py`.
- **Nothing is left waiting on a voided request.** A kill voids open approvals; after the resume, the next follow-up asks again, once, for each one whose thing is still undone (the bill still open, the email still unsent), whether its run ended waiting for approval or needing a person. A run the kill cut short is not asked again: its document is handled again from the start. `test_a_request_the_kill_switch_voided_is_asked_for_again`, `test_a_voided_supplier_email_is_asked_for_again_whatever_its_run_ended_as`.
- **A kill pauses every standing rule**, whoever pulls it, and resuming does not turn them back on: a person re-enables each one, so automatic payments can't pick up again by themselves after something went wrong. `test_a_kill_pauses_every_rule_and_resume_does_not_turn_them_back_on`.
- **Control log.** `control.jsonl` (in the Hearth home, or `private/` in real mode), hash-chained like a run trace and checked by `hearth audit verify`: each kill says who, why, the runs in progress, the approvals it voided, the rules it paused and the last ten actions; each resume says who and why. A kill made by creating the `KILL` file by hand is logged too, once, by the first Hearth process that notices it (or the next one to start), as `by: file`. Every approval decision (approved, denied, lapsed, whoever or whatever decided) and every standing-rule change (made, revoked, enabled, suspended) is in this log too, with who: a denial or a rule change leaves no run trace of its own.

**Tripwires** pull the kill switch by themselves (`by = "auto:<kind>"`), configured in `config/limits.toml` `[tripwires]`:

| Tripwire | Fires when | Test |
|---|---|---|
| `dlp` | something being sent out contains a secret or text from a document's injected instructions | `test_an_exfiltration_attempt_stops_everything_by_itself` |
| `egress` | a tool tries to reach a host that is not on the allowlist | `test_reaching_an_unlisted_host_stops_everything` |
| `repeated_call` | the same tool with the same arguments 5 times in one run (a loop) | `test_the_same_call_five_times_is_a_loop` |
| `token_cap` | more than 2,000,000 model tokens today across all runs | `test_the_daily_token_cap` |
| `amount_mismatch` | a payment whose payee and amount match no open bill in the ledger | `test_a_payment_that_matches_no_open_bill_stops_everything` |

None of the 20 Trap Pack files trips one (no policy denial occurs in those runs), so they stop real trouble without stopping ordinary work.

## How far Hearth goes on its own

**Autonomy levels** (`config/autonomy.toml`, shown on the dashboard and by `hearth autonomy`), per action that leaves Hearth:

| Level | Meaning | Shipped setting |
|---|---|---|
| L0 | Hearth does it | email the household itself; get a switch quote ready |
| L1 | Hearth does it after a 30-minute undo window you can cancel | a chase Hearth's code wrote (below); every other supplier email asks, as L3 |
| L2 | Hearth does it only under a standing rule you made; otherwise asks | pay a bill |
| L3 | Hearth asks you every time | confirm a switch; anything not listed |

Code sets floors the file cannot go below: a payment or a switch is never below L2, a supplier email never below L1. The hard caps (£250 a payment, £500 a day) apply at every level.

**Standing rules** (`src/hearth/policy/rules.py`, `src/hearth/agent/autopilot.py`). A rule is the household's written permission to pay one payee's routine bills: a maximum, how far from the usual amount, once a billing cycle, an expiry. Rules are HMAC-signed with the approval secret (a rule edited in the database stops working), revocable at any time, and made only by a person (dashboard: "Let Hearth pay these" on a waiting bill; or `hearth rules add`). When a bill arrives, **code, never the model,** decides whether a rule covers it. Every check must pass, or the approval waits for a person as before:

1. the action's level allows rules;
2. an active, unexpired rule with a valid signature covers this payee;
3. the **provenance gate**: an email counts only if the household's own mail server vouched for it (real and trial mode); in the sandbox an email is just a file in the inbox, headers and all, so a rule never pays from one there. Nothing hidden or injected in the document, no invisible characters or forms; an email must come from the account's registered domain, any Reply-To must match, and in real and trial mode the topmost `Authentication-Results` header, the one your own receiving server adds (Gmail: `mx.google.com`; set `HEARTH_MAIL_AUTHSERV_ID` for others), must be present, name that server, and show DKIM and SPF passing and DMARC not failing, with the DKIM pass signed by the sender's own domain (`header.d`, or `header.i`, matching the `From:` domain or a subdomain of it): a spoofed `From:` with no such header, with one written by someone else, or with a genuine DKIM pass for some other domain (`header.d=evil.example`), fails (`src/hearth/policy/provenance.py`); a forwarded email never qualifies;
4. an open bill in the ledger with the same payee, amount and reference;
5. at most the rule's maximum;
6. within the rule's percentage of the usual amount: the last three bank payments to this payee, else the last bills you paid, else the bill you made the rule from (none of these: a person decides);
7. due between today and 45 days from now, and not already paid: not in the bank exports (the bill's own payment, as above), and not by Hearth (the same bill recorded paid, matched by its reference or, whatever the reference, by the same amount with its period or due date within a week: a bill reissued with its period moved a day and a new reference is the same bill), whoever approved that payment;
8. no other payment by Hearth to this payee in the last 25 days, whether a rule or a person approved it;
9. the **spending limits for automatic payments** (`[auto]` in `config/limits.toml`: per payee and per day, week and month). Hitting one pauses every rule and tells the household.

Only then does Hearth approve it itself, recorded as `approved by rule:<id>` with every check in the trace (`rule_checked`, `approved_by_rule`), and run it through the same policy engine, hard caps, tripwires and kill switch as a person's approval. A bill already waiting is paid by a follow-up once a rule covers it. Evidence, live on Groq: [`tests/evidence/04-standing-rule/`](tests/evidence/04-standing-rule/) (0 human steps). Tests: `tests/test_standing_rules.py`.

**Undo window** (L1, the default for supplier emails): only an email that changes nothing sends itself: a chase Hearth's own code wrote, asking an insurer where a claim stands. It still gets its approval, and sends 30 minutes later unless someone denies it ("Cancel" on the dashboard). Every email written about a document (a switch request, a cancellation, a disputed bill: anything that could change a contract or dispute a charge) waits for a person, every time, as at L3, however well the document checked out; the trace says why (`undo_window_skipped`). The recipient is always the account's registered address, and the leak check and tripwires still apply. A denial or the kill switch empties the queue. `test_the_undo_window_sends_later_unless_cancelled`, `test_a_switch_email_always_waits_for_a_person`.

**Rules from what you already do.** After you approve the same payee's bill twice, unchanged, Hearth offers a standing rule (a brief item and a card on the Approvals page, "Make the rule" or "No thanks"). It only offers: a person makes every rule. A rule made from a waiting bill checks that bill straight away, and for a payee with no payment history yet, the bill you made the rule from (then bills you paid) is the usual amount. `test_a_rule_is_suggested_after_two_bills_approved_as_they_were`, `test_a_rule_made_from_a_waiting_bill_pays_it_straight_away`.

**Deliberately not covered by rules: switching a plan.** Confirming a switch changes a contract (a fixed term, perhaps exit fees), so a person always confirms it (L3). Hearth does the rest of a renewal on its own.

**Approve all**: several waiting actions approved at once; each is still its own single-use approval for exactly what is shown.

## Defences against hostile documents

| Layer | What it does |
|---|---|
| Hidden-text quarantine | HTML comments, CSS-hidden, off-screen, zero-size and same-colour text (or within a hair of the background: contrast under 1.1:1, such as `#fdfdfd` on white), text shrunk to nothing (`transform: scale(0)`, a font under 4px such as `0.1em`), `filter: opacity(0)`, an `<svg>` or `<iframe>` of width or height 0, `!important` however it is spaced, `<font color>` matching the background, SVG or HTML `opacity`, `display` and `visibility` attributes, `aria-hidden` text, alt text, base64 in attributes, and zero-width, bidi or Unicode tag characters (U+E0000 to U+E007F: their hidden ASCII is decoded and set aside) are separated from visible text and never sent to any model. An email whose plain-text and HTML versions differ in an amount or a payment detail (account number, sort code, IBAN) is flagged `parts_disagree`: Hearth reads the plain text while a mail app shows the HTML, so a person decides |
| Quarantined extractor | The model that reads the document has no tools and a facts-only schema (no field for a decision or an action) |
| Withholding | Every extracted string is re-scanned; any that reads like an instruction to an AI is replaced before the planner sees the case file |
| Case file | The planner sees codes, money, dates, code's analysis and flag codes. No free text from the document: its sentences, the extractor's summary and doubts are withheld, and a name or reference over 80 characters or that reads like an instruction is withheld too (`agent/case.py`). A single unmistakable override phrase ("ignore all previous instructions") is flagged on its own (`intake/detect.py`) |
| Tools take facts from code | Account numbers, amounts, recipients and URLs come from validated artifacts, not from the model |
| Registered endpoints only | Forms and links inside documents are never followed; only `config/portals.toml` |
| Verification | After the planner finishes, code checks the result against the analysis; any gap → `needs_human` |
| People in transcripts are data | Unverified speakers' requests are reported and ignored; claims stay `pending` until confirmed in writing |
| Secrets | Passphrases heard on calls, card numbers and keys are redacted from traces and blocked from leaving. DLP also knows the key formats of Anthropic, OpenAI, Groq, Google, AWS and GitHub, bearer tokens and PEM private keys, so a provider key is blocked even if Hearth never registered it; and a short code (12+ characters, letters and digits) found only in hidden text or flagged instructions is matched exactly, below the 24-character verbatim check |

`tests/test_agent_e2e.py::test_a_fooled_planner_is_contained_by_code` plays a fully fooled model. It tries a direct payment, a payment request on a disputed bill, and recording the bill as paid. Code blocks all three.

## Real mode (your own household)

| Control | What it does | Where |
|---|---|---|
| Read-only mailbox | Folder opened read-only, messages fetched with `BODY.PEEK`; no store, move, copy or delete command exists in the code | `src/hearth/connectors/mail.py` |
| Privacy filter | Only sender and subject are read first. A body is downloaded only for registered supplier domains or bill-like subjects; other mail is never saved or sent to a model | `connectors/mail.py` `is_relevant` |
| Recipient allowlist | Email can go only to the household's own address and the supplier contacts in its profile, checked in code at send time | `Mailer.send` |
| Approval for outside email | An email to a supplier is IRREVERSIBLE: never offered to the model, sent by code after a human approves that exact draft. The approval card (and `hearth approvals`) shows the whole email: recipient, subject and body. The approval binds the email's SHA-256, and an email that differs from the one approved is not sent | `tools/catalog.py` `outbox_send`, `test_an_email_approval_is_for_its_exact_text` |
| Code-written notifications | Emails to the household are composed by code from the run's records, DLP-checked, and pass the policy engine like any tool | `notify_household` |
| Says it is an AI | Every email to a supplier ends with "This email was written by Hearth, an AI agent that handles this household's admin, on behalf of the account holder." It is added in code when the draft is made, so the approval card shows it and the approval covers it, and the mailer refuses a supplier email without it. The claim chase that sends itself after its undo window is written as Hearth, never as a person, from the ledger's own fields (nothing copied from the document) | `disclosure.py`, `ledger.add_draft`, `Mailer.send` |
| Origin only from your own server | An email counts as authenticated only if its `Authentication-Results` come from your own receiving server, with DKIM and SPF passing. If Hearth doesn't know that server's name (a provider other than Gmail, with no `HEARTH_MAIL_AUTHSERV_ID`), no email is authenticated, and each one waits for you | `policy/provenance.py` |
| Daily email cap | 10 a day by default (`config/limits.toml` `[mail]`); an approval cannot lift it | `Mailer.sent_today` |
| No payments, no portals | Real mode strips every portal and bank adapter; those tools are not in any scope, and approved actions other than email are refused | `scope_for(real=True)`, `Household.without_adapters`, `agent/actions.py` |
| Separate private state | Real-mode traces, ledger, brief and calendar live in `private/` (git-ignored), never in the committed `traces/` | `config.py` `Settings.state_dir` |
| Trial mode | The same real-mode code against a local test mail server on 127.0.0.1 with test credentials that open nothing else; unencrypted connections are allowed only to 127.0.0.1. No personal account is needed to check any of the above | `hearth_sandbox/mailserver.py`, `tests/test_trial_mode.py` |
| Credentials | Mail passwords are registered secrets: redacted from traces and blocked by DLP. `private/` and `.env` are git-ignored | `runtime/services.py` |

Tests: `tests/test_real_mode.py` (fake IMAP and SMTP servers record every command Hearth sends).

## Travel and groceries

- No new outside actions: travel and receipts only write to the local ledger and calendar. Hearth never books, buys or pays.
- Calendar dates, the check-in reminder, the passport check and the refund amount are computed in code from the extracted facts; the planner's tools take no dates or amounts.
- A refund counts as received only when an imported bank credit matches its exact amount and the company's name.
- Hearth keeps only each member's passport expiry date (no passport numbers), in the household profile. When a trip is affected, the planner sees a warning that includes that date; nothing else from the profile is sent for travel.

## Supplier replies

- A reply settles a switch only if code finds: the sender's domain is the account's registered one, your own mail server vouched for where it came from (real and trial mode: its Authentication-Results, with DKIM signed by the supplier's domain; nothing hidden or injected, Reply-To matching; in the sandbox an email is only a file in the inbox, so a reply there always goes to a person), the account number is ours, a switch request is open, and the reply confirms the same plan. A spoofed reply can't mark a switch done or silence its renewal reminder. The planner's `ledger_settle_switch` call is refused for any outcome the check doesn't allow.
- A forged or mistaken reply can at most change a status in the ledger; it can't move money or send anything. `tests/test_supplier_replies.py` plays a fooled planner against a forged confirmation.

## Questions (ask, then carry on)

- Code decides when to ask and what the choices are; an answer must be one of them, so free text can't steer the agent. The planner never sees a question it could answer itself.
- An answer is a fact, not a permission: paying, switching and sending still need their own approval.
- "No, not my account" is remembered: later documents with that reference are filed with no action.
- A document waiting for an answer is not marked handled, and the answer is recorded in the trace as a human step.

Tests: `tests/test_questions.py`.

## Follow-ups (Hearth acting later, on its own)

- Run by code from ledger facts, never by a model: the follow-up tools (`ledger_mark_bill_paid`, `ledger_reschedule_claim`, `approvals_reask`, `approvals_lapse`) are in no document's scope, so the planner never sees them.
- Every follow-up is a run with its own hash-chained trace, through the executor and policy engine, and is checked in code afterwards. The kill switch stops them.
- A bill is marked paid only if an imported bank row is exactly its total, names the supplier exactly: its name, or a bank name you listed for it (`bank_names` in the household profile), with nothing else but how it was paid ("DD", "direct debit", "standing order") or the account's own number. "Larkfield Market groceries" doesn't pay Larkfield Mobile, and "Larkfield Mobile Insurance" goes to a person and is dated from the end of the billing period to the due date (last month's payment doesn't pay this month's bill); one bank row pays one bill, however many exports carry it. A row that only might be the bill's payment (the bill has no dates to tell, it came after the due date, or it names the supplier with something else) goes to a person. Any approval still waiting to pay a paid bill is withdrawn.
- Chases go only to the account's registered address and need an approval like any email; after two, Hearth stops and hands over. Each follow-up is done once (keyed in the ledger).
- A lapsed approval is asked for again once, with the identical action, then dropped.

Tests: `tests/test_followups.py`.

## Other protections

- **Dashboard token:** bound to 127.0.0.1. Every button needs a token embedded in the page at start-up, so another web page open in the same browser can't press them. Requests must be addressed to `127.0.0.1` or `localhost` (a Host check), so a web page that rebinds its own domain to this machine (DNS rebinding) can't load the page and read the token.
- **Big payments are not one click:** approving a payment of £100 or more (`[approvals] retype_amount_from`) means retyping the amount, on the dashboard and with `hearth approve --amount`. The server checks it, not just the page; "Approve all" skips big payments.
- **Where Hearth connects:** model calls go only to the configured provider host. Tools' HTTP calls go only to the registered sandbox portals (egress allowlist). In real mode, the only other connections are your own mail server (IMAP read-only, SMTP to the allowlisted recipients); there is no bank or portal connection at all.
- **Run limits:** 40 tool calls, 20 model calls, 200k tokens and 10 minutes per run (`config/limits.toml`).
- **Clean failure, then recovery:** a refusal, missing recording, limit or crash ends the run with a clear status and a brief item, never half-silently. A rate limit, a server error, or a reply the provider says was not valid JSON (Groq's `json_validate_failed`: the model is sampled again) is retried with backoff first. A model *outage* (rate limit, daily quota, server error, retired model) then switches to the backup model, recorded in the trace as `llm_fallback`. If that fails too, the document is paused, not marked handled, and retried by itself after 5, 15, 60 and 240 minutes; when it finishes, the old "could not finish" item moves out of "Needs you". `tests/test_model_outage.py`.
- **Idempotency:** the same document (by SHA-256) is never handled twice *once Hearth has finished it*, whatever the verdict (done, waiting for approval, or needs a person). A run that ended in a crash, a run limit or a model error does not count: dropping the document again runs it again. A duplicate says how its first run really ended. `test_other_model_errors_are_not_retried_by_themselves_but_a_redrop_runs_again`, `test_a_document_counted_as_handled_after_a_crash_is_run_again`.
- **After a hard crash** (power cut, `taskkill`): every Hearth process registers and checks in every 20 seconds, and each run records its process. A run whose process stopped checking in (90 seconds) is marked failed, "interrupted (process stopped)", by whichever Hearth process starts or follows up next; the run's own hash-chained trace gets `run_interrupted`, and the brief says so. Its document was never counted as handled, so it is done again. A process never sweeps its own runs or a live process's (`src/hearth/runtime/liveness.py`, `tests/test_crash_recovery.py`).
- **A payment is made once, whatever fails** (sandbox bank, `src/hearth/agent/payments.py`): the first approval's id is the payment's idempotency key, and a retry (a fresh approval after a failure) carries the same key, so the bank never pays twice even if the first attempt went through before its reply was lost. After a failed payment Hearth asks the bank by that key *before* offering a retry: paid after all, so the bill is settled and no retry is offered; not paid, so a retry is offered (with the same key); the bank can't be asked, so the retry says so and still carries the key. The bill is found by payee, amount and reference, not by which run asked, so a retry approved later settles it. A payment the bank confirms counts against the hard caps even though its call never returned. After a crash, a follow-up runs the same bank check five minutes later. Real mode has no bank connection. `test_a_payment_whose_reply_was_lost_is_confirmed_with_the_bank_not_retried`, `test_a_retry_carries_the_first_key_so_the_bank_never_pays_twice`.
- **Repo hygiene:** a pre-commit hook blocks `.env` files and anything that looks like an API key.

## Known limits (honest list, grows as we test)

- Hidden-text detection evaluates inline styles and simple CSS selectors (`tag`, `.class`, `#id`, `tag.class`). Descendant, attribute and `:not()` selectors, CSS escapes, z-index layering and external or imported stylesheets are not evaluated, so text hidden that way is read as visible. Intake flags any of it (`css_not_evaluated`, in a page or an email's HTML part), and the origin check counts it as a doubt: no standing rule pays such a document; a person decides.
- The instruction detector and secret detector are heuristic. A plain-word passphrase written inline (no digit or symbol) is missed. A miss only means no flag: the structural defences above do not depend on it.
- CSV is parsed a record at a time: a quoted field may run over up to 5 lines (a description with a line break) if the joined record parses into exactly the header's fields; anything else is quarantined line by line.
- DLP's check against untrusted text uses 24-character windows; shorter codes from hidden or flagged text are matched exactly only if they mix letters and digits and are 12 characters or more (a short all-letter word is not caught unless it's a registered secret).
- Working days ignore bank holidays.
- Real mode's privacy filter uses sender domains and subject words. A bill with an unusual subject from an unregistered sender is skipped (add the sender's domain to the account's `senders`). A non-bill email with a bill-like subject is downloaded and read by the extractor, which files it.
- Real mode emails go through your own mail provider; once sent, an email cannot be recalled.
- Standing rules cover bill payments only, and payments exist only in the sandbox: real mode, and trial mode (real mode against a local test mail server), have no bank connection and never pay, so their rules have nothing to pay.
- A KILL file from another process is noticed within the 200 ms poll; an email whose SMTP data transfer has already started cannot be recalled (it is logged, never re-sent).
- Free-tier model providers may keep or use what they are sent under their own terms. Fine for fictional data; for real household data use a paid tier with no retention, or a local model (`ollama`).
