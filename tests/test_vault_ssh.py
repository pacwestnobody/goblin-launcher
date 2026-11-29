"""Lab SSH sign-in accepts every vault secret. The password never rides on the command line."""
import subprocess

import pytest

from goblin.vault import ssh
from goblin.vault.crypto import VaultError


def _pin(data, host):
    ssh.known_hosts(data).write_text(
        f"{host} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n")


def _cred(kind, secret, username="root"):
    field = {"ssh_private_key": "private_key", "password": "password", "api_token": "secret"}[kind]
    return {"id": "lab", "kind": kind, "label": "", "fields": {field: secret, "username": username}}


def test_a_password_is_given_to_askpass_and_stays_off_the_command_line(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _pin(data, "10.0.0.9")
    seen = {}
    real_run = subprocess.run

    def fake_run(argv, **kw):
        if argv and argv[0] == "ssh":
            seen["argv"] = argv
            seen["env"] = kw.get("env") or {}
            asked = real_run([seen["env"]["SSH_ASKPASS"], "Password:"], capture_output=True)
            seen["asked"] = asked.stdout
            return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
        return real_run(argv, **kw)

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    out = ssh.run(data, {"host": "10.0.0.9", "user": "root"}, _cred("password", "s3cret-value"), "uptime")
    assert out["exit_code"] == 0 and out["stdout"] == "ok\n"
    assert "s3cret-value" not in " ".join(seen["argv"])
    assert seen["asked"] == b"s3cret-value\n"
    assert seen["env"]["SSH_ASKPASS_REQUIRE"] == "force"
    assert "BatchMode=no" in seen["argv"] and "PubkeyAuthentication=no" in seen["argv"]
    assert list(tmp_path.rglob("goblin-*")) == []


def test_an_api_token_signs_in_the_same_way(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _pin(data, "10.0.0.9")
    seen = {}
    real = subprocess.run

    def fake_run(argv, **kw):
        if not argv or argv[0] != "ssh":
            return real(argv, **kw)
        seen["argv"] = argv
        seen["env"] = kw.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    ssh.run(data, {"host": "10.0.0.9"}, _cred("api_token", "tok-1"), "true")
    assert seen["argv"][0] == "ssh" and "-i" not in seen["argv"]
    assert "SSH_ASKPASS" in seen["env"]


def test_a_private_key_still_uses_the_identity_file(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _pin(data, "10.0.0.9")
    seen = {}
    real = subprocess.run

    def fake_run(argv, **kw):
        if not argv or argv[0] != "ssh":
            return real(argv, **kw)
        seen["argv"] = argv
        seen["env"] = kw.get("env")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    ssh.run(data, {"host": "10.0.0.9"}, _cred("ssh_private_key", "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n"), "true")
    assert "-i" in seen["argv"] and "BatchMode=yes" in seen["argv"]
    assert seen["env"] is None
    assert "-----BEGIN" not in " ".join(seen["argv"])
    assert list(tmp_path.rglob("goblin-*")) == []


def test_an_empty_secret_is_refused(tmp_path):
    data = tmp_path / "data"
    _pin(data, "10.0.0.9")
    with pytest.raises(VaultError, match="no secret"):
        ssh.run(data, {"host": "10.0.0.9"}, _cred("password", ""), "true")


def test_an_unpinned_host_is_refused_before_ssh(tmp_path, monkeypatch):
    real = subprocess.run

    def fake_run(argv, **kw):
        if argv and argv[0] == "ssh":
            raise AssertionError("ssh ran")
        return real(argv, **kw)

    monkeypatch.setattr(ssh.subprocess, "run", fake_run)
    with pytest.raises(VaultError, match="not pinned"):
        ssh.run(tmp_path, {"id": "rn", "host": "10.9.9.9"}, _cred("password", "x"), "true")
