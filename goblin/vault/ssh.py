"""Run one command on a lab host over SSH with whatever secret the vault holds for it.

A private key is the identity file. Any other secret (a password, an API token) is the SSH
password, handed over through SSH_ASKPASS so it never appears on the command line. Host keys
are pinned in <data>/ssh/known_hosts (StrictHostKeyChecking=yes): a host that isn't pinned is
refused, not trusted on first use. Pin a host as root: `goblin-vault pin-host ID`.
The secret exists on disk only for the length of the call, in a mode-600 temp file.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
from pathlib import Path

from .crypto import VaultError, secret_of


def known_hosts(data: Path) -> Path:
    d = Path(data) / "ssh"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    p = d / "known_hosts"
    if not p.is_file():
        p.write_text("# goblin-vault pinned host keys\n")
        p.chmod(0o600)
    return p


def _lookup(host: str, port: int) -> str:
    return host if int(port) == 22 else f"[{host}]:{port}"


def is_pinned(data: Path, host: str, port: int = 22) -> bool:
    r = subprocess.run(["ssh-keygen", "-F", _lookup(host, port), "-f", str(known_hosts(data))],
                       capture_output=True, text=True, timeout=10)
    return r.returncode == 0 and bool(r.stdout.strip())


def pin_host(data: Path, host: str, port: int = 22) -> str:
    """Fetch and pin a host's keys (root CLI only; you are vouching for what the network says)."""
    r = subprocess.run(["ssh-keyscan", "-p", str(port), "-T", "8", host], capture_output=True, text=True, timeout=20)
    keys = "\n".join(l for l in r.stdout.splitlines() if l and not l.startswith("#"))
    if not keys:
        raise VaultError(f"no SSH host keys from {host}:{port}")
    with known_hosts(data).open("a") as f:
        f.write(keys + "\n")
    return keys


def _user(target: dict, cred: dict) -> str:
    user = (cred.get("fields") or {}).get("username") or target.get("user") or "root"
    return user.split("@", 1)[0] if "@" in user else user


def _argv(data: Path, target: dict, user: str) -> list[str]:
    host, port = target["host"], int(target.get("port") or 22)
    return ["ssh", "-p", str(port), "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={known_hosts(data)}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-o", "ConnectTimeout=10",
            f"{user}@{host}"]


def _secret_file(prefix: str, text: str) -> str:
    """A mode-600 file holding the secret. OpenSSH strips one trailing newline from askpass."""
    fd, path = tempfile.mkstemp(prefix=prefix)
    os.fchmod(fd, 0o600)
    os.write(fd, (text if text.endswith("\n") else text + "\n").encode())
    os.close(fd)
    return path


def _invoke(argv: list[str], timeout: int, env: dict | None = None) -> dict:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired as e:
        raise VaultError(f"timed out after {timeout}s") from e
    return {"exit_code": p.returncode, "stdout": p.stdout, "stderr": p.stderr}


def run(data: Path, target: dict, cred: dict, command: str, timeout: int = 120) -> dict:
    secret = secret_of(cred)
    if not secret:
        raise VaultError(f"credential {cred['id']} has no secret")
    host, port = target["host"], int(target.get("port") or 22)
    if not is_pinned(data, host, port):
        raise VaultError(f"{host} is not pinned; as root run: goblin-vault pin-host {target['id']}")
    user = _user(target, cred)
    argv = _argv(data, target, user)
    if cred.get("kind") == "ssh_private_key":
        key_path = _secret_file("goblin-key-", secret)
        try:
            argv[1:1] = ["-i", key_path, "-o", "BatchMode=yes"]
            return _invoke([*argv, command], timeout)
        finally:
            Path(key_path).unlink(missing_ok=True)
    secret_path = _secret_file("goblin-secret-", secret)
    fd, ask = tempfile.mkstemp(prefix="goblin-ask-")
    try:
        os.fchmod(fd, 0o700)
        os.write(fd, f"#!/bin/sh\nexec cat {shlex.quote(secret_path)}\n".encode())
        os.close(fd)
        argv[1:1] = ["-o", "BatchMode=no", "-o", "PubkeyAuthentication=no",
                     "-o", "PreferredAuthentications=keyboard-interactive,password",
                     "-o", "NumberOfPasswordPrompts=1"]
        env = os.environ.copy()
        env["SSH_ASKPASS"] = ask
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.pop("SSH_AUTH_SOCK", None)
        return _invoke([*argv, command], timeout, env)
    finally:
        Path(secret_path).unlink(missing_ok=True)
        Path(ask).unlink(missing_ok=True)


def allowed(target: dict, command: str, full_access: bool) -> bool:
    """The host's program list (first word), unless its credential has full access."""
    if full_access:
        return True
    progs = target.get("allowed_commands") or []
    cmd = command.strip()
    return any(cmd == p or cmd.startswith(p + " ") for p in progs)
