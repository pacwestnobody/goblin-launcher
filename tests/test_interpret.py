"""Terminal sessions become card candidates: the interpreter reads a Claude/Grok-style trace for a kind, a
dead end and a verified finish, the runtime queues it, and the real writer + checker store the card.
Scripted writer model; no network."""
import json
from pathlib import Path

import yaml

from goblin.librarian import config, interpret
from goblin.librarian.runtime import Librarian
from goblin.librarian.store import Store

ERR = "ImportError: no module named fastjson"


def setup(tmp: Path, mode="store"):
    app = tmp / "app"
    app.mkdir()
    home = tmp / "home"
    home.mkdir()
    card = {
        "type": "repair",
        "route": ["Point the app at its own venv in its config", "Re-run the import check"],
        "dead_fork": {"path": "pip install fastjson", "killed_by_step": 5, "observation": "import still fails after pip install"},
        "probes": {
            "applies": {"read": "py_import", "args": [str(app)], "match": {"regex": "no module named fastjson"}},
            "success": {"read": "py_import", "args": [str(app)], "match": {"regex": "^OK$"}},
        },
    }
    w = tmp / "writer.json"
    w.write_text(json.dumps([{"text": json.dumps(card)}]))
    data = {
        "mode": mode,
        "models": {"w": {"provider": "mock", "script": str(w)}},
        "roles": {"talker": "w", "writer": "w"},
        "reads": {
            "py_import": {"description": "import check", "cmd": ["cat", "{0}/status"], "target": "local", "exit_meaningful": True},
            "https_page": {"description": "page", "cmd": ["curl", "-skL", "https://{0}/"], "target": "local"},
        },
        "job_kinds": {"python_dep_fix": {"tool_family": "python", "stable": True}},
    }
    (home / "config.yaml").write_text(yaml.safe_dump(data))
    return app, config.load(home)


def session_calls(app):
    """A Claude Code session as the hook records it: Bash calls with their exit codes and output."""
    c = lambda cmd, code, out: ("Bash", {"command": cmd, "description": "x"}, code, out)
    return [
        c(f"cat {app}/status 2>&1", 1, ERR),                          # 1 the check fails
        c("pip install fastjson", 0, "Requirement already satisfied"),  # 2 the tempting path
        c(f"cat {app}/config", 0, "venv=system"),                     # 3
        c("pip install --force-reinstall fastjson", 0, "ok"),         # 4
        c(f"cat {app}/status", 1, ERR),                               # 5 still failing: the dead end
        c(f"sed -i s/system/venv/ {app}/config", 0, ""),              # 6 the real fix
        c(f"echo OK > {app}/status", 0, ""),                          # 7
        c(f"cat {app}/status", 0, "OK"),                              # 8 passes
    ]


def test_match_read_with_placeholders_inside_words():
    reads = {"https_page": {"cmd": ["curl", "-skL", "https://{0}/"], "target": "local"},
             "sandbox_only": {"cmd": ["ls", "{0}"], "target": "sandbox"}}
    assert interpret.match_read("curl -skL https://192.168.1.1/ | head", reads) == ("https_page", ["192.168.1.1"])
    assert interpret.match_read("ls /tmp", reads) is None              # reads for other targets are not ours


def test_terminal_session_to_card(tmp_path):
    app, cfg = setup(tmp_path)
    lib = Librarian(cfg)
    for tool, args, code, out in session_calls(app):
        lib.trace_full({"agent": "claude", "session": "s1", "tool": tool, "args": args, "exit": code, "output": out})
    end = lib.end_full({"agent": "claude", "session": "s1", "status": "done"})
    assert end["kind"] == "python_dep_fix", end
    pend = lib.pending()
    assert len(pend) == 1 and pend[0]["kind"] == "python_dep_fix"
    results = lib.write_pending()
    assert results and results[0]["outcome"] == "written", results
    assert not lib.pending()
    assert len(Store(cfg.path(cfg["store"]["path"])).all_readable()) == 1


def test_no_dead_end_no_card(tmp_path):
    app, cfg = setup(tmp_path)
    calls = session_calls(app)
    straight = [calls[0], calls[5], calls[6], calls[7]]                # failed, fixed, passed: nothing abandoned
    lib = Librarian(cfg)
    for tool, args, code, out in straight:
        lib.trace_full({"agent": "grok", "session": "s2", "tool": tool, "args": args, "exit": code, "output": out})
    assert lib.end_full({"agent": "grok", "session": "s2", "status": "done"})["kind"] is None
    assert not lib.pending()


def test_never_fixed_no_card(tmp_path):
    app, cfg = setup(tmp_path)
    lib = Librarian(cfg)
    for tool, args, code, out in session_calls(app)[:5]:
        lib.trace_full({"agent": "grok", "session": "s3", "tool": tool, "args": args, "exit": code, "output": out})
    assert lib.end_full({"agent": "grok", "session": "s3", "status": "done"})["kind"] is None


def test_shadow_mode_classifies_but_queues_nothing(tmp_path):
    app, cfg = setup(tmp_path, mode="shadow")
    lib = Librarian(cfg)
    for tool, args, code, out in session_calls(app):
        lib.trace_full({"agent": "claude", "session": "s4", "tool": tool, "args": args, "exit": code, "output": out})
    assert lib.end_full({"agent": "claude", "session": "s4", "status": "done"})["kind"] == "python_dep_fix"
    assert not lib.pending()


def test_trace_keeps_its_job_kind(tmp_path):
    """The job kind used to overwrite the meta line's marker, so a saved trace lost it on reading back."""
    from goblin.librarian.trace import Trace
    p = tmp_path / "t.jsonl"
    t = Trace(str(p), "j1")
    t.meta["kind"] = "python_dep_fix"
    t.call("Bash", {}, 0, "x")
    t.save()
    u = Trace.load(str(p))
    assert u.meta["kind"] == "python_dep_fix" and len(u.records) == 1
    p.write_text('{"kind": "service_start_fix", "job_id": "old"}\n{"kind": "call", "step": 1, "tool": "x", "exit": 0, "output": ""}\n')
    v = Trace.load(str(p))                                      # files saved the old way still read right
    assert v.meta["kind"] == "service_start_fix" and v.job_id == "old" and len(v.records) == 1


READS = {
    "systemctl_status": {"cmd": ["systemctl", "status", "--no-pager", "{0}"], "target": "job"},
    "systemctl_user_status": {"cmd": ["systemctl", "--user", "status", "--no-pager", "{0}"], "target": "local"},
    "http_get": {"cmd": ["curl", "-sL", "--max-time", "5", "http://{0}"], "target": "local"},
    "https_page": {"cmd": ["curl", "-skL", "--max-time", "5", "https://{0}/"], "target": "local"},
    "ping_once": {"cmd": ["ping", "-c", "1", "-W", "2", "{0}"], "target": "local", "trivial": True},
    "py_import": {"cmd": ["python3", "-c", "import importlib,sys; importlib.import_module(sys.argv[1]); print('OK')", "{0}"],
                  "target": "local"},
    "remote_only": {"cmd": ["pip", "show", "{0}"], "target": "sandbox"},
}


def test_checks_in_the_forms_agents_type():
    """Flags, sudo, redirections and `;` / passing `&&` chains still name the check the exit code belongs to."""
    m = interpret.match_check
    assert m("systemctl --user status app.service --no-pager", 3, READS) == ("systemctl_user_status", ["app.service"])
    assert m("sudo systemctl status nginx -l --no-pager 2>&1", 3, READS) == ("systemctl_status", ["nginx"])
    assert m("systemctl restart nginx; systemctl status nginx", 0, READS) == ("systemctl_status", ["nginx"])
    assert m("cd /srv && systemctl status nginx", 0, READS) == ("systemctl_status", ["nginx"])
    assert m("curl -s 10.0.0.5:5000/api/version", 7, READS) == ("http_get", ["10.0.0.5:5000/api/version"])
    assert m("curl -sk https://10.0.0.1/ -o /dev/null", 0, READS) == ("https_page", ["10.0.0.1"])
    assert m('python3 -c "import fastjson"', 1, READS) == ("py_import", ["fastjson"])


def test_checks_whose_exit_belongs_to_something_else_do_not_count():
    m = interpret.match_check
    assert m("systemctl status nginx | head", 3, READS) is None          # the exit is head's
    assert m("cd /srv && systemctl status nginx", 3, READS) is None      # cd or the check failed: unknown
    assert m("systemctl status nginx; echo done", 0, READS) is None      # the exit is echo's
    assert m("systemctl status nginx || true", 0, READS) is None
    assert m("cat <<EOF\nsystemctl status a\nEOF", 0, READS) is None
    assert m("ping -c 3 10.0.0.2", 1, READS) is None                     # trivial reads are never checks
    assert m("pip show requests", 1, READS) is None                      # a read for another target


def test_a_session_typed_the_usual_way_becomes_a_candidate():
    """Check fails, an attempt, still fails, a fix, passes: written with flags and chains, no exact reads."""
    cfg = {"reads": READS, "job_kinds": {"service_start_fix": {"tool_family": "systemd", "stable": True}}}
    calls = [
        ("systemctl status app --no-pager -l", 3, "Active: failed (Result: exit-code)\nModuleNotFoundError: fastjson"),
        ("systemctl restart app", 0, ""),
        ("sleep 2; systemctl status app --no-pager", 3, "Active: failed (Result: exit-code)"),
        ("sed -i 's#/usr/bin/python3#/opt/app/.venv/bin/python#' /etc/systemd/system/app.service", 0, ""),
        ("systemctl daemon-reload && systemctl restart app && systemctl status app --no-pager", 0, "Active: active (running)"),
    ]
    records = [{"kind": "call", "step": i + 1, "tool": "Bash", "args": {"command": c}, "exit": e, "output": o}
               for i, (c, e, o) in enumerate(calls)]
    got = interpret.interpret(records, cfg)
    assert got and got["kind"] == "service_start_fix" and got["check"] == ["systemctl_status", ["app"]]
    assert got["fork_step"] == 3 and got["evidence_step"] == 5
