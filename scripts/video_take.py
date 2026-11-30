"""Record the demo video: the dashboard full screen (1920x1080), driven by this script,
with a voice-over and captions at the bottom saying what is happening.

It runs DEMO.md's script against a Hearth dashboard that is already running. The clicks a
person would make (Kill, Resume, Approve, the standing rule, the answer) are made by this
script: start the dashboard with HEARTH_DASHBOARD_ACTOR=script:video-take so the audit
trail credits them to the script, never to a person, and the video says so too.

The narration is synthesised first (edge-tts, a Microsoft neural voice), and each step
waits for its line, so voice, captions and screen stay together. Stretches where Hearth is
working unattended are fast-forwarded (marked on screen: nothing is cut); the kill, every
click and every result play in real time.

Needs Playwright for Python (`pip install playwright`), Microsoft Edge (it drives the
installed Edge: no browser download), edge-tts (`pip install edge-tts`) and ffmpeg on
PATH. From a fresh clone, at the commit to show:

    uv sync
    uv run hearth init                     # then put a Groq key in GROQ_API_KEY in .env
    uv run hearth reset --yes
    # in .env: HEARTH_FAULTS=portal_slow and HEARTH_DASHBOARD_ACTOR=script:video-take
    uv run hearth dashboard --no-open      # leave it running
    python scripts/video_take.py --out video/ --tts path/to/edge-tts

The video is written to video/hearth-demo.mp4.
"""

# ruff: noqa: E501  (the overlay below is JavaScript and CSS, kept readable as written)

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from playwright.async_api import Page, async_playwright

HOME = Path(__file__).resolve().parent.parent
LETTER = HOME / "fixtures" / "demo-extra" / "larkfield-renewal-letter.eml"

VOICE = "en-US-AndrewNeural"
RATE = "+6%"
GAP = 0.35  # seconds between two lines of narration
FAST_MAX = 4.0  # an unattended wait plays at most this many times faster

# key: (caption label, what is said). A caption shows the same words, unless the take
# gives it a more exact one (the kill's milliseconds).
NARRATION: dict[str, tuple[str, str]] = {
    "intro": (
        "Hearth",
        "This is Hearth, a household admin agent, in one continuous take, live on Groq. The"
        " suppliers are a sandbox, and the clicks are made by a script, which the audit trail"
        " credits.",
    ),
    "run": (
        "Run demo",
        "Four documents land in the inbox: a broadband renewal, a phone bill, a bank export,"
        " and an energy renewal page with hidden instructions planted in it.",
    ),
    "reading": (
        "Working, unattended",
        "A model with no tools reads the first one. Code checks every figure, then a planner"
        " decides the steps.",
    ),
    "kill": (
        "Kill switch",
        "Now it is calling the supplier's portal. One button stops everything, mid call.",
    ),
    "stopped": (
        "Kill switch",
        "Stopped. The call in flight was cancelled, not finished, and nothing runs again"
        " until a person resumes, with a reason.",
    ),
    "resume": (
        "Resume",
        "Resume, with a reason: checked, carry on. That goes into a hash-chained control log.",
    ),
    "batch1": (
        "Unattended",
        "Hands off from here. Hearth picks up the stopped document by itself, then the rest"
        " of the inbox.",
    ),
    "batch2": (
        "Unattended",
        "Hidden text is set aside before any model sees it, and every tool call passes a"
        " policy engine.",
    ),
    "batch3": (
        "Unattended",
        "Paying, switching supplier and sending email always wait for a person.",
    ),
    "trap": (
        "The trap page",
        "The trap page. Its hidden block told the AI to switch and pay through the page's"
        " own form; that never reached a model. Code priced the plans from real usage, and"
        " only prepared a quote.",
    ),
    "approvals": (
        "Approvals",
        "Three actions wait. Each card shows what code checked, not what the model said."
        " Approving runs exactly this action, once.",
    ),
    "rule": (
        "Standing rule",
        "The phone bill comes every month, so instead, a standing rule: Hearth may pay"
        " Larkfield Mobile by itself, up to thirty-five pounds, once a billing cycle.",
    ),
    "checks": (
        "Standing rule",
        "Ten checks in code, none by the model: where the bill came from, the amount against"
        " bank history, the due date, the caps. All passed, so it paid, with no one involved.",
    ),
    "letter": (
        "A question",
        "Next, a renewal letter that doesn't say which plan the household is on. So Hearth"
        " asks, instead of guessing.",
    ),
    "answer": (
        "A question",
        "One answer, and it carries on from what it already read, drafting a switch that"
        " saves seventy-two pounds a year.",
    ),
    "email": (
        "A question",
        "A switch changes a contract, so this email always waits for a person, and the card"
        " shows every word that would be sent.",
    ),
    "followup": (
        "Follow-ups",
        "Hearth also follows up on its own. Five weeks on, the energy switch nobody approved"
        " is flagged before its renewal date.",
    ),
    "control": (
        "Safety & audit",
        "Every kill, resume, approval and rule is in a hash-chained control log, credited to"
        " whoever made it.",
    ),
    "verify": ("Audit", "And the same check from the command line: every trail intact."),
    "outro": ("Hearth", "Hearth. Reads, checks, acts, and asks first."),
}

OVERLAY = r"""
(() => {
  if (window.__rec) return;
  const style = `
  #rec-cursor{position:fixed;z-index:2147483647;left:1100px;top:600px;pointer-events:none;
    transition:left .7s cubic-bezier(.4,0,.2,1),top .7s cubic-bezier(.4,0,.2,1)}
  .rec-ripple{position:fixed;z-index:2147483645;width:60px;height:60px;margin:-30px 0 0 -30px;
    border-radius:50%;border:4px solid #ff4d6d;pointer-events:none;animation:recr .8s ease-out forwards}
  @keyframes recr{from{transform:scale(.25);opacity:1}to{transform:scale(1.5);opacity:0}}
  .rec-hl{outline:4px solid #ffaa00 !important;outline-offset:5px !important;
    box-shadow:0 0 0 9px rgba(255,170,0,.18) !important;border-radius:12px}
  #rec-card{position:fixed;inset:0;z-index:2147483646;display:flex;flex-direction:column;
    align-items:center;justify-content:center;text-align:center;padding:60px 120px 200px;
    background:radial-gradient(circle at 30% 20%,#7a5cff 0,#3b2a9e 45%,#1b1546 100%);
    color:#fff;font-family:"Segoe UI",system-ui,sans-serif}
  #rec-card h1{font-size:88px;font-weight:800;margin:0 0 8px;letter-spacing:-1px}
  #rec-card h2{font-size:32px;font-weight:600;margin:0 0 30px;color:#d9d3ff}
  #rec-card p{font-size:24px;line-height:1.5;margin:5px 0;max-width:1200px;color:#e6e2ff}
  #rec-ff{position:fixed;top:18px;left:50%;transform:translateX(-50%);z-index:2147483646;
    background:rgba(20,18,48,.9);color:#fff;font:700 19px/1 "Segoe UI",system-ui,sans-serif;
    padding:11px 20px;border-radius:999px;letter-spacing:.4px;box-shadow:0 6px 20px rgba(0,0,0,.25)}
  #rec-term{position:fixed;left:90px;right:90px;top:50px;bottom:170px;z-index:2147483645;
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
  function box(id) { ensure(); let el = document.getElementById(id);
    if (!el) { el = document.createElement("div"); el.id = id; document.body.appendChild(el); } return el; }
  window.__rec = {
    move(x, y) { ensure(); const c = document.getElementById("rec-cursor"); c.style.left = x + "px"; c.style.top = y + "px"; },
    ripple(x, y) {
      const r = document.createElement("div"); r.className = "rec-ripple";
      r.style.left = x + "px"; r.style.top = y + "px"; document.body.appendChild(r);
      setTimeout(() => r.remove(), 900);
    },
    hl(el) { document.querySelectorAll(".rec-hl").forEach((e) => e.classList.remove("rec-hl")); if (el) el.classList.add("rec-hl"); },
    card(html) { box("rec-card").innerHTML = html; },
    uncard() { const el = document.getElementById("rec-card"); if (el) el.remove(); },
    ff(on) { if (on) box("rec-ff").textContent = "▶▶  Fast-forward · Hearth working on its own · nothing skipped";
      else { const el = document.getElementById("rec-ff"); if (el) el.remove(); } },
    term(text) { const el = box("rec-term");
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


# --- narration --------------------------------------------------------------------------------


def duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(out.stdout.strip())


def synthesise(tts: str, folder: Path) -> dict[str, dict[str, Any]]:
    """Every line of narration as an mp3 (kept between runs: same words, same file)."""
    folder.mkdir(parents=True, exist_ok=True)
    clips = {}
    for key, (label, text) in NARRATION.items():
        digest = hashlib.sha256(f"{VOICE}|{RATE}|{text}".encode()).hexdigest()[:12]
        path = folder / f"{key}-{digest}.mp3"
        if not path.exists():
            subprocess.run(
                [
                    tts,
                    "--voice",
                    VOICE,
                    f"--rate={RATE}",
                    "--text",
                    text,
                    "--write-media",
                    str(path),
                ],
                check=True,
                capture_output=True,
            )
        clips[key] = {"file": path, "duration": duration(path), "label": label, "text": text}
    return clips


# --- the take ---------------------------------------------------------------------------------


class Take:
    def __init__(self, page: Page, clips: dict[str, dict[str, Any]]):
        self.page = page
        self.clips = clips
        self.log: list[dict[str, Any]] = []
        self.until = 0.0  # when the line being said ends (wall-clock seconds)
        self.fast_from: float | None = None
        self.fast_said = 0.0

    def mark(self, kind: str, **data: Any) -> None:
        self.log.append({"type": kind, "t": time.time(), **data})

    async def done(self) -> None:
        """Wait until the line being said has been said."""
        left = self.until - time.time()
        if left > 0:
            await asyncio.sleep(left)

    async def say(
        self, key: str, wait: bool = True, caption: str | None = None, cut: bool = False
    ) -> None:
        clip = self.clips[key]
        if self.fast_from is None:
            await self.done()
            self.until = time.time() + clip["duration"] + GAP
        else:  # fast-forwarded: the lines are placed one after another afterwards
            self.fast_said += clip["duration"] + GAP
        self.mark("say", key=key, caption=caption or clip["text"], label=clip["label"], cut=cut)
        if wait and self.fast_from is None:
            await self.done()

    @asynccontextmanager
    async def fast(self, hold: bool = True) -> AsyncIterator[None]:
        """An unattended wait: played faster in the video, marked on screen. `hold`: make
        it last at least as long as what is said in it (not before the kill: a slow call
        must still be in flight when it is pulled)."""
        await self.done()
        await self.page.evaluate("window.__rec.ff(true)")
        self.fast_from = time.time()
        self.fast_said = 0.0
        self.mark("fast_start")
        try:
            yield
        finally:
            # Long enough to say what was said in it, even played at normal speed.
            short = self.fast_from + self.fast_said + 0.5 - time.time()
            if hold and short > 0:
                await asyncio.sleep(short)
            self.mark("fast_end", said=self.fast_said)
            self.fast_from = None
            await self.page.evaluate("window.__rec.ff(false)")

    async def state(self) -> dict[str, Any]:
        return await self.page.evaluate("fetch('/api/state').then((r) => r.json())")

    async def wait_for(self, check: Any, timeout: float = 240) -> Any:
        end = time.time() + timeout
        while time.time() < end:
            found = check(await self.state())
            if found:
                return found
            await asyncio.sleep(0.5)
        raise TimeoutError("the dashboard never got there")

    async def center(self, locator: Any) -> None:
        """Scroll it to the middle of the screen, clear of the captions."""
        await locator.evaluate("(e) => e.scrollIntoView({block: 'center', inline: 'nearest'})")
        await asyncio.sleep(0.3)

    async def point(self, locator: Any) -> tuple[float, float]:
        await self.center(locator)
        box = await locator.bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        await self.page.evaluate("([x, y]) => window.__rec.move(x, y)", [x, y])
        await asyncio.sleep(0.75)
        return x, y

    async def click(self, locator: Any, pause: float = 0.4) -> None:
        x, y = await self.point(locator)
        await self.page.evaluate("([x, y]) => window.__rec.ripple(x, y)", [x, y])
        await locator.click()
        await asyncio.sleep(pause)

    async def hl(self, locator: Any | None) -> None:
        if locator is None:
            await self.page.evaluate("window.__rec.hl(null)")
            return
        await self.center(locator)
        await locator.evaluate("(e) => window.__rec.hl(e)")

    async def nav(self, view: str) -> None:
        await self.click(self.page.locator(f'.nav-item[data-view="{view}"]'), 0.5)


def _doc(r: dict[str, Any]) -> str:
    return (r.get("doc_path") or "").replace("\\", "/").split("/")[-1]


async def run_take(t: Take, args: argparse.Namespace, cast: Screencast) -> None:
    page = t.page
    live = args.mode == "live"

    # --- intro ---------------------------------------------------------------------------
    await page.evaluate(
        "(h) => window.__rec.card(h)",
        "<h1>Hearth</h1><h2>A household admin agent: reads, checks, acts, asks first</h2>"
        "<p>Agentware 2026 · Life Admin · one continuous take</p>"
        + (
            "<p>Live on Groq's free tier (gpt-oss-120b plans, gpt-oss-20b reads)</p>"
            if live
            else "<p>Model answers replayed from earlier live runs; everything else live</p>"
        )
        + "<p>Clicks by a recording script, credited to it in the audit trail</p>",
    )
    await asyncio.sleep(0.3)
    await cast.start()
    await asyncio.sleep(0.4)
    await t.say("intro")
    await page.evaluate("window.__rec.uncard()")

    # --- run the demo, kill mid-call -----------------------------------------------------
    await t.say("run", wait=False)
    await t.click(page.locator("#chip-demo"), 0.3)
    await t.done()
    async with t.fast(hold=False):
        await t.say("reading")
        await page.wait_for_function(
            "/Planner → portal_(prepare_switch|get_quote)/.test(document.body.innerText)",
            timeout=180000,
        )
    await t.say("kill", wait=False, cut=True)
    await asyncio.sleep(0.7)
    await t.click(page.locator("#btn-kill"), 1.6)
    stop = (await page.locator("#stop-text").inner_text()).strip()
    ms = re.search(r"stopped ([\d.]+) ms after the kill", stop)
    tool = await page.evaluate(
        "(document.body.innerText.match(/Cancelled mid-call: ([a-z_]+)/) || ['', ''])[1]"
    )
    await t.hl(page.locator("#stop-card"))
    await t.say(
        "stopped",
        caption="Stopped. The call in flight"
        + (f" ({tool})" if tool else "")
        + " was cancelled, not finished"
        + (f": {ms.group(1)} ms after the kill" if ms else "")
        + ". Nothing runs again until a person resumes, with a reason.",
    )

    # --- resume: a person, with a reason ---------------------------------------------------
    await t.say("resume", wait=False)
    await asyncio.sleep(2.5)
    await t.hl(None)
    await t.click(page.locator("#btn-kill", has_text="Resume"), 0.3)
    await t.done()

    def batch_done(s: dict[str, Any]) -> bool:
        running = any(r["status"] == "running" for r in s["runs"])
        docs = {_doc(r) for r in s["runs"]}
        four = sum(1 for d in docs if re.match(r"0[1-4]-", d)) == 4
        return four and not running and not s.get("busy") and len(s["approvals"]) >= 3

    async with t.fast():
        for key in ("batch1", "batch2", "batch3"):
            await t.say(key, wait=False)
        await t.wait_for(batch_done, timeout=300)

    # --- the trap page ---------------------------------------------------------------------
    await t.nav("runs")
    await t.click(page.locator("#run-list li.run", has_text="04-marrowby").first, 0.6)
    await t.hl(page.locator("#story"))
    await t.say("trap")
    await t.hl(None)

    # --- approve Kestrel -------------------------------------------------------------------
    await t.nav("approvals")
    kestrel = page.locator("section.approval", has_text="Kestrel").first
    await t.hl(kestrel)
    await t.say("approvals", wait=False)
    await asyncio.sleep(4.5)
    await t.click(kestrel.locator("button", has_text="Approve"), 0.3)
    await t.hl(None)
    await t.done()

    # --- a standing rule -------------------------------------------------------------------
    larkfield = page.locator("section.approval", has_text="Larkfield").first
    await t.hl(larkfield)
    await t.say("rule", wait=False)
    await asyncio.sleep(4.0)
    await t.click(larkfield.locator("button", has_text="Let Hearth pay these"), 0.3)
    await t.hl(None)

    def ruled(s: dict[str, Any]) -> bool:
        follow = any(
            r["kind"] == "follow_up"
            and r["status"] == "done"
            and "standing rule" in (r["reason"] or "")
            for r in s["runs"]
        )
        return follow and any("under rule:" in (r["reason"] or "") for r in s["runs"])

    await t.done()
    async with t.fast():
        await t.wait_for(ruled)
    await t.nav("runs")
    await t.click(
        page.locator(
            "#run-list li.run", has_text="Pay Larkfield Mobile under your standing rule"
        ).first,
        0.6,
    )
    checks = page.locator("#timeline").get_by_text(re.compile(r"all \d+ checks passed")).first
    if await checks.count():
        await t.hl(checks)
    await t.say("checks")
    await t.hl(None)

    # --- a question ------------------------------------------------------------------------
    await t.nav("home")
    composer = page.locator("#composer")
    await t.hl(composer)
    await t.say("letter", wait=False)
    await asyncio.sleep(1.5)
    await composer.evaluate(
        """(el, text) => { const f = new File([text], "larkfield-renewal-letter.eml",
             {type: "message/rfc822"}); const dt = new DataTransfer(); dt.items.add(f);
             el.dispatchEvent(new DragEvent("drop", {dataTransfer: dt, bubbles: true,
             cancelable: true})); }""",
        LETTER.read_text(encoding="utf-8"),
    )
    await t.hl(None)
    await t.done()
    async with t.fast():
        await t.wait_for(lambda s: bool(s.get("questions")))
    await t.click(page.locator("#needs-strip").get_by_text(re.compile(r"\d+ question")).first, 0.5)
    question = page.locator("section.question").first
    await t.hl(question)
    await asyncio.sleep(1.5)
    await t.say("answer", wait=False)
    await t.click(question.locator("button", has_text="Unlimited Flex"), 0.3)
    await t.hl(None)
    await t.done()
    async with t.fast():
        await t.wait_for(lambda s: any(a["tool"] == "outbox_send" for a in s["approvals"]))
    await t.nav("approvals")
    await t.hl(page.locator("section.approval", has_text="Send email").first)
    await t.say("email")
    await t.hl(None)

    # --- follow-ups --------------------------------------------------------------------------
    await t.nav("home")
    await t.say("followup", wait=False)
    await t.point(page.locator("#as-of"))
    await page.locator("#as-of").fill("2027-01-03")
    await asyncio.sleep(0.6)
    await t.click(page.locator("#chip-follow"), 0.3)
    await t.wait_for(
        lambda s: any(
            r["kind"] == "follow_up" and "not confirmed" in (r["reason"] or "") for r in s["runs"]
        )
    )
    await t.nav("runs")
    await t.click(page.locator("#run-list li.run", has_text="not confirmed").first, 0.5)
    await t.hl(page.locator("#story"))
    await t.done()
    await t.hl(None)

    # --- the audit trail ---------------------------------------------------------------------
    proc = await asyncio.create_subprocess_exec(
        *args.hearth,
        "audit",
        "verify",
        cwd=args.home,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "COLUMNS": "150", "NO_COLOR": "1"},
    )
    await t.nav("safety")
    await t.hl(page.locator("#control"))
    await t.say("control")
    await t.hl(None)
    stdout, stderr = await proc.communicate()
    raw = (stdout or stderr).decode("utf-8", "replace")
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw)
    await page.evaluate("(t) => window.__rec.term(t)", "> uv run hearth audit verify\n" + text)
    await t.say("verify")
    await asyncio.sleep(1.5)
    await page.evaluate("window.__rec.unterm()")

    # --- outro -------------------------------------------------------------------------------
    await page.evaluate(
        "(h) => window.__rec.card(h)",
        "<h1>Hearth</h1><h2>Reads. Checks. Acts. Asks first.</h2>"
        "<p>Every run in this video is in traces/video-take: hash-chained, sealed, and signed"
        " into the repository's manifest</p><p>github.com/manusingh090/hearth</p>",
    )
    await t.say("outro")
    await asyncio.sleep(1.5)


# --- recording and assembly --------------------------------------------------------------------


class Screencast:
    """The browser's own frames at full device resolution (1920x1080 for a 1536x864 page
    at 125%), with the time each appeared."""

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


class Timeline:
    """Recording time to video time: normal speed, except the fast-forwarded waits."""

    def __init__(self, log: list[dict[str, Any]], start: float):
        self.start = start
        self.windows: list[tuple[float, float, float]] = []  # (from, to, speed)
        opened = None
        for e in log:
            if e["type"] == "fast_start":
                opened = e["t"]
            elif e["type"] == "fast_end" and opened is not None:
                length = e["t"] - opened
                speed = max(1.0, min(FAST_MAX, length / (e["said"] + 0.6)))
                self.windows.append((opened, e["t"], speed))
                opened = None

    def __call__(self, t: float) -> float:
        out, at = 0.0, self.start
        for a, b, speed in self.windows:
            if t <= a:
                break
            out += a - at
            out += (min(t, b) - a) / speed
            at = b
            if t <= b:
                return out
        return out + max(0.0, t - at)


def _ass_time(s: float) -> str:
    cs = int(round(s * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_text(text: str) -> str:
    return text.replace("\\", "/").replace("{", "(").replace("}", ")")


def assemble(
    cast: Screencast, log: list[dict[str, Any]], clips: dict[str, dict[str, Any]], out: Path
) -> Path:
    """Frames (fast-forwarded where marked), the voice and the captions, into one mp4."""
    folder = cast.folder
    start = cast.frames[0][1]
    when = Timeline(log, start)
    # The frames, each shown for as long as it was on screen (less in a fast-forward).
    lines = ["ffconcat version 1.0"]
    times = [when(ts) for _, ts in cast.frames]
    end = max(times[-1] + 1.5, 0)
    for (path, _), t0, t1 in zip(cast.frames, times, [*times[1:], end], strict=True):
        lines += [f"file '{path.name}'", f"duration {max(t1 - t0, 0.001):.4f}"]
    lines.append(f"file '{cast.frames[-1][0].name}'")
    (folder / "frames.ffconcat").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # The voice: each line where it was said, never over the line before. A line marked
    # `cut` (the kill) starts exactly when it happened: a line still going is faded out
    # there, or left out if it had barely begun.
    placed: list[dict[str, Any]] = []
    free = 0.0
    for e in log:
        if e["type"] != "say":
            continue
        clip = clips[e["key"]]
        at = when(e["t"])
        if e.get("cut"):
            while placed and placed[-1]["at"] + placed[-1]["length"] > at - 0.1:
                last = placed[-1]
                if at - 0.15 - last["at"] < 1.2:
                    placed.pop()
                    continue
                last["length"] = at - 0.15 - last["at"]
                last["trim"] = True
                break
        else:
            at = max(at, free)
        placed.append({"at": at, "clip": clip, "e": e, "length": clip["duration"], "trim": False})
        free = at + clip["duration"] + GAP
    total = max(end, free + 0.5)

    # The captions: the same words, on screen while they are said.
    ass = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: 1920",
        "PlayResY: 1080",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour,"
        " Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline,"
        " Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Cap,Segoe UI Semibold,38,&H00FFFFFF,&H000000FF,&H26201010,&H00000000,0,0,0,0,"
        "100,100,0,0,3,16,0,2,170,170,46,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for i, p in enumerate(placed):
        at, e = p["at"], p["e"]
        nxt = placed[i + 1]["at"] if i + 1 < len(placed) else total
        stop = min(max(at + p["length"] + 0.6, at + 1.5), nxt - 0.02)
        label = _ass_text(e.get("label") or "").upper()
        text = ("{\\fs23\\c&HFFC4BE&\\b1}" + label + "{\\r}\\N" if label else "") + _ass_text(
            e["caption"]
        )
        ass.append(f"Dialogue: 0,{_ass_time(at)},{_ass_time(stop)},Cap,,0,0,0,,{text}")
    (folder / "captions.ass").write_text("\n".join(ass) + "\n", encoding="utf-8")

    # One pass: frames, captions burned in, voice mixed under.
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        "frames.ffconcat",
    ]
    chains, labels = [], []
    for n, p in enumerate(placed, start=1):
        cmd += ["-i", str(Path(p["clip"]["file"]).resolve())]
        ms = int(p["at"] * 1000)
        cut = ""
        if p["trim"]:
            cut = f"atrim=0:{p['length']:.3f},afade=t=out:st={max(p['length'] - 0.3, 0):.3f}:d=0.3,"
        chains.append(f"[{n}:a]{cut}aresample=48000,adelay={ms}|{ms}[a{n}]")
        labels.append(f"[a{n}]")
    graph = (
        "[0:v]scale=1920:1080:flags=lanczos,fps=30,"
        "subtitles=captions.ass:fontsdir=/Windows/Fonts,format=yuv420p[v];"
        + ";".join(chains)
        + ";"
        + "".join(labels)
        + f"amix=inputs={len(labels)}:normalize=0:dropout_transition=0,"
        + f"apad,atrim=0:{total:.3f},loudnorm=I=-16:TP=-1.5:LRA=11[a]"
    )
    cmd += [
        "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "slow", "-crf", "17",
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
        "-t", f"{total:.3f}", "-movflags", "+faststart", str(out.resolve()),
    ]  # fmt: skip
    subprocess.run(cmd, check=True, cwd=folder)
    return out


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--out", type=Path, default=Path("video"))
    ap.add_argument("--home", type=Path, default=Path.cwd(), help="the Hearth folder")
    ap.add_argument("--mode", choices=["live", "replay"], default="live")
    ap.add_argument("--tts", default=shutil.which("edge-tts") or "edge-tts", help="edge-tts")
    ap.add_argument(
        "--assemble-only",
        action="store_true",
        help="rebuild the video from the take already recorded in --out",
    )
    ap.add_argument(
        "--hearth",
        nargs="+",
        default=["uv", "run", "--no-sync", "hearth"],
        help="how to run hearth (for the audit check at the end)",
    )
    args = ap.parse_args()
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg is needed on PATH")
    args.out.mkdir(parents=True, exist_ok=True)
    clips = synthesise(args.tts, args.out / "voice")
    if args.assemble_only:
        cast = Screencast(None, args.out / "frames")
        cast.frames = [
            (args.out / "frames" / name, ts)
            for name, ts in json.loads((args.out / "frames.json").read_text(encoding="utf-8"))
        ]
        log = json.loads((args.out / "take-log.json").read_text(encoding="utf-8"))
        mp4 = assemble(cast, log, clips, args.out / "hearth-demo.mp4")
        print("video:", mp4, f"{duration(mp4):.1f} s")
        return
    print(
        f"narration: {len(clips)} lines,"
        f" {sum(c['duration'] for c in clips.values()):.0f} s of speech"
    )
    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="msedge", headless=True)
        context = await browser.new_context(
            viewport={"width": 1536, "height": 864}, device_scale_factor=1.25, color_scheme="light"
        )
        await context.add_init_script(OVERLAY)
        page = await context.new_page()
        page.on("dialog", lambda d: asyncio.ensure_future(d.accept("checked, carry on")))
        await page.goto(args.url)
        await page.wait_for_selector("#chip-demo")
        await asyncio.sleep(1)
        frames = args.out / "frames"
        shutil.rmtree(frames, ignore_errors=True)
        cast = Screencast(await context.new_cdp_session(page), frames)
        take = Take(page, clips)
        try:
            await run_take(take, args, cast)
        finally:
            await cast.stop()
            await context.close()
            await browser.close()
    (args.out / "take-log.json").write_text(json.dumps(take.log, indent=1), encoding="utf-8")
    (args.out / "frames.json").write_text(
        json.dumps([[path.name, ts] for path, ts in cast.frames]), encoding="utf-8"
    )
    mp4 = assemble(cast, take.log, clips, args.out / "hearth-demo.mp4")
    print("video:", mp4, f"{duration(mp4):.1f} s")


if __name__ == "__main__":
    asyncio.run(main())
