"""Reading a terminal session's trace the way a Ledger job records itself.

Sessions from Grok Build or Claude Code are traced call by call, but they carry no job kind, no place key,
no abandoned fork and no finish record, so the writer could never use them. This module supplies those,
in plain code, from the trace alone (never from anything a model said):

1. Shell commands that match an allowlisted read exactly are marked as that read (read_id, read_args).
2. A *check* is such a read that once failed and later passed with the same arguments.
3. The job kind follows from the check's read (systemctl → service_start_fix, py_import → python_dep_fix,
   ollama_tags → ollama_fix, ping/dns/http → network_diag).
4. The dead end: between the first failure and the pass, the check was run again after some attempt and
   still failed. That still-failing check is where the path was abandoned (the fork's at_step).
5. The finish: success, with the passing check as evidence.

A session where any of this is missing gets no kind and writes nothing. That keeps cards trustworthy.
"""
from __future__ import annotations

import json
import re
import shlex

from .keys import make_key

SHELL_TOOLS = {"Bash", "bash", "run_terminal_command", "shell", "run_command", "exec", "terminal"}
KIND_OF_READ = {
    "systemctl_status": "service_start_fix",
    "systemctl_user_status": "service_start_fix",
    "py_import": "python_dep_fix",
    "pip_show": "python_dep_fix",
    "ollama_tags": "ollama_fix",
    "ping_once": "network_diag",
    "dns_query": "network_diag",
    "https_page": "network_diag",
    "http_get": "network_diag",
    "ip_route_default": "network_diag",
}


def command_of(rec) -> str | None:
    """The shell command of a recorded call, if it was one."""
    if rec.get("kind") != "call" or rec.get("tool") not in SHELL_TOOLS:
        return None
    args = rec.get("args") or {}
    if isinstance(args, dict) and "redacted" in args:
        args = args["redacted"]
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return None
    if not isinstance(args, dict):
        return None
    cmd = args.get("command") or args.get("cmd")
    return cmd if isinstance(cmd, str) else None


def _words(cmd: str) -> list[str] | None:
    """The first command of a pipeline, without redirections: what actually produced the exit code shown."""
    try:
        parts = shlex.split(cmd, posix=True)
    except ValueError:
        return None
    out = []
    for p in parts:
        if p in ("|", "&&", ";", "||") or p.startswith("|"):
            break
        if p in ("2>&1", "2>/dev/null", ">/dev/null", "&>/dev/null") or p.startswith("2>") or p.startswith(">"):
            continue
        out.append(p)
    return out or None


def _split_placeholders(token: str):
    """'https://{0}/' → [('https://', None), ('', 0), ('/', None)]"""
    out = []
    pos = 0
    for m in re.finditer(r"\{(\d+)\}", token):
        if m.start() > pos:
            out.append((token[pos:m.start()], None))
        out.append(("", int(m.group(1))))
        pos = m.end()
    if pos < len(token):
        out.append((token[pos:], None))
    return out


def match_read(cmd: str, reads: dict) -> tuple[str, list[str]] | None:
    """(read_id, args) if the command is exactly one of the allowlisted reads run on this machine."""
    words = _words(cmd)
    if not words:
        return None
    for rid, spec in reads.items():
        if spec.get("trivial") or spec.get("target", "local") not in ("local", "job"):
            continue
        tmpl = spec.get("cmd") or []
        if len(tmpl) != len(words):
            continue
        got: dict[int, str] = {}
        ok = True
        for t, w in zip(tmpl, words):
            if "{" not in t:
                if t != w:
                    ok = False
                    break
                continue
            # a word with placeholders in it, e.g. "https://{0}/" or "{0}/status"
            pattern = "".join(f"(?P<p{m}>.+?)" if m is not None else re.escape(lit)
                              for lit, m in _split_placeholders(t))
            hit = re.fullmatch(pattern, w)
            if not hit:
                ok = False
                break
            for name, val in hit.groupdict().items():
                got[int(name[1:])] = val
        if ok:
            return rid, [got[i] for i in sorted(got)]
    return None


def _failed(rec) -> bool:
    return rec.get("exit") not in (0, None)


# ---- the same checks in the forms agents actually type ------------------------------------
# Agents add flags (`-l`, `--no-pager`, `-c 3`), drop scheme or trailing slash, and chain commands.
# A check found this way counts only when the call's exit code is that check's own exit code:
# the whole call is the check, or the check is the last command of a `;` chain, or every command
# of an `&&` chain passed. Never through a pipe or `||`, where the exit belongs to something else.
_VALUE_FLAGS = {"ping": {"-c", "-W", "-w", "-i", "-s", "-I", "-t"},
                "curl": {"-m", "--max-time", "-A", "-H", "-o", "-w", "-X", "-d", "--connect-timeout", "-u", "-e"},
                "dig": {"-p", "-t", "-c"}, "systemctl": {"-n", "--lines", "-o", "--output", "-H", "--host"}}


def _segments(cmd: str) -> tuple[list[list[str]], str] | None:
    """Split a command into its commands and say how they are joined ('', ';' or '&&'); None if a pipe,
    `||`, a subshell or anything else would make the exit code belong to something other than a check."""
    try:
        if "<<" in cmd:                                   # a heredoc: the exit belongs to whatever reads it
            return None
        bare = re.sub(r"(?<!\S)(?:\d|&)?>>?&?\s*(?:\d\b|\S+)", " ", cmd)   # redirections: 2>&1, 2>/dev/null, >out
        lex = shlex.shlex(bare.replace("\n", " ; "), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    segs, cur, joins = [], [], set()
    for t in toks:
        if t in (";", "&&"):
            if cur:
                segs.append(cur)
            cur = []
            joins.add(t)
        elif t in ("|", "||", "|&", "&", "(", ")", "`") or t.startswith("$("):
            return None
        elif t and set(t) <= set("<>&"):
            return None                                   # a redirection the cleanup above did not understand
        else:
            cur.append(t)
    if cur:
        segs.append(cur)
    segs = [s for s in segs if s]
    if len(joins) > 1:
        return None
    return segs, (joins.pop() if joins else "")


def _positional(words: list[str], tool: str) -> list[str]:
    vals, out, skip = _VALUE_FLAGS.get(tool, set()), [], False
    for w in words[1:]:
        if skip:
            skip = False
        elif w in vals:
            skip = True
        elif not w.startswith("-"):
            out.append(w)
    return out


def _loose_one(words: list[str], reads: dict) -> tuple[str, list[str]] | None:
    """(read_id, args) for one command that is an allowlisted check in another spelling."""
    while words and (words[0] == "sudo" or re.fullmatch(r"\w+=\S*", words[0])):
        words = words[1:]
    if not words:
        return None
    tool, pos = words[0].rsplit("/", 1)[-1], None
    hit = None
    if tool == "systemctl":
        pos = _positional(words, tool)
        if len(pos) == 2 and pos[0] == "status":
            hit = ("systemctl_user_status" if "--user" in words else "systemctl_status", [pos[1]])
    elif tool == "ping":
        pos = _positional(words, tool)
        if len(pos) == 1:
            hit = ("ping_once", pos)
    elif tool == "curl":
        pos = _positional(words, tool)
        if len(pos) == 1:
            url = pos[0]
            m = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/api/tags", url)
            if m:
                hit = ("ollama_tags", [m.group(1)])
            elif url.startswith("https://"):
                host = url[8:]
                if re.fullmatch(r"[\w.-]+(:\d+)?/?", host):
                    hit = ("https_page", [host.rstrip("/")])
            else:
                rest = url[7:] if url.startswith("http://") else url
                if re.fullmatch(r"[\w.-]+(:\d+)?(/\S*)?", rest) and "." in rest.split("/")[0]:
                    hit = ("http_get", [rest])
    elif tool == "dig":
        pos = _positional(words, tool)
        server = [w for w in pos if w.startswith("@")]
        names = [w for w in pos if not w.startswith("@") and not w.startswith("+")]
        if len(server) == 1 and len(names) == 1:
            hit = ("dns_query", [server[0][1:], names[0]])
    elif re.fullmatch(r"python3(\.\d+)?", tool) and len(words) >= 3:
        if words[1] == "-c":
            m = re.fullmatch(r"\s*import\s+([A-Za-z_][\w.]*)\s*(;.*)?", words[2], re.S)
            if m and len(words) == 3:
                hit = ("py_import", [m.group(1)])
        elif words[1:4] == ["-m", "pip", "show"] and len(words) == 5:
            hit = ("pip_show", [words[4]])
    elif tool in ("pip", "pip3") and len(words) == 3 and words[1] == "show":
        hit = ("pip_show", [words[2]])
    if not hit or hit[0] not in reads:
        return None
    spec = reads[hit[0]]
    if spec.get("trivial") or spec.get("target", "local") not in ("local", "job"):
        return None
    return hit


def match_check(cmd: str, exit_code, reads: dict) -> tuple[str, list[str]] | None:
    """The allowlisted check this call's exit code belongs to, exact or in another spelling."""
    exact = match_read(cmd, reads)
    if exact:
        return exact
    split = _segments(cmd)
    if not split:
        return None
    segs, join = split
    if len(segs) == 1 or join == ";":
        return _loose_one(segs[-1], reads)
    if join == "&&" and exit_code == 0:                   # every command passed, the last check among them
        for words in reversed(segs):
            hit = _loose_one(words, reads)
            if hit:
                return hit
    return None


def interpret(records: list[dict], cfg) -> dict | None:
    """
    Work out kind, key, fork and finish for a terminal session. Returns
    {kind, key, artifact, family, records, check, fork_step, evidence_step, reason} or None.
    `records` are the trace's records (calls in order); the returned records are a new list with read ids
    marked and the fork and finish records put in.
    """
    reads = cfg["reads"]
    kinds = cfg["job_kinds"]
    calls = [dict(r) for r in records if r.get("kind") == "call"]
    for c in calls:
        cmd = command_of(c)
        hit = match_check(cmd, c.get("exit"), reads) if cmd else None
        if hit:
            c["read_id"], c["read_args"] = hit
    # every check signature: the same read with the same arguments, in order
    sigs: dict[tuple, list[dict]] = {}
    for c in calls:
        if c.get("read_id") in KIND_OF_READ:
            sigs.setdefault((c["read_id"], tuple(c["read_args"])), []).append(c)
    best = None
    for (rid, args), runs in sigs.items():
        kind = KIND_OF_READ[rid]
        if kind not in kinds or not kinds[kind].get("stable"):
            continue
        first_fail = next((r for r in runs if _failed(r)), None)
        if not first_fail:
            continue
        passed = next((r for r in runs if r["step"] > first_fail["step"] and not _failed(r)), None)
        if not passed:
            continue
        # a still-failing rerun of the check after some other command was tried: the abandoned path
        killer = None
        for r in runs:
            if first_fail["step"] < r["step"] < passed["step"] and _failed(r):
                tried = [c for c in calls if first_fail["step"] < c["step"] < r["step"] and not c.get("read_id")]
                if tried:
                    killer = r
        if not killer:
            continue
        span = passed["step"] - first_fail["step"]
        if best is None or span > best["span"]:
            best = {"rid": rid, "args": list(args), "kind": kind, "first": first_fail, "killer": killer, "passed": passed, "span": span}
    if not best:
        return None
    family = kinds[best["kind"]].get("tool_family", "shell")
    artifact = best["args"][0] if best["args"] else best["rid"]
    key = make_key(best["kind"], family, artifact, best["first"].get("output") or "")
    out = []
    by_step = {c["step"]: c for c in calls}
    for r in records:
        if r.get("kind") == "call":
            out.append(by_step.get(r["step"], r))
            if r["step"] == best["killer"]["step"]:
                out.append({"kind": "fork", "step": r["step"], "at_step": r["step"],
                            "reason": f"{best['rid']} still failing after the attempt before it"})
        elif r.get("kind") not in ("fork", "finish"):
            out.append(r)
    out.append({"kind": "finish", "step": best["passed"]["step"], "status": "success", "evidence_step": best["passed"]["step"]})
    return {
        "kind": best["kind"], "key": key, "artifact": artifact, "family": family, "records": out,
        "check": [best["rid"], best["args"]], "fork_step": best["killer"]["step"], "evidence_step": best["passed"]["step"],
        "reason": f"{best['rid']} {' '.join(best['args'])} failed at step {best['first']['step']}, still failed at "
                  f"{best['killer']['step']} after an attempt, passed at {best['passed']['step']}",
    }
