"""A local test mail server (IMAP and SMTP on 127.0.0.1) for trial mode.

Trial mode runs Hearth's real mail code, unchanged, against this server instead of a
personal mailbox: no account, no internet, nothing leaves the machine.

- IMAP serves the .eml files in <store>/inbox (UID = order added). It supports what a
  read-only client needs: CAPABILITY, LOGIN, SELECT/EXAMINE, UID SEARCH, UID FETCH
  (BODY.PEEK), NOOP, LOGOUT. Anything that would change the mailbox (STORE, COPY,
  MOVE, EXPUNGE, APPEND, DELETE) is refused and logged, so a test can prove Hearth
  never asked.
- SMTP accepts mail after AUTH and saves each message to <store>/sent as .eml.

Every command received is appended to <store>/commands.log.
"""

from __future__ import annotations

import base64
import re
import socket
import socketserver
import threading
from email.utils import parseaddr
from pathlib import Path

WRITES = {"STORE", "COPY", "MOVE", "EXPUNGE", "APPEND", "DELETE", "RENAME", "CREATE"}


AUTHSERV_ID = "hearth-trial-mail"  # this server's name in its Authentication-Results


def stamp(raw: bytes, genuine: bool) -> bytes:
    """Do what a real receiving server does: remove any Authentication-Results header that
    claims to be this server's (anyone can write one into a message), then add its own on
    top. This test server can't check DKIM or SPF, so `genuine` stands in for that check:
    the sample supplier emails are loaded as genuine (their DKIM and SPF would pass at a
    real server); anything else added (`hearth testmail add`) is not, unless you say so."""
    first_nl = raw.find(b"\n")
    nl = b"\r\n" if first_nl > 0 and raw[first_nl - 1 : first_nl] == b"\r" else b"\n"
    end = raw.find(nl + nl)
    head, body = (raw, b"") if end < 0 else (raw[:end], raw[end:])
    fields: list[list[bytes]] = []
    for line in head.split(nl):
        if line[:1] in (b" ", b"\t") and fields:
            fields[-1].append(line)
        else:
            fields.append([line])

    def claims_us(field: list[bytes]) -> bool:
        name, _, value = field[0].partition(b":")
        if name.strip().lower() != b"authentication-results":
            return False
        authserv = b"".join(field)[len(name) + 1 :].split(b";", 1)[0].strip().lower()
        return authserv == AUTHSERV_ID.encode()

    kept = [f for f in fields if not claims_us(f)]
    sender = ""
    for f in kept:
        name, _, value = f[0].partition(b":")
        if name.strip().lower() == b"from":
            joined = b" ".join([value, *f[1:]]).decode("utf-8", "replace")
            sender = parseaddr(joined)[1].rpartition("@")[2].lower()
            break
    if genuine and sender:
        results = f"dkim=pass header.d={sender}; spf=pass smtp.mailfrom={sender}"
    else:
        results = "dkim=none; spf=none (the trial server checked nothing: not a genuine email)"
    ours = f"Authentication-Results: {AUTHSERV_ID}; {results}".encode()
    return nl.join([ours, *(line for f in kept for line in f)]) + body


class MailStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.inbox = self.root / "inbox"
        self.sent = self.root / "sent"
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.sent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def messages(self) -> list[tuple[int, bytes]]:
        out = []
        for p in sorted(self.inbox.glob("*.eml")):
            m = re.match(r"(\d+)-", p.name)
            if m:
                out.append((int(m.group(1)), p.read_bytes()))
        return out

    def add(self, raw: bytes, name: str = "message", genuine: bool = False) -> int:
        """Deliver a message, stamped with this server's own Authentication-Results."""
        raw = stamp(raw, genuine)
        with self._lock:
            uids = [u for u, _ in self.messages()]
            uid = (max(uids) if uids else 0) + 1
            safe = re.sub(r"[^A-Za-z0-9.-]+", "-", Path(name).stem)[:40] or "message"
            (self.inbox / f"{uid:04d}-{safe}.eml").write_bytes(raw)
            return uid

    def save_sent(self, raw: bytes) -> Path:
        with self._lock:
            n = len(list(self.sent.glob("*.eml"))) + 1
            path = self.sent / f"{n:04d}.eml"
            path.write_bytes(raw)
            return path

    def log(self, line: str) -> None:
        with self._lock, (self.root / "commands.log").open("a", encoding="utf-8") as fh:
            fh.write(line.rstrip() + "\n")


def _headers(raw: bytes, fields: list[str]) -> bytes:
    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    keep, current = [], False
    for line in head.splitlines():
        if line[:1] in (b" ", b"\t"):
            if current:
                keep.append(line)
            continue
        name = line.split(b":", 1)[0].decode("ascii", "replace").strip().lower()
        current = name in fields
        if current:
            keep.append(line)
    return b"\r\n".join(keep) + b"\r\n\r\n"


class _Imap(socketserver.StreamRequestHandler):
    server: _Server

    def send(self, text: str | bytes) -> None:
        self.wfile.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        self.wfile.flush()

    def handle(self) -> None:
        store, logged_in = self.server.store, False
        self.send("* OK Hearth test IMAP ready\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").strip()
            parts = text.split(" ", 2)
            if len(parts) < 2:
                continue
            tag, cmd = parts[0], parts[1].upper()
            rest = parts[2] if len(parts) > 2 else ""
            store.log(
                "IMAP " + (f"{tag} LOGIN {rest.split(' ')[0]} ****" if cmd == "LOGIN" else text)
            )
            if cmd == "CAPABILITY":
                self.send(f"* CAPABILITY IMAP4rev1 AUTH=PLAIN\r\n{tag} OK done\r\n")
            elif cmd == "LOGIN":
                user, _, password = rest.partition(" ")
                if (
                    user.strip('"') == self.server.user
                    and password.strip('"') == self.server.password
                ):
                    logged_in = True
                    self.send(f"{tag} OK logged in\r\n")
                else:
                    self.send(f"{tag} NO wrong user or password\r\n")
            elif cmd == "LOGOUT":
                self.send(f"* BYE\r\n{tag} OK bye\r\n")
                return
            elif cmd == "NOOP":
                self.send(f"{tag} OK\r\n")
            elif not logged_in:
                self.send(f"{tag} NO log in first\r\n")
            elif cmd in ("SELECT", "EXAMINE"):
                n = len(store.messages())
                mode = "READ-ONLY" if cmd == "EXAMINE" else "READ-WRITE"
                self.send(f"* {n} EXISTS\r\n* 0 RECENT\r\n{tag} OK [{mode}] done\r\n")
            elif cmd in WRITES or (cmd == "UID" and rest.split(" ")[0].upper() in WRITES):
                self.send(f"{tag} NO this test mailbox refuses changes\r\n")
            elif cmd == "UID":
                sub, _, args = rest.partition(" ")
                self._uid(tag, sub.upper(), args)
            else:
                self.send(f"{tag} BAD unsupported\r\n")

    def _uid(self, tag: str, sub: str, args: str) -> None:
        msgs = self.server.store.messages()
        if sub == "SEARCH":
            m = re.search(r"UID (\d+):\*", args)
            uids = [u for u, _ in msgs]
            if m:
                low = int(m.group(1))
                uids = [u for u in uids if u >= low] or uids[-1:]
            self.send(f"* SEARCH {' '.join(map(str, uids))}\r\n{tag} OK done\r\n")
        elif sub == "FETCH":
            uid_s, _, what = args.partition(" ")
            byuid = dict(msgs)
            raw = byuid.get(int(uid_s)) if uid_s.isdigit() else None
            if raw is not None:
                fields = re.search(r"HEADER\.FIELDS \(([^)]*)\)", what, re.IGNORECASE)
                body = _headers(raw, fields.group(1).lower().split()) if fields else raw
                section = "BODY[HEADER.FIELDS (FROM SUBJECT)]" if fields else "BODY[]"
                self.send(
                    f"* {uid_s} FETCH (UID {uid_s} {section} {{{len(body)}}}\r\n".encode()
                    + body
                    + b")\r\n"
                )
            self.send(f"{tag} OK done\r\n")
        else:
            self.send(f"{tag} BAD unsupported\r\n")


class _Smtp(socketserver.StreamRequestHandler):
    server: _Server

    def send(self, text: str) -> None:
        self.wfile.write(text.encode("utf-8"))
        self.wfile.flush()

    def handle(self) -> None:
        store, authed = self.server.store, False
        self.send("220 Hearth test SMTP ready\r\n")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            text = line.decode("utf-8", "replace").strip()
            cmd = text.split(" ", 1)[0].upper()
            store.log("SMTP " + (text if cmd != "AUTH" else "AUTH ****"))
            if cmd in ("EHLO", "HELO"):
                self.send("250-hearth.test\r\n250 AUTH PLAIN LOGIN\r\n")
            elif cmd == "AUTH":
                authed = self._auth(text)
                self.send("235 ok\r\n" if authed else "535 wrong user or password\r\n")
            elif cmd == "MAIL":
                self.send("250 ok\r\n" if authed else "530 log in first\r\n")
            elif cmd == "RCPT":
                self.send("250 ok\r\n")
            elif cmd == "DATA":
                self.send("354 end with .\r\n")
                lines = []
                while True:
                    chunk = self.rfile.readline()
                    if not chunk or chunk in (b".\r\n", b".\n"):
                        break
                    lines.append(chunk[1:] if chunk.startswith(b"..") else chunk)
                path = store.save_sent(b"".join(lines))
                store.log(f"SMTP saved {path.name}")
                self.send("250 queued\r\n")
            elif cmd == "RSET" or cmd == "NOOP":
                self.send("250 ok\r\n")
            elif cmd == "QUIT":
                self.send("221 bye\r\n")
                return
            else:
                self.send("502 unsupported\r\n")

    def _auth(self, text: str) -> bool:
        parts = text.split()
        mech = parts[1].upper() if len(parts) > 1 else ""
        if mech == "PLAIN":
            blob = parts[2] if len(parts) > 2 else None
            if blob is None:
                self.send("334 \r\n")
                blob = self.rfile.readline().decode().strip()
            _, user, password = base64.b64decode(blob).decode().split("\x00")
        elif mech == "LOGIN":
            self.send("334 VXNlcm5hbWU6\r\n")
            user = base64.b64decode(self.rfile.readline().strip()).decode()
            self.send("334 UGFzc3dvcmQ6\r\n")
            password = base64.b64decode(self.rfile.readline().strip()).decode()
        else:
            return False
        return user == self.server.user and password == self.server.password


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    store: MailStore
    user: str
    password: str


def port_in_use(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


class TestMailServer:
    """IMAP and SMTP on 127.0.0.1, each in a background thread."""

    __test__ = False  # not a pytest test class

    def __init__(self, root: Path, imap_port: int, smtp_port: int, user: str, password: str):
        self.store = MailStore(root)
        self.imap_port, self.smtp_port = imap_port, smtp_port
        self.user, self.password = user, password
        self._servers: list[_Server] = []

    def start(self) -> bool:
        """Start both servers. False if another process already serves these ports."""
        if port_in_use(self.imap_port) or port_in_use(self.smtp_port):
            return False
        for port, handler in ((self.imap_port, _Imap), (self.smtp_port, _Smtp)):
            srv = _Server(("127.0.0.1", port), handler)
            srv.store, srv.user, srv.password = self.store, self.user, self.password
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self._servers.append(srv)
        return True

    def stop(self) -> None:
        for srv in self._servers:
            srv.shutdown()
            srv.server_close()
        self._servers.clear()
