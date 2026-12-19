#!/usr/bin/env python3
"""claude-explorer — find, triage and dispatch Claude Code (and opencode) work across your machines.

Hosts are discovered with `tailscale status --json` (or given with --hosts). Each Linux host is read
over SSH by piping a small stdlib-only Python script to `python3 -` (nothing is installed remotely);
the local machine is read directly.

    claude-explorer               Claude Code and opencode sessions on every host, grouped by how to finish them
    claude-explorer todo          ... as Todoist tasks, with points for finishing them
    claude-explorer dispatch      hand Todoist tasks labelled @claude to Claude Code agents
    claude-explorer videos        gather the screen recordings of a terminal into one folder
    claude-explorer move          move these sessions (and their folders) to another host
    claude-explorer export        claude.ai conversations, grouped by topic, from its data export
    claude-explorer web           the triage in a web browser, on http://localhost:8768/

Required Notice: Copyright 2026 Thibault JY Derrien (https://github.com/tjyderrien)
Licensed under PolyForm Noncommercial 1.0.0 (see LICENSE.md); commercial use needs a separate license.
"""
import argparse
import base64
import calendar
import concurrent.futures as cf
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

CONFIG_PATH = os.path.expanduser("~/.config/claude-explorer.json")
LEGACY_CONFIG = os.path.expanduser("~/.config/tailmon.json")  # read first; CONFIG_PATH overrides it
STATE_DIR = os.path.expanduser("~/.local/state/claude-explorer")
LEGACY_STATE = os.path.expanduser("~/.local/state/tailmon")
DEFAULT_CONFIG = {
    # SSH user per hostname; hosts not listed use "default_user"
    # (null: whatever ssh picks, i.e. ~/.ssh/config or your local username).
    "users": {},
    "default_user": None,
    # SSH private key passed with -i; null: ssh's usual keys / agent.
    "identity": None,
    # Hostnames never contacted.
    "exclude": [],
    # Regexes on a session's folder or first request; matching sessions are hidden.
    "claude_exclude": [],
    # `todo`: Todoist API token (or set TODOIST_API_TOKEN) and the project its tasks go to.
    "todoist_token": None,
    "todoist_project": "Claude sessions",
    # Claude accounts (e.g. seats of a Team plan): name -> config dir, logged in once per host with
    # `CLAUDE_CONFIG_DIR=<dir> claude`. ~/.claude is always included, as "default" unless named here.
    "claude_accounts": {},
    # `dispatch`: Todoist label and project that hand a task to an agent, and how many agents may run at once.
    "dispatch_label": "claude",
    "dispatch_project": "Claude-Tasks",
    "dispatch_max": 3,  # per account
    # Hours an account is left alone after one of its agents hit the usage limit.
    "dispatch_rest_hours": 1.0,
    # Hosts where agents get a restricted shell: hostname -> true (SHELL_COMMANDS) or a list of command
    # prefixes. Elsewhere agents have no shell at all.
    "dispatch_shell": {},
    # Give a task the due date "today" when its report is posted (unless it already has one), so it shows
    # up in Todoist's Today view and reminders.
    "dispatch_due_today": True,
}
# `dispatch_shell: true`: SLURM plus read-only file commands and harmless setup.
SHELL_COMMANDS = ["sbatch", "squeue", "sacct", "sinfo", "scontrol show job",
                  "ls", "cat", "head", "tail", "grep", "wc", "diff", "mkdir", "cp", "scp"]
# Refused even if a prefix above would let them through.
SHELL_DENY = ["rm", "mv", "scancel", "sudo", "ssh", "curl", "wget", "chmod", "git push"]


# ---------------------------------------------------------------------------------------------
# Hosts
# ---------------------------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    for path in (LEGACY_CONFIG, CONFIG_PATH):
        if os.path.exists(path):
            with open(path) as f:
                cfg.update({k: v for k, v in json.load(f).items() if k in DEFAULT_CONFIG})
    return cfg


def shell_for(cfg, host):
    """Command prefixes an agent may run on host; empty: no shell."""
    allowed = {k.lower(): v for k, v in cfg["dispatch_shell"].items()}.get(host.lower())
    return list(SHELL_COMMANDS) if allowed is True else list(allowed or [])


def migrate_state():
    """Copy todo/dispatch state written by `tailmon todo|dispatch` the first time."""
    if os.path.isdir(STATE_DIR) or not os.path.isdir(LEGACY_STATE):
        return
    os.makedirs(STATE_DIR)
    for name in ("todo.json", "dispatch.json"):
        if os.path.exists(os.path.join(LEGACY_STATE, name)):
            shutil.copy2(os.path.join(LEGACY_STATE, name), os.path.join(STATE_DIR, name))


def discover():
    """Return (self_node, [peer nodes]) from tailscale; each node is a dict."""
    st = json.loads(subprocess.run(["tailscale", "status", "--json"], check=True,
                                   stdout=subprocess.PIPE).stdout)

    def node(p):
        return {"name": p["DNSName"].split(".")[0] or p["HostName"], "dns": p["DNSName"].rstrip("."),
                "ip": (p.get("TailscaleIPs") or [None])[0], "os": p.get("OS", ""), "online": p.get("Online", False)}
    return node(st["Self"]), [node(p) for p in (st.get("Peer") or {}).values()]


def targets_for(cfg, only=None, oses=("linux",)):
    """Return ([(node, is_self)], [skipped nodes]); peers whose OS isn't in `oses` are skipped."""
    try:
        me, peers = discover()
    except (OSError, subprocess.CalledProcessError, ValueError):
        if not only:
            sys.exit("claude-explorer: tailscale isn't available; name the hosts with --hosts")
        # Without Tailscale: plain ssh names, as in ~/.ssh/config.
        local = os.uname().nodename.split(".")[0]
        return [({"name": h, "dns": None, "ip": None, "os": "linux", "online": True}, h == local)
                for h in sorted(only)], []
    targets, skipped = [(me, True)], []
    for p in peers:
        if only and p["name"] not in only:
            continue
        if p["name"] in cfg["exclude"]:
            continue
        if p["os"] not in oses or not p["online"]:
            skipped.append(p)
            continue
        targets.append((p, False))
    if only:
        targets = [t for t in targets if t[0]["name"] in only]
    return targets, skipped


COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text, pct):
    if not COLOR or pct is None:
        return text
    code = "31" if pct >= 90 else "33" if pct >= 70 else "32"
    return "\033[%sm%s\033[0m" % (code, text)


def bar(pct, width=10):
    filled = int(round(pct / 100.0 * width))
    return c("\u2588" * filled + "\u00b7" * (width - filled), pct)


# ---------------------------------------------------------------------------------------------
# Claude Code and opencode sessions: a stdlib-only worker summarizes ~/.claude and opencode's database on
# each host, in the same form; triage happens here and doesn't care which tool a session belongs to.
# ---------------------------------------------------------------------------------------------
# Shared by the workers below: reading opencode's session database (one SQLite file per host).
OPENCODE_LIB = r'''
import os, shutil, tempfile

OC_DATA = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "opencode")
OC_DB = os.path.join(OC_DATA, "opencode.db")

def oc_read(query):
    """query(connection) on opencode's database, read-only; None when this host has none."""
    if not os.path.exists(OC_DB):
        return None
    import sqlite3
    try:
        db = sqlite3.connect("file:%s?mode=ro" % OC_DB, uri=True, timeout=10)
        try:
            return query(db)
        finally:
            db.close()
    except sqlite3.OperationalError:
        # E.g. a full disk: SQLite can't make its -shm file. Read a copy, in memory if possible.
        tmp = tempfile.mkdtemp(dir="/dev/shm" if os.access("/dev/shm", os.W_OK) else None)
        try:
            for suffix in ("", "-wal"):
                if os.path.exists(OC_DB + suffix):
                    shutil.copy(OC_DB + suffix, os.path.join(tmp, "opencode.db" + suffix))
            db = sqlite3.connect(os.path.join(tmp, "opencode.db"))
            try:
                return query(db)
            finally:
                db.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
'''

CLAUDE_AGENT = OPENCODE_LIB + r'''
import calendar, glob, json, os, re, subprocess, sys, time

DAYS = float(sys.argv[1])
CONFIGS = sys.argv[2:] or ["~/.claude"]
HOME = os.path.expanduser("~")
NOISE = ("<command", "<local-command", "<system", "<bash-", "<task-notification",
         "[Request interrupted", "Caveat:", "This session is being continued")

def text_of(row):
    content = (row.get("message") or {}).get("content")
    if isinstance(content, str):
        return content, False, False
    parts, has_tool_use, has_tool_result = [], False, False
    for block in content or []:
        kind = block.get("type")
        if kind == "text":
            parts.append(block.get("text", ""))
        elif kind == "tool_use":
            has_tool_use = True
        elif kind == "tool_result":
            has_tool_result = True
    return "\n".join(parts), has_tool_use, has_tool_result

def live_sessions(config):
    """Session id -> registry entry, for processes that are still alive."""
    live = {}
    for path in glob.glob(os.path.join(os.path.expanduser(config), "sessions/*.json")):
        try:
            with open(path) as f:
                entry = json.load(f)
            os.kill(int(entry["pid"]), 0)
        except (OSError, ValueError, KeyError):
            continue
        live[entry.get("sessionId")] = entry
    return live

_git_cache = {}

def git_state(cwd):
    if cwd in _git_cache:
        return _git_cache[cwd]
    state = None
    if cwd and os.path.isdir(cwd) and os.path.realpath(cwd) != os.path.realpath(HOME):
        try:
            out = subprocess.run(["git", "-C", cwd, "status", "-sb", "--porcelain"], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True, timeout=20)
            if out.returncode == 0:
                lines = out.stdout.splitlines()
                branch = lines[0][3:] if lines else ""
                ahead = re.search(r"(?:ahead|devant) (\d+)", branch)
                state = {"branch": branch.split("...")[0], "dirty": len(lines) - 1,
                         "ahead": int(ahead.group(1)) if ahead else 0, "upstream": "..." in branch}
        except (OSError, subprocess.SubprocessError):
            pass
    _git_cache[cwd] = state
    return state

def summarize(path, live):
    prompts, last_reply, title, cwd = [], "", "", ""
    first_ts = last_ts = ""
    last_kind = None  # "reply", "tool_use", "tool_result", "prompt"
    with open(path, errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "summary":
                title = row.get("summary") or title
            title = row.get("customTitle") or row.get("aiTitle") or title
            if row.get("type") not in ("user", "assistant") or row.get("isSidechain"):
                continue
            cwd = row.get("cwd") or cwd
            if row.get("timestamp"):
                first_ts = first_ts or row["timestamp"]
                last_ts = row["timestamp"]
            text, tool_use, tool_result = text_of(row)
            text = text.strip()
            if row["type"] == "user":
                if tool_result:
                    last_kind = "tool_result"
                elif text and not row.get("isMeta") and not text.startswith(NOISE):
                    prompts.append(re.sub(r"\s+", " ", text))
                    last_kind = "prompt"
            else:
                if text:
                    last_reply, last_kind = text, "reply"
                if tool_use:
                    last_kind = "tool_use"
    if not prompts:
        return None
    sid = os.path.basename(path)[:-6]
    entry = live.get(sid)
    return {
        "tool": "claude", "id": sid, "path": path, "cwd": cwd, "title": title,
        "start": first_ts, "end": last_ts or time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(os.path.getmtime(path))),
        "prompts": len(prompts), "first_prompt": prompts[0][:400],
        "last_prompt": prompts[-1][:400], "last_reply": last_reply[-1500:], "last_kind": last_kind,
        "live": {"pid": entry["pid"], "status": entry.get("status"), "name": entry.get("name"),
                 "kind": entry.get("kind")} if entry else None,
        "git": git_state(cwd),
    }

cutoff = time.time() - DAYS * 86400
sessions = []
for config in CONFIGS:
    live = live_sessions(config)
    for path in glob.glob(os.path.join(os.path.expanduser(config), "projects/*/*.jsonl")):
        try:
            if os.path.getmtime(path) < cutoff:
                continue
            summary = summarize(path, live)
        except OSError:
            continue
        if summary:
            summary["config"] = config
            sessions.append(summary)

def oc_processes():
    """Running opencode processes (Linux): pid, folder, start time in ms, session given with -s, server?"""
    found = []
    try:
        with open("/proc/stat") as f:
            boot = next(int(line.split()[1]) for line in f if line.startswith("btime"))
    except (OSError, StopIteration):
        return found
    for proc in glob.glob("/proc/[0-9]*"):
        try:
            with open(proc + "/cmdline", errors="replace") as f:
                args = [a for a in f.read().split("\0") if a]
            names = [os.path.basename(a) for a in args[:2]]
            if "opencode" not in names:
                continue
            args = args[names.index("opencode") + 1:]
            if args and args[0] in ("export", "import", "db", "session", "stats", "models", "auth", "upgrade"):
                continue
            cwd = os.readlink(proc + "/cwd")
            with open(proc + "/stat") as f:
                ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            continue
        sid = None
        for i, a in enumerate(args):
            if a in ("-s", "--session") and i + 1 < len(args):
                sid = args[i + 1]
            elif a.startswith("--session="):
                sid = a.split("=", 1)[1]
        if args and args[0] != "run" and os.path.isdir(os.path.join(cwd, args[0])):
            cwd = os.path.realpath(os.path.join(cwd, args[0]))  # `opencode some/project`
        found.append({"pid": int(os.path.basename(proc)), "cwd": cwd, "sid": sid,
                      "start": (boot + ticks / float(os.sysconf("SC_CLK_TCK"))) * 1000,
                      "server": bool(args) and args[0] in ("serve", "web")})
    return found

def oc_runs():
    """opencode's log: each process writes under its own run id. Run id -> when and in which folder it began,
    the sessions it worked on (latest last), and those it is working on."""
    runs = {}
    for path in sorted(glob.glob(os.path.join(OC_DATA, "log", "*.log"))):
        with open(path, errors="replace") as f:
            for line in f:
                m = re.match(r"timestamp=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d{3})Z .*?\brun=(\w+) (.*)", line)
                if not m:
                    continue
                run = runs.get(m.group(3))
                if run is None:
                    first = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) * 1000 + int(m.group(2))
                    run = runs[m.group(3)] = {"first": first, "cwd": None, "worked": [], "looping": set()}
                text = m.group(4)
                if run["cwd"] is None and text.startswith('message="creating instance" directory='):
                    run["cwd"] = text.split(" directory=", 1)[1].strip().strip('"')
                s = re.search(r"\bsession\.id=(ses_\w+)", text) or re.match(r"message=created id=(ses_\w+)", text)
                if not s:
                    continue
                sid = s.group(1)
                if sid in run["worked"]:
                    run["worked"].remove(sid)
                run["worked"].append(sid)
                if text.startswith("message=loop "):
                    run["looping"].add(sid)
                elif text.startswith(('message="exiting loop"', "message=cancel")):
                    run["looping"].discard(sid)
    return runs

def oc_match(procs, runs):
    """pid -> run id, only where one single run fits (same folder, begun as the process started)."""
    fits = {}
    for p in procs:
        fits[p["pid"]] = set(
            k for k, r in runs.items() if -5000 <= r["first"] - p["start"] <= 30000 and
            (p["server"] or (r["cwd"] and os.path.realpath(r["cwd"]) == os.path.realpath(p["cwd"]))))
    matched = {}
    while True:
        # A run that fits two processes is nobody's until one of them is settled by another run.
        sure = [(pid, next(iter(ks))) for pid, ks in fits.items() if len(ks) == 1 and
                sum(1 for other in fits.values() if ks <= other) == 1]
        if not sure:
            return matched
        for pid, k in sure:
            matched[pid] = k
            del fits[pid]

def oc_live(rows, parents):
    """(session id -> process, session id -> pid that may have it open). Nothing is guessed: a process whose
    run can't be told makes every session it could have open a "maybe", and a warning."""
    live, maybe = {}, {}
    procs = oc_processes()
    runs = oc_runs() if procs else {}
    matched = oc_match(procs, runs)

    def top(sid):  # a subagent's session counts as its parent
        while parents.get(sid):
            sid = parents[sid]
        return sid

    for p in procs:
        run = runs.get(matched.get(p["pid"]))
        if run:
            p["looping"] = set(top(x) for x in run["looping"])
            last = run["worked"][-1] if run["worked"] else p["sid"]
            for sid in p["looping"] | (set([top(last)]) if last and not p["server"] else set()):
                live[sid] = p
            continue
        could = [r["id"] for r in rows if r["id"] == p["sid"] or r["updated"] >= p["start"] and
                 (p["server"] or os.path.realpath(r["cwd"]) == os.path.realpath(p["cwd"]))]
        for sid in could:
            maybe[sid] = p["pid"]
        if could:
            warnings.append("can't tell which session opencode pid %d has open in %s: %s" % (
                p["pid"], p["cwd"], ", ".join(x[:12] for x in could)))
    return live, dict((k, v) for k, v in maybe.items() if k not in live)

def oc_iso(ms):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000.0)) + ".%03dZ" % (ms % 1000)

def oc_summarize(db, r, proc, maybe):
    parts = {}
    for mid, data in db.execute("SELECT message_id, data FROM part WHERE session_id = ? ORDER BY time_created, id",
                                (r["id"],)):
        parts.setdefault(mid, []).append(json.loads(data))
    prompts, last_reply, last_kind, limit, busy, last_ts = [], "", None, False, False, r["created"]
    shell = False  # `!command` typed by the user: recorded as a message pair, but the model did nothing
    for mid, created, data in db.execute("SELECT id, time_created, data FROM message WHERE session_id = ? "
                                         "ORDER BY time_created, id", (r["id"],)):
        msg = json.loads(data)
        own = parts.get(mid, [])
        done = (msg.get("time") or {}).get("completed")
        last_ts = max(last_ts, done or created)
        texts = [p for p in own if p.get("type") == "text" and (p.get("text") or "").strip()]
        if msg.get("role") == "user":
            text = "\n".join(p["text"] for p in texts if not p.get("synthetic") and not p.get("ignored")).strip()
            shell = bool(texts) and not text
            if text:
                prompts.append(re.sub(r"\s+", " ", text))
                last_kind, limit = "prompt", False
            busy = bool(text) and bool(proc) and r["id"] in proc["looping"] and time.time() * 1000 - created < 300000
            continue
        if shell:
            continue
        error, limit = msg.get("error") or {}, False
        for p in own:
            if p.get("type") == "text" and (p.get("text") or "").strip():
                last_reply, last_kind = p["text"].strip(), "reply"
            elif p.get("type") == "tool":
                last_kind = "tool_use"
        busy = not done and not error and bool(proc) and created >= proc["start"]
        if error or not done:
            last_kind = "tool_use"  # cut off, whatever it had already written
        if error and error.get("name") != "MessageAbortedError":
            last_reply = str((error.get("data") or {}).get("message") or error.get("name"))
            limit = bool(re.search(r"(usage|rate).?limit|quota|insufficient (credit|balance)|\b429\b", last_reply, re.I))
        asked = [p for p in own if p.get("tool") == "question" and (p.get("state") or {}).get("status") == "running"]
        if busy and asked:  # waiting for an answer, not working
            questions = ((asked[-1]["state"].get("input") or {}).get("questions")) or []
            last_reply = " ".join(str(q.get("question", "")) for q in questions if isinstance(q, dict)).strip()
            last_reply = last_reply.rstrip("?") + "?"
            last_kind, busy = "reply", False
    if not prompts:
        return None
    title = r["title"] or ""
    return {
        "tool": "opencode", "id": r["id"], "path": OC_DB, "cwd": r["cwd"], "config": None,
        "title": "" if re.match(r"(New|Child) session - \d{4}-", title) else title,
        "start": oc_iso(r["created"]), "end": oc_iso(last_ts),
        "prompts": len(prompts), "first_prompt": prompts[0][:400],
        "last_prompt": prompts[-1][:400], "last_reply": last_reply[-1500:], "last_kind": last_kind,
        "limit": limit, "archived": bool(r["archived"]),
        "live": {"pid": proc["pid"], "status": "busy" if busy else "idle", "name": None,
                 "kind": "server" if proc["server"] else "interactive"} if proc else None,
        "maybe_live": maybe,  # pid of a process that may have it open
        "git": git_state(r["cwd"]),
    }

def oc_sessions(db):
    # Subagents' sessions have a parent, and are part of it.
    rows = [dict(zip(("id", "cwd", "title", "created", "updated", "archived"), row)) for row in db.execute(
        "SELECT id, directory, title, time_created, time_updated, time_archived FROM session "
        "WHERE parent_id IS NULL AND time_updated >= ? ORDER BY time_updated DESC", (cutoff * 1000,))]
    live, maybe = oc_live(rows, dict(db.execute("SELECT id, parent_id FROM session")))
    return [s for s in (oc_summarize(db, r, live.get(r["id"]), maybe.get(r["id"])) for r in rows) if s]

warnings = []
try:
    sessions += oc_read(oc_sessions) or []
except Exception as e:  # never lose the Claude sessions over this
    warnings.append("opencode sessions not read: %s" % e)
def claude_users():
    """Other users of Claude Code here. Their files are private, so only what anyone can see: the owner and
    time of their /tmp/claude-<uid> folder, and their running claude processes."""
    import pwd
    me, users = os.getuid(), {}
    def entry(uid):
        return users.setdefault(uid, {"uid": uid, "running": 0, "last": 0, "since": None})
    for d in glob.glob("/tmp/claude-*"):
        try:
            st = os.stat(d)
        except OSError:
            continue
        if os.path.isdir(d) and st.st_uid != me:
            u = entry(st.st_uid)
            u["last"] = max(u["last"], st.st_mtime)
    try:
        with open("/proc/stat") as f:
            boot = next(int(line.split()[1]) for line in f if line.startswith("btime"))
    except (OSError, StopIteration):
        boot = None
    if boot is not None:  # Linux
        hz = os.sysconf("SC_CLK_TCK")
        for proc in glob.glob("/proc/[0-9]*"):
            try:
                uid = os.stat(proc).st_uid
                if uid == me:
                    continue
                with open(proc + "/cmdline", "rb") as f:
                    args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
                if not args or not (os.path.basename(args[0]) == "claude" or "/claude/" in args[0]
                                    or any(a.endswith("@anthropic-ai/claude-code/cli.js") for a in args[1:3])):
                    continue
                with open(proc + "/stat") as f:
                    started = boot + int(f.read().rsplit(")", 1)[1].split()[19]) / float(hz)
            except (OSError, ValueError, IndexError):
                continue
            u = entry(uid)
            u["running"] += 1
            u["since"] = min(u["since"] or started, started)
            u["last"] = max(u["last"], started)
    else:  # macOS
        try:
            out = subprocess.run(["ps", "-A", "-o", "uid=,comm="], stdout=subprocess.PIPE,
                                 universal_newlines=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        for line in out.splitlines():
            uid, _, comm = line.strip().partition(" ")
            if uid.isdigit() and int(uid) != me and os.path.basename(comm.strip()) == "claude":
                entry(int(uid))["running"] += 1
    for u in users.values():
        try:
            u["user"] = pwd.getpwuid(u["uid"]).pw_name
        except KeyError:
            u["user"] = "uid %d" % u["uid"]
    return sorted(users.values(), key=lambda u: -u["last"])

try:
    import pwd
    me_name = pwd.getpwuid(os.getuid()).pw_name
except (ImportError, KeyError):
    me_name = os.environ.get("USER", "")
try:
    others = claude_users()
except Exception as e:
    others = []
    warnings.append("other users not read: %s" % e)
json.dump({"home": HOME, "user": me_name, "others": others, "sessions": sessions, "warnings": warnings}, sys.stdout)
'''

DEFAULT_CLAUDE = "~/.claude"
# Session state, in report order; the first matching rule in classify() wins.
CLAUDE_STATES = [
    ("RUNNING", "Running now"),
    ("INPUT", "Needs your input"),
    ("LIMIT", "Cut off by usage limit"),
    ("INTERRUPTED", "Stopped mid-task"),
    ("UNFINISHED", "Announced more work, never reported back"),
    ("GIT", "Done, but git work not committed/pushed"),
    ("OPEN", "Idle session still open"),
    ("DONE", "Done"),
]
# How to finish a session, in report order (quickest first).
CLAUDE_METHODS = [
    ("COMMAND", "Run a command yourself"),
    ("GIT", "Commit / push git"),
    ("ANSWER", "Answer the session"),
    ("RESTART", "Restart the task in a new session"),
    ("WAIT", "Running, just wait"),
    ("CLOSE", "Idle, can be closed"),
    ("DONE", "Done"),
]
LIMIT_RE = re.compile(r"hit your (session|usage) limit|usage limit", re.I)
ASK_RE = re.compile(
    r"\?\s*$|\b(want me to|do you want|would you like|shall I|tell me (which|if|when)|"
    r"let me know|or say which|which do you prefer|can you run|run it yourself|"
    r"voulez-vous|veux-tu|tu veux|pouvez-vous|peux-tu)\b", re.I)
BYE_RE = re.compile(r"^\W*(thanks|thank you|merci|ok|okay)?\W*(good ?bye|bye|à plus|ciao)?\W*$", re.I)
PROMISE_RE = re.compile(
    r"\b(I'll report back|I will report|next I'll|now I'm|I'm checking|still running|"
    r"running in the background|when it finishes|once it finishes|I'll wait|waiting for|"
    r"en cours|je reviens)\b", re.I)
CMD_RE = re.compile(r"(^|\n)\s*`*! \S|run (it|this|these|them) yourself|in your own terminal|"
                    r"you need to run|dans votre propre terminal|lance[rz]? (cette|la) commande", re.I)


def claude_accounts(cfg):
    """Account name -> Claude config dir; ~/.claude is always one of them."""
    accounts = dict(cfg["claude_accounts"])
    if DEFAULT_CLAUDE not in accounts.values():
        accounts = dict([("default", DEFAULT_CLAUDE)] + list(accounts.items()))
    return accounts


def resume_cmd(config, sid=""):
    # ~/.claude is the default: setting CLAUDE_CONFIG_DIR to it would also move ~/.claude.json.
    env = "" if config in (None, DEFAULT_CLAUDE) else "CLAUDE_CONFIG_DIR=%s " % config
    return ("%sclaude --resume %s" % (env, sid)).strip()


def resume_session(s, pick=False):
    """Command that reopens a session from its folder (pick: Claude Code's own chooser will do)."""
    if s.get("tool") == "opencode":
        return "opencode --session " + s["id"]
    return resume_cmd(s.get("config"), "" if pick else s["id"])


def short_id(s):
    """Enough of the id to tell sessions apart: opencode's all start with "ses_"."""
    return s["id"][:12 if s.get("tool") == "opencode" else 8]


def claude_cmd(node, cfg, is_self, days):
    return remote_python(node, cfg, is_self, [str(days)] + list(claude_accounts(cfg).values()))


def claude_on_host(node, cfg, is_self, days):
    try:
        r = subprocess.run(claude_cmd(node, cfg, is_self, days), input=CLAUDE_AGENT, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=180)
    except subprocess.TimeoutExpired:
        return {"node": node["name"], "error": "timeout"}
    if r.returncode != 0:
        err = (r.stderr.strip().splitlines() or ["exit %d" % r.returncode])[-1]
        return {"node": node["name"], "error": err[:160]}
    try:
        return dict(json.loads(r.stdout), node=node["name"])
    except ValueError:
        return {"node": node["name"], "error": "unreadable output"}


def claude_classify(s):
    live, git = s.get("live"), s.get("git") or {}
    reply = s["last_reply"]
    if live and live.get("status") == "busy":
        return "RUNNING"
    if s.get("archived"):
        return "DONE"
    if s.get("limit") or LIMIT_RE.search(reply[-300:]):
        return "LIMIT"
    if s["last_kind"] == "prompt" and BYE_RE.search(s["last_prompt"]):
        return "DONE"
    if s["last_kind"] in ("tool_use", "tool_result", "prompt") and not live:
        return "INTERRUPTED"
    tail = reply[-600:]
    if ASK_RE.search(tail):
        return "INPUT"
    if PROMISE_RE.search(tail):
        return "UNFINISHED"
    if git.get("ahead") or git.get("dirty"):
        return "GIT"
    return "OPEN" if live else "DONE"


def claude_method(s):
    state, live = s["state"], s.get("live")
    if state == "RUNNING":
        return "WAIT"
    if state in ("LIMIT", "INTERRUPTED", "UNFINISHED"):
        return "ANSWER" if live else "RESTART"
    if state == "INPUT":
        return "COMMAND" if CMD_RE.search(s["last_reply"][-1500:].replace("*", "")) else "ANSWER"
    if state == "GIT":
        return "GIT"
    return "CLOSE" if state == "OPEN" else "DONE"


def claude_dedupe(sessions):
    """Resumed/forked sessions repeat the same first prompt; keep the most recent."""
    groups = {}
    for s in sessions:
        groups.setdefault((s["node"], s.get("tool"), s["first_prompt"][:200]), []).append(s)
    kept = []
    for group in groups.values():
        latest = max(group, key=lambda s: s["end"])
        latest["live"] = latest.get("live") or next((s["live"] for s in group if s.get("live")), None)
        kept.append(latest)
    return kept


def one_line(text, limit):
    text = re.sub(r"\s+", " ", re.sub(r"[*`#|]", "", text)).strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def ago(ts):
    try:
        then = calendar.timegm(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S"))  # session timestamps are UTC
    except ValueError:
        return "?"
    days = (time.time() - then) / 86400
    return "%dh" % (days * 24) if days < 1 else "%dd" % days


def gist(s):
    """The part of the last reply that says what is pending."""
    sentences = re.split(r"(?<=[.?!:])\s+", re.sub(r"\s+", " ", s["last_reply"]).strip())
    if s["state"] == "INPUT":
        asks = [x for x in sentences if ASK_RE.search(x)]
        return asks[-1] if asks else sentences[-1]
    if s["state"] in ("LIMIT", "INTERRUPTED"):
        return "Last request: " + s["last_prompt"]
    return " ".join(sentences[-2:])


def git_note(git):
    bits = []
    if git.get("ahead"):
        bits.append("%d commit(s) not pushed" % git["ahead"])
    if git.get("dirty"):
        bits.append("%d uncommitted change(s)" % git["dirty"])
    if not git.get("upstream"):
        bits.append("no upstream")
    return "git %s: %s" % (git["branch"], ", ".join(bits))


def command_in(reply):
    """First shell command suggested in a reply (a `! cmd` line or a code block line)."""
    for line in reply.splitlines():
        line = line.strip().strip("`")
        if line.startswith("! "):
            return line[2:]
    for block in reversed(re.findall(r"```[a-z]*\n(.*?)```", reply, re.S)):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if lines:
            return lines[0]
    return ""


def next_step(s):
    how = s["method"]
    if how == "COMMAND":
        cmd = command_in(s["last_reply"])
        return ("$ " + cmd) if cmd else gist(s)
    if how == "GIT":
        return git_note(s.get("git") or {}).split(": ", 1)[-1]
    if how == "RESTART":
        return ("[%s] " % s["state"].lower()) + s["last_prompt"]
    if how in ("CLOSE", "DONE"):
        return s["title"] or s["first_prompt"]
    return gist(s)


def project(s):
    if os.path.realpath(s["cwd"] or s["home"]) == os.path.realpath(s["home"]):
        return "~ " + (s["title"] or s["first_prompt"])
    return os.path.basename(s["cwd"].rstrip("/"))


def matches_project(s, query):
    """Every word of query (any case) is in the session's project name or folder."""
    text = (project(s) + " " + (s["cwd"] or "")).lower()
    return all(w in text for w in query.lower().split())


def render_claude(sessions, show_all, by, markdown=False):
    if by == "host":
        groups = [(h, h) for h in sorted({s["node"] for s in sessions})]
        key_of = "node"
    else:
        groups, key_of = (CLAUDE_STATES, "state") if by == "state" else (CLAUDE_METHODS, "method")
    seen, unique = set(), []
    for s in sorted(sessions, key=lambda s: s["end"], reverse=True):
        if not show_all and s["method"] == "DONE":
            continue
        key = (s["node"], s["cwd"]) if s["method"] == "GIT" else s["id"]
        if key not in seen:  # one git row per folder
            seen.add(key)
            unique.append(s)
    rows = {s["id"]: [s["node"], short_id(s), project(s), ago(s["end"]), next_step(s)] for s in unique}
    head = ["Host", "Hash", "Project", "Last", "Next step"]
    w = [min(cap, max([len(head[i])] + [len(r[i]) for r in rows.values()])) for i, cap in enumerate([16, 12, 28, 4])]
    rest = max(30, shutil.get_terminal_size((140, 24)).columns - sum(w) - 10)
    fmt = "  %-{}s  %-{}s  %-{}s  %-{}s  %s".format(*w)
    order = [m for m, _ in CLAUDE_METHODS]
    lines = []
    for key, label in groups:
        group = [s for s in unique if s[key_of] == key]
        if not group:
            continue
        group.sort(key=lambda s: (order.index(s["method"]), s["end"]) if by == "host" else (s["node"], s["end"]))
        title = "%s (%d)" % (label, len(group))
        if markdown:
            lines += ["", "## " + title, "", "| " + " | ".join(head) + " |", "|---|---|---|---|---|"]
            lines += ["| " + " | ".join(one_line(x, 300).replace("|", "/") for x in rows[s["id"]]) + " |"
                      for s in group]
        else:
            lines += ["", title, fmt % tuple(head),
                      fmt % tuple("-" * n for n in w + [min(rest, 40)])]
            for s in group:
                r = rows[s["id"]]
                lines.append(fmt % (one_line(r[0], w[0]), r[1], one_line(r[2], w[2]), r[3], one_line(r[4], rest)))
    return "\n".join(lines)


def claude_sessions(cfg, only, days, hosts=None):
    """Classified sessions of every target host; returns (sessions, errors, skipped, targets). A host whose
    Claude sessions were read but not its opencode ones is in errors too, with "partial" set."""
    # Reading sessions works on macOS too (opencode's live processes are only seen on Linux).
    targets, skipped = targets_for(cfg, only, oses=("linux", "macOS"))
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        results = list(ex.map(lambda t: claude_on_host(t[0], cfg, t[1], days), targets))
    exclude = [re.compile(p, re.I) for p in cfg["claude_exclude"]]
    names = {d: n for n, d in claude_accounts(cfg).items()}
    sessions, errors = [], [r for r in results if "error" in r]
    errors += [{"node": r["node"], "error": w, "partial": True} for r in results for w in r.get("warnings", [])]
    for data in results:
        for s in data.get("sessions", []):
            if not any(p.search(s["cwd"]) or p.search(s["first_prompt"]) for p in exclude):
                sessions.append(dict(s, node=data["node"], home=data["home"], user=data.get("user"),
                                     account=names.get(s.get("config"), s.get("config"))))
        if hosts is not None and "error" not in data:
            hosts[data["node"]] = {"user": data.get("user"), "others": data.get("others", [])}
    sessions = claude_dedupe(sessions)
    for s in sessions:
        s["state"] = claude_classify(s)
        s["method"] = claude_method(s)
    return sessions, errors, skipped, targets


def claude_main(argv):
    ap = argparse.ArgumentParser(prog="claude-explorer",
                                 description="List the Claude Code and opencode sessions on every host and group them "
                                             "by how to finish them")
    ap.add_argument("--days", type=float, default=60, help="look back this many days (default %(default)g)")
    ap.add_argument("--hosts", help="comma-separated host names")
    ap.add_argument("--all", action="store_true", help="also list finished sessions")
    ap.add_argument("--by", choices=["method", "state", "host"], default="method",
                    help="group by how to finish it (default), session state, or host")
    ap.add_argument("--markdown", metavar="FILE", help="also write the report as Markdown to FILE")
    ap.add_argument("--json", action="store_true", help="print the raw session data as JSON")
    ap.add_argument("--project", action="append", default=[], metavar="WORDS",
                    help="only sessions whose project or folder has all these words (\"tail mon\"); repeatable")
    a = ap.parse_args(argv[1:])
    cfg = load_config()
    only = set(x for x in a.hosts.split(",") if x) if a.hosts else None
    sessions, errors, skipped, targets = claude_sessions(cfg, only, a.days)
    if a.project:
        sessions = [s for s in sessions if any(matches_project(s, q) for q in a.project)]

    if a.json:
        print(json.dumps({"sessions": sessions, "errors": errors,
                          "skipped": [p["name"] for p in skipped]}, indent=1))
    else:
        print("Sessions on %s (last %g days)" % (", ".join(n["name"] for n, _ in targets) or "no host", a.days))
        print(render_claude(sessions, a.all, a.by) or "\nnothing pending")
    if a.markdown:
        with open(os.path.expanduser(a.markdown), "w") as f:
            f.write("# Claude Code and opencode sessions — %s\n" % time.strftime("%Y-%m-%d %H:%M"))
            f.write(render_claude(sessions, a.all, a.by, markdown=True) + "\n")
    for r in errors:
        print("%s: ERROR: %s" % (r["node"], r["error"]), file=sys.stderr)
    if skipped:
        print("not checked: " + ", ".join(
            "%s (%s)" % (p["name"], p["os"] if p["online"] else "offline") for p in skipped), file=sys.stderr)


# ---------------------------------------------------------------------------------------------
# Todoist: one task per pending Claude session; finishing it (in Todoist or for real) earns points.
# ---------------------------------------------------------------------------------------------
TODOIST_API = os.environ.get("TODOIST_API_URL", "https://api.todoist.com/api/v1")
TODO_STATE = os.path.join(STATE_DIR, "todo.json")
# Points per way of finishing a session; RUNNING ("WAIT") and DONE sessions get no task.
TODO_POINTS = {"COMMAND": 10, "GIT": 10, "ANSWER": 15, "RESTART": 25, "CLOSE": 5}
TODO_VERBS = {"COMMAND": "Run", "GIT": "Commit/push", "ANSWER": "Answer", "RESTART": "Restart", "CLOSE": "Close"}
LEVEL_POINTS = 100


class TodoistError(Exception):
    pass


# Pauses between attempts when Todoist has a temporary problem (about 2 minutes in all).
RETRY_WAITS = (2, 5, 15, 30, 60)
RETRY_CODES = {408, 429, 500, 502, 503, 504}


def todoist(token, method, path, body=None):
    # The same request ID on every attempt, so Todoist can drop a repeat of a write it already did.
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "X-Request-Id": str(uuid.uuid4())}
    data = json.dumps(body).encode() if body is not None else None
    for attempt, wait in enumerate(RETRY_WAITS + (None,)):
        req = urllib.request.Request(TODOIST_API + path, method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            error = "HTTP %d %s" % (exc.code, exc.read()[:200].decode(errors="replace"))
            if exc.code not in RETRY_CODES:
                raise TodoistError("%s %s: %s" % (method, path, error))
            after = exc.headers.get("Retry-After", "")
            if wait is not None and after.isdigit():
                wait = max(wait, min(int(after), 300))
        except (urllib.error.URLError, OSError) as exc:  # network trouble, timeouts
            error = str(exc)
        if wait is None:
            raise TodoistError("%s %s: %s (gave up after %d attempts)" % (method, path, error, attempt + 1))
        print("Todoist: %s %s: %s; retrying in %ds" % (method, path, error, wait), file=sys.stderr)
        time.sleep(wait)


def todoist_all(token, path):
    """Follow next_cursor through a paginated listing."""
    items, cursor = [], None
    while True:
        sep = "&" if "?" in path else "?"
        page = todoist(token, "GET", path + (sep + "cursor=" + urllib.parse.quote(cursor) if cursor else ""))
        items += page.get("results", [])
        cursor = page.get("next_cursor")
        if not cursor:
            return items


def todo_project(token, name):
    for p in todoist_all(token, "/projects"):
        if p["name"] == name:
            return p["id"]
    return todoist(token, "POST", "/projects", {"name": name})["id"]


def todo_key(s):
    # One git task per folder, as in the report; otherwise one task per session.
    return "%s:%s" % (s["node"], s["cwd"] if s["method"] == "GIT" else s["id"])


def todo_task(s):
    content = "%s [%s] %s: %s" % (TODO_VERBS[s["method"]], s["node"], project(s), one_line(next_step(s), 200))
    description = "Folder: %s on %s\nResume: cd %s && %s\nWorth %d points (claude-explorer todo)" % (
        s["cwd"] or s["home"], s["node"], shlex.quote(s["cwd"] or s["home"]), resume_session(s, pick=True),
        TODO_POINTS[s["method"]])
    return content, description


def load_todo_state():
    try:
        with open(TODO_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"tasks": {}, "log": []}


def save_todo_state(state):
    os.makedirs(os.path.dirname(TODO_STATE), exist_ok=True)
    tmp = TODO_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, TODO_STATE)


def streak(log):
    """Consecutive days, ending today or yesterday, with at least one finished task."""
    days = {e["date"] for e in log}
    day = time.time()
    if time.strftime("%Y-%m-%d", time.localtime(day)) not in days:
        day -= 86400
    n = 0
    while time.strftime("%Y-%m-%d", time.localtime(day)) in days:
        n += 1
        day -= 86400
    return n


def render_score(state):
    total = sum(e["points"] for e in state["log"])
    today = time.strftime("%Y-%m-%d")
    level, into = divmod(total, LEVEL_POINTS)
    return "%d points (today %d)  level %d %s %d/%d  streak %d day(s)  %d task(s) open" % (
        total, sum(e["points"] for e in state["log"] if e["date"] == today), level + 1,
        bar(100.0 * into / LEVEL_POINTS), into, LEVEL_POINTS, streak(state["log"]), len(state["tasks"]))


def todo_sync(token, cfg, sessions, reachable, days, dry_run, partial=()):
    """Mirror pending sessions into Todoist; returns (state, [log entries earned now], [created], [closed]).
    partial: hosts whose opencode sessions couldn't be read."""
    state = load_todo_state()
    state.setdefault("dismissed", {})
    # A day of margin: a session a little younger than --days may have dropped out between two runs.
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - (days - 1) * 86400))
    pending = {todo_key(s): s for s in sorted(sessions, key=lambda s: s["end"])
               if s["method"] in TODO_POINTS}
    project_id = todo_project(token, cfg["todoist_project"]) if not dry_run else None
    open_ids = {t["id"] for t in todoist_all(token, "/tasks?project_id=" + project_id)} if not dry_run else None
    earned, created, closed = [], [], []

    def gone(key):
        """Not pending any more, and we did look: an unread session isn't a finished one."""
        host, what = key.split(":", 1)
        # A folder's git task may have come from an opencode session as well.
        unread = host in partial and what.startswith(("ses_", "/"))
        return key not in pending and host in reachable and not unread

    def award(key, task, why):
        entry = {"date": time.strftime("%Y-%m-%d"), "time": time.strftime("%H:%M"), "points": task["points"],
                 "what": task["content"], "how": why}
        earned.append(entry)
        state["log"].append(entry)
        del state["tasks"][key]

    for key, task in list(state["tasks"].items()):
        if dry_run:
            if gone(key):
                closed.append(task["content"])
            continue
        if task["id"] not in open_ids:
            # Gone from the project: ticked off in Todoist (points) or deleted there (none).
            t = todoist(token, "GET", "/tasks/" + task["id"])
            if t and t.get("checked") and not t.get("is_deleted"):
                award(key, task, "checked in Todoist")
            else:
                del state["tasks"][key]
                state["dismissed"][key] = True  # deleted in Todoist: don't add it back
        elif gone(key):
            todoist(token, "POST", "/tasks/%s/close" % task["id"])
            closed.append(task["content"])
            if task.get("end", "") < cutoff:
                del state["tasks"][key]  # older than --days, so not seen: not proof it was finished
            else:
                # The session no longer needs anything: it was finished outside Todoist.
                award(key, task, "finished in the session")
    state["dismissed"] = {k: v for k, v in state["dismissed"].items() if k in pending}
    for key, s in pending.items():
        if key in state["dismissed"]:
            continue
        content, description = todo_task(s)
        if key in state["tasks"]:
            task = state["tasks"][key]
            if task["content"] != content and not dry_run:
                todoist(token, "POST", "/tasks/" + task["id"], {"content": content, "description": description})
                task.update(content=content, points=TODO_POINTS[s["method"]])
            task["end"] = s["end"]
            continue
        created.append(content)
        if not dry_run:
            t = todoist(token, "POST", "/tasks", {"content": content, "description": description,
                                                   "project_id": project_id})
            state["tasks"][key] = {"id": t["id"], "content": content, "points": TODO_POINTS[s["method"]],
                                   "end": s["end"]}
    if not dry_run:
        save_todo_state(state)
    return state, earned, created, closed


def todo_main(argv):
    ap = argparse.ArgumentParser(prog="claude-explorer todo",
                                 description="Turn pending Claude Code and opencode sessions into Todoist tasks and earn "
                                             "points for finishing them")
    ap.add_argument("--days", type=float, default=60, help="look back this many days (default %(default)g)")
    ap.add_argument("--hosts", help="comma-separated host names")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, without touching Todoist")
    ap.add_argument("--score", action="store_true", help="only show points, level and streak")
    ap.add_argument("--log", action="store_true", help="list the finished tasks and their points")
    a = ap.parse_args(argv[1:])
    if a.score or a.log:
        state = load_todo_state()
        if a.log:
            for e in state["log"]:
                print("%s %s  +%-3d %s (%s)" % (e["date"], e["time"], e["points"], e["what"], e["how"]))
        print(render_score(state))
        return
    cfg = load_config()
    token = os.environ.get("TODOIST_API_TOKEN") or cfg["todoist_token"]
    if not token and not a.dry_run:
        sys.exit("claude-explorer: set TODOIST_API_TOKEN or \"todoist_token\" in %s\n"
                 "  (token: Todoist > Settings > Integrations > Developer)" % CONFIG_PATH)
    only = set(x for x in a.hosts.split(",") if x) if a.hosts else None
    sessions, errors, skipped, targets = claude_sessions(cfg, only, a.days)
    reachable = {n["name"] for n, _ in targets} - {r["node"] for r in errors if not r.get("partial")}
    partial = {r["node"] for r in errors if r.get("partial")}
    try:
        state, earned, created, closed = todo_sync(token, cfg, sessions, reachable, a.days, a.dry_run, partial)
    except TodoistError as exc:
        sys.exit("claude-explorer: Todoist: %s" % exc)
    prefix = "would " if a.dry_run else ""
    for content in created:
        print("%sadd    %s" % (prefix, content))
    for content in closed:
        print("%sclose  %s" % (prefix, content))
    for e in earned:
        print(c("+%-3d", 0) % e["points"] + "  %s (%s)" % (e["what"], e["how"]))
    if not (created or closed or earned):
        print("Todoist is up to date")
    print(render_score(state))
    for r in errors:
        print("%s: ERROR: %s (its tasks were left alone)" % (r["node"], r["error"]), file=sys.stderr)


# ---------------------------------------------------------------------------------------------
# Dispatch: Todoist tasks labelled @claude are handed to an unattended Claude Code agent on a host.
# ---------------------------------------------------------------------------------------------
AGENT_LAUNCHER = r'''
import base64, getpass, json, os, shutil, subprocess, sys, time

RUN = os.path.expanduser("~/.local/state/claude-explorer/agents")
LEGACY_RUN = os.path.expanduser("~/.local/state/tailmon/agents")  # agents started by tailmon
NOTE = ("You were started unattended from a Todoist task by `claude-explorer dispatch`; nobody is watching. "
        "You can read and edit files, but you have no shell. Don't stop to ask questions: do what you can. "
        "If the task needs a command run or a decision made, end your reply with exactly what the user "
        "should run or decide. Your final reply is posted as a comment on the task.")
NOTE_SHELL = ("You were started unattended from a Todoist task by `claude-explorer dispatch`; nobody is watching. "
              "You can read and edit files, and you have a restricted shell: only commands starting with %s. "
              "Anything else is refused, and so is any command using $VARIABLES, $(...) or backquotes: write "
              "every value literally (your user name is %s, your home directory is %s). Never cancel jobs. "
              "You cannot wait for long jobs: submit them with sbatch, check they are queued, and end your reply "
              "with the job IDs, where their output will be and how to check it. Don't stop to ask questions: "
              "do what you can, and end with exactly what the user should run or decide. Your final reply is "
              "posted as a comment on the task.")

def emit(value):
    print(json.dumps(value))

op = sys.argv[1]

def login_of(config):
    """(one-year token from `claude setup-token` or None, whether /login was done) in a config dir."""
    folder = os.path.expanduser(config)
    try:
        with open(os.path.join(folder, "oauth-token")) as f:
            token = "".join(f.read().split())  # the terminal may have wrapped it
    except OSError:
        token = ""
    return token or None, os.path.exists(os.path.join(folder, ".credentials.json"))

if op == "accounts":  # which config dirs hold a login; never the token itself
    found = {}
    for d in sys.argv[2:]:
        token, login = login_of(d)
        found[d] = login
        if token:
            age = time.time() - os.path.getmtime(os.path.join(os.path.expanduser(d), "oauth-token"))
            found[d] = "token, %d days old" % (age / 86400)
    emit(found)
    raise SystemExit
sid = sys.argv[2]
out_path = os.path.join(RUN, sid + ".json")
if op == "check" and not os.path.exists(out_path):
    out_path = os.path.join(LEGACY_RUN, sid + ".json")
if op == "answer":  # `claude-explorer web`: the user's reply to a session, resumed unattended
    out_path = os.path.join(RUN, sid + ".answer.json")
if op in ("start", "answer"):
    folder, config = os.path.expanduser(sys.argv[3]), sys.argv[4]
    name, prompt = (base64.b64decode(x).decode() for x in sys.argv[5:7])
    shell = json.loads(base64.b64decode(sys.argv[7]).decode()) if len(sys.argv) > 7 else {"allow": []}
    if shell["allow"]:
        tools = (["--allowedTools"] + ["Bash(%s:*)" % c for c in shell["allow"]]
                 + ["--disallowedTools"] + ["Bash(%s:*)" % c for c in shell["deny"]])
        note = NOTE_SHELL % (", ".join("`%s`" % c for c in shell["allow"]), getpass.getuser(),
                             os.path.expanduser("~"))
    else:
        tools, note = ["--disallowedTools", "Bash"], NOTE
    if op == "answer":
        note = note.replace("You were started unattended from a Todoist task by `claude-explorer dispatch`; "
                            "nobody is watching.",
                            "The user answered your last message from the web page of `claude-explorer`: nobody "
                            "is watching this terminal or can approve anything.").replace(
            " Your final reply is posted as a comment on the task.", " The user reads your final reply on that page.")
    env = dict(os.environ)
    if config != "~/.claude":  # the default; setting it would also move ~/.claude.json
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(config)
    token, login = login_of(config)
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token  # wins over /login
    elif login:
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)  # exported in your shell: maybe another account's
    # Non-interactive ssh shells often lack ~/.local/bin on the PATH.
    extra = [os.path.expanduser(p) for p in ("~/.local/bin", "~/.claude/local", "~/.npm-global/bin")]
    claude = shutil.which("claude", path=os.pathsep.join([os.environ.get("PATH", "")] + extra))
    created = not os.path.isdir(folder)
    if not claude:
        emit({"error": "claude not found on this host"})
    elif op == "answer":
        if not os.path.isdir(folder):
            emit({"error": "folder %s is gone" % folder})
        else:
            os.makedirs(RUN, exist_ok=True)
            with open(out_path, "w") as out:
                p = subprocess.Popen([claude, "-p", prompt, "--resume", sid, "--output-format", "json",
                                      "--permission-mode", "acceptEdits", "--append-system-prompt", note] + tools,
                                     cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=subprocess.STDOUT, start_new_session=True)
            emit({"pid": p.pid})
    else:
        os.makedirs(folder, exist_ok=True)  # the task may be to start something new there
        os.makedirs(RUN, exist_ok=True)
        with open(out_path, "w") as out:
            p = subprocess.Popen([claude, "-p", prompt, "--output-format", "json", "--permission-mode", "acceptEdits",
                                  "--session-id", sid, "--name", name, "--append-system-prompt", note] + tools,
                                 cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True)  # survives the ssh session
        emit({"pid": p.pid, "created": created})
elif op == "check":
    try:
        with open("/proc/%s/cmdline" % sys.argv[3], "rb") as f:
            running = sid.encode() in f.read()
    except OSError:
        running = False
    try:
        with open(out_path, errors="replace") as f:
            output = f.read()[-400000:]
    except OSError:
        output = ""
    emit({"running": running, "output": output})
'''
DISPATCH_STATE = os.path.join(STATE_DIR, "dispatch.json")


def remote_python(node, cfg, is_self, args):
    """Command running `python3 -I - args...` on the node (directly when it is this machine)."""
    if is_self:
        return [sys.executable, "-I", "-"] + args
    ssh, host = ssh_to(node, cfg)
    # ssh passes the command through the remote login shell.
    return ssh + [host] + [shlex.quote(value) for value in ["python3", "-I", "-"] + args]


def ssh_to(node, cfg):
    """(ssh command with options, user@host) for reaching node."""
    user = cfg["users"].get(node["name"], cfg["default_user"])
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
           "-o", "StrictHostKeyChecking=accept-new", "-o", "ServerAliveInterval=5",
           "-o", "ServerAliveCountMax=3"]
    if cfg.get("identity"):
        ssh += ["-i", os.path.expanduser(cfg["identity"])]
    if node["dns"] or node["ip"]:
        ssh += ["-o", "HostName=%s" % (node["dns"] or node["ip"])]
    return ssh, "%s@%s" % (user, node["name"]) if user else node["name"]


def launcher(node, cfg, is_self, args):
    try:
        r = subprocess.run(remote_python(node, cfg, is_self, args), input=AGENT_LAUNCHER, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    if r.returncode != 0:
        return {"error": ((r.stderr.strip().splitlines() or ["exit %d" % r.returncode])[-1])[:160]}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"error": "unreadable output"}


def relabel(token, task_id, drop, add):
    task = todoist(token, "GET", "/tasks/" + task_id)
    if task:
        drop = {d.lower() for d in drop}
        labels = [l for l in task.get("labels", []) if l.lower() not in drop]
        todoist(token, "POST", "/tasks/" + task_id, {"labels": labels + [add]})


def agent_result(output):
    """The JSON result `claude -p --output-format json` printed; warnings may come before it."""
    for line in reversed(output.strip().splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                pass
    return None


def agent_report(run, output):
    """(outcome, Todoist comment) for an agent that stopped; outcome is "done", "failed" or "limit"."""
    resume = "Resume: `ssh %s`, then `cd %s && %s`" % (run["node"], run["dir"],
                                                      resume_cmd(run.get("config"), run["sid"]))
    where = "Agent on %s, account %s%s" % (run["node"], run.get("account", "default"),
                                          ", restricted shell" if run.get("shell") else "")
    result = agent_result(output)
    if result is None:
        outcome = "limit" if LIMIT_RE.search(output[-500:]) else "failed"
        return outcome, "%s, stopped without a result:\n```\n%s\n```\n%s" % (
            where, output.strip()[-3000:] or "(no output)", resume)
    text = result.get("result", "").strip()
    if LIMIT_RE.search(text[-300:]):
        return "limit", "%s, hit its usage limit; the task will be retried on another account.\n\n%s" % (
            where, resume)
    return "failed" if result.get("is_error") else "done", "%s, in %s (%s, %d turns, $%.2f):\n\n%s\n\n%s" % (
        where, run["dir"], result.get("subtype", "?"), result.get("num_turns", 0),
        result.get("total_cost_usd", 0), text[:12000], resume)


def dispatch_main(argv):
    ap = argparse.ArgumentParser(prog="claude-explorer dispatch",
                                 description="Hand Todoist tasks labelled @claude to Claude Code agents on the "
                                             "tailnet, and post their reports back")
    ap.add_argument("--dry-run", action="store_true", help="show what would start, without starting anything")
    ap.add_argument("--status", action="store_true", help="only list the agents still running and the accounts resting")
    ap.add_argument("--report-only", action="store_true", help="post the reports of agents that stopped; start nothing")
    ap.add_argument("--accounts", action="store_true", help="show which Claude accounts are logged in on each host")
    a = ap.parse_args(argv[1:])
    try:
        with open(DISPATCH_STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {"running": {}}
    state.setdefault("rest", {})
    cfg = load_config()
    accounts = claude_accounts(cfg)
    if a.status:
        for task_id, run in state["running"].items():
            print("%-12s %-16s %-10s %s  %s  %s" % (run["started"], run["node"], run.get("account", "default"),
                                                     run["sid"][:8], run["dir"], run["content"]))
        for name, until in sorted(state["rest"].items()):
            if until > time.time():
                print("account %s rests until %s (usage limit)" % (name, time.strftime("%H:%M", time.localtime(until))))
        print("%d agent(s) running" % len(state["running"]))
        return
    if a.accounts:
        targets, _ = targets_for(cfg)
        with cf.ThreadPoolExecutor(max_workers=16) as ex:
            found = list(ex.map(lambda t: launcher(t[0], cfg, t[1], ["accounts"] + list(accounts.values())), targets))
        for (n, _), logins in zip(targets, found):
            if "error" in logins:
                print("%-16s ERROR: %s" % (n["name"], logins["error"]))
            else:
                print("%-16s %s" % (n["name"], "  ".join(
                    "%s %s" % (name, "ok" if logins.get(d) is True else "ok (%s)" % logins[d] if logins.get(d)
                               else "-") for name, d in accounts.items())))
        print("log an account in on a host with:  CLAUDE_CONFIG_DIR=<dir> claude   (then /login)")
        print("or for a year, for dispatch only: see \"Staying logged in\" in USAGE.md")
        return
    token = os.environ.get("TODOIST_API_TOKEN") or cfg["todoist_token"]
    if not token:
        sys.exit("claude-explorer: set TODOIST_API_TOKEN or \"todoist_token\" in %s" % CONFIG_PATH)
    targets, _ = targets_for(cfg)
    nodes = {n["name"].lower(): (n, is_self) for n, is_self in targets}
    me = next(n["name"].lower() for n, is_self in targets if is_self)
    label = cfg["dispatch_label"]
    logged_in = {}  # host -> names of the accounts logged in there

    def save():
        os.makedirs(os.path.dirname(DISPATCH_STATE), exist_ok=True)
        with open(DISPATCH_STATE + ".tmp", "w") as f:
            json.dump(state, f, indent=1)
        os.replace(DISPATCH_STATE + ".tmp", DISPATCH_STATE)

    try:
        # Agents that stopped: post their report and mark the task done (or failed); you close it.
        for task_id, run in list(state["running"].items()):
            if run["node"].lower() not in nodes:
                continue  # host offline: check next time
            n, is_self = nodes[run["node"].lower()]
            check = launcher(n, cfg, is_self, ["check", run["sid"], str(run["pid"])])
            if "error" in check or check["running"]:
                continue
            outcome, comment = agent_report(run, check["output"])
            if a.dry_run:
                print("would report  [%s %s] %s: %s (%s)" % (run["node"], run["sid"][:8], run["dir"], run["content"], outcome))
                continue
            try:
                current = todoist(token, "GET", "/tasks/" + task_id)
                if current:
                    if not run.get("reported"):  # posted on an earlier run whose relabel failed
                        todoist(token, "POST", "/comments", {"task_id": task_id, "content": comment})
                        run["reported"] = True
                        save()
                    # A usage limit isn't the task's fault: put it back in the queue for another account.
                    relabel(token, task_id, (label, label + "-running"),
                            label if outcome == "limit" else label + "-" + outcome)
                    if outcome != "limit" and cfg["dispatch_due_today"] and not current.get("due"):
                        todoist(token, "POST", "/tasks/" + task_id, {"due_string": "today"})
            except TodoistError as exc:
                print("not reported yet, will try again next run: %s (%s)" % (run["content"], exc), file=sys.stderr)
                continue
            if outcome == "limit":
                state["rest"][run.get("account", "default")] = time.time() + cfg["dispatch_rest_hours"] * 3600
            print("%-6s  [%s %s %s] %s: %s" % (outcome, run["node"], run.get("account", "default"), run["sid"][:8], run["dir"],
                                               run["content"]))
            del state["running"][task_id]
            save()

        if a.report_only:
            print("%d agent(s) running" % len(state["running"]))
            return

        # New @claude tasks: start an agent on the host named by another label, else here.
        # "@word" in the title counts as a label too, as Todoist leaves it as text for unknown labels.
        tasks = todoist_all(token, "/tasks")
        tag_re = re.compile(r"(?<!\S)@([\w.-]+)")
        lowered = label.lower()
        finished = {lowered + "-running", lowered + "-done", lowered + "-failed"}

        def tags(t):
            return [l.lower() for l in t.get("labels", [])] + [m.lower() for m in tag_re.findall(t["content"])]
        # Every task of the dispatch project is for an agent, labelled or not.
        project_ids = {p["id"] for p in todoist_all(token, "/projects")
                       if p["name"].lower() == (cfg["dispatch_project"] or "").lower()}
        wanted = [t for t in tasks if (lowered in tags(t) or t.get("project_id") in project_ids)
                  and not finished & set(tags(t))]
        if not wanted:
            seen = sorted({l for t in tasks for l in tags(t)})
            print("no open task labelled @%s%s among %d open tasks (labels seen: %s)" % (
                label, " or in project %s" % cfg["dispatch_project"] if project_ids else "", len(tasks),
                ", ".join("@" + l for l in seen) or "none"))
        for task in wanted:
            if task["id"] in state["running"]:
                continue
            hosts = [l for l in tags(task) if l in nodes]
            name = hosts[0] if hosts else me
            pinned = [acc for acc in accounts if acc.lower() in tags(task)]
            title = tag_re.sub(lambda m: "" if m.group(1).lower() in nodes or m.group(1).lower() == lowered
                               or m.group(1).lower() in (acc.lower() for acc in accounts)
                               else m.group(0), task["content"])
            title = re.sub(r"\s+", " ", title).strip()
            folder = "~"
            lines, after = [], []
            for line in (task.get("description") or "").splitlines():
                dep = re.match(r"\s*after:\s*(.+?)\s*$", line, re.I)
                m = re.match(r"\s*dir:\s*(.+?)\s*$", line, re.I) or (
                    re.match(r"\s*([~/]\S*)\s*$", line) if not lines and folder == "~" else None)
                if dep:  # "after: <part of another task's title, or its ID>"
                    after.append(dep.group(1))
                elif m:  # "dir: path", or a description that starts with a bare path
                    folder = m.group(1)
                elif line.strip() or lines:
                    lines.append(line)
            # Prerequisites still open must be @claude-done; closed ones count as finished.
            blocking = []
            for want in after:
                for t in tasks:
                    if t["id"] != task["id"] and (t["id"] == want or want.lower() in t["content"].lower()) \
                            and lowered + "-done" not in tags(t):
                        blocking.append("%s%s" % (t["content"][:60], " (failed)" if lowered + "-failed" in tags(t)
                                                  else ""))
            if blocking:
                print("waiting  [%s] %s: %s (after: %s)" % (name, folder, title, "; ".join(blocking)))
                continue
            # The least busy account logged in on that host, not resting after a usage limit.
            n, is_self = nodes[name]
            if name not in logged_in:
                found = launcher(n, cfg, is_self, ["accounts"] + list(accounts.values()))
                logged_in[name] = {acc for acc, d in accounts.items() if found.get(d)}
            busy = {}
            for run in state["running"].values():
                busy[run.get("account", "default")] = busy.get(run.get("account", "default"), 0) + 1
            free = [acc for acc in (pinned or accounts) if acc in logged_in[name]
                    and state["rest"].get(acc, 0) <= time.time() and busy.get(acc, 0) < cfg["dispatch_max"]]
            if not free:
                print("waiting  [%s] %s: %s (no free account: %s)" % (name, folder, title, ", ".join(
                    "%s %s" % (acc, "not logged in" if acc not in logged_in[name] else "resting"
                               if state["rest"].get(acc, 0) > time.time() else "busy")
                    for acc in (pinned or accounts))))
                continue
            account = min(free, key=lambda acc: busy.get(acc, 0))
            if a.dry_run:
                print("would start  [%s %s%s] %s: %s" % (name, account, ", shell" if shell_for(cfg, name) else "",
                                                         folder, title))
                busy[account] = busy.get(account, 0) + 1
                state["running"]["dry-%s" % task["id"]] = {"account": account}
                continue
            sid = str(uuid.uuid4())
            prompt = "\n\n".join(x for x in [title, "\n".join(lines).strip()] if x)
            allow = shell_for(cfg, n["name"])
            started = launcher(n, cfg, is_self, ["start", sid, folder, accounts[account],
                                                 base64.b64encode(("todo: " + title)[:80].encode()).decode(),
                                                 base64.b64encode(prompt.encode()).decode(),
                                                 base64.b64encode(json.dumps(
                                                     {"allow": allow, "deny": SHELL_DENY}).encode()).decode()])
            if "error" in started:
                print("%s: ERROR: %s (%s)" % (n["name"], started["error"], task["content"]), file=sys.stderr)
                continue
            state["running"][task["id"]] = {"node": n["name"], "sid": sid, "pid": started["pid"], "dir": folder,
                                            "content": title, "started": time.strftime("%m-%d %H:%M"),
                                            "account": account, "config": accounts[account], "shell": bool(allow)}
            save()
            try:
                todoist(token, "POST", "/comments", {"task_id": task["id"], "content":
                        "Agent started on %s with account %s in %s%s (session %s)%s." % (
                            n["name"], account, folder, " (folder created)" if started.get("created") else "", sid,
                            ", with a shell limited to: " + ", ".join(allow) if allow else ", without a shell")})
                relabel(token, task["id"], (label,), label + "-running")
            except TodoistError as exc:  # the agent runs anyway; its report will still be posted
                print("started, but Todoist wasn't updated: %s (%s)" % (title, exc), file=sys.stderr)
            print("started  [%s %s %s] %s: %s" % (n["name"], account, sid[:8], folder, title))
    except TodoistError as exc:
        sys.exit("claude-explorer: Todoist: %s" % exc)
    print("%d agent(s) running" % len([k for k in state["running"] if not k.startswith("dry-")]))


# ---------------------------------------------------------------------------------------------
# Videos: gather the screen recordings of a terminal (CLI tutorials, demos) from every host into one folder.
# ---------------------------------------------------------------------------------------------
VIDEO_AGENT = r'''
import base64, json, os, shutil, subprocess, sys, tempfile
EXTS = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ogv", ".m4v", ".gif", ".cast"}
SKIP = {"node_modules", "site-packages", "miniforge3", "miniconda3", "anaconda3", "nvhpc", "snap", "spack",
        "__pycache__", "venv", "Trash"}
W, H = 960, 540

def scan(roots, min_kb):
    out = []
    for root in roots:
        root = os.path.expanduser(root)
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if not x.startswith(".") and x not in SKIP]
            for f in files:
                ext = os.path.splitext(f)[1].lower()
                if ext not in EXTS:
                    continue
                p = os.path.join(d, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size < (1024 if ext == ".gif" else min_kb) * 1024 and ext != ".cast":
                    continue
                out.append({"path": p, "size": st.st_size, "mtime": int(st.st_mtime)})
    return out

def text_lines(buf):
    """Most evenly spaced text lines found in one of 4 column bands: runs of 4-24 rows full of sharp edges,
    separated by quiet rows, of nearly the same height. Night scenes and renderings have few or none."""
    best = 0
    for band in range(4):
        x0, x1 = band * W // 4, (band + 1) * W // 4
        edges = []
        for y in range(H):
            row = buf[y * W + x0:y * W + x1]
            edges.append(sum(1 for a, b in zip(row, row[1:]) if abs(a - b) > 50))
        heights, y = [], 0
        while y < H:
            if edges[y] >= 4:
                top = y
                while y < H and edges[y] >= 4:
                    y += 1
                if 4 <= y - top <= 24:
                    heights.append(y - top)
            else:
                y += 1
        if heights:
            mid = sorted(heights)[len(heights) // 2]
            best = max(best, sum(1 for h in heights if abs(h - mid) <= 2))
    return best

def frame_score(buf):
    """[share of the 8x6 tiles with a flat dark background, sharp text and no soft camera gradients,
    evenly spaced text lines]; video_frame_ok decides from these."""
    tw, th = W // 8, H // 6
    good = 0
    for ty in range(6):
        for tx in range(8):
            px = [buf[(ty * th + y) * W + tx * tw + x] for y in range(th) for x in range(tw)]
            hist = [0] * 256
            for v in px:
                hist[v] += 1
            mode = max(range(256), key=lambda i: sum(hist[max(0, i - 6):i + 7]))
            n = len(px)
            flat = sum(hist[max(0, mode - 6):mode + 7]) / n
            text = sum(c for i, c in enumerate(hist) if abs(i - mode) > 60) / n
            soft = sum(1 for y in range(0, th, 2) for a, b in zip(px[y * tw:(y + 1) * tw], px[y * tw + 1:(y + 1) * tw])
                       if 3 <= abs(a - b) <= 20) / ((th + 1) // 2 * (tw - 1))
            good += mode < 90 and flat >= 0.55 and 0.01 <= text <= 0.45 and soft <= 0.18
    share = good / 48
    return [round(share, 2), text_lines(buf) if share >= 0.1 else 0]

def score(path):
    if path.lower().endswith(".cast"):
        return {"frames": "cast"}
    if not shutil.which("ffmpeg"):
        return {"error": "no ffmpeg"}
    dur = 0.0
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                    path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60).stdout)
    except (ValueError, subprocess.TimeoutExpired):
        pass
    notes = []
    for t in ([dur * f for f in (0.15, 0.4, 0.65, 0.9)] if dur > 2 else [0]):
        try:
            buf = subprocess.run(["ffmpeg", "-v", "error", "-ss", "%.2f" % t, "-i", path, "-frames:v", "1",
                                  "-vf", "scale=%d:%d" % (W, H), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120).stdout
        except subprocess.TimeoutExpired:
            continue
        if len(buf) != W * H:
            continue
        notes.append(frame_score(buf))
    if not notes:
        return {"error": "no frame decoded"}
    return {"frames": notes, "duration": round(dur)}

mode = sys.argv[1]
if mode == "scan":
    print(json.dumps({"home": os.path.expanduser("~"), "ffmpeg": bool(shutil.which("ffmpeg")),
                      "tmp_free": shutil.disk_usage(tempfile.gettempdir()).free,
                      "files": scan(json.loads(sys.argv[3]), int(sys.argv[2]))}))
elif mode == "score":
    print(json.dumps({p: score(p) for p in json.loads(base64.b64decode(sys.argv[2]))}))
elif mode == "score-stdin":  # the video arrives on stdin from a host without ffmpeg
    fd, tmp = tempfile.mkstemp(suffix=sys.argv[2])
    try:
        with os.fdopen(fd, "wb") as f:
            shutil.copyfileobj(sys.stdin.buffer, f, 1 << 20)
        print(json.dumps(score(tmp)))
    finally:
        os.unlink(tmp)
'''
VIDEO_CACHE = os.path.join(STATE_DIR, "videos.json")
VIDEO_SCORER = 3  # bump when frame_score's measurements change: cached ones of other versions are redone


def video_frame_ok(m):
    """A frame looks like a terminal: a dark text area and evenly spaced text lines (many lines suffice)."""
    share, lines = m
    return (share >= 0.2 and lines >= 10) or lines >= 20


def video_score(frames):
    if frames == "cast":
        return 1.0
    return round(sum(map(video_frame_ok, frames)) / len(frames), 2)
VIDEO_MANIFEST = ".claude-explorer-videos.json"


def video_cmd(node, cfg, is_self, args, stdin_script=True):
    """Run VIDEO_AGENT on node; with stdin_script=False the script is passed with -c so stdin stays free."""
    if stdin_script:
        return remote_python(node, cfg, is_self, args)
    code = "import base64;exec(base64.b64decode(%r))" % base64.b64encode(VIDEO_AGENT.encode()).decode()
    if is_self:
        return [sys.executable, "-I", "-c", code] + args
    ssh, host = ssh_to(node, cfg)
    return ssh + [host] + [shlex.quote(v) for v in ["python3", "-I", "-c", code] + args]


def video_run(node, cfg, is_self, args, timeout):
    try:
        r = subprocess.run(video_cmd(node, cfg, is_self, args), input=VIDEO_AGENT, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    if r.returncode != 0:
        return {"error": ((r.stderr.strip().splitlines() or ["exit %d" % r.returncode])[-1])[:160]}
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"error": "unreadable output"}


def video_pipe_score(src, analyzer, cfg, path):
    """Score a video of a host without ffmpeg by streaming it to the analyzer host."""
    if src[1]:
        reader = None
        stdin = open(path, "rb")
    else:
        ssh, host = ssh_to(src[0], cfg)
        reader = subprocess.Popen(ssh + [host, "cat " + shlex.quote(path)], stdout=subprocess.PIPE)
        stdin = reader.stdout
    try:
        r = subprocess.run(video_cmd(analyzer[0], cfg, analyzer[1], ["score-stdin", os.path.splitext(path)[1]],
                                     stdin_script=False),
                           stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    finally:
        stdin.close()
        if reader:
            reader.kill()
            reader.wait()
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"error": (r.stderr.decode(errors="replace").strip().splitlines() or ["failed"])[-1][:160]}


def video_name(dest, manifest, key, path, size):
    """File name in dest: the original name; a different video with the same name gets ' (2)', ' (3)'…"""
    if key in manifest:
        return manifest[key]["file"]
    stem, ext = os.path.splitext(os.path.basename(path))
    taken = {v["file"]: v["size"] for v in manifest.values()}
    for i in range(1, 1000):
        name = stem + ext if i == 1 else "%s (%d)%s" % (stem, i, ext)
        if taken.get(name) == size:  # same name and size: the same video already copied from elsewhere
            return None
        if name not in taken and not os.path.exists(os.path.join(dest, name)):
            return name
    return None


def videos_main(argv):
    ap = argparse.ArgumentParser(prog="claude-explorer videos",
                                 description="Find the videos on every host that look like a terminal "
                                             "(CLI tutorials, screen recordings) and copy them into one folder")
    ap.add_argument("--dest", default="~/Videos/CLI-tutorials", help="folder to gather them in (default %(default)s)")
    ap.add_argument("--hosts", help="comma-separated host names")
    ap.add_argument("--roots", default="~", help="comma-separated folders to search on each host (default %(default)s); "
                                                 "hidden folders and software trees are skipped")
    ap.add_argument("--min-score", type=float, default=0.25,
                    help="share of sampled frames that must look like a terminal (default %(default)g)")
    ap.add_argument("--min-kb", type=int, default=100, help="ignore smaller videos (default %(default)d KB)")
    ap.add_argument("--max-mb", type=int, default=2000,
                    help="largest video streamed to another host for scoring when its own host has no ffmpeg "
                         "(default %(default)d MB)")
    ap.add_argument("--scan-timeout", type=int, default=3600,
                    help="seconds allowed for listing one host's files (default %(default)d)")
    ap.add_argument("--dry-run", action="store_true", help="only list what would be copied")
    ap.add_argument("--all", action="store_true", help="also list the videos that don't look like a terminal")
    ap.add_argument("--rescore", action="store_true", help="ignore cached scores")
    a = ap.parse_args(argv[1:])
    cfg = load_config()
    only = set(x for x in a.hosts.split(",") if x) if a.hosts else None
    roots = [r for r in a.roots.split(",") if r]
    targets, skipped = targets_for(cfg, only)
    dest = os.path.expanduser(a.dest)

    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        scans = list(ex.map(lambda t: video_run(t[0], cfg, t[1], ["scan", str(a.min_kb), json.dumps(roots)],
                                                       a.scan_timeout),
                            targets))
    try:
        with open(VIDEO_CACHE) as f:
            cache = {} if a.rescore else json.load(f)
    except (OSError, ValueError):
        cache = {}
    analyzers = [t for t, s in zip(targets, scans) if s.get("ffmpeg")]
    tmp_free = {t[0]["name"]: s.get("tmp_free", 0) for t, s in zip(targets, scans)}
    analyzers.sort(key=lambda t: -tmp_free[t[0]["name"]])  # stream videos to the one with most room first
    has_ffmpeg = {t[0]["name"] for t in analyzers}
    by_key = {t[0]["name"]: t for t in targets}
    videos, todo = [], {}  # todo: host name -> [videos to score]
    for t, s in zip(targets, scans):
        if "error" in s:
            print("%s: ERROR: %s%s" % (t[0]["name"], s["error"], "; narrow it with --roots or raise --scan-timeout"
                                         if s["error"] == "timeout" else ""), file=sys.stderr)
            continue
        for v in s["files"]:
            v.update(host=t[0]["name"], key="%s:%s" % (t[0]["name"], v["path"]))
            hit = cache.get(v["key"])
            if hit and (hit["size"], hit["mtime"], hit.get("v")) == (v["size"], v["mtime"], VIDEO_SCORER):
                v.update(score=video_score(hit["frames"]))
            else:
                todo.setdefault(t[0]["name"], []).append(v)
            videos.append(v)
    print("%d video(s) on %s; scoring %d" % (len(videos), ", ".join(t[0]["name"] for t in targets),
                                              sum(len(x) for x in todo.values())), file=sys.stderr)

    def score_host(item):
        name, vs = item
        t = by_key[name]
        if name in has_ffmpeg:
            res = {}
            for i in range(0, len(vs), 20):  # in batches: one ssh call per 20 videos
                chunk = [v["path"] for v in vs[i:i + 20]]
                r = video_run(t[0], cfg, t[1], ["score", base64.b64encode(json.dumps(chunk).encode()).decode()],
                              60 + 60 * len(chunk))
                res.update(r if "error" not in r else {p: r for p in chunk})
            return [(v, res.get(v["path"], {"error": "missing"})) for v in vs]
        out = []
        for v in vs:
            if v["path"].lower().endswith(".cast"):
                out.append((v, {"frames": "cast"}))
            elif not analyzers:
                out.append((v, {"error": "no host with ffmpeg"}))
            elif v["size"] > a.max_mb << 20:
                out.append((v, {"error": "too big to stream for scoring (--max-mb)"}))
            else:
                r = {"error": "no host with ffmpeg has room for it"}
                for analyzer in analyzers:
                    if tmp_free[analyzer[0]["name"]] > v["size"] + (1 << 30):
                        r = video_pipe_score(t, analyzer, cfg, v["path"])
                        if "No space left" not in r.get("error", ""):
                            break
                out.append((v, r))
        return out

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        for done in ex.map(score_host, todo.items()):
            for v, r in done:
                if "frames" in r:
                    v["score"] = video_score(r["frames"])
                    cache[v["key"]] = {"size": v["size"], "mtime": v["mtime"], "frames": r["frames"], "v": VIDEO_SCORER}
                else:
                    v["error"] = r["error"]
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(VIDEO_CACHE, "w") as f:
        json.dump(cache, f, indent=1)

    try:
        with open(os.path.join(dest, VIDEO_MANIFEST)) as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        manifest = {}
    picked = sorted((v for v in videos if v.get("score", 0) >= a.min_score), key=lambda v: (v["host"], v["path"]))
    if not a.dry_run:
        os.makedirs(dest, exist_ok=True)
    copied = 0
    for v in picked:
        name = video_name(dest, manifest, v["key"], v["path"], v["size"])
        target = os.path.join(dest, name) if name else None
        have = target and os.path.exists(target) and os.path.getsize(target) == v["size"]
        status = "duplicate" if not name else "have" if have else "copy"
        print("%-9s %4.0f%% %8.1f MB  %s:%s%s" % (status, 100 * v["score"], v["size"] / 2 ** 20, v["host"], v["path"],
                                               "  ->  " + name if name and status == "copy" else ""))
        if status != "copy":
            continue
        if a.dry_run:
            manifest[v["key"]] = {"file": name, "size": v["size"], "score": v["score"]}  # not saved
            copied += 1
            continue
        node, is_self = by_key[v["host"]]
        try:
            if is_self:
                shutil.copy2(v["path"], target)
            else:
                ssh, host = ssh_to(node, cfg)
                subprocess.run(["rsync", "-t", "--partial", "-s", "-e", " ".join(shlex.quote(x) for x in ssh),
                                "%s:%s" % (host, v["path"]), target], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            print("  copy failed: %s" % exc, file=sys.stderr)
            continue
        manifest[v["key"]] = {"file": name, "size": v["size"], "score": v["score"]}
        with open(os.path.join(dest, VIDEO_MANIFEST), "w") as f:
            json.dump(manifest, f, indent=1)
        copied += 1
    if a.all:
        for v in sorted(videos, key=lambda v: (v["host"], v["path"])):
            if v.get("score", 0) < a.min_score:
                print("%-9s %4s  %8.1f MB  %s:%s" % ("no", "%.0f%%" % (100 * v["score"]) if "score" in v else "?",
                                                    v["size"] / 2 ** 20, v["host"], v["path"]))
    for v in videos:
        if "error" in v:
            print("not scored: %s:%s (%s)" % (v["host"], v["path"], v["error"]), file=sys.stderr)
    print("%d terminal video(s) found, %d %s to %s" % (len(picked), copied,
                                                      "would be copied" if a.dry_run else "copied", dest))
    if skipped:
        print("not checked: " + ", ".join(
            "%s (%s)" % (p["name"], p["os"] if p["online"] else "offline") for p in skipped), file=sys.stderr)


# ---------------------------------------------------------------------------------------------
# Move: carry Claude Code sessions (and the folders they work in) to another host, e.g. before
# maintenance. Only ever run by hand: it shows a plan, asks, copies, and leaves the originals alone.
# ---------------------------------------------------------------------------------------------
MOVE_AGENT = OPENCODE_LIB + r'''
import glob, json, os, shutil, subprocess, sys, tarfile, tempfile

op, arg = sys.argv[1], json.loads(sys.argv[2])
HOME = os.path.expanduser("~")

def emit(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()

def walk_one_fs(path):
    """os.walk that stays on path's filesystem: no sshfs or other mounts below it."""
    dev = os.lstat(path).st_dev
    for root, dirs, names in os.walk(path):
        dirs[:] = [d for d in dirs if os.lstat(os.path.join(root, d)).st_dev == dev]
        yield root, dirs, names

def size_of(path, cap):
    """(bytes, files, over): stops counting once over `cap` bytes, so a huge disk is cheap to rule out."""
    total = files = 0
    for root, dirs, names in walk_one_fs(path):
        for n in names:
            try:
                total += os.lstat(os.path.join(root, n)).st_size
            except OSError:
                continue
            files += 1
            if total > cap:
                return total, files, True
    return total, files, False

def git_of(path):
    try:
        r = subprocess.run(["git", "-C", path, "status", "--porcelain", "-b"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, universal_newlines=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or os.path.realpath(path) == os.path.realpath(HOME):
        return None
    lines = r.stdout.splitlines()
    return {"branch": lines[0][3:].split("...")[0] if lines else "", "dirty": max(0, len(lines) - 1)}

def oc_binary():
    """opencode's path; a non-login shell often lacks it in PATH."""
    places = [os.path.join(HOME, d, "opencode") for d in (".opencode/bin", ".local/bin", ".bun/bin", ".npm-global/bin")]
    places += ["/usr/local/bin/opencode", "/opt/homebrew/bin/opencode"]
    places += sorted(glob.glob(os.path.join(HOME, ".nvm/versions/node/*/bin/opencode")))
    return shutil.which("opencode") or next((p for p in places if os.access(p, os.X_OK)), None)

def oc_family(db):
    """The asked sessions that are in the database -> [their subagents' sessions, parents first]."""
    parents = list(db.execute("SELECT id, parent_id FROM session ORDER BY time_created"))
    known, out = set(i for i, _ in parents), {}
    for sid in arg["ids"]:
        if sid in known:
            family = [sid]
            for x in family:  # grows while it is read
                family += [i for i, p in parents if p == x and i not in family]
            out[sid] = family[1:]
    return out

def oc_run(args, **kw):
    r = subprocess.run([oc_binary()] + args, stderr=subprocess.PIPE, timeout=600, **kw)
    if r.returncode != 0:
        sys.exit("opencode %s: %s" % (args[0], (r.stderr.decode(errors="replace").strip().splitlines() or
                                                ["exit %d" % r.returncode])[-1]))

if op == "opencode":  # is opencode here, and which of these sessions does it have?
    emit({"bin": oc_binary(), "login": os.path.exists(os.path.join(OC_DATA, "auth.json")),
          "have": oc_read(oc_family) or {}})
elif op == "oc_export":  # one session as JSON on stdout (by way of a file: a pipe may lose the end)
    with tempfile.TemporaryFile() as f:
        oc_run(["export", arg["id"]], stdin=subprocess.DEVNULL, stdout=f)
        f.seek(0)
        shutil.copyfileobj(f, sys.stdout.buffer)
elif op == "oc_import":  # one session from stdin; opencode files it under the folder it is run in
    fd, tmp = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(fd, "wb") as f:
            shutil.copyfileobj(sys.stdin.buffer, f)
        oc_run(["import", tmp], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, cwd=arg["cwd"])
    finally:
        os.unlink(tmp)
elif op == "inspect":
    out = {"home": HOME, "sessions": {}, "sizes": {}, "exists": {}, "logins": {}}
    for s in arg.get("sessions", []):
        config = os.path.expanduser(s["config"])
        paths = [s["path"], s["path"][:-6],  # transcript, and its folder of subagents / tool results
                 os.path.join(config, "file-history", s["id"]), os.path.join(config, "session-env", s["id"]),
                 os.path.join(os.path.dirname(s["path"]), "memory")]
        first = None  # the folder the session was started in: Claude Code files it under that one
        try:
            with open(s["path"], errors="replace") as f:
                for line in f:
                    if '"cwd"' in line:
                        try:
                            first = json.loads(line).get("cwd")
                        except ValueError:
                            continue
                        if first:
                            break
        except OSError:
            pass
        out["sessions"][s["id"]] = {"paths": [p for p in paths if os.path.exists(p)], "start": first}
    for p in arg.get("sizes", []):
        if os.path.isdir(p):
            size, files, over = size_of(p, arg.get("cap", 1 << 40))
            out["sizes"][p] = {"bytes": size, "files": files, "over": over, "git": git_of(p),
                               "mount": os.path.ismount(p)}
    for p in arg.get("exists", []):
        out["exists"][p] = os.path.lexists(p)
    out["writable"] = {}
    for p in arg.get("writable", []):  # can this folder be created (or written to)?
        q = p
        while not os.path.exists(q) and q != os.path.dirname(q):
            q = os.path.dirname(q)
        out["writable"][p] = os.access(q, os.W_OK)
    for c in arg.get("configs", []):
        out["logins"][c] = os.path.exists(os.path.join(os.path.expanduser(c), ".credentials.json"))
    emit(out)
elif op == "pack":  # tar.gz of these paths (files or folders) on stdout, names without the leading "/"
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar:
        for p in arg["paths"]:
            try:
                if not os.path.isdir(p) or os.path.islink(p):
                    tar.add(p, arcname=p.lstrip("/"))
                    continue
                for root, dirs, names in walk_one_fs(p):
                    for x in [root] + [os.path.join(root, n) for n in names] + \
                             [os.path.join(root, d) for d in dirs if os.path.islink(os.path.join(root, d))]:
                        try:
                            tar.add(x, arcname=x.lstrip("/"), recursive=False)
                        except OSError as e:
                            sys.stderr.write("pack: skipped %s\n" % e)
            except OSError as e:
                sys.stderr.write("pack: %s\n" % e)
elif op == "unpack":  # extract a tar from stdin under the allowed roots; never replace anything
    roots = [os.path.normpath(r) for r in arg["roots"]]
    written = skipped = failed = 0
    errors = []
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as tar:
        for m in tar:
            dest = os.path.normpath("/" + m.name)
            if not any(dest == r or dest.startswith(r + "/") for r in roots) or ".." in m.name.split("/"):
                failed += 1
                errors.append("outside the allowed folders: %s" % dest)
                continue
            if m.isdir():
                os.makedirs(dest, exist_ok=True)
                continue
            if os.path.lexists(dest):
                skipped += 1
                continue
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if hasattr(tarfile, "tar_filter"):
                    tar.extract(m, "/", filter="tar")
                else:
                    tar.extract(m, "/")
                written += 1
            except (OSError, tarfile.TarError) as e:
                failed += 1
                errors.append(str(e))
    emit({"written": written, "skipped": skipped, "failed": failed, "errors": errors[:10]})
'''
MOVE_STATE = os.path.join(STATE_DIR, "moves.json")
MOVE_NUMBERS = os.path.join(STATE_DIR, "session-numbers.json")


def number_sessions(host, sessions):
    """Session id -> number on this host. A number, once given, is kept for good (also after the session
    is gone), so #12 means the same session in every listing; new sessions get the next ones."""
    try:
        with open(MOVE_NUMBERS) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        saved = {}
    nums = dict(saved.get(host, {}))
    nxt = max(nums.values(), default=0) + 1
    for s in sorted(sessions, key=lambda s: (s["cwd"], s["end"])):
        if s["id"] not in nums:
            nums[s["id"]], nxt = nxt, nxt + 1
    if nums != saved.get(host):
        saved[host] = nums
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(MOVE_NUMBERS + ".tmp", "w") as f:
            json.dump(saved, f, indent=1)
        os.replace(MOVE_NUMBERS + ".tmp", MOVE_NUMBERS)
    return nums


def pick_sessions(sessions, nums, selectors, home):
    """Sessions named by number (12, #12, 12-15), id prefix (6+ hex characters) or words of their title,
    first request or folder ("osvc tax": every word must appear). Returns (chosen, [(selector, count)])."""
    def tilde(p):
        return "~" + p[len(home):] if under(p, home) else p

    chosen, counts = [], []
    for x in selectors:
        bare = x.strip().lstrip("#")
        rng = re.fullmatch(r"(\d{1,5})(?:-(\d{1,5}))?", bare)
        if rng and (x.strip().startswith("#") or len(bare) < 6):
            lo, hi = int(rng.group(1)), int(rng.group(2) or rng.group(1))
            hit = [s for s in sessions if lo <= nums.get(s["id"], 0) <= hi]
        elif re.fullmatch(r"ses_\w+", bare):  # opencode; its ids are case-sensitive
            hit = [s for s in sessions if s["id"].startswith(bare)]
        elif re.fullmatch(r"[0-9a-f-]{6,36}", bare.lower()):
            hit = [s for s in sessions if s["id"].startswith(bare.lower())]
        else:
            words = bare.lower().split()
            hit = [s for s in sessions
                   if all(w in " ".join((s["title"], s["first_prompt"], tilde(s["cwd"]))).lower() for w in words)]
        counts.append((x, len(hit)))
        chosen += [s for s in hit if s not in chosen]
    return chosen, counts
MOVE_MAX_GB = 2.0


def move_cmd(node, cfg, is_self, op, arg):
    """Run MOVE_AGENT on node with -c, so stdin stays free for `unpack`."""
    code = "import base64;exec(base64.b64decode(%r))" % base64.b64encode(MOVE_AGENT.encode()).decode()
    args = ["python3", "-I", "-c", code, op, json.dumps(arg)]
    if is_self:
        return [sys.executable] + args[1:]
    ssh, host = ssh_to(node, cfg)
    return ssh + [host] + [shlex.quote(v) for v in args]


def move_inspect(node, cfg, is_self, arg, op="inspect"):
    r = subprocess.run(move_cmd(node, cfg, is_self, op, arg), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=900)
    if r.returncode != 0:
        sys.exit("claude-explorer: %s: %s" % (node["name"], (r.stderr.strip().splitlines() or
                                                            ["exit %d" % r.returncode])[-1][:200]))
    return json.loads(r.stdout.strip().splitlines()[-1])


def project_dir_name(path):
    """Claude Code's folder name for a working directory under projects/."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def under(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def home_rewriter(old, new):
    """Rewrite the source home to the target's in transcript text (JSON lines): /home/a/x -> /home/b/x,
    but not /home/a.b or /home/ab."""
    if old == new:
        return None
    # Not after a letter, dot or dash, except the n / t / r of a JSON escape (\n/home/a/... in a command).
    pat = re.compile(r"(?:(?<![\w.-])|(?<=\\[ntr]))%s(?=/|\"|'|\\|\s|$|[:;,)\]}])" % re.escape(old))
    return lambda text: pat.sub(lambda m: new, text)


def move_stream(src, dst, cfg, paths, rename, roots, rewrite, label):
    """Pack `paths` on src, rename (and rewrite transcripts) here, unpack on dst. Returns dst's report."""
    import io
    import tarfile
    import threading
    pack = subprocess.Popen(move_cmd(src[0], cfg, src[1], "pack", {"paths": paths}), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    unpack = subprocess.Popen(move_cmd(dst[0], cfg, dst[1], "unpack", {"roots": roots}), stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    pack_err = []
    threading.Thread(target=lambda: pack_err.extend(pack.stderr.read().decode(errors="replace").splitlines()),
                     daemon=True).start()
    moved, last = [0], [time.time()]

    def progress(n):
        moved[0] += n
        if sys.stderr.isatty() and time.time() - last[0] > 1:
            last[0] = time.time()
            sys.stderr.write("\r  %s: %s copied\033[K" % (label, human_bytes(moved[0])))
            sys.stderr.flush()

    try:
        with tarfile.open(fileobj=pack.stdout, mode="r|gz") as tin, \
                tarfile.open(fileobj=unpack.stdin, mode="w|gz") as tout:
            for m in tin:
                # Long names travel in PAX headers, which would win over the new name and size.
                m.pax_headers = {k: v for k, v in m.pax_headers.items() if k not in ("path", "linkpath", "size")}
                m.name = rename("/" + m.name).lstrip("/")
                if m.issym() and m.linkname.startswith("/"):
                    m.linkname = rename(m.linkname)
                elif m.islnk():  # hard links name another member of the archive
                    m.linkname = rename("/" + m.linkname).lstrip("/")
                if m.isfile():
                    data = tin.extractfile(m)
                    if rewrite and m.name.endswith(".jsonl"):
                        body = rewrite(data.read().decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")
                        m.size = len(body)
                        data = io.BytesIO(body)
                    tout.addfile(m, data)
                    progress(m.size)
                else:
                    tout.addfile(m)
    except (OSError, EOFError, tarfile.TarError) as e:
        pack.kill()
        pack_err.append(str(e))
    finally:
        try:
            unpack.stdin.close()
        except OSError:
            pass
    if sys.stderr.isatty():
        sys.stderr.write("\r\033[K")
    out, err = unpack.stdout.read(), unpack.stderr.read()  # stdin is already closed: no communicate()
    unpack.wait()
    pack.wait()
    try:
        report = json.loads(out.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = {"written": 0, "skipped": 0, "failed": 1,
                  "errors": [(err.decode(errors="replace").strip().splitlines() or ["unpack failed"])[-1]]}
    if pack.returncode not in (0, None) or [e for e in pack_err if e.strip()]:
        report["failed"] = report.get("failed", 0) + 1
        report.setdefault("errors", []).extend([e for e in pack_err if e.strip()][-3:] or
                                               ["pack exited %d" % pack.returncode])
    report["bytes"] = moved[0]
    return report


def move_opencode(src, dst, cfg, sid, cwd, rewrite):
    """Copy one opencode session with opencode's own export and import. Returns an error message or None."""
    try:
        r = subprocess.run(move_cmd(src[0], cfg, src[1], "oc_export", {"id": sid}), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
        if r.returncode == 0:
            body = r.stdout.decode("utf-8")
            body = rewrite(body) if rewrite else body
            json.loads(body)  # complete?
            r = subprocess.run(move_cmd(dst[0], cfg, dst[1], "oc_import", {"cwd": cwd}), input=body.encode("utf-8"),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=900)
    except subprocess.TimeoutExpired:
        return "timeout"
    except ValueError as e:
        return "unreadable export: %s" % e
    if r.returncode != 0:
        return (r.stderr.decode(errors="replace").strip().splitlines() or ["exit %d" % r.returncode])[-1][:200]
    return None


def human_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024.0


def find_host(cfg, name):
    """(node, is_self) for a host name, online, of an OS that runs the move agent."""
    try:
        me, peers = discover()
    except (OSError, subprocess.CalledProcessError, ValueError):
        local = os.uname().nodename.split(".")[0]
        return {"name": name, "dns": None, "ip": None, "os": "linux", "online": True}, name == local
    for n in [me] + peers:
        if n["name"] == name:
            if n is not me and not n["online"]:
                sys.exit("claude-explorer: %s is offline" % name)
            if n["os"] not in ("linux", "macOS"):
                sys.exit("claude-explorer: %s runs %s; moves need Linux or macOS" % (name, n["os"]))
            return n, n is me
    sys.exit("claude-explorer: no host named %s on the tailnet" % name)


def move_main(argv):
    ap = argparse.ArgumentParser(
        prog="claude-explorer move",
        description="Move Claude Code and opencode sessions from one host to another (before maintenance, say): the "
                    "transcripts, their checkpoints and memory, and the folders they work in. Shows the plan "
                    "and asks first; nothing on the source host is changed or deleted.")
    ap.add_argument("sessions", nargs="*", metavar="SESSION",
                    help="which sessions: numbers from the list (12, 12-15), words of their name, request or "
                         "folder (\"osvc tax\"), or ids (6+ first characters); none: every session of the host")
    ap.add_argument("--from", dest="src", required=True, metavar="HOST", help="host the sessions are on")
    ap.add_argument("--to", dest="dst", required=True, metavar="HOST", help="host to move them to")
    ap.add_argument("--folder", action="append", default=[], metavar="DIR",
                    help="only sessions working in DIR or below (~ is the source home); repeatable")
    ap.add_argument("--days", type=float, default=3650, help="only sessions active in the last N days")
    ap.add_argument("--max-gb", type=float, default=MOVE_MAX_GB,
                    help="don't copy a folder bigger than this (default %(default)g GB); its sessions still move")
    ap.add_argument("--no-folders", action="store_true", help="move the sessions only, copy no folders")
    ap.add_argument("--dry-run", action="store_true", help="show the plan and stop")
    ap.add_argument("--yes", action="store_true", help="don't ask before copying")
    a = ap.parse_args(argv[1:])
    cfg = load_config()
    if a.src == a.dst:
        ap.error("--from and --to are the same host")
    src, dst = find_host(cfg, a.src), find_host(cfg, a.dst)
    accounts = claude_accounts(cfg)
    names = {d: n for n, d in accounts.items()}

    # 1. The sessions of the source host (every transcript, not only the latest of a resumed chain).
    data = claude_on_host(src[0], cfg, src[1], a.days)
    if "error" in data:
        sys.exit("claude-explorer: %s: %s" % (a.src, data["error"]))
    for w in data.get("warnings", []):
        print("warning: %s: %s" % (a.src, w), file=sys.stderr)
    src_home = data["home"]
    sessions = data["sessions"]
    for s in sessions:
        s["cwd"] = s["cwd"] or src_home
    nums = number_sessions(a.src, sessions)
    if a.sessions:
        sessions, counts = pick_sessions(sessions, nums, a.sessions, src_home)
        missing = [x for x, n in counts if not n]
        if missing:
            sys.exit("claude-explorer: no session matches %s on %s (see the list: --dry-run)" % (
                ", ".join(repr(x) for x in missing), a.src))
        for x, n in counts:
            if n > 1:
                print("%r matches %d sessions" % (x, n))
    if a.folder:
        roots = [os.path.normpath(f.replace("~", src_home, 1) if f.startswith("~") else f) for f in a.folder]
        sessions = [s for s in sessions if any(under(s["cwd"] or src_home, r) for r in roots)]
    if not sessions:
        sys.exit("claude-explorer: no session to move on %s" % a.src)
    for s in sessions:
        s["state"] = claude_classify(s)
    is_open = lambda s: s.get("live") or s.get("maybe_live")  # in doubt, it stays
    live = [s for s in sessions if is_open(s)]
    sessions = [s for s in sessions if not is_open(s)]
    claude = [s for s in sessions if s["tool"] == "claude"]  # files to copy
    opencode = [s for s in sessions if s["tool"] == "opencode"]  # rows of a database: exported and imported

    # 2. What each session needs, on both hosts.
    cap = int(a.max_gb * 2**30)
    scratch = lambda p: under(p, "/tmp") and not under(p, src_home)  # Claude's scratchpads and the like
    folders = sorted({s["cwd"] for s in sessions if not scratch(s["cwd"]) and s["cwd"] != src_home})
    if a.no_folders:
        folders = []
    info = move_inspect(src[0], cfg, src[1], {"sessions": [{"id": s["id"], "path": s["path"], "config": s["config"]}
                                                           for s in claude], "sizes": folders, "cap": cap})
    dst_probe = move_inspect(dst[0], cfg, dst[1], {"configs": sorted({s["config"] for s in claude})})
    dst_home = dst_probe["home"]
    oc_src = oc_dst = {"bin": None, "login": False, "have": {}}
    if opencode:
        oc_src = move_inspect(src[0], cfg, src[1], {"ids": [s["id"] for s in opencode]}, "opencode")
        oc_dst = move_inspect(dst[0], cfg, dst[1], {"ids": [x for s in opencode for x in
                                                            [s["id"]] + oc_src["have"].get(s["id"], [])]}, "opencode")

    def translate(path):
        return dst_home + path[len(src_home):] if under(path, src_home) else path

    renames = {}  # source path prefix -> target path prefix, longest first when applied
    for s in opencode:
        s["new_cwd"] = s["resume_in"] = translate(s["cwd"])
    for s in claude:
        old_dir = os.path.dirname(s["path"])
        # `claude --resume` finds a session from the folder it was started in (its projects/ folder name),
        # which may not be the last folder it worked in.
        start = (info["sessions"].get(s["id"]) or {}).get("start")
        project = next((p for p in (start, s["cwd"]) if p and project_dir_name(p) == os.path.basename(old_dir)), None)
        new_dir = os.path.dirname(translate(s["path"]))
        if project:
            new_dir = os.path.join(os.path.dirname(new_dir), project_dir_name(translate(project)))
        elif src_home != dst_home:
            print("warning: %s: can't tell which folder %s stands for; it keeps that name" % (
                s["id"][:8], os.path.basename(old_dir)), file=sys.stderr)
        renames[old_dir] = new_dir
        s["new_cwd"] = translate(s["cwd"])
        s["resume_in"] = translate(project or s["cwd"])
        s["new_path"] = os.path.join(new_dir, os.path.basename(s["path"]))
    renames[src_home] = dst_home
    order = sorted(renames, key=len, reverse=True)

    def rename(path):
        for p in order:
            if under(path, p):
                return renames[p] + path[len(p):]
        return path

    there_info = move_inspect(dst[0], cfg, dst[1], {"exists": [s["new_path"] for s in claude] +
                                                    [s["new_cwd"] for s in opencode] +
                                                    [translate(f) for f in folders],
                                                    "writable": [translate(f) for f in folders],
                                                    "sizes": [translate(f) for f in folders], "cap": 0})
    exists = there_info["exists"]
    copy = []
    folder_note = {}
    for f in folders:  # parents first: a copied parent brings its subfolders along
        size = info["sizes"].get(f)
        parent = next((g for g in copy if under(f, g)), None)
        if parent:
            folder_note[f] = "comes with %s" % parent
        elif exists.get(translate(f)):
            git = (there_info["sizes"].get(translate(f)) or {}).get("git")
            folder_note[f] = "already on %s%s, left as it is" % (
                a.dst, " (git %s, %d uncommitted there)" % (git["branch"], git["dirty"]) if git else "")
        elif size is None:
            folder_note[f] = "missing on %s, nothing to copy" % a.src
        elif size["over"]:
            folder_note[f] = "over %g GB: NOT copied (--max-gb, or copy it yourself)" % a.max_gb
        elif not there_info["writable"].get(translate(f)):
            folder_note[f] = "you can't create %s on %s: NOT copied" % (translate(f), a.dst)
        else:
            copy.append(f)
            folder_note[f] = "copy, %s in %d files%s" % (human_bytes(size["bytes"]), size["files"],
                                                         ", git %s, %d uncommitted" % (size["git"]["branch"],
                                                                                       size["git"]["dirty"])
                                                         if size["git"] else "")
    there = [s for s in sessions if (s["id"] in oc_dst["have"] if s["tool"] == "opencode" else
                                     exists.get(s["new_path"]))]
    todo = [s for s in sessions if s not in there]
    blocked = []  # (opencode session, why it can't move): opencode must run on both hosts, in the folder
    for s in todo:
        if s["tool"] == "opencode":
            missing = [h for h, oc in ((a.src, oc_src), (a.dst, oc_dst)) if not oc["bin"]]
            if missing:
                blocked.append((s, "opencode isn't installed on %s" % " and ".join(missing)))
            elif not exists.get(s["new_cwd"]) and not any(under(s["cwd"], f) for f in copy):
                blocked.append((s, "its folder won't be on %s; copy it there first" % a.dst))
    todo = [s for s in todo if not any(s is b for b, _ in blocked)]

    # 3. The plan.
    print("Move from %s (%s) to %s (%s)" % (a.src, src_home, a.dst, dst_home))
    def tilde(p):
        return "~" + p[len(src_home):] if under(p, src_home) else p

    def row(s, extra=""):
        return "  #%-4d %-46s %-11s %-4s %s%s" % (nums[s["id"]], one_line(s["title"] or s["first_prompt"], 46),
                                                 s["state"].lower(), ago(s["end"]), tilde(s["cwd"]), extra)

    print("\nSessions (%d to move%s):" % (len(todo), ", %d already there" % len(there) if there else ""))
    for s in sorted(todo, key=lambda s: nums[s["id"]]):
        print(row(s))
    if live:
        print("\nStill open on %s, NOT moved (exit them first, then run this again):" % a.src)
        for s in sorted(live, key=lambda s: nums[s["id"]]):
            print(row(s, "  (pid %s)" % s["live"]["pid"] if s.get("live") else
                      "  (maybe open: pid %s)" % s["maybe_live"]))
    if blocked:
        print("\nopencode sessions that can't move now:")
        for s, why in sorted(blocked, key=lambda b: nums[b[0]["id"]]):
            print(row(s, "  (%s)" % why))
    if folders:
        print("\nFolders:")
        for f in folders:
            shown = f if translate(f) == f else "%s -> %s" % (f, translate(f))
            print("  %s: %s" % (shown, folder_note[f]))
    homeless = sorted({s["cwd"] for s in todo if s["cwd"] != src_home and not exists.get(translate(s["cwd"]))
                       and not any(under(s["cwd"], f) for f in copy)})
    if homeless:
        print("\nThese sessions move, but their folder won't be on %s; copy it before resuming them:" % a.dst)
        for f in homeless:
            print("  " + f)
    no_login = [c for c, ok in dst_probe["logins"].items() if not ok]
    if no_login:
        print("\nNot logged in on %s: %s (log in there with `%s` and /login)" % (
            a.dst, ", ".join(names.get(c, c) for c in no_login),
            "; ".join(resume_cmd(c).replace(" --resume", "") for c in no_login)))
    if any(s["tool"] == "opencode" for s in todo) and not oc_dst["login"]:
        print("\nopencode has no login on %s (log in there with `opencode auth login`)" % a.dst)
    if src_home != dst_home:
        print("\nPaths under %s are rewritten to %s in the transcripts." % (src_home, dst_home))
    total = sum(info["sizes"][f]["bytes"] for f in copy)
    if not todo and not copy:
        print("\nNothing to do.")
        return
    if a.dry_run:
        print("\nDry run: nothing copied.")
        return
    if not a.yes:
        try:
            answer = input("\nCopy %d session(s) and %d folder(s) (%s) to %s? [y/N] " % (
                len(todo), len(copy), human_bytes(total), a.dst))
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes", "o", "oui"):
            print("Nothing copied.")
            return

    # 4. Copy: sessions first (small), then each folder. The target never replaces an existing file.
    rewrite = home_rewriter(src_home, dst_home)
    failed = False
    claude = [s for s in todo if s["tool"] == "claude"]
    opencode = [s for s in todo if s["tool"] == "opencode"]
    session_paths = sorted({p for s in claude for p in (info["sessions"].get(s["id"]) or {}).get("paths", [])})
    # where the target may write: its home, and account dirs that live outside it
    roots = sorted({dst_home} | {os.path.dirname(rename(p)) for p in session_paths if not under(p, src_home)})
    if session_paths:
        r = move_stream(src, dst, cfg, session_paths, rename, roots, rewrite, "sessions")
        print("sessions: %d files written, %d already there%s" % (r["written"], r["skipped"],
                                                                 ", %d FAILED" % r["failed"] if r["failed"] else ""))
        for e in r.get("errors", []):
            print("  " + e, file=sys.stderr)
        failed |= bool(r["failed"])
    for f in copy:
        r = move_stream(src, dst, cfg, [f], rename, [translate(f)], None, f)
        print("%s: %s, %d files written%s" % (translate(f), human_bytes(r["bytes"]), r["written"],
                                             ", %d FAILED" % r["failed"] if r["failed"] else ""))
        for e in r.get("errors", []):
            print("  " + e, file=sys.stderr)
        failed |= bool(r["failed"])

    for s in opencode:  # after the folders: the import runs in the session's own
        for sid in [s["id"]] + [x for x in oc_src["have"].get(s["id"], []) if x not in oc_dst["have"]]:
            error = move_opencode(src, dst, cfg, sid, s["new_cwd"], rewrite)
            if error:
                print("  opencode %s: FAILED: %s" % (sid, error), file=sys.stderr)
                failed = True
                break

    # 5. Check, remember, and say how to go on.
    check = move_inspect(dst[0], cfg, dst[1], {"exists": [s["new_path"] for s in claude]})["exists"]
    have = move_inspect(dst[0], cfg, dst[1], {"ids": [s["id"] for s in opencode]}, "opencode")["have"] \
        if opencode else {}
    arrived = [s for s in todo if (s["id"] in have if s["tool"] == "opencode" else check.get(s["new_path"]))]
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        with open(MOVE_STATE) as fh:
            log = json.load(fh)
    except (OSError, ValueError):
        log = []
    log.append({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "from": a.src, "to": a.dst,
                "sessions": [s["id"] for s in arrived], "folders": copy})
    with open(MOVE_STATE, "w") as fh:
        json.dump(log, fh, indent=1)
    print("\n%d of %d session(s) are on %s. Resume them there with:" % (len(arrived), len(todo), a.dst))
    for s in sorted(arrived, key=lambda s: (s["resume_in"], s["end"])):
        print("  #%-4d %s\n        ssh %s, then: cd %s && %s" % (
            nums[s["id"]], one_line(s["title"] or s["first_prompt"], 60), a.dst, shlex.quote(s["resume_in"]),
            resume_session(s)))
    print("\nThe originals are still on %s; nothing there was changed." % a.src)
    if failed or len(arrived) < len(todo):
        sys.exit(1)


# ---------------------------------------------------------------------------------------------
# export: the conversations of claude.ai, from its official data export, grouped by topic.
# ---------------------------------------------------------------------------------------------
WEB_STATE = os.path.join(STATE_DIR, "web.json")  # where the last export was: paths only, no content
WEB_URL = "https://claude.ai/chat/"
WEB_HELP = ("On claude.ai: Settings > Privacy > Export data. Download the file(s) from the link you get by email, "
            "then: claude-explorer export FILE.zip [FILE2.zip ...]")
WEB_THRESHOLD = 0.2
WORD_RE = re.compile(r"[^\W_]+(?:[-+#.][^\W_]+)*[+#]*")
# Words that say nothing about the topic (accents removed), in English and French.
WEB_STOP = set("""
a about after again all also am an and any are as at be because been before being but by can could did do does
doing don done each else every few for from get give go good had has have having he hello help her here hey hi him
his how i if in into is it its just know let like ll look make many may me more most much my need new no not now of
off ok on one only or other our out over please same she should so some such sure tell than thank thanks that the
their them then there these they thing things this those through to too two up us use using ve very want was way we
well were what when where which while who why will with without work would write yes you your
au aux avec avoir bien bonjour ca car ce ceci cela ces cet cette chaque comme comment dans de des donc du elle elles
en encore est et etait etre eu faire fais fait faut il ils je la le les leur leurs lui ma mais me meme merci mes moi
mon ne nos notre nous on ont ou oui par pas peu peut peux plus pour pourquoi pouvez puis qu quand que quel quelle
quels qui quoi sa sans se ses si son sont suis sur ta te tes toi ton tous tout toute toutes tres tu un une vais
veux voici vos votre voudrais vous
untitled conversation chat claude
""".split())


def web_words(text):
    """Topic words of a text: no accents, no case, no plural, no stop words."""
    text = unicodedata.normalize("NFKD", text.lower())
    out = []
    for w in WORD_RE.findall("".join(ch for ch in text if not unicodedata.combining(ch))):
        if w in WEB_STOP or len(w) < 2 or w.isdigit():
            continue
        out.append(w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def web_text(message):
    """What was said in a message, without thinking and tool calls."""
    blocks = [b.get("text") or "" for b in message.get("content") or []
              if isinstance(b, dict) and b.get("type") == "text"]
    return ("\n\n".join(b for b in blocks if b.strip()) or message.get("text") or "").strip()


def web_json_files(path):
    """(name, parsed JSON) of each .json file in an export: a .zip, its unzipped folder, or one file."""
    if os.path.isdir(path):
        for folder, _, names in os.walk(path):
            for name in sorted(names):
                if name.endswith(".json"):
                    with open(os.path.join(folder, name), encoding="utf-8") as f:
                        yield name, json.load(f)
    elif zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:  # read in memory, never extracted
            for name in sorted(z.namelist()):
                if name.endswith(".json"):
                    yield name, json.loads(z.read(name).decode("utf-8"))
    else:
        with open(path, encoding="utf-8") as f:
            try:
                data = json.load(f)
            except ValueError:
                raise ValueError("%s: neither a .zip nor JSON" % path) from None
        yield os.path.basename(path), data


def web_load(paths):
    """Conversations of all the exports, newest first; the latest copy of one that is in several."""
    found = {}
    for path in paths:
        seen = False
        for _, data in web_json_files(path):
            if isinstance(data, dict):
                data = data.get("conversations") or [data]
            for conv in data if isinstance(data, list) else []:
                if not (isinstance(conv, dict) and conv.get("uuid") and isinstance(conv.get("chat_messages"), list)):
                    continue  # users, projects, ...
                seen = True
                messages = [{"who": "user" if m.get("sender") == "human" else "claude", "text": web_text(m),
                             "time": m.get("created_at") or "",
                             "files": [f.get("file_name") for f in (m.get("attachments") or []) + (m.get("files") or [])
                                       if isinstance(f, dict) and f.get("file_name")]}
                            for m in conv["chat_messages"] if isinstance(m, dict)]
                messages = [m for m in messages if m["text"] or m["files"]]
                if not messages:
                    continue  # opened, nothing said
                asked = [m["text"] for m in messages if m["who"] == "user" and m["text"]]
                start = conv.get("created_at") or messages[0]["time"]
                new = {"id": conv["uuid"], "title": (conv.get("name") or "").strip() or
                       one_line(asked[0] if asked else "(untitled)", 60),
                       "start": start, "end": conv.get("updated_at") or messages[-1]["time"] or start,
                       "first_prompt": asked[0] if asked else "", "asked": asked, "messages": messages}
                if new["id"] not in found or new["end"] >= found[new["id"]]["end"]:
                    found[new["id"]] = new
        if not seen:
            raise ValueError("%s: no conversations in it; is it a claude.ai data export?" % path)
    return sorted(found.values(), key=lambda s: (s["end"], s["id"]), reverse=True)


def web_vectors(chats):
    """A unit vector of topic words per conversation: its title counts most, then your first requests."""
    counts = []
    for s in chats:
        tf = {}
        for text, weight in ((s["title"], 3), ("\n".join(x[:1500] for x in s["asked"][:3]), 1)):
            for w in web_words(text):
                tf[w] = tf.get(w, 0) + weight
        counts.append(tf)
    df = {}
    for tf in counts:
        for w in tf:
            df[w] = df.get(w, 0) + 1
    vectors = []
    for tf in counts:
        v = {w: (1 + math.log(n)) * math.log(1 + len(chats) / df[w]) for w, n in tf.items()}
        # The heaviest words only: a long pasted text shouldn't drown the topic.
        v = dict(sorted(v.items(), key=lambda x: (-x[1], x[0]))[:40])
        norm = math.sqrt(sum(x * x for x in v.values())) or 1
        vectors.append({w: x / norm for w, x in v.items()})
    return vectors


def web_topics(chats, threshold):
    """Group conversations about the same thing: closest pairs first, and two groups merge only if they are
    alike as a whole, so A~B and B~C don't chain unrelated A and C together."""
    vectors = web_vectors(chats)
    index = {}
    for i, v in enumerate(vectors):
        for w, x in v.items():
            index.setdefault(w, []).append((i, x))
    pairs = []
    for i, v in enumerate(vectors):
        sims = {}
        for w, x in v.items():
            for j, y in index[w]:
                if j > i:
                    sims[j] = sims.get(j, 0) + x * y
        pairs += [(-sim, i, j) for j, sim in sims.items() if sim >= threshold]
    group = list(range(len(chats)))
    members = {i: [i] for i in group}
    total = {i: dict(v) for i, v in enumerate(vectors)}
    for _, i, j in sorted(pairs):
        a, b = group[i], group[j]
        if a == b:
            continue
        # Average similarity between the members of the two groups.
        small, big = sorted((total[a], total[b]), key=len)
        if sum(x * big.get(w, 0) for w, x in small.items()) < threshold * len(members[a]) * len(members[b]):
            continue
        for w, x in total.pop(b).items():
            total[a][w] = total[a].get(w, 0) + x
        for k in members[b]:
            group[k] = a
        members[a] += members.pop(b)
    topics = []
    for a, ids in members.items():
        ids.sort()  # chats are newest first
        words = sorted(total[a].items(), key=lambda x: (-x[1], x[0]))[:4]
        topics.append({"words": [w for w, _ in words], "chats": [chats[i] for i in ids]})
    topics.sort(key=lambda t: t["chats"][0]["end"], reverse=True)
    topics.sort(key=lambda t: len(t["chats"]), reverse=True)
    for n, t in enumerate(topics, 1):
        t["number"] = n
    return topics


def web_find(chats, query):
    """Conversations with every word of query, those that have it in the title first, then the most recent."""
    words = [w for w in unicodedata.normalize("NFC", query).lower().split()]
    hits = []
    for s in chats:
        title = unicodedata.normalize("NFC", s["title"]).lower()
        text = title + "\n" + unicodedata.normalize("NFC", "\n".join(m["text"] for m in s["messages"])).lower()
        if all(w in text for w in words):
            hits.append((not all(w in title for w in words), s))
    return [s for _, s in sorted(hits, key=lambda h: h[0])]  # stable: newest first within each


def web_row(s, mark=" "):
    n = len(s["messages"])
    width = max(30, shutil.get_terminal_size((140, 24)).columns - 78)
    return "  %s %-5s %4d msg  %s%s  %s" % (mark, ago(s["end"]), n, WEB_URL, s["id"], one_line(s["title"], width))


def web_merged(topic):
    """Every conversation of a topic in one Markdown text, oldest first, to go on in a single one."""
    chats = sorted(topic["chats"], key=lambda s: s["start"])
    lines = ["# %d earlier conversations about: %s" % (len(chats), ", ".join(topic["words"])), "",
             "Exported from claude.ai, oldest first. Where they disagree, the later one is usually right."]
    for s in chats:
        lines += ["", "---", "", "# %s" % one_line(s["title"], 200), "",
                  "%s to %s, %s%s" % (s["start"][:10], s["end"][:10], WEB_URL, s["id"])]
        for m in s["messages"]:
            lines += ["", "**%s:**" % ("Me" if m["who"] == "user" else "Claude"), ""]
            lines += [m["text"]] if m["text"] else []
            lines += ["(attached, not included: %s)" % ", ".join(m["files"])] if m["files"] else []
    return "\n".join(lines) + "\n"


def web_main(argv):
    ap = argparse.ArgumentParser(prog="claude-explorer export",
                                 description="Find the topics spread over several claude.ai conversations",
                                 epilog=WEB_HELP)
    ap.add_argument("export", nargs="*", help="claude.ai data export: .zip file(s) or unzipped folder(s); "
                                              "default: the one(s) given last time")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--find", metavar="WORDS", help="conversations with all these words, to go on in one of them "
                                                      "instead of starting another")
    what.add_argument("--merge", nargs=2, metavar=("TOPIC", "FILE"),
                      help="write the conversations of topic number TOPIC to one Markdown FILE")
    ap.add_argument("--days", type=float, help="only conversations used in the last DAYS days (default: all)")
    ap.add_argument("--all", action="store_true", help="also list topics with a single conversation")
    ap.add_argument("--threshold", type=float, default=WEB_THRESHOLD, metavar="0-1",
                    help="how alike conversations of a topic are: lower groups more (default %(default)g)")
    ap.add_argument("--json", action="store_true", help="print the result as JSON, without the messages")
    a = ap.parse_args(argv[1:])
    if not 0 < a.threshold <= 1:
        ap.error("--threshold must be above 0 and at most 1")
    if a.merge and not a.merge[0].lstrip("#").isdigit():
        ap.error("--merge: TOPIC is the number shown by claude-explorer export")

    paths = [os.path.abspath(os.path.expanduser(p)) for p in a.export]
    if not paths:
        try:
            with open(WEB_STATE) as f:
                paths = json.load(f)["export"]
        except (OSError, ValueError, KeyError):
            sys.exit("claude-explorer export: no export yet. " + WEB_HELP)
    try:
        chats = web_load(paths)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as e:
        sys.exit("claude-explorer export: can't read the export: %s\n%s" % (e, WEB_HELP))
    if a.export:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(WEB_STATE, "w") as f:
            json.dump({"export": paths}, f)
    newest = chats[0]["end"] if chats else ""
    exclude = [re.compile(p, re.I) for p in load_config()["claude_exclude"]]
    chats = [s for s in chats if not any(p.search(s["title"]) or p.search(s["first_prompt"]) for p in exclude)]
    if a.days is not None:
        since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - a.days * 86400))
        chats = [s for s in chats if s["end"] >= since]

    def public(s):
        return {"id": s["id"], "title": s["title"], "url": WEB_URL + s["id"], "start": s["start"], "end": s["end"],
                "messages": len(s["messages"])}
    if a.find:
        hits = web_find(chats, a.find)
        if a.json:
            print(json.dumps([public(s) for s in hits], indent=1))
        else:
            print("\n".join(web_row(s) for s in hits) or "no conversation has: " + a.find)
    else:
        topics = web_topics(chats, a.threshold)
        several = [t for t in topics if len(t["chats"]) > 1]
        if a.merge:
            number, out = int(a.merge[0].lstrip("#")), os.path.expanduser(a.merge[1])
            topic = next((t for t in topics if t["number"] == number), None)
            if not topic:
                sys.exit("claude-explorer export: no topic %d" % number)
            try:  # private content: readable by you only, and never over another file
                with os.fdopen(os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                    f.write(web_merged(topic))
            except OSError as e:
                sys.exit("claude-explorer export: can't write %s: %s" % (out, e.strerror))
            print("%d conversation(s) about %s, %s: %s" % (len(topic["chats"]), ", ".join(topic["words"]),
                                                           human_bytes(os.path.getsize(out)), out))
            print("Attach it to one new conversation, or add it to a project's files, and go on from there.")
            return
        if a.json:
            print(json.dumps([{"number": t["number"], "words": t["words"], "chats": [public(s) for s in t["chats"]]}
                              for t in (topics if a.all else several)], indent=1))
        else:
            print("%d claude.ai conversations; %d topics are spread over %d of them" % (
                len(chats), len(several), sum(len(t["chats"]) for t in several)))
            for t in topics if a.all else several:
                print("\n#%d  %s (%d)" % (t["number"], ", ".join(t["words"]) or "?", len(t["chats"])))
                for i, s in enumerate(t["chats"]):
                    print(web_row(s, ">" if i == 0 and len(t["chats"]) > 1 else " "))
            if several:
                print("\n> most recent: go on there. Or put a topic in one file: claude-explorer export --merge TOPIC FILE.md")
    if newest and not a.json:
        print("The export's latest conversation is %s old; newer ones need a new export." % ago(newest),
              file=sys.stderr)
# Web interface: `claude-explorer web` serves the triage to a browser (stdlib http.server).
# ---------------------------------------------------------------------------------------------
def ui_resume(s, node, cfg, is_self):
    """Shell command that reopens a session where it lives: over ssh -t when it is on another host."""
    here = "cd %s && %s" % (shlex.quote(s["cwd"] or s["home"]), resume_session(s))
    if is_self:
        return here
    user = cfg["users"].get(s["node"], cfg["default_user"])
    return "ssh -t %s %s" % ("%s@%s" % (user, s["node"]) if user else s["node"], shlex.quote(here))


def ui_session(s, nodes, cfg):
    node, is_self = nodes.get(s["node"], ({}, False))
    git = s.get("git") or {}
    return {
        "id": s["id"], "short": short_id(s), "node": s["node"], "tool": s.get("tool") or "claude",
        "user": s.get("user") or "?",
        "account": s.get("account"), "project": project(s), "cwd": s["cwd"] or s["home"], "title": s["title"],
        "end": s["end"], "start": s.get("start"), "prompts": s.get("prompts"),
        "state": s["state"], "method": s["method"], "next": one_line(next_step(s), 600),
        "first_prompt": s["first_prompt"], "last_prompt": s["last_prompt"], "last_reply": s["last_reply"],
        "git": git_note(git) if git else None, "live": bool(s.get("live")), "maybe_live": bool(s.get("maybe_live")),
        "resume": ui_resume(s, node, cfg, is_self),
    }


UI_ANSWERS = ("Yes", "No", "I don't know")


def ui_answer(s, node, is_self, cfg, text):
    """Resume session s on its host with the user's reply, unattended (same limits as `dispatch`)."""
    if s.get("tool") == "opencode":
        return {"error": "opencode sessions can't be answered from here"}
    if s.get("live"):
        return {"error": "this session is open in a terminal on %s: answer it there" % s["node"]}
    shell = {"allow": shell_for(cfg, s["node"]), "deny": SHELL_DENY}
    b64 = lambda x: base64.b64encode(x.encode()).decode()
    return launcher(node, cfg, is_self, ["answer", s["id"], s["cwd"] or s["home"], s.get("config") or DEFAULT_CLAUDE,
                                         b64("web: " + text), b64(text), b64(json.dumps(shell))])


# Runs on the session's host: bring the terminal window holding a process to the front.
UI_FOCUS = r"""
import ctypes, ctypes.util, json, os, subprocess, sys
pid = int(sys.argv[1])
title = sys.argv[2].lower() if len(sys.argv) > 2 else ""

def emit(value):
    print(json.dumps(value))
    raise SystemExit

def run(args, env=None):
    try:
        return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True,
                              timeout=10, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return None

def parent(p):
    out = run(["ps", "-o", "ppid=", "-p", str(p)])
    return int(out) if out and out.strip().isdigit() else 0

chain, p = [], pid
while p > 1 and len(chain) < 40:
    chain.append(p)
    p = parent(p)
names = [(run(["ps", "-o", "comm=", "-p", str(c)]) or "").strip() for c in chain]
for n in names:
    if os.path.basename(n) in ("screen", "SCREEN", "tmux", "tmux: server") or n.startswith("tmux"):
        emit({"error": "it runs inside %s: attach to it (screen -r, tmux attach) on that host"
                       % os.path.basename(n).split(":")[0].lower()})
if any(os.path.basename(n) == "sshd" or n.startswith("sshd") for n in names):
    emit({"error": "it was started over ssh: its window is on the machine you connected from"})
if sys.platform == "darwin":
    tty = (run(["ps", "-o", "tty=", "-p", str(pid)]) or "").strip()
    if not tty or tty == "??":
        emit({"error": "no terminal holds this session"})
    tty = "/dev/" + tty
    for app, script in (
            ("iTerm", 'tell application "iTerm2" to repeat with w in windows\n repeat with t in tabs of w\n '
                      'repeat with s in sessions of t\n if tty of s is "%s" then\n select w\n tell t to select\n '
                      'activate\n return "ok"\n end if\n end repeat\n end repeat\n end repeat' % tty),
            ("Terminal", 'tell application "Terminal" to repeat with w in windows\n repeat with t in tabs of w\n '
                         'if tty of t is "%s" then\n set selected of t to true\n set index of w to 1\n activate\n '
                         'return "ok"\n end if\n end repeat\n end repeat' % tty)):
        if any(app.lower() in n.lower() for n in names) and (run(["osascript", "-e", script]) or "").strip() == "ok":
            emit({"ok": "shown in %s" % app})
    if not any(x in n for n in names for x in ("iTerm", "Terminal")):
        emit({"error": "its terminal (%s) isn't Terminal or iTerm" % tty})
    emit({"error": "macOS didn't let ssh control the terminal: on the Mac, answer the prompt or allow it once in "
                   "System Settings > Privacy & Security > Automation (sshd-keygen-wrapper)"})
try:
    with open("/proc/%d/environ" % pid, "rb") as f:
        environ = dict(x.split("=", 1) for x in f.read().decode(errors="replace").split("\0") if "=" in x)
except OSError:
    environ = {}
if environ.get("WT_SESSION") or "microsoft" in os.uname().release.lower():
    emit({"error": "it is in a Windows Terminal tab: this page can't pick a tab"})
env = dict(os.environ, **{k: environ[k] for k in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY") if k in environ})
if not env.get("DISPLAY"):
    emit({"error": "no graphical display for this session"})

def x11_activate():
    # EWMH through libX11 itself, so no wmctrl/xdotool is needed: find the windows of the session's
    # terminal (by _NET_WM_PID), prefer the one titled like the session, and ask the window manager to
    # activate it. None when libX11 or the display can't be used.
    lib = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        x = ctypes.cdll.LoadLibrary(lib)
    except OSError:
        return None
    if env.get("XAUTHORITY"):
        os.environ["XAUTHORITY"] = env["XAUTHORITY"]
    ul, vp = ctypes.c_ulong, ctypes.c_void_p
    x.XOpenDisplay.restype, x.XOpenDisplay.argtypes = vp, [ctypes.c_char_p]
    x.XDefaultRootWindow.restype, x.XDefaultRootWindow.argtypes = ul, [vp]
    x.XInternAtom.restype, x.XInternAtom.argtypes = ul, [vp, ctypes.c_char_p, ctypes.c_int]
    x.XGetWindowProperty.argtypes = [vp, ul, ul, ctypes.c_long, ctypes.c_long, ctypes.c_int, ul, ctypes.POINTER(ul),
                                     ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ul), ctypes.POINTER(ul),
                                     ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte))]
    x.XSendEvent.argtypes = [vp, ul, ctypes.c_int, ctypes.c_long, vp]
    x.XFree.argtypes, x.XFlush.argtypes, x.XCloseDisplay.argtypes = [vp], [vp], [vp]
    dpy = x.XOpenDisplay(env["DISPLAY"].encode())
    if not dpy:
        return None
    try:
        root = x.XDefaultRootWindow(dpy)
        atom = lambda name: x.XInternAtom(dpy, name.encode(), 0)

        def prop(win, name):
            kind, fmt, n, after = ul(), ctypes.c_int(), ul(), ul()
            data = ctypes.POINTER(ctypes.c_ubyte)()
            if x.XGetWindowProperty(dpy, win, atom(name), 0, 1 << 16, 0, 0, ctypes.byref(kind), ctypes.byref(fmt),
                                    ctypes.byref(n), ctypes.byref(after), ctypes.byref(data)) != 0 or not data:
                return None
            try:
                if fmt.value == 32:  # Xlib hands 32-bit items back as C longs
                    return list(ctypes.cast(data, ctypes.POINTER(ul))[:n.value])
                return bytes(data[:n.value]).decode("utf-8", "replace")
            finally:
                x.XFree(data)

        found = []
        for win in prop(root, "_NET_CLIENT_LIST") or []:
            owner = (prop(win, "_NET_WM_PID") or [0])[0]
            if owner in chain:
                found.append((win, prop(win, "_NET_WM_NAME") or prop(win, "WM_NAME") or ""))
        if not found:
            return False
        win = next((w for w, name in found if title and title in name.lower()), found[0][0])

        class ClientMessage(ctypes.Structure):
            _fields_ = [("type", ctypes.c_int), ("serial", ul), ("send_event", ctypes.c_int), ("display", vp),
                        ("window", ul), ("message_type", ul), ("format", ctypes.c_int), ("l", ctypes.c_long * 5)]

        class XEvent(ctypes.Union):
            _fields_ = [("xclient", ClientMessage), ("pad", ctypes.c_long * 24)]

        ev = XEvent()
        ev.xclient.type, ev.xclient.send_event, ev.xclient.display = 33, 1, dpy  # ClientMessage
        ev.xclient.window, ev.xclient.message_type, ev.xclient.format = win, atom("_NET_ACTIVE_WINDOW"), 32
        ev.xclient.l[0] = 2  # from a pager: window managers honour it even against focus stealing prevention
        x.XSendEvent(dpy, root, 0, (1 << 20) | (1 << 19), ctypes.byref(ev))
        x.XFlush(dpy)
        return len(found)
    finally:
        x.XCloseDisplay(dpy)

shown = x11_activate()
if shown:
    emit({"ok": "window shown" + (" (the terminal has %d windows: the one titled like the session if any)" % shown
                                  if shown > 1 else "")})
listing = run(["wmctrl", "-lp"], env)
if listing:
    for line in listing.splitlines():
        cols = line.split(None, 4)
        if len(cols) > 2 and cols[2].isdigit() and int(cols[2]) in chain:
            run(["wmctrl", "-ia", cols[0]], env)
            emit({"ok": "window shown"})
for c in chain:
    wid = (run(["xdotool", "search", "--pid", str(c)], env) or "").split()
    if wid:
        run(["xdotool", "windowactivate", wid[-1]], env)
        emit({"ok": "window shown"})
if shown is None and listing is None and run(["xdotool", "version"], env) is None:
    emit({"error": "can't reach the display %s (or install wmctrl or xdotool)" % env["DISPLAY"]})
emit({"error": "no window found for this session (Wayland, or a terminal multiplexer?)"})
"""


def ui_focus(s, node, is_self, cfg):
    pid = (s.get("live") or {}).get("pid")
    if not pid:
        return {"error": "this session isn't open anywhere: use Open in terminal"}
    try:
        r = subprocess.run(remote_python(node, cfg, is_self, [str(pid), s.get("title") or ""]), input=UI_FOCUS,
                           stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        return json.loads(r.stdout.strip().splitlines()[-1])
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return {"error": "%s didn't answer" % s["node"]}


def ui_terminal(cmd, title):
    """Open a terminal window on this machine (where `web` runs) that runs cmd, then stays open."""
    keep = "%s; exec \"${SHELL:-bash}\" -l" % cmd
    try:
        if os.environ.get("WSL_DISTRO_NAME") and shutil.which("wt.exe"):
            subprocess.Popen(["wt.exe", "-w", "0", "new-tab", "--title", title, "wsl.exe", "-d",
                              os.environ["WSL_DISTRO_NAME"], "--", "bash", "-lc", keep],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            return {"ok": "opened in a new Windows Terminal tab"}
        if sys.platform == "darwin":
            script = 'tell application "Terminal"\n do script %s\n activate\nend tell' % json.dumps(keep)
            subprocess.run(["osascript", "-e", script], stdout=subprocess.DEVNULL, timeout=15, check=True)
            return {"ok": "opened in Terminal"}
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            for term in (["x-terminal-emulator", "-e"], ["gnome-terminal", "--"], ["konsole", "-e"],
                         ["xfce4-terminal", "-x"], ["xterm", "-e"]):
                if shutil.which(term[0]):
                    subprocess.Popen(term + ["bash", "-lc", keep], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                    return {"ok": "opened in " + term[0]}
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": "couldn't open a terminal: %s" % e}
    return {"error": "no terminal can be opened where claude-explorer web runs (no display)"}


BOARD_FILE = os.path.join(STATE_DIR, "board.json")
BOARD_COLUMNS = [("waiting", "Waiting for help"), ("helping", "Someone is helping"), ("done", "Done")]
BOARD_KEEP_DONE = 7 * 86400
BOARD_METHODS = ("COMMAND", "GIT", "ANSWER", "RESTART")  # waiting for someone: not running, idle or done
BOARD_FIELDS = {"id": 80, "short": 16, "node": 80, "user": 80, "tool": 20, "project": 200, "cwd": 400, "title": 300,
                "end": 40, "state": 20, "method": 20, "next": 700, "last_prompt": 500, "last_reply": 1600, "git": 300}


class Board:
    """A kanban of the sessions waiting for something, shared by the people who publish to it."""

    def __init__(self, path=BOARD_FILE):
        import threading
        self.path, self.lock = path, threading.Lock()
        try:
            with open(path) as f:
                self.cards = json.load(f).get("cards", {})
        except (OSError, ValueError):
            self.cards = {}

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"cards": self.cards}, f)
        os.replace(tmp, self.path)

    def note(self, card, by, text, system=False):
        card["notes"].append({"by": by, "at": time.time(), "text": text[:2000], "system": system})
        del card["notes"][:-100]

    def publish(self, owner, sessions):
        """owner (user@host) waits on these sessions; its cards that aren't among them were resolved."""
        now, seen = time.time(), set()
        with self.lock:
            for s in sessions[:500]:
                if not isinstance(s, dict) or s.get("method") not in BOARD_METHODS or not s.get("id"):
                    continue
                key = "%s:%s" % (owner, s["id"])
                seen.add(key)
                card = self.cards.get(key)
                session = {k: str(s.get(k) or "")[:n] for k, n in BOARD_FIELDS.items()}
                if card is None:
                    card = self.cards[key] = {"key": key, "owner": owner, "column": "waiting", "helper": None,
                                              "created": now, "notes": []}
                elif card["column"] == "done" and card.get("auto") and session["end"] > card["session"]["end"]:
                    card.update(column="waiting", auto=False, helper=None)  # waiting again, on something new
                    self.note(card, owner, "waiting again", True)
                card["session"], card["seen"] = session, now
            for key, card in self.cards.items():
                if card["owner"] == owner and key not in seen and card["column"] != "done":
                    card.update(column="done", auto=True, done_at=now)
                    self.note(card, owner, "no longer waiting on its host", True)
            for key in [k for k, c in self.cards.items()
                        if c["column"] == "done" and now - c.get("done_at", now) > BOARD_KEEP_DONE]:
                del self.cards[key]
            self.save()
        return {"ok": len(seen)}

    def act(self, key, action, by, text=""):
        with self.lock:
            card = self.cards.get(key)
            if not card:
                return {"error": "no such card (it may have been resolved)"}
            if action == "help":
                card.update(column="helping", helper=by)
                self.note(card, by, "is helping", True)
            elif action == "unhelp":
                card.update(column="waiting", helper=None)
                self.note(card, by, "stopped helping", True)
            elif action == "done":
                card.update(column="done", auto=False, done_at=time.time())
                self.note(card, by, "marked it done", True)
            elif action == "reopen":
                card.update(column="helping" if card.get("helper") else "waiting", auto=False)
                self.note(card, by, "reopened it", True)
            elif action == "note" and text.strip():
                self.note(card, by, text.strip())
            else:
                return {"error": "unknown action"}
            self.save()
        return {"ok": True}

    def snapshot(self):
        with self.lock:
            return {"columns": BOARD_COLUMNS, "cards": sorted(self.cards.values(), key=lambda c: c["session"]["end"],
                                                              reverse=True)}


class BoardLink:
    """This instance's way to the board: its own Board (--host-board) or another instance's (--board URL)."""

    def __init__(self, me, board=None, url=None):
        self.me, self.board, self.where = me, board, "this machine"
        if url:
            parts = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
            self.base = "%s://%s" % (parts.scheme, parts.netloc)
            self.token = (urllib.parse.parse_qs(parts.query).get("token") or [None])[0]
            self.where = parts.netloc

    def call(self, path, body=None):
        if self.board is not None:
            if path == "/api/board":
                return self.board.snapshot()
            if path == "/api/board/publish":
                return self.board.publish(body["owner"], body["sessions"])
            return self.board.act(body["key"], body["action"], body["by"], body.get("text", ""))
        headers = {"X-Claude-Explorer": "1", "Content-Type": "application/json", "X-Board-Peer": "1"}
        if self.token:
            headers["X-Token"] = self.token
        req = urllib.request.Request(self.base + path, headers=headers, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"error": "board at %s: %s" % (self.where, getattr(e, "reason", e))}

    def publish(self, sessions):
        by_owner = {}
        for s in sessions:
            by_owner.setdefault("%s@%s" % (s.get("user") or "?", s["node"]), []).append(s)
        return [self.call("/api/board/publish", {"owner": o, "sessions": ss}) for o, ss in by_owner.items()]

    def get(self):
        r = self.call("/api/board")
        if "error" not in r:
            r.update(me=self.me, where=self.where)
        return r

    def act(self, key, action, text="", by=None):
        return self.call("/api/board/act", {"key": key, "action": action, "text": text, "by": by or self.me})


class UiScanner:
    """Reads every host in the background, at most one scan at a time; keeps the latest result."""

    def __init__(self, cfg, only, days, every, board=None):
        import threading
        self.cfg, self.only, self.days, self.every, self.board = cfg, only, days, every, board
        self.lock, self.wake = threading.Lock(), threading.Event()
        self.state = {"sessions": [], "errors": [], "skipped": [], "hosts": [], "scanned": None,
                      "scanning": True, "seconds": None, "days": days, "answered": {}}
        self.raw, self.answered = {}, {}  # session id -> (session, node, is_self); id -> what was sent
        threading.Thread(target=self.loop, daemon=True).start()

    def scan(self):
        t0 = time.time()
        try:
            hosts = {}
            sessions, errors, skipped, targets = claude_sessions(self.cfg, self.only, self.days, hosts)
        except (OSError, ValueError, subprocess.CalledProcessError) as e:
            with self.lock:
                self.state.update(scanning=False, errors=[{"node": "tailscale", "error": str(e)[:160]}])
            return
        nodes = {n["name"]: (n, is_self) for n, is_self in targets}
        rows = sorted((ui_session(s, nodes, self.cfg) for s in sessions), key=lambda r: r["end"], reverse=True)
        with self.lock:
            self.raw = {s["id"]: (s, *nodes.get(s["node"], ({}, False))) for s in sessions}
            self.state = {"sessions": rows, "errors": errors, "days": self.days, "answered": self.answered,
                          "users": hosts,
                          "skipped": [{"name": p["name"], "os": p["os"], "online": p["online"]} for p in skipped],
                          "hosts": sorted(nodes), "scanned": time.time(), "scanning": False,
                          "seconds": round(time.time() - t0, 1), "board": bool(self.board)}
        if self.board:
            # Sign as this host is named in the sessions (its Tailscale name), not by its local hostname.
            here = next((n["name"] for n, is_self in nodes.values() if is_self), None)
            if here:
                self.board.me = "%s@%s" % (self.board.me.rsplit("@", 1)[0], here)
            failed = [r["error"] for r in self.board.publish(rows) if "error" in r]
            if failed:
                with self.lock:
                    self.state["errors"] = self.state["errors"] + [{"node": "board", "error": failed[0]}]

    def loop(self):
        while True:
            self.scan()
            self.wake.wait(self.every)
            self.wake.clear()
            with self.lock:
                self.state["scanning"] = True

    def refresh(self):
        with self.lock:
            self.state["scanning"] = True
        self.wake.set()

    def answer(self, sid, text):
        with self.lock:
            found = self.raw.get(sid)
            if sid in self.answered and time.time() - self.answered[sid]["at"] < 600:
                return {"error": "already answered %r: wait for Claude to finish" % self.answered[sid]["text"]}
        if not found:
            return {"error": "unknown session: refresh the page"}
        s, node, is_self = found
        r = ui_answer(s, node, is_self, self.cfg, text)
        if "error" not in r:
            with self.lock:
                self.answered[sid] = {"text": text, "at": time.time(), "node": s["node"]}
        return r

    def open(self, sid, mode):
        with self.lock:
            found = self.raw.get(sid)
        if not found:
            return {"error": "unknown session: refresh the page"}
        s, node, is_self = found
        if mode == "show":
            return ui_focus(s, node, is_self, self.cfg)
        if s.get("live"):
            return {"error": "still open on %s: a second copy would fight over it. Use Show window, or close it "
                             "first" % s["node"]}
        return ui_terminal(ui_resume(s, node, self.cfg, is_self), project(s)[:40])

    def snapshot(self):
        with self.lock:
            return json.dumps(self.state)


def ui_main(argv):
    import http.server
    ap = argparse.ArgumentParser(prog="claude-explorer web",
                                 description="Serve the triage of every host's sessions to a web browser")
    ap.add_argument("--days", type=float, default=60, help="look back this many days (default %(default)g)")
    ap.add_argument("--hosts", help="comma-separated host names")
    ap.add_argument("--every", type=float, default=120, metavar="SEC",
                    help="read every host again after SEC seconds (default %(default)g); the page can ask sooner")
    ap.add_argument("--bind", default="127.0.0.1", metavar="ADDR",
                    help="address to listen on (default %(default)s: this machine only)")
    ap.add_argument("--port", type=int, default=8768, help="TCP port (default %(default)s)")
    ap.add_argument("--token", help="require ?token=TOKEN (or an X-Token header) on every request")
    board = ap.add_mutually_exclusive_group()
    board.add_argument("--host-board", action="store_true",
                       help="keep the shared board of waiting sessions here, for the people who publish to it")
    board.add_argument("--board", metavar="URL",
                       help="publish your waiting sessions to the board kept by another claude-explorer web "
                            "(http://host:8768/?token=...); default: \"board\" in the config")
    a = ap.parse_args(argv[1:])
    cfg = load_config()
    only = set(x for x in a.hosts.split(",") if x) if a.hosts else None
    try:
        import pwd
        me = "%s@%s" % (pwd.getpwuid(os.getuid()).pw_name, discover()[0]["name"])
    except (ImportError, KeyError, OSError, ValueError, subprocess.CalledProcessError):
        me = "%s@%s" % (os.environ.get("USER", "?"), os.uname().nodename.split(".")[0])
    link = (BoardLink(me, board=Board()) if a.host_board else
            BoardLink(me, url=a.board or cfg.get("board")) if (a.board or cfg.get("board")) else None)
    scanner = UiScanner(cfg, only, a.days, max(10.0, a.every), link)
    page = UI_PAGE.replace("__ANSWERS__", json.dumps(UI_ANSWERS)).replace("__METHODS__", json.dumps(CLAUDE_METHODS)).replace(
        "__STATES__", json.dumps(CLAUDE_STATES)).encode()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def allowed(self):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if a.token and a.token not in query.get("token", []) and self.headers.get("X-Token") != a.token:
                self.send_error(403, "forbidden: add ?token=...")
                return False
            return True

        def send(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.allowed():
                return
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                return self.send(page, "text/html; charset=utf-8")
            if path == "/api/sessions":
                return self.send(scanner.snapshot().encode(), "application/json")
            if path == "/api/board":
                r = link.get() if link else {"error": "no board", "me": me}
                return self.send(json.dumps(r).encode(), "application/json")
            self.send_error(404)

        def do_POST(self):
            if not self.allowed():
                return
            # Only this page may act: a custom header can't be sent cross-site without a CORS preflight,
            # which this server never grants, so another website open in the browser can't answer sessions.
            origin = self.headers.get("Origin")
            if self.headers.get("X-Claude-Explorer") != "1" or (
                    origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host")):
                return self.send_error(403, "forbidden")
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/refresh":
                scanner.refresh()
                return self.send(b'{"ok": true}', "application/json")
            if path.startswith("/api/board/"):
                try:
                    body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4000000)))
                except (ValueError, TypeError):
                    return self.send_error(400, "bad request")
                if not link:
                    r = {"error": "no board here"}
                elif path == "/api/board/publish" and a.host_board:  # from another instance
                    r = link.call(path, body) if isinstance(body.get("sessions"), list) and body.get("owner") \
                        else {"error": "bad request"}
                elif path == "/api/board/act":
                    # This page acts as this instance's user; another instance (peer) says who acts.
                    peer = a.host_board and self.headers.get("X-Board-Peer") == "1"
                    r = link.act(str(body.get("key")), str(body.get("action")), str(body.get("text") or ""),
                                 by=str(body.get("by")) if peer else None)
                else:
                    r = {"error": "not here"}
                return self.send(json.dumps(r).encode(), "application/json")
            if path not in ("/api/answer", "/api/open"):
                return self.send_error(404)
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10000)))
                sid = str(body["id"])
                arg = str(body["text"] if path == "/api/answer" else body["mode"])
            except (ValueError, KeyError, TypeError):
                return self.send_error(400, "bad request")
            if path == "/api/open":
                r = scanner.open(sid, arg) if arg in ("show", "terminal") else {"error": "bad mode"}
            else:
                r = {"error": "not an allowed answer"} if arg not in UI_ANSWERS else scanner.answer(sid, arg)
            self.send(json.dumps(r).encode(), "application/json")

    srv = http.server.ThreadingHTTPServer((a.bind, a.port), Handler)
    srv.daemon_threads = True
    host = "localhost" if a.bind in ("127.0.0.1", "::1") else ("[%s]" % a.bind if ":" in a.bind else a.bind)
    print("claude-explorer web: http://%s:%d/%s  (Ctrl-C to stop)" % (host, a.port,
                                                                     "?token=" + a.token if a.token else ""),
          flush=True)
    srv.serve_forever()


UI_PAGE = r'''<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Explorer</title>
<style>
:root{--bg:#faf9f5;--card:#fff;--line:#e6e2d6;--txt:#1f1e1b;--dim:#6b6860;--acc:#c96442;--acc-soft:#f3e3da;
--ok:#2f7d4f;--warn:#a86b00;--bad:#c0392b;--info:#2f6fb0;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:dark){:root{--bg:#1c1b19;--card:#262523;--line:#3a3834;--txt:#ece9e1;--dim:#a29e94;
--acc:#e08a63;--acc-soft:#3d2e27;--ok:#6cc08b;--warn:#e0b04f;--bad:#ef7b6e;--info:#7fb2e8}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
header{position:sticky;top:0;z-index:3;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(8px);
border-bottom:1px solid var(--line);padding:12px 24px}
.top{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
h1{font-size:18px;margin:0;font-weight:650}
h1 span{color:var(--acc)}
.status{color:var(--dim);font-size:13px;margin-left:auto;display:flex;align-items:center;gap:8px}
.spin{width:12px;height:12px;border:2px solid var(--line);border-top-color:var(--acc);border-radius:50%;animation:r 1s linear infinite;display:none}
.scanning .spin{display:inline-block}
@keyframes r{to{transform:rotate(360deg)}}
button,select,input{font:inherit;color:inherit}
.btn{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:5px 12px;cursor:pointer}
.btn:hover{border-color:var(--acc)}
.btn.primary{background:var(--acc);border-color:var(--acc);color:#fff}
.controls{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
input[type=search]{flex:1;min-width:220px;max-width:420px;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 10px}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
.seg button{border:0;background:var(--card);padding:5px 11px;cursor:pointer;color:var(--dim)}
.seg button.on{background:var(--acc-soft);color:var(--acc);font-weight:600}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{border:1px solid var(--line);border-radius:20px;padding:2px 10px;font-size:12px;cursor:pointer;background:var(--card);color:var(--dim)}
.chip.on{border-color:var(--acc);color:var(--acc);background:var(--acc-soft)}
.chip .n{opacity:.7;margin-left:4px}
label.chk{color:var(--dim);font-size:13px;display:flex;gap:5px;align-items:center;cursor:pointer}
main{padding:18px 24px 50px;max-width:1500px;margin:0 auto}
.summary{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px}
.pill{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 14px;cursor:pointer;min-width:120px}
.pill .v{font-size:20px;font-weight:650;font-variant-numeric:tabular-nums}
.pill .k{color:var(--dim);font-size:12px}
.pill:hover{border-color:var(--acc)}
section{margin-bottom:22px}
section h2{font-size:14px;margin:0 0 8px;display:flex;align-items:center;gap:8px;font-weight:600}
section h2 .n{color:var(--dim);font-weight:400}
.list{display:flex;flex-direction:column;gap:8px}
.s{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;border-left:3px solid var(--line)}
.COMMAND{--m:var(--info)}.GIT{--m:var(--warn)}.ANSWER{--m:var(--acc)}.RESTART{--m:var(--bad)}
.WAIT{--m:var(--ok)}.CLOSE{--m:#8a7fb8}.DONE{--m:var(--dim)}
.s{display:grid;grid-template-columns:52px 1fr;gap:0 14px;border-left-color:var(--m)}
.s>.body{min-width:0}
.illu{width:52px;height:52px;border-radius:12px;display:grid;place-items:center;color:var(--m);
background:color-mix(in srgb,var(--m) 13%,transparent);border:1px solid color-mix(in srgb,var(--m) 25%,transparent)}
.illu svg{width:38px;height:38px;overflow:visible}
.illu.sm{width:30px;height:30px;border-radius:8px}.illu.sm svg{width:22px;height:22px}
.pill{display:flex;align-items:center;gap:10px}
.pill .illu{width:38px;height:38px;border-radius:10px}.pill .illu svg{width:28px;height:28px}
@keyframes sand{0%,100%{transform:scaleY(1)}50%{transform:scaleY(.55)}}
@keyframes blink{0%,49%{opacity:1}50%,100%{opacity:0}}
@keyframes zz{0%{transform:translate(0,0);opacity:0}30%{opacity:1}100%{transform:translate(4px,-6px);opacity:0}}
@keyframes spinr{to{transform:rotate(360deg)}}
.anim-sand{transform-origin:20px 14px;animation:sand 2.4s ease-in-out infinite}
.anim-blink{animation:blink 1.1s steps(1) infinite}
.anim-z{animation:zz 2.6s ease-out infinite}.anim-z2{animation:zz 2.6s ease-out 1.3s infinite}
@media (prefers-reduced-motion:reduce){.anim-sand,.anim-blink,.anim-z,.anim-z2{animation:none}}
.line1{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.proj{font-weight:600}
.tag{font-size:11px;padding:0 7px;border-radius:20px;border:1px solid var(--line);color:var(--dim);white-space:nowrap}
.tag.host{color:var(--txt)}
.tag.live{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 50%,var(--line))}
.tag.st{color:var(--acc);border-color:color-mix(in srgb,var(--acc) 40%,var(--line))}
.ago{margin-left:auto;color:var(--dim);font-size:12px;font-variant-numeric:tabular-nums;white-space:nowrap}
.next{margin-top:4px;white-space:pre-wrap;word-break:break-word}
.next.cmd{font-family:var(--mono);font-size:13px;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:4px 8px;display:inline-block}
.acts{display:flex;gap:8px;margin-top:8px;align-items:center;flex-wrap:wrap}
.acts .btn{font-size:12px;padding:3px 10px}
.answer{display:inline-flex;gap:6px;align-items:center;margin-right:6px;padding-right:12px;border-right:1px solid var(--line)}
.answer .btn{font-weight:600}
.answer .btn.yes{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 45%,var(--line))}
.answer .btn.no{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 45%,var(--line))}
.answer .btn.idk{color:var(--dim)}
.answer .btn:disabled{opacity:.45;cursor:not-allowed}
.sent{font-size:12px;color:var(--ok);font-weight:600}
.mini{font-family:var(--mono);font-size:11px;color:var(--dim)}
details.more{margin-top:8px}
details.more summary{cursor:pointer;color:var(--dim);font-size:12px}
.kv{display:grid;grid-template-columns:110px 1fr;gap:4px 12px;font-size:13px;margin-top:6px}
.kv .k{color:var(--dim)}
.kv .v{white-space:pre-wrap;word-break:break-word}
.reply{max-height:260px;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:6px 9px;font-size:13px}
.empty{color:var(--dim);text-align:center;padding:50px 0}
.errs:empty,.people:empty{display:none}
body.board .controls #by,body.board .controls #sort,body.board .controls .chk,body.board #summary,body.board #groups,body.board #people{display:none}
body:not(.board) #board{display:none}
.boardhead{color:var(--dim);font-size:13px;margin-bottom:12px}
.cols{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px;align-items:start}
@media (max-width:900px){.cols{grid-template-columns:1fr}}
.col{background:color-mix(in srgb,var(--line) 35%,transparent);border-radius:12px;padding:10px;min-height:120px}
.col h2{font-size:13px;margin:2px 4px 10px;display:flex;gap:6px}
.col h2 .n{color:var(--dim);font-weight:400}
.bk{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--m);border-radius:10px;padding:9px 11px;margin-bottom:9px}
.bk .line1{gap:6px}
.bk .illu{width:30px;height:30px;border-radius:8px}.bk .illu svg{width:22px;height:22px}
.bk .next{font-size:13px;margin-top:6px}
.bk .owner{font-weight:600}
.bk .helper{color:var(--ok);font-size:12px}
.notes{margin-top:8px;display:flex;flex-direction:column;gap:4px}
.notes .n{font-size:12px;background:var(--bg);border-radius:6px;padding:4px 7px;white-space:pre-wrap;word-break:break-word}
.notes .n.sys{background:none;color:var(--dim);padding:0 7px}
.notes .n b{font-weight:600}
.bk textarea{width:100%;margin-top:6px;font:inherit;font-size:12px;background:var(--bg);color:var(--txt);border:1px solid var(--line);border-radius:6px;padding:5px 7px;resize:vertical;min-height:32px}
.bk .acts{margin-top:6px}
.setup{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;max-width:760px}
.setup code{font-family:var(--mono);font-size:12px;background:var(--bg);padding:1px 5px;border-radius:4px}
.people{margin-bottom:16px;padding:10px 14px;border-radius:10px;font-size:13px;background:var(--card);border:1px solid var(--line)}
.people .t{font-weight:600;margin-bottom:4px}
.people .h{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:3px 0}
.people .h b{min-width:90px}
.people .u{border:1px solid var(--line);border-radius:20px;padding:1px 9px;font-size:12px}
.people .u.on{border-color:color-mix(in srgb,var(--ok) 50%,var(--line))}
.people .u.on::before{content:"● ";color:var(--ok)}
.people .note{color:var(--dim);font-size:12px;margin-top:4px}
.errs{display:flex;flex-direction:column;gap:4px;margin-bottom:16px;padding:10px 14px;border-radius:10px;font-size:13px;
background:color-mix(in srgb,var(--bad) 9%,var(--card));border:1px solid color-mix(in srgb,var(--bad) 35%,var(--line))}
.errs .t{font-weight:600;color:var(--bad)}
.errs .e{font-family:var(--mono);font-size:12px;word-break:break-word}
.errs .e b{font-family:system-ui,sans-serif}
.errs .e.partial{color:var(--dim)}
.foot{color:var(--dim);font-size:12px;margin-top:6px}
.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%);background:var(--txt);color:var(--bg);padding:7px 14px;border-radius:8px;font-size:13px;opacity:0;transition:opacity .2s;pointer-events:none}
.toast.on{opacity:1}
</style></head><body>
<header id="hdr"><div class="top"><h1>Claude <span>Explorer</span></h1>
<div class="seg" id="view"><button data-view="sessions" class="on">My sessions</button><button data-view="board">Board</button></div>
<div class="status"><span class="spin"></span><span id="status">reading hosts…</span>
<button class="btn primary" id="refresh">Refresh</button></div></div>
<div class="controls">
<input type="search" id="q" placeholder="Filter: project, folder, request, reply…">
<div class="seg" id="by"><button data-by="method" class="on">To do</button><button data-by="state">State</button><button data-by="node">Host</button><button data-by="user">User</button><button data-by="date">Date</button></div>
<div class="seg" id="sort" title="Order by the time of the last action"><button data-sort="new" class="on">Newest first</button><button data-sort="old">Oldest first</button></div>
<label class="chk"><input type="checkbox" id="all"> show done</label>
<label class="chk" title="Only the sessions open in a terminal right now (or maybe open)"><input type="checkbox" id="open"> open only</label>
<div class="chips" id="hosts"></div></div></header>
<main><div class="errs" id="errs"></div><div class="people" id="people"></div><div class="summary" id="summary"></div><div id="groups"></div><div id="board"></div><div class="foot" id="foot"></div></main>
<div class="toast" id="toast"></div>
<script>
const METHODS = __METHODS__, STATES = __STATES__, ANSWERS = __ANSWERS__;
const SOFT = 'fill="currentColor" fill-opacity=".18"';
const ILLU = {
  // a terminal window with a blinking cursor
  COMMAND: `<rect x="4" y="7" width="32" height="26" rx="4" ${SOFT} stroke="currentColor" stroke-width="2"/>
    <path d="M4 13h32" stroke="currentColor" stroke-width="2"/><circle cx="8.5" cy="10" r="1.2" fill="currentColor"/><circle cx="12.5" cy="10" r="1.2" fill="currentColor"/>
    <path d="M10 19l5 3.5-5 3.5" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
    <rect class="anim-blink" x="18" y="25" width="8" height="2.4" rx="1" fill="currentColor"/>`,
  // two branches meeting, and a commit flying up to the remote
  GIT: `<path d="M12 33V11M12 24c0-6 14-4 14-11" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>
    <circle cx="12" cy="33" r="3.2" ${SOFT} stroke="currentColor" stroke-width="2"/><circle cx="12" cy="11" r="3.2" ${SOFT} stroke="currentColor" stroke-width="2"/>
    <circle cx="26" cy="13" r="3.2" fill="currentColor"/>
    <path d="M31 27v-9m-3.5 3.5L31 18l3.5 3.5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>`,
  // a speech bubble asking a question
  ANSWER: `<path d="M7 9h26a3 3 0 0 1 3 3v14a3 3 0 0 1-3 3H18l-7 6v-6H7a3 3 0 0 1-3-3V12a3 3 0 0 1 3-3z" ${SOFT} stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
    <path d="M16.5 15.5a3.5 3.5 0 1 1 5 3.2c-1 .5-1.5 1.2-1.5 2.3" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>
    <circle cx="20" cy="25" r="1.4" fill="currentColor"/>`,
  // a circular arrow around a play button
  RESTART: `<path d="M31 14a12 12 0 1 0 2 9" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
    <path d="M32.5 6.5V14H25" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
    <path d="M17 15.5v9l7.5-4.5z" fill="currentColor" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/>`,
  // an hourglass with sand running
  WAIT: `<path d="M11 5h18M11 35h18" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>
    <path d="M13 5c0 8 7 9 7 15s-7 7-7 15M27 5c0 8-7 9-7 15s7 7 7 15" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
    <path class="anim-sand" d="M15.5 9h9c-.8 4-4.5 6-4.5 8-0-2-3.7-4-4.5-8z" fill="currentColor" fill-opacity=".55"/>
    <path d="M15 33c1-4 5-5 5-7 0 2 4 3 5 7z" fill="currentColor"/>`,
  // a laptop asleep
  CLOSE: `<rect x="8" y="11" width="22" height="15" rx="2" ${SOFT} stroke="currentColor" stroke-width="2"/>
    <path d="M4 30h30l-2 3H6z" fill="currentColor"/>
    <path d="M14 19.5c1.2 1.2 2.8 1.2 4 0M20 19.5c1.2 1.2 2.8 1.2 4 0" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
    <text class="anim-z" x="30" y="10" font-size="7" font-weight="700" fill="currentColor" font-family="system-ui">z</text>
    <text class="anim-z2" x="33" y="6" font-size="5.5" font-weight="700" fill="currentColor" font-family="system-ui">z</text>`,
  // a tick in a badge
  DONE: `<circle cx="20" cy="20" r="14" ${SOFT} stroke="currentColor" stroke-width="2"/>
    <path d="M13.5 20.5l4.5 4.5 9-9.5" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>`,
};
const illu = (m, cls = "") => `<span class="illu ${m} ${cls}" aria-hidden="true"><svg viewBox="0 0 40 40">${ILLU[m] || ILLU.DONE}</svg></span>`;
const STATE_LABEL = Object.fromEntries(STATES), METHOD_LABEL = Object.fromEntries(METHODS);
const tok = new URLSearchParams(location.search).get("token");
const api = p => p + (tok ? "?token=" + encodeURIComponent(tok) : "");
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ui = Object.assign({view: "sessions", by: "method", sort: "new", all: false, open: false, q: "", hosts: []}, JSON.parse(localStorage.getItem("cx-ui") || "{}"));
for (const [k, v] of new URLSearchParams(location.search))  // ?by=date&sort=old&q=words&all=1&open=1&hosts=a,b
  if (k === "view" && ["sessions", "board"].includes(v)) ui.view = v;
  else if (k === "by" && ["method", "state", "node", "user", "date"].includes(v)) ui.by = v;
  else if (k === "sort" && ["new", "old"].includes(v)) ui.sort = v;
  else if (k === "q") ui.q = v;
  else if (k === "all") ui.all = v === "1";
  else if (k === "open") ui.open = v === "1";
  else if (k === "hosts") ui.hosts = v.split(",").filter(Boolean);
const opened = new Set();
let data = null;
function save() { localStorage.setItem("cx-ui", JSON.stringify(ui)); }
function ago(ts) {
  const t = Date.parse(ts.slice(0, 19) + "Z"), d = (Date.now() - t) / 1000;
  if (isNaN(d)) return "?";
  return d < 3600 ? Math.max(1, Math.round(d / 60)) + " min" : d < 86400 ? Math.round(d / 3600) + " h" : Math.round(d / 86400) + " d";
}
function toast(msg) { const t = $("toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("on"), 1600); }
async function copy(text) {
  try { await navigator.clipboard.writeText(text); }
  catch { const ta = document.createElement("textarea"); ta.value = text; document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove(); }
  toast("Copied: " + (text.length > 70 ? text.slice(0, 69) + "…" : text));
}
function visible() {
  if (!data) return [];
  const words = ui.q.toLowerCase().split(/\s+/).filter(Boolean);
  const seen = new Set();
  return data.sessions.filter(s => {
    if (ui.open && !(s.live || s.maybe_live)) return false;
    if (!ui.all && !ui.open && s.method === "DONE") return false;
    if (ui.hosts.length && !ui.hosts.includes(s.node)) return false;
    const key = s.method === "GIT" ? s.node + "\0" + s.cwd : s.id;   // one git row per folder, as in the terminal
    if (seen.has(key)) return false;
    seen.add(key);
    if (!words.length) return true;
    const hay = [s.project, s.cwd, s.title, s.first_prompt, s.last_prompt, s.last_reply, s.node, s.next, s.short].join(" ").toLowerCase();
    return words.every(w => hay.includes(w));
  });
}
function answerButtons(s) {
  if (s.state !== "INPUT" || s.tool !== "claude") return "";
  const sent = data.answered[s.id];
  if (sent && Date.parse(s.end.slice(0, 19) + "Z") / 1000 < sent.at)
    return `<span class="answer"><span class="sent">✓ answered “${esc(sent.text)}” ${ago(new Date(sent.at * 1000).toISOString())} ago: Claude is on it</span></span>`;
  const why = s.live ? ` disabled title="Open in a terminal on ${esc(s.node)}: answer it there"` : "";
  const cls = {"Yes": "yes", "No": "no"};
  return `<span class="answer">` + ANSWERS.map(a => `<button class="btn ${cls[a] || "idk"}" data-answer="${esc(a)}" data-id="${esc(s.id)}"${why}>${esc(a)}</button>`).join("") + `</span>`;
}
async function post(path, body) {
  try {
    const r = await fetch(api(path), {method: "POST", headers: {"Content-Type": "application/json", "X-Claude-Explorer": "1"},
                                      body: JSON.stringify(body)});
    return await r.json().catch(() => ({error: "HTTP " + r.status}));
  } catch (e) { return {error: String(e)}; }
}
async function openSession(id, mode) {
  const j = await post("api/open", {id, mode});
  if (j.error) alert((mode === "show" ? "Can't show the window: " : "Can't open a terminal: ") + j.error);
  else toast(j.ok);
}
async function answer(id, text) {
  const s = data.sessions.find(x => x.id === id);
  if (!s || !confirm(`Answer “${text}” to ${s.project} on ${s.node}?\n\n“${s.next.slice(0, 300)}”\n\nClaude resumes this session in the background on ${s.node}, without a shell unless dispatch_shell allows one.`)) return;
  try {
    const r = await fetch(api("api/answer"), {method: "POST", headers: {"Content-Type": "application/json", "X-Claude-Explorer": "1"},
                                              body: JSON.stringify({id, text})});
    const j = await r.json().catch(() => ({error: "HTTP " + r.status}));
    if (j.error) return alert("Not sent: " + j.error);
    data.answered[id] = {text, at: Date.now() / 1000, node: s.node};
    toast(`Sent “${text}” to ${s.project} on ${s.node}`);
    draw();
  } catch (e) { alert("Not sent: " + e); }
}
function card(s) {
  const isCmd = s.method === "COMMAND" && s.next.startsWith("$ ");
  const open = opened.has(s.id);
  return `<div class="s ${s.method}">${illu(s.method)}<div class="body">
  <div class="line1"><span class="proj">${esc(s.project)}</span>
    <span class="tag host">${esc(s.node)}</span>
    ${s.tool !== "claude" ? `<span class="tag">${esc(s.tool)}</span>` : ""}
    ${s.account && s.account !== "default" ? `<span class="tag">${esc(s.account)}</span>` : ""}
    ${ui.by !== "state" ? `<span class="tag st" title="${esc(STATE_LABEL[s.state])}">${esc(s.state.toLowerCase())}</span>` : ""}
    ${s.live ? `<span class="tag live">● open</span>` : ""}
    <span class="ago" title="${esc(s.end)}">${ago(s.end)} ago</span></div>
  <div class="next${isCmd ? " cmd" : ""}">${esc(isCmd ? s.next.slice(2) : s.next)}</div>
  <div class="acts">${answerButtons(s)}
    ${s.live ? `<button class="btn" data-open="show" data-id="${esc(s.id)}" title="Bring its terminal window to the front, on ${esc(s.node)}">Show window</button>`
             : (s.tool === "claude" || s.tool === "opencode") ? `<button class="btn" data-open="terminal" data-id="${esc(s.id)}" title="${esc(s.resume)}">Open in terminal</button>` : ""}
    <button class="btn" data-copy="${esc(s.resume)}" title="${esc(s.resume)}">Copy resume command</button>
    ${isCmd ? `<button class="btn" data-copy="${esc(s.next.slice(2))}">Copy command</button>` : ""}
    <button class="btn" data-copy="${esc(s.cwd)}">Copy folder</button>
    <span class="mini">${esc(s.short)}</span></div>
  <details class="more" data-id="${esc(s.id)}"${open ? " open" : ""}><summary>Details</summary>
    <div class="kv">
      <span class="k">Folder</span><span class="v mono">${esc(s.cwd)}</span>
      ${s.title ? `<span class="k">Title</span><span class="v">${esc(s.title)}</span>` : ""}
      <span class="k">State</span><span class="v">${esc(STATE_LABEL[s.state] || s.state)}</span>
      ${s.git ? `<span class="k">Git</span><span class="v">${esc(s.git)}</span>` : ""}
      <span class="k">Requests</span><span class="v">${s.prompts ?? "?"}${s.start ? " · started " + esc(ago(s.start)) + " ago" : ""}</span>
      <span class="k">First request</span><span class="v">${esc(s.first_prompt)}</span>
      ${s.last_prompt !== s.first_prompt ? `<span class="k">Last request</span><span class="v">${esc(s.last_prompt)}</span>` : ""}
      ${s.last_reply ? `<span class="k">Last reply</span><div class="v reply">${esc(s.last_reply)}</div>` : ""}
      <span class="k">Resume</span><span class="v mono">${esc(s.resume)}</span>
    </div></details></div></div>`;
}
let board = null;
function boardCard(c, me) {
  const s = c.session, mine = c.owner === me, helping = c.helper === me;
  const notes = c.notes.map(n => n.system
    ? `<div class="n sys">${esc(n.by)} ${esc(n.text)} · ${ago(new Date(n.at * 1000).toISOString())} ago</div>`
    : `<div class="n"><b>${esc(n.by)}</b> · ${ago(new Date(n.at * 1000).toISOString())} ago<br>${esc(n.text)}</div>`).join("");
  let acts = "";
  if (c.column === "waiting") acts += `<button class="btn" data-board="help" data-key="${esc(c.key)}">${mine ? "I'm on it" : "I'll help"}</button>`;
  if (c.column === "helping" && helping) acts += `<button class="btn" data-board="unhelp" data-key="${esc(c.key)}">Stop helping</button>`;
  if (c.column !== "done") acts += `<button class="btn" data-board="done" data-key="${esc(c.key)}">Done</button>`;
  else acts += `<button class="btn" data-board="reopen" data-key="${esc(c.key)}">Reopen</button>`;
  return `<div class="bk ${esc(s.method)}">
    <div class="line1">${illu(s.method)}<span class="proj">${esc(s.project)}</span><span class="tag host">${esc(c.owner)}</span>
      <span class="ago" title="${esc(s.end)}">${ago(s.end)} ago</span></div>
    ${c.helper ? `<div class="helper">● ${esc(c.helper === me ? "you are" : c.helper + " is")} helping</div>` : ""}
    <div class="next">${esc(s.next)}</div>
    <details class="more" data-id="b:${esc(c.key)}"${opened.has("b:" + c.key) ? " open" : ""}><summary>Details</summary><div class="kv">
      <span class="k">Folder</span><span class="v mono">${esc(s.cwd)}</span>
      ${s.git ? `<span class="k">Git</span><span class="v">${esc(s.git)}</span>` : ""}
      <span class="k">Last request</span><span class="v">${esc(s.last_prompt)}</span>
      ${s.last_reply ? `<span class="k">Last reply</span><div class="v reply">${esc(s.last_reply)}</div>` : ""}
      <span class="k">Session</span><span class="v mono">${esc(s.short)} on ${esc(s.node)}</span></div></details>
    <div class="notes">${notes}</div>
    <textarea data-note="${esc(c.key)}" placeholder="${mine ? "Note for the helpers…" : "Suggest an answer or a fix…"}" rows="1">${esc(drafts[c.key] || "")}</textarea>
    <div class="acts">${acts}<button class="btn" data-board="note" data-key="${esc(c.key)}">Send note</button></div></div>`;
}
const drafts = {};
function drawBoard() {
  if (!board) { $("board").innerHTML = `<div class="empty">Loading the board…</div>`; return; }
  if (board.error === "no board") {
    $("board").innerHTML = `<div class="setup"><b>No board yet.</b><p>A board shows every waiting session of the people who publish to it, so that the users of a machine can help each other.</p>
      <p>One of you keeps it: <code>claude-explorer web --host-board --bind &lt;address&gt; --token &lt;secret&gt;</code></p>
      <p>Everyone else starts their own page with <code>claude-explorer web --board http://&lt;address&gt;:8768/?token=&lt;secret&gt;</code> (or <code>"board"</code> in <code>~/.config/claude-explorer.json</code>). Each page publishes its user's waiting sessions every scan.</p></div>`;
    return;
  }
  if (board.error) { $("board").innerHTML = `<div class="errs"><div class="t">⚠ ${esc(board.error)}</div></div>`; return; }
  const words = ui.q.toLowerCase().split(/\s+/).filter(Boolean);
  const cards = board.cards.filter(c => (!ui.hosts.length || ui.hosts.includes(c.session.node)) &&
    words.every(w => [c.owner, c.helper, c.session.project, c.session.cwd, c.session.next, c.session.last_prompt, ...c.notes.map(n => n.text)].join(" ").toLowerCase().includes(w)));
  const people = new Set(board.cards.filter(c => c.column !== "done").map(c => c.owner));
  $("board").innerHTML = `<div class="boardhead">Board kept on ${esc(board.where)} · you are <b>${esc(board.me)}</b> · ${people.size} ${people.size === 1 ? "person" : "people"} waiting on something</div><div class="cols">` +
    board.columns.map(([col, label]) => { const list = cards.filter(c => c.column === col);
      return `<div class="col"><h2>${esc(label)} <span class="n">${list.length}</span></h2>${list.map(c => boardCard(c, board.me)).join("")}</div>`; }).join("") + `</div>`;
}
async function loadBoard() {
  if (ui.view !== "board") return;
  try { const r = await fetch(api("api/board")); board = await r.json(); } catch (e) { board = {error: "server not reachable"}; }
  const typing = document.activeElement && document.activeElement.dataset && document.activeElement.dataset.note;
  if (!typing) draw();
}
async function boardAct(key, action) {
  const text = action === "note" ? (drafts[key] || "").trim() : "";
  if (action === "note" && !text) return;
  const j = await post("api/board/act", {key, action, text});
  if (j.error) return alert(j.error);
  if (action === "note") delete drafts[key];
  await loadBoard();
}
function draw() {
  document.querySelectorAll("details.more").forEach(d => d.open ? opened.add(d.dataset.id) : opened.delete(d.dataset.id));
  document.body.classList.toggle("board", ui.view === "board");
  document.querySelectorAll("#view button").forEach(b => b.classList.toggle("on", b.dataset.view === ui.view));
  document.querySelectorAll("#by button").forEach(b => b.classList.toggle("on", b.dataset.by === ui.by));
  document.querySelectorAll("#sort button").forEach(b => b.classList.toggle("on", b.dataset.sort === ui.sort));
  $("all").checked = ui.all; $("open").checked = ui.open; if ($("q").value !== ui.q) $("q").value = ui.q;
  $("hdr").classList.toggle("scanning", !data || data.scanning);
  if (!data) return;
  $("status").textContent = data.scanning ? (data.scanned ? "refreshing…" : "reading hosts…")
    : `read ${new Date(data.scanned * 1000).toLocaleTimeString()} · ${data.seconds}s · last ${data.days} days`;
  const counts = {};
  data.sessions.forEach(s => counts[s.node] = (counts[s.node] || 0) + (s.method !== "DONE" ? 1 : 0));
  $("hosts").innerHTML = data.hosts.map(h => `<span class="chip${ui.hosts.includes(h) ? " on" : ""}" data-host="${esc(h)}">${esc(h)}<span class="n">${counts[h] || 0}</span></span>`).join("");
  const rows = visible();
  const pending = data.sessions.filter(s => s.method !== "DONE");
  $("summary").innerHTML = METHODS.filter(([m]) => m !== "DONE").map(([m, label]) => {
    const n = new Set(pending.filter(s => s.method === m).map(s => m === "GIT" ? s.node + s.cwd : s.id)).size;
    return n ? `<div class="pill" data-jump="${m}">${illu(m)}<div><div class="v">${n}</div><div class="k">${esc(label)}</div></div></div>` : "";
  }).join("");
  let groups;
  const when = ts => Date.parse(ts.slice(0, 19) + "Z") || 0;
  const midnight = new Date(); midnight.setHours(0, 0, 0, 0);
  const day = 86400000, t0 = midnight.getTime();
  const bucket = s => { const t = when(s.end); return t >= t0 ? "today" : t >= t0 - day ? "yesterday" : t >= t0 - 6 * day ? "week" : t >= t0 - 29 * day ? "month" : "older"; };
  if (ui.by === "node") groups = data.hosts.map(h => [h, h]);
  else if (ui.by === "user") groups = [...new Set(data.sessions.map(s => s.user))].sort().map(u => [u, u + " — on " + [...new Set(data.sessions.filter(s => s.user === u).map(s => s.node))].sort().join(", ")]);
  else if (ui.by === "date") groups = [["today", "Today"], ["yesterday", "Yesterday"], ["week", "Earlier this week"], ["month", "Earlier this month"], ["older", "Older"]];
  else groups = ui.by === "state" ? STATES : METHODS;
  if (ui.by === "date" && ui.sort === "old") groups = [...groups].reverse();
  const keyOf = s => ui.by === "date" ? bucket(s) : s[ui.by];
  let html = "";
  for (const [g, label] of groups) {
    const list = rows.filter(s => keyOf(s) === g);
    if (!list.length) continue;
    list.sort((a, b) => ui.sort === "old" ? when(a.end) - when(b.end) : when(b.end) - when(a.end));
    html += `<section id="g-${esc(g)}"><h2>${ui.by === "method" ? illu(g, "sm") : ""}${esc(label)} <span class="n">${list.length}</span></h2><div class="list">${list.map(card).join("")}</div></section>`;
  }
  $("groups").innerHTML = html || `<div class="empty">${data.scanned ? (ui.q || ui.hosts.length || ui.open ? "No session matches the filter." : "Nothing pending. 🎉") : "Reading every host… the first scan can take a minute."}</div>`;
  if (ui.view === "board" && !(document.activeElement && document.activeElement.dataset && document.activeElement.dataset.note)) drawBoard();
  const others = Object.entries(data.users || {}).filter(([, h]) => h.others.length).sort();
  $("people").innerHTML = others.length ? `<div class="t">Other users of Claude Code</div>` + others.map(([node, h]) =>
    `<div class="h"><b>${esc(node)}</b>` + h.others.map(u => `<span class="u${u.running ? " on" : ""}" title="uid ${u.uid}">${esc(u.user)}` +
      (u.running ? ` · ${u.running} running` : "") + (u.last ? ` · active ${ago(new Date(u.last * 1000).toISOString())} ago` : "") + `</span>`).join("") + `</div>`).join("") +
    `<div class="note">Their sessions are private (their files are readable only by them); this is what anyone on the host can see.</div>` : "";
  const full = data.errors.filter(e => !e.partial).length;
  $("errs").innerHTML = data.errors.length ? `<div class="t">⚠ ${full ? `${full} host${full > 1 ? "s" : ""} not read` : "Some sessions not read"}${full && data.errors.length > full ? `, ${data.errors.length - full} partly read` : ""}</div>` +
    data.errors.map(e => `<div class="e${e.partial ? " partial" : ""}"><b>${esc(e.node)}</b> ${e.partial ? "(partly read) " : ""}${esc(e.error)}</div>`).join("") : "";
  $("foot").textContent = data.skipped.length ? "Not checked: " + data.skipped.map(p => `${p.name} (${p.online ? p.os : "offline"})`).join(", ") : "";
}
async function load() {
  try { const r = await fetch(api("api/sessions")); if (r.ok) { data = await r.json(); draw(); } }
  catch { $("status").textContent = "server not reachable"; }
}
document.addEventListener("click", e => {
  const t = e.target.closest("[data-copy],[data-host],[data-by],[data-sort],[data-jump],[data-answer],[data-open],[data-view],[data-board]");
  if (!t) return;
  if (t.dataset.board) return boardAct(t.dataset.key, t.dataset.board);
  if (t.dataset.view) { ui.view = t.dataset.view; save(); draw(); return loadBoard(); }
  if (t.dataset.answer) return answer(t.dataset.id, t.dataset.answer);
  if (t.dataset.open) return openSession(t.dataset.id, t.dataset.open);
  if (t.dataset.copy != null) return copy(t.dataset.copy);
  if (t.dataset.host) { const h = t.dataset.host; ui.hosts = ui.hosts.includes(h) ? ui.hosts.filter(x => x !== h) : [...ui.hosts, h]; }
  if (t.dataset.by) ui.by = t.dataset.by;
  if (t.dataset.sort) ui.sort = t.dataset.sort;
  if (t.dataset.jump) { if (ui.by !== "method") { ui.by = "method"; draw(); } document.getElementById("g-" + t.dataset.jump)?.scrollIntoView({behavior: "smooth", block: "start"}); return save(); }
  save(); draw();
});
$("q").addEventListener("input", e => { ui.q = e.target.value; save(); draw(); });
document.addEventListener("input", e => { if (e.target.dataset && e.target.dataset.note) drafts[e.target.dataset.note] = e.target.value; });
$("all").addEventListener("change", e => { ui.all = e.target.checked; save(); draw(); });
$("open").addEventListener("change", e => { ui.open = e.target.checked; save(); draw(); });
$("refresh").addEventListener("click", async () => { await fetch(api("api/refresh"), {method: "POST", headers: {"X-Claude-Explorer": "1"}}); if (data) data.scanning = true; draw(); });
document.addEventListener("keydown", e => { if (e.key === "/" && document.activeElement !== $("q")) { e.preventDefault(); $("q").focus(); } });
load(); loadBoard(); setInterval(load, 4000); setInterval(loadBoard, 4000);
</script></body></html>
'''


def main():
    argv = sys.argv[1:]
    command = argv[0] if argv and argv[0] in ("triage", "todo", "dispatch", "videos", "move", "export", "web") else "triage"
    if argv and argv[0] == command:
        argv = argv[1:]
    migrate_state()
    {"triage": claude_main, "todo": todo_main, "dispatch": dispatch_main,
     "videos": videos_main, "move": move_main, "export": web_main, "web": ui_main}[command]([command] + argv)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
