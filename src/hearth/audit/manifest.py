"""A signed list of the committed audit trails: each one's length and last hash, signed
with Ed25519.

A trail's hash chain shows it was not edited in place, but someone who rewrites a whole
trail and computes every hash again still has a chain that holds. Its seal (an HMAC) is
checked only with the secret of the Hearth that wrote it, which never leaves that
machine, so a clone of the repository cannot check it. This manifest closes that gap for
the committed trails: anyone can check it with the public key in the repository
(`hearth audit manifest`), and no one can sign a new one without the private key, which
stays in private/ (git-ignored) on the machine that signed it.

Only trails git tracks count (staged or committed): a run you make yourself lands in
traces/ too, and is not part of the repository until you add it. Outside a git checkout
(a downloaded zip) every trail in the signed folders counts.

The limit: whoever can rewrite the repository can also replace the public key and sign a
new manifest with their own. That is caught only by comparing the key with one published
elsewhere: the fingerprint in the README as submitted, or the repository's history.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from hearth.audit.chain import verify_file
from hearth.clock import iso, utcnow
from hearth.jsonutil import canonical_json

MANIFEST_FILE = "audit-manifest.json"
PUBLIC_KEY_FILE = "audit-manifest.pub"
PRIVATE_KEY_FILE = Path("private") / "audit-manifest.key"
FOLDERS = ("traces", "tests/evidence", "tests/trap-pack")


class ManifestError(Exception):
    pass


@dataclass
class Manifest:
    """A manifest whose signature checked out against the repository's public key."""

    root: Path
    trails: dict[str, dict[str, Any]]
    folders: tuple[str, ...]
    fingerprint: str
    signed_at: str | None = None
    tracked: set[str] | None = None  # trails git tracks; None: not a git checkout

    def covers(self, path: Path) -> str | None:
        """The trail's name in the manifest if it sits in a signed folder and is part of
        the repository (tracked by git), else None."""
        name = signed_name(self.root, path, self.folders)
        if name is not None and self.tracked is not None and name not in self.tracked:
            return None  # your own run, not committed
        return name

    def check(self, path: Path, events: int, head: str) -> str | None:
        """Why this trail does not match the manifest, or None if it does."""
        name = self.covers(path)
        if name is None:
            return None
        entry = self.trails.get(name)
        if entry is None:
            return "not in the signed manifest"
        if entry["events"] != events:
            return f"the signed manifest has {entry['events']} events for it, the file {events}"
        if entry["head"] != head:
            return "its last hash differs from the signed manifest's: rewritten?"
        return None


@dataclass
class Problems:
    fingerprint: str | None = None
    checked: int = 0
    not_committed: int = 0  # trails in the signed folders that git does not track
    errors: list[tuple[str, str]] = field(default_factory=list)  # (trail, why)


def signed_name(root: Path, path: Path, folders: tuple[str, ...] = FOLDERS) -> str | None:
    """A trail's name (its path from the repository root) if it is in a signed folder."""
    try:
        rel = Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None
    return rel if any(rel.startswith(f + "/") for f in folders) else None


def fingerprint(public: bytes) -> str:
    digest = hashlib.sha256(public).hexdigest()[:32]
    return ":".join(digest[i : i + 4] for i in range(0, 32, 4))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _raw(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def trails_under(root: Path, folders: tuple[str, ...] = FOLDERS) -> list[Path]:
    found: list[Path] = []
    for f in folders:
        if (Path(root) / f).is_dir():
            found.extend((Path(root) / f).rglob("*.jsonl"))
    return sorted(found)


def tracked_trails(root: Path, folders: tuple[str, ...] = FOLDERS) -> set[str] | None:
    """The trails git tracks in the signed folders (paths from the root), or None when the
    root is not a git checkout or git can't be run: then every file counts."""
    try:
        done = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z", "--", *folders],
            capture_output=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {n for n in done.stdout.decode("utf-8").split("\0") if n.endswith(".jsonl")}


def committed_trails(root: Path, folders: tuple[str, ...] = FOLDERS) -> tuple[list[Path], int]:
    """The trails that are part of the repository, and how many others were left out."""
    files = trails_under(root, folders)
    tracked = tracked_trails(root, folders)
    if tracked is None:
        return files, 0
    kept = [p for p in files if p.relative_to(root).as_posix() in tracked]
    return kept, len(files) - len(kept)


def _entry(path: Path) -> dict[str, Any]:
    report = verify_file(path, require_end=path.name.startswith("run_"))
    if not report.ok:
        raise ManifestError(f"{path}: {report.error} (not signing a broken trail)")
    return {"events": report.events, "head": report.last_hash}


def _body(manifest: dict[str, Any]) -> bytes:
    return canonical_json({k: v for k, v in manifest.items() if k != "signature"}).encode()


def sign(root: Path, key_path: Path | None = None, new_key: bool = False) -> dict[str, Any]:
    """List every trail under the signed folders and sign the list. Writes the manifest and
    the public key at the root of the repository."""
    root = Path(root)
    key_path = key_path or root / PRIVATE_KEY_FILE
    if new_key:
        if key_path.exists():
            raise ManifestError(f"{key_path} already exists: sign with it, or move it away")
        private = Ed25519PrivateKey.generate()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.write_bytes(
            private.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    elif not key_path.exists():
        raise ManifestError(f"no signing key at {key_path} (make one with --new-key)")
    else:
        loaded = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ManifestError(f"{key_path} is not an Ed25519 key")
        private = loaded
    public = _raw(private.public_key())
    committed, _ = committed_trails(root)
    trails = {p.relative_to(root).as_posix(): _entry(p) for p in committed}
    manifest: dict[str, Any] = {
        "about": (
            "The length and last hash of every committed audit trail, signed with Ed25519."
            " Check it with: hearth audit manifest"
        ),
        "algorithm": "Ed25519",
        "public_key": _b64(public),
        "fingerprint": fingerprint(public),
        "folders": list(FOLDERS),
        "signed_at": iso(utcnow()),
        "trails": trails,
    }
    manifest["signature"] = _b64(private.sign(_body(manifest)))
    (root / MANIFEST_FILE).write_text(
        json.dumps(manifest, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / PUBLIC_KEY_FILE).write_text(_b64(public) + "\n", encoding="utf-8", newline="\n")
    return manifest


def present(root: Path) -> bool:
    """This folder has a signed manifest, or should have (its public key is here)."""
    return (Path(root) / PUBLIC_KEY_FILE).exists() or (Path(root) / MANIFEST_FILE).exists()


def load(root: Path) -> Manifest:
    """The manifest, once its signature checks out against the repository's public key."""
    root = Path(root)
    pub_path, man_path = root / PUBLIC_KEY_FILE, root / MANIFEST_FILE
    if not pub_path.exists():
        raise ManifestError(f"no public key ({PUBLIC_KEY_FILE}) to check the manifest with")
    if not man_path.exists():
        raise ManifestError(f"{MANIFEST_FILE} is missing: the committed trails are unsigned")
    try:
        public = base64.b64decode(pub_path.read_text(encoding="utf-8").strip(), validate=True)
        key = Ed25519PublicKey.from_public_bytes(public)
        manifest = json.loads(man_path.read_text(encoding="utf-8"))
        signature = base64.b64decode(manifest["signature"], validate=True)
    except (ValueError, KeyError, TypeError) as exc:
        raise ManifestError(f"cannot read the manifest or its key: {exc}") from exc
    if manifest.get("public_key") != _b64(public):
        raise ManifestError(f"the manifest was signed with another key, not {PUBLIC_KEY_FILE}'s")
    try:
        key.verify(signature, _body(manifest))
    except InvalidSignature:
        raise ManifestError("the manifest's signature does not match: it was edited") from None
    return Manifest(
        root=root,
        trails=dict(manifest.get("trails") or {}),
        folders=tuple(manifest.get("folders") or FOLDERS),
        fingerprint=fingerprint(public),
        signed_at=manifest.get("signed_at"),
        tracked=tracked_trails(root, tuple(manifest.get("folders") or FOLDERS)),
    )


def check_all(root: Path) -> Problems:
    """The signature, then every committed trail under the signed folders: listed,
    unchanged, and none listed that is gone."""
    out = Problems()
    try:
        manifest = load(root)
    except ManifestError as exc:
        out.errors.append((MANIFEST_FILE, str(exc)))
        return out
    out.fingerprint = manifest.fingerprint
    seen = set()
    committed, out.not_committed = committed_trails(root, manifest.folders)
    for path in committed:
        name = path.relative_to(root).as_posix()
        seen.add(name)
        out.checked += 1
        report = verify_file(path, require_end=path.name.startswith("run_"))
        if not report.ok:
            out.errors.append((name, str(report.error)))
            continue
        why = manifest.check(path, report.events, report.last_hash)
        if why:
            out.errors.append((name, why))
    for name in sorted(set(manifest.trails) - seen):
        out.errors.append((name, "in the signed manifest, but the file is gone"))
    return out
