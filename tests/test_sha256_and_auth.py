"""Unit tests for Phase C2 SHA256 verification and via54askpass memory helper."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from via54dl.integrity import (
    compute_sha256,
    parse_sha256_file,
    prompt_secret_via_askpass,
    verify_sha256,
)


def test_compute_and_verify_sha256(tmp_path: Path):
    f = tmp_path / "payload.bin"
    f.write_bytes(b"via54-integrity-test")
    expected = hashlib.sha256(b"via54-integrity-test").hexdigest()
    assert compute_sha256(f) == expected
    assert verify_sha256(f, expected.upper()) is True


def test_verify_sha256_mismatch_removes_file(tmp_path: Path):
    f = tmp_path / "corrupt.bin"
    f.write_bytes(b"bad-bytes")
    wrong = "0" * 64
    assert verify_sha256(f, wrong, remove_on_fail=True) is False
    assert not f.exists()


def test_parse_sha256_file(tmp_path: Path):
    digest_a = "a" * 64
    digest_b = "b" * 64
    cf = tmp_path / "SHA256SUMS"
    cf.write_text(f"{digest_a}  foo.zip\n{digest_b} *bar.tar.gz\n", encoding="utf-8")
    assert parse_sha256_file(cf, "bar.tar.gz") == digest_b
    assert parse_sha256_file(cf) == digest_a


def test_prompt_secret_via_askpass_uses_memory_only():
    fake = subprocess.CompletedProcess(args=[], returncode=0, stdout="dummy-in-memory", stderr="")
    with mock.patch("via54dl.integrity.shutil.which", return_value="via54askpass.exe"):
        with mock.patch("via54dl.integrity.subprocess.run", return_value=fake) as mrun:
            val = prompt_secret_via_askpass("Service", "Enter key", "download")
            assert val == "dummy-in-memory"
            assert "--no-newline" in mrun.call_args[0][0]
