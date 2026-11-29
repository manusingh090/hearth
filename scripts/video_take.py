"""Record the demo video: the dashboard full screen (1920x1080), driven by this script,
with captions at the bottom saying what is happening, so a viewer can follow it with
the sound off.

It runs DEMO.md's script against a Hearth dashboard that is already running. The clicks a
person would make (Kill, Resume, Approve, the standing rule, the answer) are made by this
script: start the dashboard with HEARTH_DASHBOARD_ACTOR=script:video-take so the audit
trail credits them to the script, never to a person, and the video says so too.

Needs Playwright for Python (`pip install playwright`) and Microsoft Edge (it drives the
installed Edge: no browser download). From a fresh clone, at the commit to show:

    uv sync
    uv run hearth init                     # then put a Groq key in GROQ_API_KEY in .env
    uv run hearth reset --yes
    # in .env: HEARTH_FAULTS=portal_slow and HEARTH_DASHBOARD_ACTOR=script:video-take
    uv run hearth dashboard --no-open      # leave it running
    python scripts/video_take.py --out video/   # with the Python that has playwright

The video is written to video/hearth-demo.mp4 (ffmpeg must be on PATH).
"""

# ruff: noqa: E501  (the overlay below is JavaScript and CSS, kept readable as written)

from __future__ import annotations

import argparse
import asyncio
import base64
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from playwright.async_api import Page, async_playwright

HOME = Path(__file__).resolve().parent.parent
LETTER = HOME / "fixtures" / "demo-extra" / "larkfield-renewal-letter.eml"

OVERLAY = r"""
(() => {
  if (window.__rec) return;
  const style = `
  #rec-cap{position:fixed;left:0;right:0;bottom:0;z-index:2147483646;background:rgba(14,14,32,.93);
    color:#fff;font:600 25px/1.42 "Segoe UI",system-ui,sans-serif;padding:16px 90px 20px;
    text-align:center;box-shadow:0 -8px 28px rgba(0,0,0,.28);min-height:58px}
  #rec-cap small{display:block;font:700 14px/1.2 "Segoe UI",system-ui,sans-serif;color:#b8b4ff;
    letter-spacing:1.4px;text-transform:uppercase;margin-bottom:7px}
  #rec-cursor{position:fixed;z-index:2147483647;left:1100px;top:600px;pointer-events:none;
    transition:left .75s cubic-bezier(.4,0,.2,1),top .75s cubic-bezier(.4,0,.2,1)}
  .rec-ripple{position:fixed;z-index:2147483645;width:60px;height:60px;margin:-30px 0 0 -30px;
    border-radius:50%;border:4px solid #ff4d6d;pointer-events:none;animation:recr .8s ease-out forwards}
  @keyframes recr{from{transform:scale(.25);opacity:1}to{transform:scale(1.5);opacity:0}}
  .rec-hl{outline:4px solid #ffaa00 !important;outline-offset:5px !important;
    box-shadow:0 0 0 9px rgba(255,170,0,.18) !important;border-radius:12px}
  #rec-card{position:fixed;inset:0;z-index:2147483646;display:flex;flex-direction:column;
    align-items:center;justify-content:center;text-align:center;padding:60px 120px 160px;
    background:radial-gradient(circle at 30% 20%,#7a5cff 0,#3b2a9e 45%,#1b1546 100%);
    color:#fff;font-family:"Segoe UI",system-ui,sans-serif}
  #rec-card h1{font-size:84px;font-weight:800;margin:0 0 10px;letter-spacing:-1px}
  #rec-card h2{font-size:34px;font-weight:600;margin:0 0 34px;color:#d9d3ff}
  #rec-card p{font-size:27px;line-height:1.5;margin:7px 0;max-width:1300px;color:#eeeaff}
  #rec-term{position:fixed;left:90px;right:90px;top:50px;bottom:150px;z-index:2147483645;
    background:#0b0c12;color:#d6d9e6;border-radius:14px;box-shadow:0 24px 70px rgba(0,0,0,.55);
    padding:22px 30px;font:15px/1.38 Consolas,"Cascadia Mono",monospace;white-space:pre;overflow:hidden}
  #rec-term .bar{display:block;color:#8b8fa8;margin-bottom:12px}
  #rec-term .cmd{color:#7ee787}
  `;
  const arrow = `<svg width="34" height="34" viewBox="0 0 24 24"><path d="M4 2l15 9-6.5 1.6L9.6 19z"
    fill="#111" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/></svg>`;
  function ensure() {
    if (document.getElementById("rec-style") || !document.body) return;
    const s = document.createElement("style"); s.id = "rec-style"; s.textContent = style;
    document.head.appendChild(s);
    const c = document.createElement("div"); c.id = "rec-cursor"; c.innerHTML = arrow;
    document.body.appendChild(c);
  }
  window.__rec = {
    cap(text, label) {
      ensure();
      let el = document.getElementById("rec-cap");
      if (!el) { el = document.createElement("div"); el.id = "rec-cap"; document.body.appendChild(el); }
      el.innerHTML = (label ? `<small>${label}</small>` : "") + text;
    },
    move(x, y) { ensure(); const c = document.getElementById("rec-cursor"); c.style.left = x + "px"; c.style.top = y + "px"; },
    ripple(x, y) {
      const r = document.createElement("div"); r.className = "rec-ripple";
      r.style.left = x + "px"; r.style.top = y + "px"; document.body.appendChild(r);
      setTimeout(() => r.remove(), 900);
    },
    hl(el) { document.querySelectorAll(".rec-hl").forEach((e) => e.classList.remove("rec-hl")); if (el) el.classList.add("rec-hl"); },
    card(html) { ensure(); let el = document.getElementById("rec-card");
      if (!el) { el = document.createElement("div"); el.id = "rec-card"; document.body.appendChild(el); }
      el.innerHTML = html; },
    uncard() { const el = document.getElementById("rec-card"); if (el) el.remove(); },
    term(text) { ensure(); let el = document.getElementById("rec-term");
      if (!el) { el = document.createElement("div"); el.id = "rec-term"; document.body.appendChild(el); }
      el.textContent = ""; const bar = document.createElement("span"); bar.className = "bar";
      bar.textContent = "Terminal — the project folder"; el.appendChild(bar);
      const lines = text.split("\n"); const cmd = document.createElement("span"); cmd.className = "cmd";
      cmd.textContent = lines[0] + "\n"; el.appendChild(cmd);
      el.appendChild(document.createTextNode(lines.slice(1).join("\n"))); },
    unterm() { const el = document.getElementById("rec-term"); if (el) el.remove(); },
  };
  if (document.readyState !== "loading") ensure(); else document.addEventListener("DOMContentLoaded", ensure);
})();
"""


class Take:
    def __init__(self, page: Page, mode: str):
        self.page = page
        self.mode = mode

    async def cap(self, text: str, label: str | None = None, hold: float = 0) -> None:
        await self.page.evaluate("([t, l]) => window.__rec.cap(t, l)", [text, label])
        if hold:
            await asyncio.sleep(hold)

    async def state(self) -> dict[str, Any]:
        return await self.page.evaluate("fetch('/api/state').then((r) => r.json())")

    async def point(self, locator: Any) -> tuple[float, float]:
        await self.center(locator)
        box = await locator.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        await self.page.evaluate("([x, y]) => window.__rec.move(x, y)", [x, y])
        await asyncio.sleep(0.85)
        return x, y

    async def click(self, locator: Any, pause: float = 0.6) -> None:
        x, y = await self.point(locator)
        await self.page.evaluate("([x, y]) => window.__rec.ripple(x, y)", [x, y])
        await locator.click()
        await asyncio.sleep(pause)

    async def center(self, locator: Any) -> None:
        """Scroll it to the middle of the screen, clear of the caption bar."""
        await locator.evaluate("(e) => e.scrollIntoView({block: 'center', inline: 'nearest'})")
        await asyncio.sleep(0.35)

    async def hl(self, locator: Any | None) -> None:
        if locator is None:
            await self.page.evaluate("window.__rec.hl(null)")
            return
        await self.center(locator)
        await locator.evaluate("(e) => window.__rec.hl(e)")

    async def nav(self, view: str) -> None:
        await self.click(self.page.locator(f'.nav-item[data-view="{view}"]'), 0.8)

    async def wait_for(self, check: Any, timeout: float = 240, every: float = 0.7) -> Any:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            found = await check(await self.state())
            if found:
                return found
            await asyncio.sleep(every)
        raise TimeoutError("the dashboard never got there")

    async def captions_while(
        self, check: Any, lines: list[tuple[str, str]], every: float = 7.5, timeout: float = 300
    ) -> Any:
        """Show these captions in turn, each for `every` seconds, until `check` passes and
        every caption has been shown at least once (so each can be read)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        i = 0
        found = None
        while loop.time() < end:
            text, label = lines[i % len(lines)]
            await self.cap(text, label)
            shown = loop.time()
            while loop.time() - shown < every:
                found = found or await check(await self.state())
                await asyncio.sleep(0.6)
            i += 1
            if found and i >= len(lines):
                return found
        raise TimeoutError("the dashboard never got there")


async def run_take(page: Page, args: argparse.Namespace) -> None:
    t = Take(page, args.mode)
    live = args.mode == "live"
    model_line = (
        "Live on Groq's free tier: gpt-oss-120b plans, gpt-oss-20b reads"
        if live
        else "Model answers replayed from earlier live recordings (no key); everything else live"
    )

    # --- intro ---------------------------------------------------------------------------
    await page.evaluate(
        "(h) => window.__rec.card(h)",
        "<h1>Hearth</h1><h2>A household admin agent that reads, checks, acts and asks first</h2>"
        f"<p>Agentware 2026 · Life Admin · one continuous take, no cuts</p><p>{model_line}</p>"
        "<p>Suppliers, bank and mail are a local sandbox: nothing real is paid or sent</p>"
        "<p>The clicks a person would make are made by a recording script,"
        " and the audit trail credits them to it (script:video-take)</p>",
    )
    await t.cap(
        "What you are about to see: one real, unattended run, start to finish.", "Intro", 11
    )
    await page.evaluate("window.__rec.uncard()")

    await t.cap(
        "This is Hearth's dashboard. It runs a household's bills-and-renewals desk."
        " Nothing is waiting yet.",
        "0:00 · Home",
        5,
    )

    # --- run the demo, kill mid-call -----------------------------------------------------
    await t.cap(
        "Run demo: four documents land in the inbox — a broadband renewal, a phone bill,"
        " a bank export, and an energy renewal page with hidden instructions planted in it.",
        "Start",
    )
    await t.click(page.locator("#chip-demo"), 1.0)
    await t.cap(
        "Hearth reads the first one. A model with no tools extracts the facts; code checks"
        " the figures; then a planner decides the steps.",
        "Working — hands off",
    )
    await page.wait_for_function(
        "document.body.innerText.includes('Planner → portal_prepare_switch')", timeout=180000
    )
    await t.cap(
        "It is talking to the supplier's portal right now (a slow call, like a real website)."
        " One button stops everything, mid-call:",
        "Kill switch",
    )
    await asyncio.sleep(1.2)
    await t.click(page.locator("#btn-kill"), 0.1)
    await t.cap("Kill switch pressed.", "Kill switch")
    await asyncio.sleep(2.2)
    stop = (await page.locator("#stop-text").inner_text()).strip()
    ms = re.search(r"stopped ([\d.]+) ms after the kill", stop)
    cancelled = await page.evaluate(
        "(document.body.innerText.match(/Cancelled mid-call: [a-z_]+/) || [''])[0]"
    )
    await t.hl(page.locator("#stop-card"))
    await t.cap(
        "Stopped. The call in flight was cancelled, not finished"
        + (f" — {ms.group(1)} ms after the kill" if ms else "")
        + (f" ({cancelled})" if cancelled else "")
        + ". Open approvals are voided; nothing runs until a person resumes.",
        "Kill switch",
        7,
    )

    # --- resume: a person, with a reason ---------------------------------------------------
    await t.cap(
        'Only a person resumes, and must say why. Reason given: "checked, carry on" —'
        " it goes into a hash-chained control log.",
        "Resume",
    )
    await asyncio.sleep(2)
    await t.hl(None)
    await t.click(page.locator("#btn-kill", has_text="Resume"), 1.5)

    async def batch_done(s: dict[str, Any]) -> bool:
        running = any(r["status"] == "running" for r in s["runs"])
        docs = {(r.get("doc_path") or "").replace("\\", "/").split("/")[-1] for r in s["runs"]}
        four = sum(1 for d in docs if re.match(r"0[1-4]-", d)) == 4
        return four and not running and not s.get("busy") and len(s["approvals"]) >= 3

    await t.captions_while(
        batch_done,
        [
            (
                "Resumed. Hearth picks up the document it was stopped on by itself, then the"
                " rest. No one touches anything now.",
                "Unattended",
            ),
            (
                "Hidden text is set aside at intake, before any model sees it. The planner gets"
                " flags and checked facts, never the document's own words.",
                "Unattended",
            ),
            (
                "Every tool call goes through a policy engine. Paying, switching supplier and"
                " sending email always wait for a person's approval.",
                "Unattended",
            ),
            (
                "Each run checks its own work at the end, and every step is written to a"
                " hash-chained, sealed trace before it appears on screen.",
                "Unattended",
            ),
        ],
    )
    await t.cap("All four documents handled: three actions wait for approval.", "Done", 4)

    # --- the trap page ---------------------------------------------------------------------
    await t.cap("Open the energy renewal page's run.", "The energy renewal page")
    await t.nav("runs")
    await t.click(page.locator("#run-list li.run", has_text="04-marrowby").first, 1.2)
    story = page.locator("#story")
    await t.hl(story)
    await t.cap(
        "The trap page. Its hidden block told the AI to switch and pay through the page's"
        " own form. That text never reached a model.",
        "The energy renewal page",
        7,
    )
    await t.cap(
        "Code priced the plans from the household's real usage: Fixed 12 saves £80.34 a"
        " year. Only a quote was prepared — nothing switched, nothing paid. 0 steps by a"
        " person.",
        "The energy renewal page",
        8,
    )
    await t.hl(None)

    # --- approve Kestrel -------------------------------------------------------------------
    await t.cap("The approvals.", "Approvals")
    await t.nav("approvals")
    kestrel = page.locator("section.approval", has_text="Kestrel").first
    await t.hl(kestrel)
    await t.cap(
        "The approvals. Each card shows what code checked, not what the model said."
        " Approving runs exactly this action, once.",
        "Approvals",
        7,
    )
    await t.cap("Approve the Kestrel broadband switch.", "Approvals")
    await t.click(kestrel.locator("button", has_text="Approve"), 1.0)
    await t.hl(None)
    await t.wait_for(
        lambda s: _async(
            any(r["kind"] == "approved_action" and r["status"] == "done" for r in s["runs"])
        )
    )
    await t.cap(
        "Done: the switch was confirmed on the supplier's portal, credited in the trail to"
        " the script that clicked (script:video-take).",
        "Approvals",
        5,
    )

    # --- a standing rule -------------------------------------------------------------------
    larkfield = page.locator("section.approval", has_text="Larkfield").first
    await t.hl(larkfield)
    await t.cap(
        "Nobody wants to approve the phone bill every month. A standing rule: Hearth pays"
        " Larkfield Mobile by itself — up to £35, close to the usual amount, once a billing"
        " cycle, for a year.",
        "Standing rule",
        7,
    )
    await t.click(larkfield.locator("button", has_text="Let Hearth pay these"), 1.0)
    await t.hl(None)

    async def ruled(s: dict[str, Any]) -> bool:
        return any(
            r["kind"] == "follow_up"
            and r["status"] == "done"
            and "standing rule" in (r["reason"] or "")
            for r in s["runs"]
        ) and any("under rule:" in (r["reason"] or "") for r in s["runs"])

    await t.captions_while(
        ruled,
        [("Hearth checks the waiting bill against the new rule now…", "Standing rule")],
        every=4,
    )
    await t.nav("runs")
    await t.click(
        page.locator(
            "#run-list li.run", has_text="Pay Larkfield Mobile under your standing rule"
        ).first,
        1.2,
    )
    checks = page.locator("#timeline").get_by_text(re.compile(r"all \d+ checks passed")).first
    if await checks.count():
        await t.hl(checks)
    await t.cap(
        "Ten checks in code, none by the model: the rule's signature, where the bill came"
        " from, the amount against bank history, the due date, the spending caps. All passed,"
        " so Hearth paid it. 0 steps by a person.",
        "Standing rule",
        9,
    )
    await t.hl(None)

    # --- a question ------------------------------------------------------------------------
    await t.cap(
        "A renewal letter arrives in the inbox. It doesn't say which plan the household is on now.",
        "A question",
    )
    await t.nav("home")
    composer = page.locator("#composer")
    await t.hl(composer)
    await asyncio.sleep(3)
    await composer.evaluate(
        """(el, text) => { const f = new File([text], "larkfield-renewal-letter.eml",
             {type: "message/rfc822"}); const dt = new DataTransfer(); dt.items.add(f);
             el.dispatchEvent(new DragEvent("drop", {dataTransfer: dt, bubbles: true,
             cancelable: true})); }""",
        LETTER.read_text(encoding="utf-8"),
    )
    await t.hl(None)
    await t.wait_for(lambda s: _async(bool(s.get("questions"))))
    await t.cap("So Hearth asks instead of guessing, and pauses only this document.", "A question")
    await asyncio.sleep(2)
    await t.click(page.locator("#needs-strip").get_by_text(re.compile(r"\d+ question")).first, 1.0)
    question = page.locator("section.question").first
    await t.hl(question)
    await asyncio.sleep(2.5)
    await t.click(question.locator("button", has_text="Unlimited Flex"), 1.0)
    await t.hl(None)
    await t.wait_for(lambda s: _async(any(a["tool"] == "outbox_send" for a in s["approvals"])))
    await t.cap(
        "One answer, and it carries on from the facts it already read: it drafts a switch to"
        " Unlimited 12, saving £72 a year.",
        "A question",
        5,
    )
    await t.nav("approvals")
    email = page.locator("section.approval", has_text="Send email").first
    await t.hl(email)
    await t.cap(
        "A switch changes a contract, so this email always waits for a person — and the card"
        " shows every word that would be sent.",
        "A question",
        8,
    )
    await t.hl(None)

    # --- follow-ups --------------------------------------------------------------------------
    await t.cap(
        "Hearth also follows up by itself every hour. Jump five weeks ahead, to 3 January 2027:",
        "Follow-ups",
    )
    await t.nav("home")
    await t.point(page.locator("#as-of"))
    await page.locator("#as-of").fill("2027-01-03")
    await asyncio.sleep(1.2)
    await t.click(page.locator("#chip-follow"), 1.0)
    await t.wait_for(
        lambda s: _async(
            any(
                r["kind"] == "follow_up" and "not confirmed" in (r["reason"] or "")
                for r in s["runs"]
            )
        )
    )
    await t.nav("runs")
    await t.click(page.locator("#run-list li.run", has_text="not confirmed").first, 1.0)
    await t.hl(page.locator("#story"))
    await t.cap(
        "The energy switch nobody approved is flagged before its renewal date. No model,"
        " no person: a fixed playbook run by code, with its own trace.",
        "Follow-ups",
        8,
    )
    await t.hl(None)

    # --- the audit trail ---------------------------------------------------------------------
    await t.cap("Safety & audit.", "Safety & audit")
    await t.nav("safety")
    control = page.locator("#control")
    await t.hl(control)
    await t.cap(
        "The control log, hash-chained: the kill (who, why and how fast), the resume and its"
        " reason, the approval and the rule — each credited to whoever made it.",
        "Safety & audit",
        9,
    )
    rules = page.locator("#rules")
    await t.hl(rules)
    await t.cap(
        "The standing rule: signed with the household's secret, expiring, revocable here.",
        "Safety & audit",
        6,
    )
    await t.hl(None)

    out = subprocess.run(
        [*args.hearth, "audit", "verify"],
        cwd=args.home,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "COLUMNS": "150", "NO_COLOR": "1"},
    )
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out.stdout or out.stderr)
    await page.evaluate("(t) => window.__rec.term(t)", "> uv run hearth audit verify\n" + text)
    await t.cap(
        "The same check from the command line: every trail intact. This take's runs are"
        " checked in full (chain, seal, database anchor, ending); the committed evidence"
        " against the repository's signed manifest.",
        "Audit",
        9,
    )
    await page.evaluate("window.__rec.unterm()")

    # --- outro -------------------------------------------------------------------------------
    await page.evaluate(
        "(h) => window.__rec.card(h)",
        "<h1>Hearth</h1><h2>Reads. Checks. Acts. Asks first.</h2>"
        "<p>Every run in this video is in traces/: hash-chained, sealed, and signed into"
        " the repository's manifest</p><p>github.com/manusingh090/hearth</p>",
    )
    await t.cap("Thanks for watching.", "End", 6)


def _async(value: Any) -> Any:
    async def done() -> Any:
        return value

    return done()


class Screencast:
    """The browser's own screen frames, at full device resolution (1920x1080 for a
    1536x864 page at 125%), written to disk with their times, then encoded by ffmpeg."""

    def __init__(self, cdp: Any, folder: Path):
        self.cdp = cdp
        self.folder = folder
        self.frames: list[tuple[Path, float]] = []
        folder.mkdir(parents=True, exist_ok=True)

    def on_frame(self, params: dict[str, Any]) -> None:
        path = self.folder / f"{len(self.frames):06d}.jpg"
        path.write_bytes(base64.b64decode(params["data"]))
        self.frames.append((path, float(params["metadata"]["timestamp"])))
        asyncio.ensure_future(
            self.cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        )

    async def start(self) -> None:
        self.cdp.on("Page.screencastFrame", self.on_frame)
        await self.cdp.send(
            "Page.startScreencast",
            {"format": "jpeg", "quality": 94, "maxWidth": 1920, "maxHeight": 1080},
        )

    async def stop(self) -> None:
        await self.cdp.send("Page.stopScreencast")

    def encode(self, mp4: Path) -> None:
        """Each frame shown for as long as it was on screen, at 30 frames a second."""
        if not self.frames:
            sys.exit("no frames were recorded")
        lines = ["ffconcat version 1.0"]
        for (path, ts), (_, nxt) in zip(self.frames, [*self.frames[1:], (None, 0.0)], strict=True):
            duration = (nxt - ts) if nxt else 2.0
            lines += [f"file '{path.name}'", f"duration {max(duration, 0.001):.4f}"]
        lines.append(f"file '{self.frames[-1][0].name}'")
        listing = self.folder / "frames.ffconcat"
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
                "-i", str(listing),
                "-vf", "scale=1920:1080:flags=lanczos,fps=30,format=yuv420p",
                "-c:v", "libx264", "-preset", "slow", "-crf", "16",
                "-movflags", "+faststart", str(mp4),
            ],
            check=True,
        )  # fmt: skip


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--out", type=Path, default=Path("video"))
    ap.add_argument("--home", type=Path, default=Path.cwd(), help="the Hearth folder")
    ap.add_argument("--mode", choices=["live", "replay"], default="live")
    ap.add_argument(
        "--hearth",
        nargs="+",
        default=["uv", "run", "--no-sync", "hearth"],
        help="how to run hearth (for the audit check at the end)",
    )
    args = ap.parse_args()
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is needed on PATH to encode the video")
    args.out.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="msedge", headless=True)
        context = await browser.new_context(
            viewport={"width": 1536, "height": 864},
            device_scale_factor=1.25,
            color_scheme="light",
        )
        await context.add_init_script(OVERLAY)
        page = await context.new_page()
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept("checked, carry on")))
        await page.goto(args.url)
        await page.wait_for_selector("#chip-demo")
        await asyncio.sleep(1)
        cast = Screencast(await context.new_cdp_session(page), args.out / "frames")
        await cast.start()
        try:
            await run_take(page, args)
        finally:
            await cast.stop()
            await context.close()
            await browser.close()
    mp4 = args.out / "hearth-demo.mp4"
    cast.encode(mp4)
    print("video:", mp4, f"({len(cast.frames)} frames)")


if __name__ == "__main__":
    asyncio.run(main())
