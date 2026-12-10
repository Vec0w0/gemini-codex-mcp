"""Offline verification in temporary directories; --live also runs real Codex RPCs and turns."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from xml.etree import ElementTree

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


HERE = Path(__file__).resolve().parent
TITLE = "联调两阶段验证"
OLD_ID = str(uuid4())
SENTINEL_EMAIL = "sentinel-private@example.com"
ALL_TOOLS = {
    "start_task", "continue_task", "list_sessions", "list_projects",
    "list_models", "open_codex_quota", "get_quota", "app_refresh_quota",
    "review_changes", "list_worktrees", "diff_worktree", "cleanup_worktree",
}


def passed(label):
    print("PASS", label, flush=True)


def check_links(record, directory, thread):
    assert record["desktop_chat_url"] == f"codex://threads/{thread}"
    link = urlsplit(record["desktop_project_url"])
    assert (link.scheme, link.netloc, link.path) == ("codex", "new", "")
    assert parse_qs(link.query) == {"path": [str(directory)]}


def configuration():
    config = Path.home() / ".gemini/config/mcp_config.json"
    default = {"command": sys.executable, "args": ["-I", "-B", "-X", "utf8", str(HERE / "worker.py")]}
    if not config.is_file():
        return default
    entry = json.loads(config.read_text(encoding="utf-8-sig")).get("mcpServers", {}).get("codex_worker", default)
    if not any(Path(arg) == HERE / "worker.py" for arg in entry["args"]):
        raise ValueError("注册的 codex_worker 指向其他目录，无法验证当前 worker.py。")
    return entry


def powershell(script, *args, env=None, ok=True):
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                             "-File", str(script), *map(str, args)], env=env, capture_output=True, timeout=45)
    assert (result.returncode == 0) == ok, (args, result.stdout.decode("utf-8", "replace"),
                                            result.stderr.decode("utf-8", "replace"))
    return result.stdout


def check_plugin_bundle():
    manifest = json.loads((HERE / "plugin.json").read_text(encoding="utf-8"))
    allowed = {"name", "displayName", "description", "version", "logo", "repository", "suggestedPrompts",
               "author", "homepage", "disabled"}
    assert set(manifest) <= allowed and manifest["name"] == "codex-worker" and manifest["version"] == "0.4.0"
    assert len(manifest["suggestedPrompts"]) == 3 and all(manifest["suggestedPrompts"])
    logo = HERE / manifest["logo"]
    svg = ElementTree.fromstring(logo.read_text(encoding="utf-8"))
    assert svg.attrib.get("viewBox") == "0 0 256 256"
    rule = (HERE / "rules/AGENTS.md").read_text(encoding="utf-8")
    assert not rule.lstrip().startswith("---")
    assert "在 Codex 打开项目" in rule and "在 Codex 打开本次对话" in rule and "quota.summary_line" in rule
    skill = (HERE / "skills/codex-collab/SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\n") and "name: codex-collab" in skill and "review_changes" in skill
    html = (HERE / "quota_app.html").read_text(encoding="utf-8")
    assert "<script type=\"module\">" in html and len(html.encode("utf-8")) < 10 * 1024 * 1024
    assert "app_refresh_quota" in html and "状态未知" in html and "awaitingInitial" in html
    node = shutil.which("node")
    if node:
        vm_check = r"""
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const html = fs.readFileSync(process.argv[1], "utf8");
const start = html.indexOf("const state = {");
const end = html.lastIndexOf("</script>");
assert.ok(start > 0 && end > start);
const code = html.slice(start, end);
new vm.Script(code);
let instance = null, refreshCalls = [], timers = [];
class FakeApp {
  constructor() { instance = this; }
  async connect() {}
  getHostCapabilities() { return { message: true, serverTools: true }; }
  getHostContext() { return { theme: "dark" }; }
  async callServerTool(req) {
    refreshCalls.push(req);
    return { structuredContent: { fetched_at_epoch: 100 + refreshCalls.length, plan_type: "plus",
      ordinary_usage_allowed: null, primary_window: null, secondary_window: null,
      extra_limits: [{ limit_id: "sol", model_slug: "gpt-6.2-sol",
        secondary_window: { used_percent: 20, remaining_percent: 80, resets_at: 1999999999 } }] } };
  }
}
const root = { innerHTML: "" };
const ctx = vm.createContext({
  App: FakeApp, applyDocumentTheme() {}, applyHostStyleVariables() {}, applyHostFonts() {},
  document: { hidden: false, documentElement: { dataset: {} },
    getElementById(id) { return id === "root" ? root : null; },
    querySelectorAll() { return []; } },
  setTimeout(fn, ms) { timers.push({ fn, ms }); return timers.length; },
  clearTimeout() {}, setInterval() { return 1; }, clearInterval() {},
  Date, Math, Number, String, Boolean, Array, JSON, Object, Promise, Error,
});
vm.runInContext(code, ctx);
(async () => {
  await new Promise((r) => setImmediate(r));
  // Trigger initial 600ms fallback when no ontoolresult arrived.
  const fb = timers.find((t) => t.ms === 600);
  assert.ok(fb);
  fb.fn();
  await new Promise((r) => setImmediate(r));
  assert.equal(refreshCalls.length, 1);
  assert.equal(refreshCalls[0].arguments.include_usage, true);
  assert.ok(root.innerHTML.includes("状态未知") && root.innerHTML.includes("gpt-6.2-sol"));
  // Sticky include_usage: false across refreshes + stale result rejection.
  instance.ontoolinput({ arguments: { include_usage: false } });
  const fb2 = timers[timers.length - 1];
  fb2.fn();
  await new Promise((r) => setImmediate(r));
  assert.equal(refreshCalls[1].arguments.include_usage, false);
  instance.ontoolresult({ structuredContent: { fetched_at_epoch: 50, plan_type: "stale" } });
  assert.ok(!root.innerHTML.includes("stale"));
})().catch((e) => { console.error(e); process.exit(1); });
"""
        check = subprocess.run([node, "-e", vm_check, str(HERE / "quota_app.html")],
                               capture_output=True, text=True, timeout=15)
        assert check.returncode == 0, check.stderr
    passed("plugin.json, logo.svg, rules/AGENTS.md, skills/codex-collab/SKILL.md and quota_app.html VM behavior")


def old_database(w):
    w.STATE.mkdir(parents=True)
    with closing(sqlite3.connect(w.STATE / "sessions.sqlite3")) as db, db:
        db.execute("""CREATE TABLE sessions(session_id TEXT PRIMARY KEY, project TEXT NOT NULL,
                   read_only INTEGER NOT NULL, created_utc TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("INSERT INTO sessions VALUES (?, 'Straße', 1, '2020-01-02 03:04:05')", (OLD_ID,))

    def migrate(_):
        with w.database() as db:
            return tuple(db.execute("SELECT session_id, turns, updated_utc, worktree_removed FROM sessions").fetchone())

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(migrate, range(4))) == [(OLD_ID, 1, "2020-01-02 03:04:05", 0)] * 4
    with w.database() as db:
        plan = db.execute("""EXPLAIN QUERY PLAN SELECT * FROM sessions
                          WHERE project=? COLLATE CASEFOLD ORDER BY rowid DESC""", ("STRASSE",)).fetchall()
        assert any("idx_sessions_project" in row["detail"] for row in plan)
        assert [r["name"] for r in db.execute("PRAGMA index_info(idx_sessions_project)")] == ["project"]
    record, = w.list_sessions("STRASSE")
    assert "worktree_removed" not in record
    assert record["session_id"] == OLD_ID and record["project"] == "Straße" and record["read_only"] is True
    assert record["workdir"] == str(w.PROJECTS / "Straße") and record["title"] == ""
    assert record["created_utc"] == record["updated_utc"] and record["turns"] == 1
    check_links(record, Path(record["workdir"]), OLD_ID)
    assert w.list_sessions() == [record]
    history, = w.list_projects()
    assert not history["exists"] and not history["locked"] and history["latest_session_id"] == OLD_ID
    passed("four-column migration to worktree_removed under concurrent opens, CASEFOLD index, historical project")


def check_cli(w, temp):
    configured = temp / "configured.exe"
    on_path = temp / "codex.exe"
    newest = temp / "store/app/resources/codex.exe"
    newest.parent.mkdir(parents=True)
    for path in (configured, on_path, newest):
        path.touch()
    with patch.object(w, "_CACHED_CLI", None), patch.dict(os.environ), \
            patch.object(shutil, "which", return_value=str(on_path)) as which, \
            patch.object(subprocess, "run", return_value=Mock(stdout=str(temp / "store"), returncode=0)) as appx:
        os.environ["CODEX_WORKER_CLI"] = str(configured)
        assert w.resolve_codex_cli() == configured
        configured.unlink()
        assert w.resolve_codex_cli() == on_path
        del os.environ["CODEX_WORKER_CLI"]
        assert w.resolve_codex_cli() == on_path and which.call_count == 1
        on_path.unlink()
        assert w.resolve_codex_cli() == newest and appx.call_count == 1
        assert "[version]" in appx.call_args.args[0][-1]
        assert w.resolve_codex_cli() == newest and appx.call_count == 1
    passed("CLI configured path, cache reuse, expired path, PATH and newest Appx fallback")


def check_installer(w, temp, env):
    script = HERE / "install.ps1"
    home = temp / "installer-profile"
    config = home / ".gemini/config/mcp_config.json"
    plugins = home / ".gemini/config/plugins.json"
    config.parent.mkdir(parents=True)
    plugins.write_text(json.dumps({
        "inherits": [{"path": "~/team-plugins.json"}],
        "entries": [{"path": (temp / "sibling-plugins").as_posix()}],
    }), encoding="utf-8")
    isolated = {**env, "USERPROFILE": str(home)}
    cli = env.get("CODEX_WORKER_CLI") or sys.executable
    if not Path(cli).is_file():
        cli = sys.executable
    powershell(script, "-CodexExe", cli, env=isolated)
    data = json.loads(config.read_bytes())
    saved = data["mcpServers"]["codex_worker"]["env"]
    assert saved["CODEX_WORKER_REVISION"].lower() == hashlib.sha256((HERE / "worker.py").read_bytes()).hexdigest()
    for key in ("CODEX_WORKER_PROJECTS_DIR", "CODEX_WORKER_STATE_DIR", "CODEX_WORKER_PROJECTS_FILE"):
        assert saved[key] == env[key]
    p_data = json.loads(plugins.read_bytes())
    assert not plugins.read_bytes().startswith(b"\xef\xbb\xbf")
    assert p_data["inherits"] == [{"path": "~/team-plugins.json"}]
    assert {"path": HERE.resolve().parent.as_posix(), "include_only": [HERE.resolve().name]} in p_data["entries"]

    prev_mcp, prev_plug = config.stat().st_mtime_ns, plugins.stat().st_mtime_ns
    powershell(script, "-CodexExe", cli, env=isolated)
    assert config.stat().st_mtime_ns == prev_mcp and plugins.stat().st_mtime_ns == prev_plug

    # Repair missing plugins.json even when mcp_config.json is already current.
    plugins.unlink()
    powershell(script, "-CodexExe", cli, env=isolated)
    assert config.stat().st_mtime_ns == prev_mcp and plugins.is_file()
    assert json.loads(plugins.read_text(encoding="utf-8")) == {
        "entries": [{"path": HERE.resolve().parent.as_posix(), "include_only": [HERE.resolve().name]}]
    }

    # Explicit exclude conflict must fail cleanly.
    plugins.write_text(json.dumps({
        "entries": [{"path": HERE.resolve().parent.as_posix(), "exclude": [HERE.resolve().name]}]
    }), encoding="utf-8")
    powershell(script, "-CodexExe", cli, env=isolated, ok=False)
    plugins.unlink()
    powershell(script, "-CodexExe", cli, env=isolated)

    # Run management from a clean directory to prove it never bootstraps a venv.
    copied = temp / "installer-only/install.ps1"
    copied.parent.mkdir()
    shutil.copyfile(script, copied)

    def manage(*args, ok=True):
        return powershell(copied, *args, env=isolated, ok=ok)

    assert json.loads(manage("-ListProjects")) == {}
    (w.PROJECTS / "Straße").mkdir(parents=True)
    other = temp / "external-target"
    other.mkdir()
    manage("-RegisterProject", "STRASSE", "-ProjectPath", other, ok=False)
    manage("-RegisterProject", "../bad", "-ProjectPath", other, ok=False)
    manage("-RegisterProject", "Missing", "-ProjectPath", other / "missing", ok=False)
    aliases = ("External", "other", "开发组")
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda alias: manage("-RegisterProject", alias, "-ProjectPath", other), aliases))
    registry = json.loads(w.PROJECTS_FILE.read_text(encoding="utf-8"))
    assert registry == dict.fromkeys(aliases, str(other)) and not w.PROJECTS_FILE.read_bytes().startswith(b"\xef\xbb\xbf")
    assert json.loads(manage("-ListProjects")) == registry
    assert w.resolve_project("EXTERNAL") == ("External", other, "registered")
    assert w.list_projects() and not (copied.parent / ".venv").exists()
    manage("-RegisterProject", "external", "-ProjectPath", temp, ok=False)
    (w.PROJECTS / "External").mkdir()
    try:
        w.resolve_project("External")
    except ValueError as exc:
        assert "重名" in str(exc)
    else:
        raise AssertionError("managed/registry collision allowed")
    (w.PROJECTS / "External").rmdir()
    for alias in aliases:
        manage("-UnregisterProject", alias.upper())
    assert json.loads(manage("-ListProjects")) == {} and json.loads(w.PROJECTS_FILE.read_bytes()) == {}
    passed("installer mcp_config.json + plugins.json sync, independent repair, exclude conflict and registry concurrency")
    return manage


FAKE_CLI = r"""
import json, os, sqlite3, sys, time
from pathlib import Path

scenario, thread, directory = sys.argv[1:4]
directory = Path(directory)
catalog = directory / "desktop-projects.json"
trace = (directory / "requests.jsonl").open("w", encoding="utf-8", buffering=1)
turn_id = "fixture-turn"

def receive():
    line = sys.stdin.buffer.readline()
    if not line:
        sys.exit(0)
    msg = json.loads(line)
    assert msg["jsonrpc"] == "2.0", msg
    trace.write(json.dumps(msg) + "\n")
    return msg

def send(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)

def notify(method, **params):
    send(method=method, params={"threadId": thread, **params})

def reverse(method, expected):
    send(id=req["id"], method=method, params={})
    assert receive() == {"jsonrpc": "2.0", "id": req["id"], **expected}

def reject(message, code=-32000):
    send(id=req["id"], error={"code": code, "message": message})

while True:
    req = receive()
    method = req["method"]
    p = req.get("params")
    if method == "initialize":
        assert req["id"] == 1 and p == {"clientInfo": {"name": "Codex Desktop", "version": "1.0.0"},
                                       "capabilities": {"experimentalApi": True}}
        send(id=1, result={})
        assert receive() == {"jsonrpc": "2.0", "method": "initialized"}
        if scenario == "control-eof-once":
            marker = directory / "eof-once"
            if not marker.exists():
                marker.write_text("1")
                sys.exit(1)
    elif method == "account/rateLimits/read":
        assert p == {"excludeResetCreditDetails": True}
        if scenario in ("quota-exhausted",):
            send(id=req["id"], result={
                "ordinaryUsageAllowed": False,
                "rateLimits": {
                    "limitId": "codex", "planType": "plus", "rateLimitReachedType": "rate_limit_reached",
                    "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1900000000},
                    "secondary": {"usedPercent": 42, "windowDurationMins": 10080, "resetsAt": 1900500000},
                },
            })
        elif scenario in ("quota-high", "control", "control-eof-once", "review"):
            reverse("item/commandExecution/requestApproval", {"result": {"decision": "decline"}})
            send(method="account/updated", params={"planType": "plus"})
            send(id=req["id"], result={
                "ordinaryUsageAllowed": True,
                "rateLimits": {
                    "limitId": "codex", "planType": "plus", "spendControlReached": False,
                    "credits": {"hasCredits": True, "unlimited": False, "balance": "12.50"},
                    "primary": {"usedPercent": 86, "windowDurationMins": 300, "resetsAt": 1900003600},
                    "secondary": {"usedPercent": 30, "windowDurationMins": 10080, "resetsAt": 1900500000},
                },
                "rateLimitsByLimitId": {
                    "codex": {"limitId": "codex", "primary": {"usedPercent": 86, "windowDurationMins": 300, "resetsAt": 1900003600}},
                    "sol": {"limitId": "sol", "limitName": "Sol Fast", "normalModelSlug": "gpt-6.2-sol",
                            "secondary": {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": 1900500000}},
                },
                "rateLimitResetCredits": {"availableCount": 2, "credits": None},
            })
        elif scenario == "quota-unknown":
            send(id=req["id"], result={})
        elif scenario == "quota-rpc-error":
            reject("auth token expired", code=-32001)
        else:
            reject("Method not found", code=-32601)
    elif method == "account/read":
        assert p == {"refreshToken": False}
        send(id=req["id"], result={
            "account": {"type": "chatgpt", "email": "sentinel-private@example.com",
                        "planType": "plus", "workspaceName": "LabWorkspace"},
        })
    elif method == "account/usage/read":
        assert p is None
        buckets = [{"startDate": f"2026-11-{d:02d}", "tokens": d * 1000} for d in range(20, 0, -1)]
        buckets.append({"startDate": "not-a-date", "tokens": 999})
        send(id=req["id"], result={
            "summary": {"lifetimeTokens": 2500000000, "peakDailyTokens": 120000000,
                        "longestRunningTurnSec": 1800, "currentStreakDays": 9, "longestStreakDays": 21},
            "dailyUsageBuckets": buckets,
        })
    elif method == "model/list":
        hidden = p.get("includeHidden", False)
        if p.get("cursor") is None:
            send(id=req["id"], result={
                "data": [
                    {"id": "gpt-6.2-astra", "displayName": "GPT-6.2-Astra", "description": "Deep model",
                     "isDefault": False, "defaultReasoningEffort": "low", "hidden": False,
                     "inputModalities": ["text", "image"],
                     "supportedReasoningEfforts": [{"reasoningEffort": e, "description": e}
                                                   for e in ("low", "medium", "high", "xhigh", "max", "ultra")]},
                    {"id": "gpt-hidden", "displayName": "Hidden", "description": "Internal",
                     "isDefault": False, "defaultReasoningEffort": "medium", "hidden": True,
                     "inputModalities": ["text"],
                     "supportedReasoningEfforts": [{"reasoningEffort": "medium", "description": "m"}]},
                ],
                "nextCursor": "m-page-2",
            })
        else:
            assert p.get("cursor") == "m-page-2"
            send(id=req["id"], result={
                "data": [
                    {"id": "gpt-6.2-astra", "displayName": "Duplicate", "description": "Dup", "hidden": False},
                    {"id": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "description": "Fast",
                     "isDefault": True, "defaultReasoningEffort": "low", "hidden": False,
                     "inputModalities": ["text"],
                     "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": "l"}]},
                ],
                "nextCursor": "m-page-2" if scenario == "cursor-loop" else None,
            })
    elif method == "project/list":
        if scenario == "list-error":
            reject("projects unavailable")
        elif p["cursor"] is None:
            send(id=req["id"], result={"data": [{"id": "unrelated", "roots": [{"path": str(directory)}]}],
                                      "nextCursor": "page2"})
        else:
            assert p == {"cursor": "page2"}
            projects = json.loads(catalog.read_text()) if catalog.exists() else []
            send(id=req["id"], result={"data": projects, "nextCursor": None})
    elif method == "project/create":
        if scenario == "create-error":
            reject("project creation unavailable")
            continue
        projects.append({"id": "desktop-" + str(len(projects) + 1), "name": p["name"],
                         "roots": [{"path": p["roots"][0]["path"].upper()}]})
        catalog.write_text(json.dumps(projects))
        send(id=req["id"], result={"project": projects[-1]})
    elif method == "thread/start":
        send(id=req["id"], result={"thread": {"id": thread, "projectId": p["projectId"]}})
    elif method == "thread/name/set":
        db = Path(os.environ["CODEX_WORKER_STATE_DIR"]) / "sessions.sqlite3"
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            assert conn.execute("SELECT turns FROM sessions WHERE session_id=?", (thread,)).fetchone() == (0,)
        conn.close()
        if scenario == "list-error":
            reject("title unavailable")
        else:
            send(id=req["id"], result={})
    elif method == "thread/resume":
        if scenario == "json-writer":
            reject("already has an active writer")
            continue
        if scenario == "writer":
            sys.stderr.buffer.write(b"already has an active writer\n" + b"x" * 6000)
            sys.exit(2)
        if scenario == "stderr":
            os.close(0)
            send(id=req["id"], result={"thread": {"id": thread, "projectId": projects[-1]["id"]}})
            sys.stderr.buffer.write(b"discard-this-prefix" + b"x" * 200000 + b"END-OF-STDERR")
            sys.exit(3)
        project_id = None if scenario in ("fallback", "metadata-error") else projects[-1]["id"]
        send(id=req["id"], result={"thread": {"id": thread, "projectId": project_id}})
        if scenario == "blocked-input":
            time.sleep(30)
    elif method == "thread/metadata/update":
        if scenario == "metadata-error":
            reject("metadata unavailable")
        else:
            send(id=req["id"], result={})
    elif method == "review/start":
        notify("turn/started", turn={"id": turn_id})
        send(id=req["id"], result={"reviewThreadId": thread, "turn": {"id": turn_id}})
        rev_item = {"id": "rev-1", "type": "exitedReviewMode", "review": "  审查通过：发现 0 个高危问题  "}
        msg_item = {"id": "msg-1", "type": "agentMessage", "phase": "final_answer", "text": "普通回退正文"}
        notify("item/completed", item=msg_item)
        notify("item/completed", item=rev_item)
        notify("turn/completed", turn={"id": turn_id, "status": "completed", "items": [msg_item, rev_item]})
    elif method == "turn/start":
        if scenario != "stall-after-response":
            notify("turn/started", turn={"id": turn_id})
        if scenario == "stall":
            continue
        if scenario == "linger":
            for rev_m in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                          "execCommandApproval", "applyPatchApproval"):
                reverse(rev_m, {"result": {"decision": "decline"}})
            reverse("item/tool/requestUserInput", {"result": {"answers": {}}})
            reverse("item/permissions/requestApproval", {"result": {"permissions": {}}})
            reverse("mcpServer/elicitation/request", {"result": {"action": "decline"}})
            reverse("future/request", {"error": {"code": -32601, "message": "Unsupported server request in headless worker"}})
        else:
            send(id=req["id"], result={"turn": {"id": turn_id}})
        if scenario == "stall-after-response":
            continue
        if scenario == "interrupted":
            notify("error", error={"message": "already has an active writer"})
            notify("turn/completed", turn={"status": "interrupted"})
            continue
        if scenario == "quota-high":
            send(method="account/rateLimits/updated", params={
                "rateLimits": {"limitId": "sol", "normalModelSlug": "gpt-6.2-sol",
                               "secondary": {"usedPercent": 25, "windowDurationMins": 10080, "resetsAt": 1900500000}}
            })
            send(method="account/rateLimits/updated", params={
                "rateLimits": {"limitId": "codex", "planType": "plus",
                               "primary": {"usedPercent": 92, "windowDurationMins": 300, "resetsAt": 1900003600},
                               "secondary": {"usedPercent": 31, "windowDurationMins": 10080, "resetsAt": 1900500000}}
            })
        items = []
        if scenario in ("linger", "failed"):
            notify("item/started", item={"type": "commandExecution", "command": "first"})
            for i in range(21):
                command = {"id": str(i), "type": "commandExecution", "command": str(i) + "-" * 600}
                notify("item/completed", item=command)
            items.extend([command, {"id": "21", "type": "commandExecution", "command": "21-" + "-" * 600}])
            change = {"id": "files", "type": "fileChange",
                      "changes": [{"path": "a.txt"}, {"path": os.path.abspath("a.txt")}, {"path": "../outside"}, {}]}
            notify("item/completed", item=change)
            items.append({**change, "changes": [*change["changes"], {"path": "b.txt"}]})
        if scenario == "failed":
            notify("turn/completed", turn={"id": turn_id, "items": items, "status": "failed",
                                          "error": {"message": "fixture failed"}})
            continue
        if scenario == "fallback":
            Path("from command.txt").write_text("ok", encoding="utf-8")
            items.append({"type": "commandExecution", "command": ["echo", "ok"]})
        if scenario == "linger":
            items.append({"id": "final", "type": "agentMessage", "phase": "final_answer", "text": " 最终答复 "})
        notify("item/completed", item={"type": "agentMessage", "text": " " if scenario == "empty" else " reply "})
        items.append({"type": "agentMessage", "text": " " if scenario == "empty" else "reply"})
        notify("thread/tokenUsage/updated", tokenUsage={"last": {"inputTokens": 8, "cachedInputTokens": 2,
                                                                "outputTokens": 3, "reasoningOutputTokens": 1}})
        if scenario == "linger":
            (directory / "completed-at").write_text(str(time.monotonic()))
        notify("turn/completed", turn={"id": turn_id, "status": "completed", "items": items})
        if scenario == "linger":
            time.sleep(30)
    elif method == "turn/interrupt":
        assert p == {"threadId": thread, "turnId": turn_id}
        send(id=req["id"], result={})
    else:
        reject("Unsupported method", code=-32601)
"""


async def must_fail(coro, message):
    try:
        await coro
    except (ValueError, RuntimeError) as exc:
        assert message in str(exc), str(exc)
        return str(exc)
    raise AssertionError(f"expected failure containing {message}")


def fixture_git(project, *args):
    result = subprocess.run(["git", "-c", "core.hooksPath=NUL", "-c", "user.name=Test",
                             "-c", "user.email=test@localhost", "-C", str(project), *map(str, args)],
                            capture_output=True, timeout=30)
    assert not result.returncode, result.stderr.decode("utf-8", "replace")
    return result.stdout.decode("utf-8").strip()


def fixture_repo(directory):
    directory.mkdir(exist_ok=True)
    fixture_git(directory, "init", "--quiet", "--template=")
    objects = fixture_git(HERE, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    (directory / ".git/objects/info/alternates").write_text(objects + "\n", encoding="utf-8", newline="\n")
    fixture_git(directory, "update-ref", "HEAD", fixture_git(HERE, "rev-parse", "--verify", "HEAD"))
    fixture_git(directory, "read-tree", "-u", "-m", "HEAD")


async def check_turns_and_v04(w, temp, manage):
    repo = temp / "external-target"
    fixture_repo(repo)
    manage("-RegisterProject", "Alias", "-ProjectPath", repo)
    alternate = temp / "alternate"
    fixture_repo(alternate)
    junction = w.PROJECTS / "junction"
    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(repo)],
                   check=True, capture_output=True)
    try:
        await must_fail(w.start_task("junction", "check", True), "目录链接")
    finally:
        junction.rmdir()
    await must_fail(w.start_task("Alias", "check", True, worktree="missing"), "工作树不存在")
    assert not w.worktree_parent(repo).exists()
    fixture_git(repo, "branch", "codex/existing")
    with patch.object(w, "git", wraps=w.git) as spy, w.project_lock(repo):
        tree = w.prepare_worktree(repo, "existing", create=True)
        calls_git = [call.args[1:] for call in spy.call_args_list if call.args[1:3] == ("worktree", "add")]
        assert calls_git == [("worktree", "add", str(tree), "codex/existing")]
        with w.project_lock(tree):
            assert w.is_locked(tree) and w.is_locked(repo)
    assert not w.is_locked(tree)
    assert w.prepare_worktree(repo, "existing", create=False) == tree
    with patch.object(w, "git", wraps=w.git) as spy:
        second = w.prepare_worktree(repo, "parallel", create=True)
        assert any(call.args[1:5] == ("worktree", "add", "-b", "codex/parallel") for call in spy.call_args_list)
    with w.project_lock(tree), w.project_lock(second):
        assert [p for p in w.list_projects() if p["project"] == "Alias"][0]["locked"]
    fixture_git(tree, "switch", "-c", "wrong")
    await must_fail(w.start_task("Alias", "check", True, worktree="existing"), "不匹配")
    fixture_git(tree, "switch", "codex/existing")
    foreign = w.worktree_parent(repo) / "foreign"
    fixture_git(alternate, "worktree", "add", "-b", "codex/foreign", foreign)
    await must_fail(w.start_task("Alias", "check", True, worktree="foreign"), "不匹配")
    passed("junction guard, read-only worktree guard, existing branch preservation, repository/branch checks and independent locks")

    launch = subprocess.Popen
    calls = []
    thread = str(uuid4())
    scenario = "events"
    cli_token = temp / "fake-cli-1.exe"
    cli_token_2 = temp / "fake-cli-2.exe"
    cli_token.touch()
    cli_token_2.touch()
    active_cli = cli_token

    def fake(args, **kwargs):
        if Path(args[0]) not in (cli_token, cli_token_2):
            return launch(args, **kwargs)
        assert args[1:] == ["--disable", "apps", "--disable", "respect_system_proxy",
                            "-c", "sandbox_workspace_write.network_access=false", "app-server", "--stdio"]
        proc = launch([sys.executable, "-I", "-B", "-X", "utf8", "-u", "-c", FAKE_CLI,
                       scenario, thread, str(temp)], **kwargs)
        calls.append(proc)
        return proc

    def requests(method):
        messages = (temp / "requests.jsonl").read_text(encoding="utf-8").splitlines()
        return [msg["params"] for msg in map(json.loads, messages) if msg.get("method") == method]

    messages = []

    class Progress:
        async def report_progress(self, step, message):
            messages.append((step, message))
            if step == 1:
                raise RuntimeError("client disconnected")

    with patch.object(w, "resolve_codex_cli", side_effect=lambda: active_cli), \
            patch.object(subprocess, "Popen", side_effect=fake):
        try:
            # 1. ControlClient reuse, auto-reconnect, CLI switch, privacy & model pagination
            scenario = "control-eof-once"
            q1, q2, models_pub, models_all = await asyncio.gather(
                w.get_quota(include_usage=True),
                w.open_codex_quota(include_usage=False),
                w.list_models(include_hidden=False),
                w.list_models(include_hidden=True),
            )
            # First connection exited once -> retried and then reused by all 4 concurrent queries!
            assert len(calls) == 2
            dumped = json.dumps(q1, ensure_ascii=False)
            assert SENTINEL_EMAIL not in dumped and q1["workspace_name"] == "LabWorkspace"
            assert q1["plan_type"] == "plus" and q1["warning"] == "high"
            assert q1["credits"]["reset_credits_available"] == 2 and q1["credits"]["balance"] == "12.50"
            assert len(q1["daily_usage"]) == 14 and q1["daily_usage"][0]["date"] == "2026-11-07"
            assert q1["daily_usage"][-1] == {"date": "2026-11-20", "tokens": 20000}
            assert q1["extra_limits"][0]["model_slug"] == "gpt-6.2-sol"
            assert q2["usage_summary"] is None and q2["daily_usage"] == [] and q2["recent_sessions"] == []
            assert [m["id"] for m in models_pub] == ["gpt-6.2-astra", "gpt-6.2-sol"]
            assert "max" in models_pub[0]["supported_reasoning_efforts"] and "ultra" in models_pub[0]["supported_reasoning_efforts"]
            assert [m["id"] for m in models_all] == ["gpt-6.2-astra", "gpt-hidden", "gpt-6.2-sol"]

            # CLI path switch triggers clean respawn of ControlClient
            active_cli = cli_token_2
            scenario = "quota-unknown"
            q_unk = await w.app_refresh_quota(include_usage=False)
            assert len(calls) == 3 and q_unk["ordinary_usage_allowed"] is None and q_unk["primary_window"] is None
            scenario = "cursor-loop"
            assert len(await w.list_models()) == 2
            await w.aclose_control()
            w.close_control()
            assert all(p.poll() is not None for p in calls)
            passed("ControlClient single-process reuse, EOF retry, CLI switch respawn, email privacy and model pagination")

            # 2. Quota pre-check block before project/thread/DB creation & live notification merge
            before_sessions = len(w.list_sessions())
            scenario = "quota-exhausted"
            err = await must_fail(w.start_task("配额拦截项目", "测试拦截"), "普通额度已耗尽")
            assert "UTC" in err and not requests("project/list") and not requests("thread/start")
            assert len(w.list_sessions()) == before_sessions
            scenario = "quota-rpc-error"
            await must_fail(w.start_task("配额鉴权失败", "测试错误透传"), "auth token expired")

            scenario = "quota-high"
            thread = str(uuid4())
            high_turn = await w.start_task("配额预警项目", "执行高水位任务", reasoning_effort="max", model="gpt-6.2-astra")
            assert high_turn["quota"]["primary_window"]["used_percent"] == 92
            assert high_turn["quota"]["extra_limits"][0]["secondary_window"]["used_percent"] == 25
            assert high_turn["quota"]["warning"] == "high"
            assert requests("turn/start")[0]["effort"] == "max"
            scenario = "quota-exhausted"
            await must_fail(w.continue_task(thread, "续接拦截"), "普通额度已耗尽")
            assert not requests("thread/resume") and w.list_sessions("配额预警项目")[0]["turns"] == 1
            passed("in-turn quota precheck block before thread/DB write, non-32601 error propagation and live quota notification merge")

            # 3. Existing v0.3 turn regressions (with -32601 graceful quota fallback)
            scenario = "events"
            thread = str(uuid4())
            await must_fail(w.start_task("新项目", "检查", True), "项目目录不存在")
            managed = await w.start_task("新项目", "创建项目")
            assert managed["project"] == str(w.PROJECTS / "新项目") and Path(managed["project"]).is_dir()
            assert managed["read_only"] is False and managed["quota"] is None
            assert w.list_sessions("新项目")[0]["project"] == "新项目"
            assert requests("turn/start") == [{"threadId": thread, "cwd": managed["workdir"], "approvalPolicy": "never",
                                               "sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False,
                                                                 "writableRoots": [managed["workdir"]]},
                                               "input": [{"type": "text", "text": "创建项目"}]}]
            for scenario in ("list-error", "create-error"):
                thread = str(uuid4())
                degraded = await w.start_task("兼容项目", "继续执行")
                assert degraded["turns"] == 1 and degraded["reply"] == "reply"
                assert requests("thread/start")[0]["projectId"] is None
                assert bool(requests("project/create")) == (scenario == "create-error")
            scenario = "linger"
            thread = str(uuid4())
            instruction = "\n  第一行    标题\n后文"
            first = await w.start_task("ALIAS", instruction, True, reasoning_effort="low",
                                       model="example-model", worktree="existing", ctx=Progress())
            elapsed = time.monotonic() - float((temp / "completed-at").read_text())
            assert 2.9 <= elapsed < 8 and calls[-1].returncode not in (None, 0), elapsed
            passed(f"completed turn survived a forced app-server tree shutdown after {elapsed:.2f}s")
            assert first["project"] == first["workdir"] == str(tree) and first["turns"] == 1
            assert first["read_only"] and first["changed_files"] == ["a.txt", "b.txt"]
            assert first["usage"] == {"input_tokens": 8, "cached_input_tokens": 2, "cache_write_input_tokens": 0,
                                      "output_tokens": 3, "reasoning_output_tokens": 1}
            assert first["reply"] == "最终答复"
            assert [c.split("-")[0] for c in first["commands_run"]] == list(map(str, range(2, 22)))
            assert all(len(c) == 500 for c in first["commands_run"]) and messages[-1][1] == "本轮已完成"
            assert [step for step, msg in messages] == list(range(1, len(messages) + 1))
            assert {"会话已开始", "命令开始", "命令结束", "文件修改已上报"} <= {msg for _, msg in messages}
            project_id = "desktop-3"
            assert requests("project/list") == [{"cursor": None}, {"cursor": "page2"}]
            assert requests("project/create") == [{"idempotencyKey": "codex-worker:" + w.path_key(repo), "name": "Alias",
                                                  "roots": [{"path": str(repo)}]}]
            common = {"cwd": str(tree), "approvalPolicy": "never"}
            assert requests("thread/start") == [{**common, "sandbox": "read-only", "developerInstructions": w.GUIDANCE,
                                                 "ephemeral": False, "projectId": project_id, "model": "example-model"}]
            assert requests("thread/name/set") == [{"threadId": thread, "name": "第一行 标题"}]
            assert requests("turn/start") == [{**common, "threadId": thread, "model": "example-model", "effort": "low",
                                               "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                                               "input": [{"type": "text", "text": instruction}]}]
            saved, = w.list_sessions("alias")
            assert saved["project"] == "Alias" and saved["title"] == "第一行 标题"
            check_links(saved, Path(saved["workdir"]), thread)
            with w.project_lock(tree):
                await must_fail(w.continue_task(thread, "check"), "已有任务")
            scenario = "fallback"
            (tree / "pre-existing.txt").write_text("dirty")
            resumed = await w.continue_task(thread, "write", False, "ultra")
            assert requests("project/list") == [{"cursor": None}, {"cursor": "page2"}] and not requests("project/create")
            assert requests("thread/resume") == [{**common, "sandbox": "workspace-write", "developerInstructions": w.GUIDANCE,
                                                  "excludeTurns": True, "threadId": thread}]
            assert requests("thread/metadata/update") == [{"threadId": thread, "projectId": project_id}]
            assert requests("turn/start") == [{**common, "threadId": thread, "effort": "ultra",
                                               "sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False,
                                                                 "writableRoots": [str(tree)]},
                                               "input": [{"type": "text", "text": "write"}]}]
            assert resumed["commands_run"] == ["echo ok"] and resumed["reply"] == "reply"
            assert resumed["session_id"] == thread and not resumed["read_only"] and resumed["turns"] == 2
            assert resumed["changed_files"] == ["from command.txt"] and resumed["workdir"] == str(tree)
            check_links(resumed, tree, thread)

            # 4. Native review_changes (4 targets, non-root guard, config pass-through & exitedReviewMode priority)
            scenario = "review"
            subdir = repo / "subpkg"
            subdir.mkdir()
            manage("-RegisterProject", "SubPkg", "-ProjectPath", subdir)
            await must_fail(w.review_changes("SubPkg", "uncommitted"), "仓库顶层")
            await must_fail(w.review_changes("Alias", "uncommitted", branch="codex/existing"), "不匹配")
            await must_fail(w.review_changes("Alias", "branch"), "非空")
            await must_fail(w.review_changes("Alias", "branch", branch="no-such-branch"), "不存在")
            head_oid = fixture_git(repo, "rev-parse", "HEAD")
            for target_args, expected_target in (
                ({"target_type": "uncommitted"}, {"type": "uncommittedChanges"}),
                ({"target_type": "branch", "branch": "codex/existing"}, {"type": "baseBranch", "branch": "codex/existing"}),
                ({"target_type": "commit", "commit_sha": "HEAD"}, {"type": "commit", "sha": head_oid}),
                ({"target_type": "custom", "instructions": "检查锁顺序"}, {"type": "custom", "instructions": "检查锁顺序"}),
            ):
                rev_thread = str(uuid4())
                thread = rev_thread
                rev = await w.review_changes("Alias", model="gpt-6.2-sol", reasoning_effort="max", **target_args)
                assert rev["read_only"] is True and rev["reply"] == "审查通过：发现 0 个高危问题"
                assert rev["quota"]["plan_type"] == "plus"
                assert requests("thread/start")[0]["config"] == {"review_model": "gpt-6.2-sol",
                                                                 "model_reasoning_effort": "max"}
                assert requests("review/start") == [{"threadId": rev_thread, "target": expected_target}]
                check_links(rev, repo, rev_thread)
            passed("review_changes 4 targets, git root guard, model/effort config forwarding and exitedReviewMode priority")

            # 5. Worktree lifecycle (list, diff 64KiB UTF-8 truncation, cleanup & resurrection guard)
            wt_session = thread = str(uuid4())
            scenario = "events"
            await w.start_task("Alias", "创建工作树会话", False, worktree="feature-wt")
            wt_path = w.worktree_parent(repo) / "feature-wt"
            (wt_path / "committed.txt").write_text("committed\n", encoding="utf-8")
            fixture_git(wt_path, "add", "committed.txt")
            fixture_git(wt_path, "commit", "-m", "wt commit")
            (wt_path / "staged.txt").write_text("staged\n", encoding="utf-8")
            fixture_git(wt_path, "add", "staged.txt")
            (wt_path / "committed.txt").write_text("committed+unstaged\n", encoding="utf-8")
            (wt_path / "中文未跟踪.txt").write_text("测" * 25000, encoding="utf-8")  # 75,000 UTF-8 bytes > 65,536

            trees = {t["worktree"]: t for t in w.list_worktrees("Alias")}
            assert "foreign" not in trees and trees["feature-wt"]["ahead"] == 1 and trees["feature-wt"]["behind"] == 0
            assert trees["feature-wt"]["dirty"] is True and not trees["feature-wt"]["locked"]

            stat_diff = w.diff_worktree("Alias", "feature-wt", stat_only=True)
            assert stat_diff["patch"] == "" and stat_diff["truncated"] is False
            assert set(stat_diff["changed_files"]) == {"committed.txt", "staged.txt", "中文未跟踪.txt"}
            assert stat_diff["stat"] == {"committed": 1, "staged": 1, "unstaged": 1, "untracked": 1}

            full_diff = w.diff_worktree("Alias", "feature-wt", stat_only=False)
            assert full_diff["truncated"] is True and 65533 <= len(full_diff["patch"].encode("utf-8")) <= 65536

            await must_fail(asyncio.to_thread(w.cleanup_worktree, "Alias", "feature-wt"), "未提交改动")
            fixture_git(wt_path, "reset", "--hard", "HEAD")
            (wt_path / "中文未跟踪.txt").unlink()
            await must_fail(asyncio.to_thread(w.cleanup_worktree, "Alias", "feature-wt"), "领先于基础项目")
            cleaned = w.cleanup_worktree("Alias", "feature-wt", force=True, delete_branch=True)
            assert cleaned["removed"] and cleaned["branch_deleted"] and cleaned["sessions_marked"] == 1
            assert not wt_path.exists()

            # Recreate a brand-new worktree with the SAME name; old session MUST still be rejected!
            thread = str(uuid4())
            await w.start_task("Alias", "同名重建新树", False, worktree="feature-wt")
            assert wt_path.is_dir()
            await must_fail(w.continue_task(wt_session, "企图续接已删旧树会话"), "原工作树已移除")
            w.cleanup_worktree("Alias", "feature-wt", force=True, delete_branch=True)
            passed("list_worktrees, diff_worktree 64KiB UTF-8 streaming cap, cleanup_worktree guards and same-name resurrection block")

            # 6. Remaining failure/timeout/revocation regressions on `saved` (`existing` worktree)
            thread = saved["session_id"]
            scenario = "failed"
            err = await must_fail(w.continue_task(thread, "check", True), thread)
            assert "a.txt" in err and "fixture failed" in err
            assert not requests("thread/metadata/update")
            scenario = "json-writer"
            for scenario in ("json-writer", "writer", "interrupted"):
                err = await must_fail(w.continue_task(thread, "check"), "请关闭或切走")
                assert "start_task" in err and requests("thread/resume")[0]["sandbox"] == "workspace-write"
                if scenario == "interrupted":
                    assert "Turn interrupted" in err
            scenario = "stderr"
            err = await must_fail(w.continue_task(thread, "x" * 100_000), "END-OF-STDERR")
            assert "discard-this-prefix" not in err and err.endswith("END-OF-STDERR".rjust(4096, "x"))
            scenario = "empty"
            thread_before_empty = thread
            thread = str(uuid4())
            await must_fail(w.start_task("Alias", "empty", True, "x" * 85), "没有返回正文")
            empty = next(s for s in w.list_sessions("Alias") if s["session_id"] == thread)
            assert empty["turns"] == 0 and empty["title"] == "x" * 80
            with patch.object(w, "TURN_TIMEOUT", 1.5):
                for scenario in ("stall", "stall-after-response"):
                    err = await must_fail(w.continue_task(thread, "x" * 100_000), "已中止")
                    assert thread in err and "changed_files=[]" in err and not w.is_locked(repo)
                    assert requests("turn/interrupt") == [{"threadId": thread, "turnId": "fixture-turn"}]
                scenario = "blocked-input"
                await must_fail(w.continue_task(thread, "x" * 100_000), "已中止")
                assert calls[-1].poll() not in (None, 0) and not w.is_locked(repo)
                assert next(s for s in w.list_sessions("Alias") if s["session_id"] == thread)["turns"] == 0
            scenario = "metadata-error"
            recovered = await w.continue_task(thread, "retry", model="resume-model")
            assert requests("thread/metadata/update") and requests("thread/resume")[0]["model"] == "resume-model"
            assert recovered["session_id"] == thread and recovered["turns"] == 1 and recovered["read_only"]
            with w.database() as db:
                db.execute("UPDATE sessions SET updated_utc='2000-01-01' WHERE session_id=?", (thread,))
            count = len(calls)
            manage("-UnregisterProject", "Alias")
            for saved_id in (thread, thread_before_empty):
                await must_fail(w.continue_task(saved_id, "check"), "授权")
            manage("-RegisterProject", "ALIAS", "-ProjectPath", alternate)
            for saved_id in (thread, thread_before_empty):
                await must_fail(w.continue_task(saved_id, "check"), "授权")
            assert len(calls) == count
        finally:
            await w.aclose_control()
    passed("desktop handshake, bounded stderr, writer diagnostics, timeout tree cleanup and revoked external sessions")


async def call(client, name, args=None):
    result = await client.call_tool(name, args or {})
    assert not result.isError, result.content
    sc = result.structuredContent
    if isinstance(sc, dict):
        return sc["result"] if set(sc) == {"result"} and isinstance(sc["result"], list) else sc
    return json.loads(result.content[0].text)


async def check_transport(entry, env, w, temp, live):
    child_env = dict(env)
    if not live:
        fake_py = temp / "fake_cli_script.py"
        fake_py.write_text(FAKE_CLI, encoding="utf-8")
        fake_cmd = temp / "fake_codex.cmd"
        fake_cmd.write_text(
            f'@"{sys.executable}" -I -B -X utf8 -u "{fake_py}" control {uuid4()} "{temp}" %*\r\n',
            encoding="utf-8",
        )
        child_env["CODEX_WORKER_CLI"] = str(fake_cmd)
    transport = StdioServerParameters(command=entry["command"], args=entry["args"], env=child_env)
    async with stdio_client(transport) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == ALL_TOOLS
        assert all("ctx" not in tool.inputSchema["properties"] for tool in tools.values())
        open_meta = tools["open_codex_quota"].meta or {}
        assert open_meta["ui"]["resourceUri"] == w.QUOTA_URI
        assert len(open_meta["com.google.antigravity/ui"]["entrypoints"]) == 2
        assert (tools["get_quota"].meta or {})["ui"]["resourceUri"] == w.QUOTA_URI
        assert (tools["app_refresh_quota"].meta or {})["ui"] == {"visibility": ["app"]}

        resources = (await client.list_resources()).resources
        assert any(str(r.uri) == w.QUOTA_URI and r.mimeType == "text/html;profile=mcp-app" for r in resources)
        res_body = await client.read_resource(w.QUOTA_URI)
        assert "CodexQuotaMonitor" in res_body.contents[0].text

        for args in ({"project": "../outside"}, {"model": "bad model"}, {"model": ""}, {"reasoning_effort": "extreme"},
                     {"worktree": ".hidden"}, {"worktree": "a..b"}, {"worktree": "-reset"}):
            invalid = await client.call_tool("start_task", {"instruction": "check", "project": "Straße", **args})
            assert invalid.isError, args
        for limit in (0, 51):
            assert (await client.call_tool("list_sessions", {"limit": limit})).isError
        assert (await client.call_tool("continue_task", {"session_id": str(uuid4()), "instruction": "x"})).isError
        assert any(r["session_id"] == OLD_ID for r in await call(client, "list_sessions"))
        assert (await call(client, "list_sessions", {"project": "STRASSE", "limit": 1}))[0]["session_id"] == OLD_ID
        with w.project_lock(w.PROJECTS / "Straße"):
            locked = next(p for p in await call(client, "list_projects") if p["project"] == "Straße")
            assert locked["locked"]
        idle = next(p for p in await call(client, "list_projects") if p["project"] == "Straße")
        assert not idle["locked"]

        # Verify empty-argument {} MCP App invocations return both text and structuredContent
        raw_quota = await client.call_tool("open_codex_quota", {})
        assert not raw_quota.isError and isinstance(raw_quota.structuredContent, dict)
        assert json.loads(raw_quota.content[0].text)["summary_line"] == raw_quota.structuredContent["summary_line"]
        models_live_or_fake = await call(client, "list_models", {})
        assert models_live_or_fake and "supported_reasoning_efforts" in models_live_or_fake[0]
        passed("stdio MCP 12-tool schemas, _meta entrypoints, ui:// resource, structuredContent and lock probe")

        if not live:
            return
        if raw_quota.structuredContent.get("ordinary_usage_allowed") is False:
            # Prove real live quota guardrail intercepts before thread creation when account is rate-limited.
            blocked = await client.call_tool("start_task", {
                "project": "联调限流拦截验证", "instruction": "不应创建线程", "read_only": False, "reasoning_effort": "low",
            })
            assert blocked.isError and "普通额度已耗尽" in blocked.content[0].text
            passed("live Codex rate-limit precheck intercepted start_task with exact UTC reset countdown")
            return
        memory = uuid4().hex[:12]
        receipt = uuid4().hex[:10]
        project = "联调样例-" + receipt
        directory = w.PROJECTS / project
        directory.mkdir()
        first = await call(client, "start_task", {"project": project, "instruction": f"记住口令 {memory}。"
                           "保持目录为空，不写文件，只回复已记住。", "read_only": True, "title": TITLE,
                           "reasoning_effort": "low"})
        thread = first["session_id"]
        check_links(first, directory, thread)
        assert first["read_only"] and first["turns"] == 1 and list(directory.iterdir()) == []
        assert first["quota"] is not None and "summary_line" in first["quota"]
        second = await call(client, "continue_task", {"session_id": thread, "read_only": False,
                            "reasoning_effort": "low", "instruction": f"在当前目录创建 receipt.txt，"
                            f"只写 {receipt}，再回复上一轮的口令。"})
        assert second["session_id"] == thread and memory in second["reply"]
        assert not second["read_only"] and second["turns"] == 2
        assert second["workdir"] == second["project"] == str(directory)
        assert (directory / "receipt.txt").read_text(encoding="utf-8-sig").strip() == receipt
        check_links(second, directory, thread)
        record, = await call(client, "list_sessions", {"project": project})
        assert record["title"] == TITLE and record["turns"] == 2 and not record["read_only"]
        check_links(record, Path(record["workdir"]), thread)
        passed("real read-only round, same-session write and recall, quota receipt, title, turns and desktop links")
        desktop_db = Path.home() / ".codex/state_5.sqlite"
        if desktop_db.is_file():
            with closing(sqlite3.connect(desktop_db.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT source, originator, project_id, name FROM threads WHERE id=?",
                                 (thread,)).fetchone()
            assert row and row[:2] == ("vscode", "Codex Desktop") and row[2] and row[3] == TITLE, row
            passed("desktop thread source, originator, project_id and title in read-only state_5.sqlite")
            proc = subprocess.Popen([str(w.resolve_codex_cli()), "--disable", "apps", "--disable",
                                     "respect_system_proxy", "app-server", "--stdio"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    text=True, encoding="utf-8", errors="replace",
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                for idx, (method, params) in enumerate((
                    ("initialize", {"clientInfo": {"name": "Codex Desktop", "version": "1.0.0"},
                                    "capabilities": {"experimentalApi": True}}),
                    ("thread/delete", {"threadId": thread}),
                    ("project/delete", {"projectId": row[2]}),
                ), 1):
                    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": idx, "method": method, "params": params}) + "\n")
                    proc.stdin.flush()
                    while line := proc.stdout.readline():
                        if json.loads(line).get("id") == idx:
                            break
                    if idx == 1:
                        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
            finally:
                w.kill_tree(proc)


async def check_history(entry, env, temp, name):
    original = Path(env.get("CODEX_WORKER_STATE_DIR") or HERE / "state") / "sessions.sqlite3"
    dest = temp / "history"
    dest.mkdir()
    with closing(sqlite3.connect(original.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(dest / "sessions.sqlite3")) as db:
        src.backup(db)
    transport = StdioServerParameters(command=entry["command"], args=entry["args"],
                                      env={**env, "CODEX_WORKER_STATE_DIR": str(dest)})
    async with stdio_client(transport) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        records = await call(client, "list_sessions", {"project": name})
        assert records, f"No recorded sessions for {name}"
        for record in records:
            check_links(record, Path(record["workdir"]), record["session_id"])
        passed(f"desktop links for {len(records)} existing session(s) in a temporary database copy")


@contextmanager
def test_directory():
    path = HERE / (".verify-" + uuid4().hex)
    path.mkdir()

    def remove_readonly(func, name, exc):
        if not isinstance(exc, PermissionError):
            raise exc
        os.chmod(name, stat.S_IWRITE)
        func(name)

    try:
        yield path
    finally:
        shutil.rmtree(path, onexc=remove_readonly)


async def verify(live, history_project):
    entry = configuration()
    inherited = {**os.environ, **entry.get("env", {})}
    check_plugin_bundle()
    with test_directory() as temp:
        env = {**inherited, "CODEX_WORKER_PROJECTS_DIR": str(temp / "projects"),
               "CODEX_WORKER_STATE_DIR": str(temp / "state"),
               "CODEX_WORKER_PROJECTS_FILE": str(temp / "config/projects.json")}
        sys.path.insert(0, str(HERE))
        with patch.dict(os.environ, env):
            import worker as w
            try:
                old_database(w)
                check_cli(w, temp)
                manage = check_installer(w, temp, env)
                await check_turns_and_v04(w, temp, manage)
                await check_transport(entry, env, w, temp, live)
            finally:
                await w.aclose_control()
        if history_project:
            await check_history(entry, inherited, temp, history_project)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Also run authenticated Codex RPCs / turns")
    parser.add_argument("--project", help="Verify existing session links using a read-only database snapshot")
    options = parser.parse_args()
    try:
        asyncio.run(verify(options.live, options.project))
    except PermissionError:
        asyncio.run(verify(options.live, options.project), loop_factory=asyncio.SelectorEventLoop)
