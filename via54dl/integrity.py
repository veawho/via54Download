"""Post-download SHA256 integrity verification & via54askpass credential helper.

Security rules:
- Never log, echo, or persist credential values returned by via54askpass.
- Delete or quarantine corrupted files immediately on SHA256 mismatch.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path
from typing import Optional


def compute_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def parse_sha256_file(sha256_file: Path, target_name: Optional[str] = None) -> str:
    """Parse a standard `sha256sum` file and return the expected hex digest."""
    lines = [l.strip() for l in sha256_file.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not lines:
        raise ValueError(f"Empty checksum file: {sha256_file}")
    if target_name:
        for line in lines:
            parts = line.split()
            if len(parts) >= 2 and parts[-1].lstrip("*").endswith(target_name):
                return parts[0].lower()
    return lines[0].split()[0].lower()


def verify_sha256(path: Path, expected_hex: str, *, remove_on_fail: bool = False) -> bool:
    """Verify SHA256 integrity of a downloaded file."""
    norm = expected_hex.strip().lower()
    if len(norm) != 64 or not all(c in "0123456789abcdef" for c in norm):
        raise ValueError("Expected SHA256 must be a 64-character hex string")
    actual = compute_sha256(path)
    ok = actual == norm
    if not ok and remove_on_fail and path.exists():
        path.unlink()
    return ok


def prompt_secret_via_askpass(title: str, prompt: str, note: str = "") -> str:
    """Request a credential in memory strictly via via54askpass (never echoed or persisted)."""
    exe = shutil.which("via54askpass.exe") or shutil.which("via54askpass")
    if not exe:
        raise RuntimeError("via54askpass binary not found on PATH")
    cmd = [exe, "secret", "--title", title, "--prompt", prompt, "--lang", "zh", "--no-newline"]
    if note:
        cmd.extend(["--note", note])
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"via54askpass exited with code {proc.returncode}")
    return proc.stdout
