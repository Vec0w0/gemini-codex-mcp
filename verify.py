"""Offline verification in temporary directories; --live also runs real Codex RPCs and turns."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager, closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from xml.etree import ElementTree

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.stdio import stdio_server


HERE = Path(__file__).resolve().parent
TITLE = "联调两阶段验证"
OLD_ID = str(uuid4())
DESKTOP_ID = str(uuid4())
PINNED_ID = str(uuid4())
WORKTREE_ID = str(uuid4())
SENTINEL_EMAIL = "sentinel-private@example.com"
PANEL_ONLY = {"app_refresh_quota", "app_open_in_codex", "app_set_session_model", "app_get_session_context"}
MODEL_TOOLS = {
    "start_task", "continue_task", "list_sessions", "list_projects",
    "list_models", "open_codex_quota", "get_quota", "fork_task", "get_session_context", "set_session_model",
    "review_changes", "list_worktrees", "diff_worktree", "cleanup_worktree",
}
ALL_TOOLS = MODEL_TOOLS | PANEL_ONLY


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
    assert set(manifest) <= allowed and manifest["name"] == "codex-worker" and manifest["version"] == "0.5.2"
    assert manifest["displayName"] == "Gemini Codex MCP"
    assert len(manifest["suggestedPrompts"]) == 3 and all(manifest["suggestedPrompts"])
    assert manifest["suggestedPrompts"][0] == "打开 Gemini Codex MCP 面板查看 GPT 剩余额度与各项目会话上下文占用率"
    logo = HERE / manifest["logo"]
    svg = ElementTree.fromstring(logo.read_text(encoding="utf-8"))
    assert svg.attrib.get("viewBox") == "0 0 256 256"
    rule = (HERE / "rules/AGENTS.md").read_text(encoding="utf-8")
    assert not rule.lstrip().startswith("---") and "fork_task" in rule and "forked_from" in rule
    assert "在 Codex 打开项目" in rule and "在 Codex 打开本次对话" in rule and "quota.summary_line" in rule
    skill = (HERE / "skills/codex-collab/SKILL.md").read_text(encoding="utf-8")
    assert skill.startswith("---\n") and "name: codex-collab" in skill and "review_changes" in skill
    readme = (HERE / "README.md").read_text(encoding="utf-8")
    for doc in (skill, readme):
        assert f"v{manifest['version']}" in doc and all(name in doc for name in ALL_TOOLS)
    script = panel_script()
    assert "CodexQuotaMonitor" in script and "app_refresh_quota" in script
    node = shutil.which("node")
    if not node:
        raise RuntimeError("离线面板交互测试需要 Node.js。")
    result = subprocess.run([node, "-e", PANEL_VM, manifest["version"]], input=script, capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stderr
    passed(f"v{manifest['version']} manifest, suggested prompt, rules, skill and README tool inventory")
    passed("Node VM Gemini Codex MCP title, appearance defaults and migration, empty projects, desktop/activity sorting, inline context meters, Desktop links, model/effort and 45s refresh")
    return script


def panel_script():
    path = HERE / "quota_app.html"
    assert path.stat().st_size < 10 * 1024 * 1024
    marker = b"const state = {"
    with path.open("rb", buffering=0) as stream:
        head = b"".join(stream.readline() for _ in range(291))
        assert b"<title>Gemini Codex MCP</title>" in head and head.rstrip().endswith(b'<script type="module">')
        # Stop at the first byte of the business script without reading the preceding SDK.
        pos = stream.seek(0, os.SEEK_END)
        tail = bytearray()
        while pos > len(head):
            pos -= 1
            stream.seek(pos)
            tail.extend(stream.read(1))
            if tail.endswith(marker[::-1]):
                tail.reverse()
                script, closing_tag, _ = tail.rpartition(b"</script>")
                assert closing_tag
                return script.decode("utf-8")
            if tail.endswith(b"const applyHostFonts"[::-1]):
                break
    raise AssertionError("quota panel business script boundary missing")


PANEL_VM = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");

// Only the DOM operations used by the dashboard. Exercise its installed listeners, not copies of their logic.
class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.attrs = {};
    this.events = {};
    this.hidden = false;
  }
  setAttribute(k, value) {
    this.attrs[k] = value;
    if (k.startsWith("data-")) this.dataset[k.slice(5)] = value;
    if (k === "hidden") this.hidden = true;
  }
  get firstElementChild() { return this.children[0] || null; }
  get nextElementSibling() {
    return this.parent?.children[this.parent.children.indexOf(this) + 1] || null;
  }
  remove() {
    if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
  insertBefore(node, before) {
    node.remove();
    const i = before ? this.children.indexOf(before) : this.children.length;
    assert(i >= 0);
    this.children.splice(i, 0, node);
    node.parent = this;
  }
  matches(selector) {
    if (selector.startsWith("#")) return this.attrs.id === selector.slice(1);
    if (selector.startsWith(".")) return (this.className || this.attrs.class || "").split(/\s+/).includes(selector.slice(1));
    const attr = /^\[([\w-]+)(?:="([^"]*)")?\]$/.exec(selector);
    return attr && attr[1] in this.attrs && (attr[2] === undefined || this.attrs[attr[1]] === attr[2]);
  }
  closest(selector) {
    for (let el = this; el; el = el.parent) if (el.matches(selector)) return el;
    return null;
  }
  querySelectorAll(selector) {
    return this.children.flatMap(el => [...(el.matches(selector) ? [el] : []), ...el.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  addEventListener(type, fn) { this.events[type] = fn; }
  async fire(type) {
    const event = { target: this, stopped: false, stopPropagation() { this.stopped = true; } };
    for (let el = this; el; el = el.parent) {
      if (el.events[type]) await el.events[type](event);
      if (event.stopped) return;
    }
    assert.fail("action did not stop propagation");
  }
  set innerHTML(markup) {
    this.markup = markup;
    this.children = [];
    const stack = [this];
    for (const [, close, tag, attrs] of markup.matchAll(/<(\/?)([\w-]+)\b([^>]*)>/g)) {
      if (close) { assert.equal(stack.pop().tag, tag); continue; }
      const node = new Element(tag);
      for (const [, k, v] of attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) node.setAttribute(k, v || "");
      stack.at(-1).insertBefore(node, null);
      if (tag === "option" && (node.parent.value === undefined || "selected" in node.attrs)) {
        node.parent.value = node.attrs.value;
      }
      if (!["input", "br", "hr"].includes(tag)) stack.push(node);
    }
    assert.equal(stack.length, 1);
  }
}

const root = new Element("div");
const document = {
  documentElement: new Element("html"), hidden: false,
  getElementById: id => id === "root" ? root : root.querySelector("#" + id),
  querySelectorAll: selector => root.querySelectorAll(selector), createElement: tag => new Element(tag),
};
const calls = [], timers = new Map();
let app, tick = 0;
const session = { session_id: "one", title: "<title>", model: "legacy-model", reasoning_effort: "ultra",
  tokens_used: 5971414, turns: 2, forked_from: "parent",
  context_used_percent: 63.1, context_used_tokens: 162994, context_window_tokens: 258400 };
const edges = [[0, "ok"], [64.9, "ok"], [65, "warn"], [84.9, "warn"], [85, "err"], [null, null]];
const otherSessions = edges.map(([pct], i) => ({session_id: "edge-" + i, context_used_percent: pct,
  context_used_tokens: pct == null ? null : Math.round(pct * 10), context_window_tokens: pct == null ? null : 1000}));
const group = (name, managed, pos, updated, sessions) => ({ project: name, path: "C:\\" + name, managed_by_worker: managed,
  desktop_position: pos, latest_updated_utc: updated, session_count: sessions.length, sessions });
const snapshot = { fetched_at_epoch: 100, plan_type: "plus", ordinary_usage_allowed: true,
  primary_window: { used_percent: 1, remaining_percent: 99 }, secondary_window: { used_percent: 65, remaining_percent: 35 },
  extra_limits: [{ limit_id: "sol", secondary_window: { used_percent: 85, remaining_percent: 15 } }],
  available_models: [{ id: "lite", supported_reasoning_efforts: ["low", "high"] }],
  project_groups: [group("A", true, 10, "2026-12-01T01:00:00Z", [session, ...otherSessions]),
    group("C", true, null, "2026-12-01 20:00:00", []), group("B", false, 0, "", [])] };
class FakeApp {
  constructor(info) { assert.equal(info.version, process.argv[1]); app = this; }
  async connect() {}
  getHostCapabilities() { return { message: true, serverTools: true }; }
  getHostContext() { return { theme: "dark" }; }
  async callServerTool({name, arguments: args}) {
    calls.push([name, {...args}]);
    switch (name) {
      case "app_refresh_quota": return { structuredContent: structuredClone(snapshot) };
      case "app_open_in_codex": return { structuredContent: { opened: true } };
      case "app_set_session_model":
        Object.assign(session, { model: args.model, reasoning_effort: args.reasoning_effort });
        return { structuredContent: {...args} };
      default: throw Error(name);
    }
  }
}
function timer(fn, ms) { timers.set(++tick, {fn, ms}); return tick; }
const ctx = vm.createContext({ document, App: FakeApp, applyDocumentTheme() {}, applyHostFonts() {}, applyHostStyleVariables() {},
  setInterval: timer, setTimeout: timer, clearInterval: id => timers.delete(id), clearTimeout: id => timers.delete(id) });
new vm.Script(fs.readFileSync(0, "utf8"), { filename: "quota-panel.js" }).runInContext(ctx);
// The host may block local storage or carry over the previous numeric sliders.
const defaults = {theme: 0, glow: 2, digits: 2, shine: 2, motion: 2};
assert.deepEqual({...ctx.loadPrismSettings("appearance")}, defaults);
ctx.localStorage = { getItem: key => key.endsWith(".v1")
  ? JSON.stringify({ glow: 0, digits: 48, shine: 100, motion: false }) : null };
assert.deepEqual({...ctx.loadPrismSettings("appearance")}, {theme: 0, glow: 0, digits: 2, shine: 3, motion: 0});
assert.deepEqual({...ctx.prismSettings({glow: -1, digits: 9, motion: "fast"})}, defaults);
delete ctx.localStorage;

const flush = () => new Promise(resolve => setImmediate(resolve));
async function fireTimer(ms) {
  const task = [...timers.values()].findLast(timer => timer.ms === ms);
  assert.ok(task);
  task.fn();
  await flush();
}
function action(el, name) {
  const node = el.querySelector('[data-action="' + name + '"]');
  assert.ok(node, name);
  return node;
}
(async () => {
  await flush();
  await fireTimer(600);
  assert.deepEqual(calls[0], ["app_refresh_quota", {include_usage: true}]);
  const summary = document.getElementById("quotaSummary");
  assert.match(summary.markup, /class="title">Gemini Codex MCP<\/span>/);
  assert.match(summary.markup, /pct-main">剩余 99%/);
  assert.match(summary.markup, /pct-sub">已用 1%/);
  assert.match(summary.markup, /fill ok" style="width:99%/);
  assert.match(summary.markup, /fill warn" style="width:35%/);
  assert.match(summary.markup, /badge err">剩余 15%/);
  const panel = document.getElementById("projectPanel");
  const groups = () => panel.querySelectorAll(".project-group");
  const keys = () => groups().map(g => g.dataset.key);
  const collapsed = () => groups().map(g => g.children[1].hidden);
  assert.equal(action(panel, "sort-desktop").attrs["aria-pressed"], "true");
  assert.deepEqual(keys(), ["C:\\B", "C:\\A", "C:\\C"]);
  assert.deepEqual(collapsed(), [true, false, true]);
  assert.match(groups()[0].children[0].markup, /0 个会话/);
  await action(panel, "sort-recent").fire("click");
  assert.deepEqual(keys(), ["C:\\C", "C:\\A", "C:\\B"]);
  assert.equal(action(panel, "sort-recent").attrs["aria-pressed"], "true");
  await action(panel, "sort-desktop").fire("click");
  assert.deepEqual(keys(), ["C:\\B", "C:\\A", "C:\\C"]);
  await action(panel, "expand").fire("click");
  assert.deepEqual(collapsed(), [false, false, false]);
  await action(panel, "collapse").fire("click");
  assert.deepEqual(collapsed(), [true, true, true]);
  await action(groups()[1], "project").fire("click");
  await action(panel, "worker-only").fire("click");
  assert.deepEqual(groups().map(g => g.dataset.key), ["C:\\A", "C:\\C"]);
  await action(panel, "all-projects").fire("click");
  const g = groups()[1], [row, ...others] = g.querySelectorAll(".session-card");
  await action(g, "open-project").fire("click");
  assert.deepEqual(calls.at(-1), ["app_open_in_codex", {project_path: "C:\\A"}]);
  const buttons = row.querySelectorAll('[data-action="open-session"]');
  assert.equal(buttons.length, 2);
  for (const button of buttons) {
    await button.fire("click");
    assert.deepEqual(calls.at(-1), ["app_open_in_codex", {session_id: "one"}]);
  }
  assert.match(row.markup, /分叉续接/);
  assert.match(row.markup, /&lt;title&gt;/);
  assert.match(row.markup, /上下文 63\.1%/);
  assert.match(row.markup, /163\.0K \/ 258\.4K/);
  assert.equal(row.querySelector(".ctx-usage").querySelector(".ok").attrs.style, "width:63.1%");
  assert.equal(others.length, edges.length);
  for (const [i, r] of others.entries()) {
    const [pct, level] = edges[i], meter = r.querySelector(".ctx-usage");
    assert.ok(meter);
    if (pct == null) {
      assert.match(r.markup, /上下文 —/);
      assert(!meter.querySelector(".track"));
    } else {
      assert.ok(r.markup.includes("上下文 " + pct + "%"));
      assert.equal(meter.querySelector("." + level).attrs.style, "width:" + pct + "%");
      assert.equal(meter.querySelector('[role="progressbar"]').attrs["aria-valuenow"], String(pct));
    }
  }
  assert(!panel.querySelector(".context-drawer") && !panel.querySelector(".turn-card") && !panel.querySelector('[data-action="context"]'));
  const model = action(row, "model");
  assert.equal(model.value, "legacy-model");
  model.value = "lite";
  await model.fire("change");
  assert.deepEqual(calls.at(-1), ["app_set_session_model", {session_id: "one", model: "lite", reasoning_effort: ""}]);
  const effort = action(row, "effort");
  assert.deepEqual(effort.children.map(e => e.attrs.value), ["", "low", "high"]);
  effort.value = "high";
  await effort.fire("change");
  assert.deepEqual(calls.at(-1), ["app_set_session_model", {session_id: "one", model: "lite", reasoning_effort: "high"}]);
  snapshot.fetched_at_epoch++;
  snapshot.project_groups.find(group => group.project === "B").desktop_position = 20;
  Object.assign(session, {context_used_percent: 85, context_used_tokens: 403750, context_window_tokens: 475000});
  await fireTimer(45000);
  assert.equal(groups()[0], g);
  assert.deepEqual(collapsed(), [false, true, true]);
  assert.equal(g.querySelector(".session-card"), row);
  assert.match(row.markup, /上下文 85%/);
  assert.equal(row.querySelector(".ctx-usage").querySelector(".err").attrs.style, "width:85%");
  assert.equal(document.getElementById("projectFeedback").textContent, "✓ 已保存");
  assert.equal(action(row, "effort").value, "high");
  assert.ok(!calls.some(([name]) => name === "app_get_session_context"));

  app.ontoolresult({structuredContent: {plan_type: "legacy", fetched_at_epoch: 102,
    recent_sessions: ["X", "Y", "X"].map((project,i) => ({project, workdir: project, session_id: String(i)}))}});
  await action(panel, "expand").fire("click");
  assert.deepEqual(collapsed(), [false, false]);
  assert.equal(groups()[0].children[1].children.length, 2);
  assert.match(summary.markup, /状态未知/);
  app.ontoolinput({arguments: {include_usage: false}});
  snapshot.fetched_at_epoch = 103;
  await fireTimer(600);
  assert.deepEqual(calls.at(-1), ["app_refresh_quota", {include_usage: false}]);
  app.ontoolresult({structuredContent: {fetched_at_epoch: 50, plan_type: "stale"}});
  assert(!summary.markup.includes("stale") && panel.hidden);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""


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
    assert all(record[key] is None for key in ("preferred_model", "preferred_effort", "forked_from"))
    assert all(w.saved_session(OLD_ID)[key] == "" for key in ("preferred_model", "preferred_effort", "forked_from"))
    check_links(record, Path(record["workdir"]), OLD_ID)
    assert w.list_sessions() == [record]
    history, = w.list_projects()
    assert not history["exists"] and not history["locked"] and history["latest_session_id"] == OLD_ID
    passed("concurrent four-column migration, preference and lineage defaults, CASEFOLD index, historical project")


def token_count(window, **last_usage):
    return json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
        "model_context_window": window, "last_token_usage": last_usage,
        "total_token_usage": {"total_tokens": 5971414},
    }}}) + "\n"


def context_usage(record):
    return record["context_used_tokens"], record["context_window_tokens"], record["context_used_percent"]


def desktop_fixture(temp):
    path = temp / "state_5.sqlite"
    project = temp / "Desktop 项目"
    project.mkdir()
    cwd = "\\\\?\\" + str(project)
    worktrees = temp / ".codex/worktrees"
    rollout = temp / f"rollout-{DESKTOP_ID}.jsonl"
    rollout.write_text(token_count(258400, total_tokens=42) + token_count(258400, total_tokens=162994)
                       + '{"type":"event_msg","payload":{"type":"token_count","info":null}}\n', encoding="utf-8")
    worker_rollout = temp / f"rollout-{OLD_ID}.jsonl"
    worker_rollout.write_text(token_count(20, total_tokens=9), encoding="utf-8")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, position INTEGER);
            CREATE TABLE project_roots(project_id TEXT, path TEXT);
            CREATE TABLE threads(id TEXT PRIMARY KEY, project_id TEXT, title TEXT, cwd TEXT, source TEXT,
                archived INTEGER, is_pinned INTEGER, updated_at INTEGER, model TEXT, reasoning_effort TEXT,
                tokens_used INTEGER, name TEXT, rollout_path TEXT);
            INSERT INTO projects VALUES ('desktop', 'project', 7), ('empty', 'Empty Desktop', 0);
        """)
        db.execute("INSERT INTO project_roots VALUES ('desktop', ?)", (cwd,))
        db.executemany("INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (DESKTOP_ID, "desktop", "private-first-prompt " * 100, cwd, "vscode", None, 0, 1800000002,
             "desktop-model", "high", 5971414, " Desktop\n chat ", str(rollout)),
            (PINNED_ID, None, "Pinned CLI", str(worktrees / "a/feature"), "cli", 0, 1, 1800000001, "pinned", "low", 0, None, None),
            (WORKTREE_ID, None, "T\n" + "x" * 200, str(worktrees / "b/branch"), "vscode", 0, 0, 1800000000,
             None, None, None, " ", None),
            (OLD_ID, None, "Desktop duplicate", str(temp / "projects/Straße"), "vscode", 0, 0, 1700000000,
             "old", "low", 17, None, str(worker_rollout)),
            (str(uuid4()), "desktop", "Archived", cwd, "vscode", 1, 1, 1900000000, None, None, 0, None, None),
            (str(uuid4()), "desktop", "Unpinned CLI", cwd, "cli", 0, 0, 1900000001, None, None, 0, None, None),
        ])
    # The first worktree can only match by legacy-to-app ID, the second only by its legacy root.
    gs = {"app-server-project-id-by-legacy-project-id-by-host": {"local": {"legacy-id": "desktop"}},
          "local-projects": {"legacy-root": {"name": "historical", "rootPaths": [str(project).swapcase()]}},
          "thread-project-assignments": {PINNED_ID: {"projectId": "legacy-id"}, WORKTREE_ID: {"projectId": "legacy-root"}}}
    (temp / "empty").mkdir()
    gs["local-projects"]["restored"] = {"rootPaths": [str(temp / "empty")]}
    gs["app-server-project-id-by-legacy-project-id-by-host"]["local"]["restored"] = "empty"
    (temp / ".codex-global-state.json").write_text(json.dumps(gs), encoding="utf-8")
    turns = [{"id": "one", "items": [
        {"type": "userMessage", "content": [{"type": "text", "text": "private-user-body"}]},
        {"type": "agentMessage", "phase": "final_answer", "text": "private-assistant-body"},
    ]}]
    (temp / f"history-{DESKTOP_ID}.json").write_text(json.dumps(turns), encoding="utf-8")
    return path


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
from uuid import UUID, uuid4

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

def history_file(uid):
    return directory / f"history-{UUID(uid)}.json"

def history(uid):
    path = history_file(uid)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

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
    elif method == "thread/fork":
        assert p["ephemeral"] is False and p["excludeTurns"] is True
        inherited = history(p["threadId"])
        assert inherited, "fixture forks must start from a completed source turn"
        thread = str(uuid4())
        history_file(thread).write_text(json.dumps(inherited), encoding="utf-8")
        send(id=req["id"], result={"thread": {"id": thread}})
    elif method == "thread/read":
        assert p["includeTurns"] is False
        send(id=req["id"], result={"thread": {"id": p["threadId"], "turns": []}})
    elif method == "thread/turns/list":
        assert p["itemsView"] == "notLoaded" and p["limit"] > 0
        records = history(p["threadId"])
        start = int(p["cursor"] or 0)
        send(id=req["id"], result={"data": [{"id": t["id"]} for t in records[start:start+1]],
                                   "nextCursor": str(start+1) if start+1 < len(records) else None})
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
            notify("error", error={"message": "already has an active writer"})
            reject("already has an active writer", code=-32600)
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
        assert p["threadId"] == thread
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
        turns = history(thread)
        turns.append({"id": turn_id, "status": "completed",
                      "items": [{"type": "userMessage", "content": p["input"]}, *items]})
        history_file(thread).write_text(json.dumps(turns), encoding="utf-8")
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


def check_dashboard_limits(w, temp):
    root, tree = str(temp / "registered"), str(temp / "worktrees/old")
    with closing(sqlite3.connect(":memory:")) as desktop, closing(sqlite3.connect(":memory:")) as local:
        desktop.row_factory = local.row_factory = sqlite3.Row
        desktop.executescript("""
            CREATE TABLE projects(id, name, position);
            INSERT INTO projects VALUES ('a','Active',0), ('b','Older',1);
            CREATE TABLE project_roots(project_id, path);
            CREATE TABLE threads(id, project_id, cwd, source, updated_at);
        """)
        desktop.execute("INSERT INTO project_roots VALUES ('a',?)", (root,))
        desktop.executemany("INSERT INTO threads VALUES (?,?,?,?,?)", [
            (str(i), 'b' if i == 0 else None if i == 500 else 'a', tree if i == 500 else root, 'vscode', i)
            for i in range(501)])
        local.execute("CREATE TABLE sessions(session_id,project,registered_root,workdir,created_utc,turns,read_only)")
        local.execute("INSERT INTO sessions VALUES ('500','Active',?,?,'2020',7,1)", (root, tree))
        local.executemany("INSERT INTO sessions VALUES (?,'Active',?,?,'2025',1,0)",
                          [(f"worker-{i}", root, root) for i in range(60)])
        with patch.object(w, "desktop_reader", lambda: nullcontext(desktop)), \
             patch.object(w, "session_reader", lambda: nullcontext(local)), \
             patch.object(w, "desktop_db_path", return_value=None), patch.object(w, "list_projects", return_value=[]):
            recent, (active, older) = w.dashboard_sessions()
        assert len(recent) == 5 and all(s["session_id"] != "500" for s in recent)
        assert active["session_count"] == len(active["sessions"]) == 560
        old = next(s for s in active["sessions"] if s["session_id"] == "500")
        assert old["managed_by_worker"] and old["read_only"] and old["turns"] == 7 and old["workdir"] == tree
        assert older["session_count"] == 1 and not older["sessions"]
    passed("61st worker session retains ownership and permissions; 501st desktop session counted beyond detail limit")


async def check_dashboard(w, temp, quota):
    check_dashboard_limits(w, temp)
    project = temp / "Desktop 项目"
    fixture = temp / "state_5.sqlite"
    before = fixture.read_bytes()
    assert w.desktop_db_path() == fixture
    groups = quota["project_groups"]
    assert [(g["project"], g["desktop_position"]) for g in groups] == [
        ("Empty Desktop", 0), ("project", 7), ("Straße", None), ("Alias", None)]
    empty, desktop, worker_group, alias = groups
    assert all(g["session_count"] == 0 and g["sessions"] == [] for g in (empty, alias))
    assert not empty["managed_by_worker"] and alias["managed_by_worker"]
    assert desktop["path"] == str(project) and not desktop["managed_by_worker"] and desktop["session_count"] == 3
    ext, pinned, legacy_root = desktop["sessions"]
    assert (ext["session_id"], ext["workdir"], ext["title"], ext["model"], ext["reasoning_effort"], ext["tokens_used"]) == (
        DESKTOP_ID, str(project), "Desktop chat", "desktop-model", "high", 5971414)
    assert context_usage(ext) == (162994, 258400, 63.1)
    assert pinned["session_id"] == PINNED_ID and pinned["tokens_used"] == 0 and pinned["read_only"] is None
    assert legacy_root["session_id"] == WORKTREE_ID and legacy_root["title"] == "T " + "x" * 118
    for session in (pinned, legacy_root):
        assert session["project"] == "project" and Path(session["workdir"]).is_relative_to(temp / ".codex/worktrees")
        assert context_usage(session) == (None, None, None)
    merged, = worker_group["sessions"]
    assert (merged["session_id"], merged["project"], merged["title"], merged["turns"], merged["read_only"]) == (
        OLD_ID, "Straße", "Desktop duplicate", 1, True)
    assert merged["managed_by_worker"] and merged["model"] == "old" and merged["tokens_used"] == 17
    assert context_usage(merged) == (9, 20, 45.0)
    assert [s["session_id"] for s in quota["recent_sessions"]] == [OLD_ID]
    with closing(sqlite3.connect(":memory:")) as legacy_db:
        legacy_db.row_factory = sqlite3.Row
        legacy_db.execute("CREATE TABLE threads(id INTEGER PRIMARY KEY, source TEXT, updated_at INTEGER)")
        legacy_db.executemany("INSERT INTO threads VALUES (?, 'vscode', ?)", ((i, i) for i in range(501)))
        assert [r["id"] for r in w.desktop_threads(legacy_db)] == list(range(500, 0, -1))
    passed("Desktop position order, empty desktop/worker projects, worktree assignments by ID/root, sidebar titles, 500-thread cap and deduplication")
    assert w.set_session_model(DESKTOP_ID, "selected", "max")["session_id"] == DESKTOP_ID
    assert w.app_set_session_model(DESKTOP_ID, reasoning_effort="") == {
        "session_id": DESKTOP_ID, "model": "selected", "reasoning_effort": None}
    with w.database() as db:
        assert tuple(db.execute("SELECT model, reasoning_effort FROM session_prefs WHERE session_id=?",
                                (DESKTOP_ID,)).fetchone()) == ("selected", "")
        assert db.execute("SELECT 1 FROM sessions WHERE session_id=?", (DESKTOP_ID,)).fetchone() is None
    event_thread = threading.get_ident()
    dashboard = w.dashboard_sessions
    def checked_dashboard():
        assert threading.get_ident() != event_thread
        return dashboard()

    with patch.object(w, "dashboard_sessions", checked_dashboard):
        refreshed = await w.app_refresh_quota()
    updated = next(s for g in refreshed["project_groups"] for s in g["sessions"] if s["session_id"] == DESKTOP_ID)
    assert updated["model"] == "selected" and updated["reasoning_effort"] == "high"
    with patch.dict(os.environ, CODEX_WORKER_DESKTOP_DB="none"):
        assert w.desktop_db_path() is None
        assert [g["project"] for g in w.dashboard_sessions()[1]] == ["Straße", "Alias"]
    await must_fail(asyncio.to_thread(w.set_session_model, str(uuid4()), "unknown"), "未知会话编号")
    assert fixture.read_bytes() == before
    passed("remaining quota summary, Desktop path normalization, cumulative tokens and persistent external preferences")

    rollout = temp / f"rollout-{DESKTOP_ID}.jsonl"
    with patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened:
        ctx = await w.get_session_context(DESKTOP_ID)
        panel_ctx = await w.app_get_session_context(DESKTOP_ID, max_turns=2)
    assert all(call.args[0] != rollout for call in opened.call_args_list), "unchanged rollout reopened"
    assert ctx == panel_ctx and context_usage(ctx) == (162994, 258400, 63.1)
    assert set(ctx) == {"session_id", "title", "cwd", "model", "reasoning_effort", "forked_from", "tokens_used", "total_turns",
                        "context_used_tokens", "context_window_tokens", "context_used_percent", "desktop_project_url", "desktop_chat_url"}
    for data in (ctx, panel_ctx, quota["project_groups"]):
        encoded = json.dumps(data)
        assert all(value not in encoded for value in ("user_text", "assistant_text", "private-user-body",
                                                      "private-assistant-body", "private-first-prompt"))
    assert (ctx["model"], ctx["reasoning_effort"], ctx["tokens_used"], ctx["cwd"], ctx["total_turns"]) == (
        "selected", "high", 5971414, str(project), 1)
    assert ctx["session_id"] == DESKTOP_ID and ctx["title"] == "Desktop chat"
    await must_fail(w.get_session_context(DESKTOP_ID, 31), "max_turns")
    check_links(ctx, project, DESKTOP_ID)
    original = rollout.stat()
    with rollout.open("a", encoding="utf-8") as stream:
        stream.write(token_count(475000, input_tokens=400000, output_tokens=3750))
    os.utime(rollout, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert context_usage(await w.get_session_context(DESKTOP_ID)) == (403750, 475000, 85.0)
    data = rollout.read_bytes()
    rollout.write_bytes(data.replace(b'"input_tokens": 400000', b'"input_tokens": 305000'))
    os.utime(rollout, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000))
    assert context_usage(await w.app_get_session_context(DESKTOP_ID)) == (308750, 475000, 65.0)
    passed("rollout last-token usage and input/output fallback, cache hit, size/mtime invalidation, both context APIs omit conversation text")
    with patch.object(w, "open_protocol_url") as opener:
        result = w.app_open_in_codex(session_id=DESKTOP_ID.upper())
        assert result == {"opened": True, "url": ctx["desktop_chat_url"]}
        opener.assert_called_once_with(ctx["desktop_chat_url"])
        assert empty["path"] == str(temp / "empty")
        for target in (project, w.PROJECTS / "Straße", Path(empty["path"])):
            result = w.app_open_in_codex(project_path=str(target))
            assert result["opened"] and parse_qs(urlsplit(result["url"]).query) == {"path": [str(target)]}
            assert result["url"].startswith("codex://new?path=")
            opener.assert_called_with(result["url"])
        for args in ({"session_id": "not-a-uuid"}, {"project_path": str(temp)}):
            try:
                w.app_open_in_codex(**args)
            except ValueError:
                pass
            else:
                raise AssertionError(f"invalid protocol target accepted: {args}")
        assert opener.call_count == 4
    passed("Desktop protocol URL dispatch and unknown target rejection")


async def check_turns(w, temp, manage):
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
            assert q1["summary_line"] == "5 小时窗口剩余 14%，7 天窗口剩余 70%"
            assert q1["warning_message"] == f"GPT 剩余额度偏低：{q1['summary_line']}。"
            assert q1["credits"]["reset_credits_available"] == 2 and q1["credits"]["balance"] == "12.50"
            assert len(q1["daily_usage"]) == 14 and q1["daily_usage"][0]["date"] == "2026-11-07"
            assert q1["daily_usage"][-1] == {"date": "2026-11-20", "tokens": 20000}
            assert q1["extra_limits"][0]["model_slug"] == "gpt-6.2-sol"
            assert q2["usage_summary"] is None and q2["daily_usage"] == [] and q2["recent_sessions"] == []
            assert [m["id"] for m in models_pub] == ["gpt-6.2-astra", "gpt-6.2-sol"]
            assert "max" in models_pub[0]["supported_reasoning_efforts"] and "ultra" in models_pub[0]["supported_reasoning_efforts"]
            assert [m["id"] for m in models_all] == ["gpt-6.2-astra", "gpt-hidden", "gpt-6.2-sol"]
            assert q1["available_models"] == models_pub
            await check_dashboard(w, temp, q1)

            # CLI path switch triggers clean respawn of ControlClient
            active_cli = cli_token_2
            scenario = "quota-unknown"
            q_unk = await w.app_refresh_quota(include_usage=False)
            assert len(calls) == 3 and q_unk["ordinary_usage_allowed"] is None and q_unk["primary_window"] is None
            assert q_unk["summary_line"] == "窗口剩余额度未知"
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
            assert requests("thread/resume") == [{**common, "sandbox": "workspace-write", "developerInstructions": w.GUIDANCE, "model": "example-model",
                                                  "excludeTurns": True, "threadId": thread}]
            assert requests("thread/metadata/update") == [{"threadId": thread, "projectId": project_id}]
            assert requests("turn/start") == [{**common, "threadId": thread, "effort": "ultra", "model": "example-model",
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
            for scenario in ("json-writer", "writer", "interrupted"):
                err = await must_fail(w.continue_task(thread, "check", fork_on_conflict=scenario != "json-writer"), "请关闭或切走")
                assert "start_task" in err and requests("thread/resume")[0]["sandbox"] == "workspace-write"
                assert not requests("thread/fork")
                if scenario == "interrupted":
                    assert "Turn interrupted" in err

            scenario = "events"
            assert w.set_session_model(thread, model="preferred")["reasoning_effort"] == "ultra"
            assert w.app_set_session_model(thread, reasoning_effort="high")["model"] == "preferred"
            resumed = await w.continue_task(thread, "remember source history")
            assert resumed["session_id"] == thread and resumed["forked_from"] is None
            turn, = requests("turn/start")
            assert (turn["model"], turn["effort"]) == ("preferred", "high")
            source_record = w.saved_session(thread)
            passed("both preference tools persist partial changes; resume inherits model and reasoning effort")

            scenario = "json-writer"
            count = len(calls)
            auto = await w.continue_task(thread, "continue on child")
            child = auto["session_id"]
            assert len(calls) == count + 1 and requests("thread/resume") and not requests("thread/start")
            assert auto["forked_from"] == thread and child != thread and auto["turns"] == 1 and auto["reply"] == "reply"
            fork, = requests("thread/fork")
            assert fork == {**requests("thread/resume")[0], "ephemeral": False}
            assert requests("thread/name/set") == [{"threadId": child, "name": source_record["title"] + " · 续"}]
            assert requests("thread/metadata/update") == [{"threadId": child, "projectId": project_id}]
            turn, = requests("turn/start")
            assert (turn["threadId"], turn["model"], turn["effort"]) == (child, "preferred", "high")
            assert w.saved_session(child)["forked_from"] == thread and w.saved_session(thread) == source_record
            check_links(auto, tree, child)
            passed("writer -32600 forks on the same connection, preserves source and lineage; opt-out retains diagnostics")

            scenario = "events"
            read_fork = await w.fork_task(thread, "inspect", read_only=True, title="只读分叉")
            assert read_fork["read_only"] and not requests("thread/resume")
            assert requests("thread/fork")[0]["sandbox"] == "read-only"
            assert requests("turn/start")[0]["effort"] == "high"
            branch = await w.fork_task(read_fork["session_id"], "implement", read_only=False, worktree="fork-test",
                                       model="branch-model", reasoning_effort="medium")
            branch_dir = w.worktree_parent(repo) / "fork-test"
            assert branch_dir.is_dir() and branch["workdir"] == str(branch_dir) and not branch["read_only"]
            assert branch["forked_from"] == read_fork["session_id"] and branch["turns"] == 1
            branch_row = w.saved_session(branch["session_id"])
            assert (branch_row["title"], branch_row["preferred_model"], branch_row["preferred_effort"]) == (
                "只读分叉 · 分叉", "branch-model", "medium")
            turn, = requests("turn/start")
            assert (turn["model"], turn["effort"], turn["sandboxPolicy"]["writableRoots"]) == (
                "branch-model", "medium", [str(branch_dir)])
            check_links(branch, branch_dir, branch["session_id"])
            for sid, expected in ((child, ["remember source history", "continue on child"]),
                                  (branch["session_id"], ["remember source history", "inspect", "implement"])):
                # Check the fake server's inherited turns directly; panel APIs expose usage metrics.
                history = json.loads((temp / f"history-{sid}.json").read_text(encoding="utf-8"))
                instructions = [part["text"] for turn in history[-len(expected):] for item in turn["items"]
                                if item["type"] == "userMessage" for part in item["content"] if part["type"] == "text"]
                assert instructions == expected
                assert (await w.get_session_context(sid))["total_turns"] == len(history)
            await w.aclose_control()
            passed("explicit fork inherits conversation history, changes permissions/model/effort and creates a same-project worktree")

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


@asynccontextmanager
async def verified_stdio(server):
    async with AsyncExitStack() as stack:
        try:
            streams = await stack.enter_async_context(stdio_client(server))
        except (PermissionError, NotImplementedError) as exc:
            if sys.platform != "win32" or isinstance(exc, PermissionError) and exc.winerror != 5:
                raise
            # Restricted Windows tokens can use anonymous pipes. Keep the SDK's JSON-RPC
            # framing and ClientSession, with its stream reader attached to the child's stdout.
            proc = stack.enter_context(subprocess.Popen(
                [server.command, *server.args], cwd=server.cwd, env=server.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding=server.encoding,
                creationflags=subprocess.CREATE_NO_WINDOW))
            streams = await stack.enter_async_context(stdio_server(anyio.wrap_file(proc.stdout),
                                                                  anyio.wrap_file(proc.stdin)))
            try:
                yield streams
            finally:
                await streams[1].aclose()
                proc.stdin.close()
                try:
                    await asyncio.to_thread(proc.wait, timeout=10)
                except subprocess.TimeoutExpired:
                    import worker
                    await asyncio.to_thread(worker.kill_tree, proc)
                    raise
            return
        yield streams


async def check_transport(entry, env, w, temp, live, panel_js):
    child_env = dict(env)
    worker_args = entry["args"]
    if not live:
        # Exercise resources/read over stdio without loading the bundled SDK. The worker source is identical.
        bundle = temp / "stdio-bundle"
        bundle.mkdir()
        shutil.copyfile(HERE / "worker.py", bundle / "worker.py")
        (bundle / "quota_app.html").write_text('<script type="module">\n' + panel_js + '\n</script>', encoding="utf-8")
        worker_args = [str(bundle / "worker.py") if Path(arg) == HERE / "worker.py" else arg for arg in worker_args]
        fake_py = temp / "fake_cli_script.py"
        fake_py.write_text(FAKE_CLI, encoding="utf-8")
        fake_cmd = temp / "fake_codex.cmd"
        fake_cmd.write_text(
            f'@"{sys.executable}" -I -B -X utf8 -u "{fake_py}" control {uuid4()} "{temp}" %*\r\n',
            encoding="utf-8",
        )
        child_env["CODEX_WORKER_CLI"] = str(fake_cmd)
    transport = StdioServerParameters(command=entry["command"], args=worker_args, env=child_env)
    async with verified_stdio(transport) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert len(tools) == 18 and set(tools) == ALL_TOOLS
        visibility = {name: (tool.meta or {}).get("ui", {}).get("visibility", ["model", "app"])
                      for name, tool in tools.items()}
        assert {name for name, roles in visibility.items() if "model" in roles} == MODEL_TOOLS
        assert {name for name, roles in visibility.items() if roles == ["app"]} == PANEL_ONLY
        assert tools["continue_task"].inputSchema["properties"]["fork_on_conflict"]["default"] is True
        assert all("ctx" not in tool.inputSchema["properties"] for tool in tools.values())
        open_meta = tools["open_codex_quota"].meta or {}
        assert open_meta["ui"]["resourceUri"] == w.QUOTA_URI
        assert open_meta["com.google.antigravity/ui"]["entrypoints"] == [
            {"type": "aux_pane", "title": "Gemini Codex MCP"}, {"type": "global", "title": "Gemini Codex MCP"}]
        assert (tools["get_quota"].meta or {})["ui"]["resourceUri"] == w.QUOTA_URI
        assert (tools["app_refresh_quota"].meta or {})["ui"] == {"visibility": ["app"]}

        resources = (await client.list_resources()).resources
        assert any(str(r.uri) == w.QUOTA_URI and r.name == "Gemini Codex MCP" and r.mimeType == "text/html;profile=mcp-app"
                   for r in resources)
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
        passed("stdio MCP 18-tool schemas (14 model-visible, 4 panel-only), entrypoints, ui:// resource, structuredContent and lock probe")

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
    async with verified_stdio(transport) as (reader, writer), ClientSession(reader, writer) as client:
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
    panel_js = check_plugin_bundle()
    with test_directory() as temp:
        env = {**inherited, "CODEX_WORKER_PROJECTS_DIR": str(temp / "projects"),
               "CODEX_WORKER_STATE_DIR": str(temp / "state"),
               "CODEX_WORKER_PROJECTS_FILE": str(temp / "config/projects.json"),
               "CODEX_WORKER_DESKTOP_DB": str(desktop_fixture(temp))}
        sys.path.insert(0, str(HERE))
        with patch.dict(os.environ, env):
            import worker as w
            try:
                old_database(w)
                check_cli(w, temp)
                manage = check_installer(w, temp, env)
                await check_turns(w, temp, manage)
                await check_transport(entry, env, w, temp, live, panel_js)
            finally:
                await w.aclose_control()
        if history_project:
            await check_history(entry, inherited, temp, history_project)
    assert not temp.exists()
    passed("temporary CLI, Desktop fixture, worktrees and test profiles removed")


def verification_loop():
    try:
        return asyncio.new_event_loop()
    except PermissionError:
        return asyncio.SelectorEventLoop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Also run authenticated Codex RPCs / turns")
    parser.add_argument("--project", help="Verify existing session links using a read-only database snapshot")
    options = parser.parse_args()
    asyncio.run(verify(options.live, options.project), loop_factory=verification_loop)
