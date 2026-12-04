"""Offline verification in temporary directories; --live also runs two real Codex turns."""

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
import subprocess
import sys
import stat
import time
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


HERE = Path(__file__).resolve().parent
TITLE = "联调两阶段验证"
OLD_ID = str(uuid4())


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
    assert (result.returncode == 0) == ok, (args, result.stderr.decode("utf-8", "replace"))
    return result.stdout


def old_database(w):
    w.STATE.mkdir(parents=True)
    with closing(sqlite3.connect(w.STATE / "sessions.sqlite3")) as db, db:
        db.execute("""CREATE TABLE sessions(session_id TEXT PRIMARY KEY, project TEXT NOT NULL,
                   read_only INTEGER NOT NULL, created_utc TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("INSERT INTO sessions VALUES (?, 'Straße', 1, '2020-01-02 03:04:05')", (OLD_ID,))
    def migrate(_):
        with w.database() as db:
            return tuple(db.execute("SELECT session_id, turns, updated_utc FROM sessions").fetchone())
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(migrate, range(4))) == [(OLD_ID, 1, "2020-01-02 03:04:05")] * 4
    with w.database() as db:
        plan = db.execute("""EXPLAIN QUERY PLAN SELECT * FROM sessions
                          WHERE project=? COLLATE CASEFOLD ORDER BY rowid DESC""", ("STRASSE",)).fetchall()
        assert any("idx_sessions_project" in row["detail"] for row in plan)
        assert [r["name"] for r in db.execute("PRAGMA index_info(idx_sessions_project)")] == ["project"]
    record, = w.list_sessions("STRASSE")
    assert record["session_id"] == OLD_ID and record["project"] == "Straße" and record["read_only"] is True
    assert record["workdir"] == str(w.PROJECTS / "Straße") and record["title"] == ""
    assert record["created_utc"] == record["updated_utc"] and record["turns"] == 1
    check_links(record, Path(record["workdir"]), OLD_ID)
    assert w.list_sessions() == [record]
    history, = w.list_projects()
    assert not history["exists"] and not history["locked"] and history["latest_session_id"] == OLD_ID
    passed("four-column migration under concurrent opens, CASEFOLD index, missing historical project")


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
    config.parent.mkdir(parents=True)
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
    previous = config.stat().st_mtime_ns
    powershell(script, "-CodexExe", cli, env=isolated)
    assert config.stat().st_mtime_ns == previous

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
    # Resolve dynamic collisions too (managed directory appeared after registration).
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
    passed("temporary installer profile and revision, pre-venv registry, concurrent updates, conflicts, UTF-8 and empty map")
    return manage


# Use a real child so EOF, blocked writes, interleaved requests and teardown exercise Windows pipes.
FAKE_CLI = r"""
import json, os, sqlite3, sys, time
from pathlib import Path

scenario, thread, directory = sys.argv[1:]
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

def reject(message):
    send(id=req["id"], error={"code": -32000, "message": message})

while True:
    req = receive()
    method = req["method"]
    p = req.get("params", {})
    if method == "initialize":
        assert req["id"] == 1 and p == {"clientInfo": {"name": "Codex Desktop", "version": "1.0.0"},
                                       "capabilities": {"experimentalApi": True}}
        send(id=1, result={})
        assert receive() == {"jsonrpc": "2.0", "method": "initialized"}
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
    elif method == "turn/start":
        if scenario != "stall-after-response":
            notify("turn/started", turn={"id": turn_id})
        if scenario == "stall":
            continue  # Wait for an interrupt before acknowledging turn/start.
        if scenario == "linger":
            for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                           "execCommandApproval", "applyPatchApproval"):
                reverse(method, {"result": {"decision": "decline"}})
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
        raise AssertionError(req)
"""


async def must_fail(coro, message):
    try:
        await coro
    except (ValueError, RuntimeError) as exc:
        assert message in str(exc), str(exc)
        return str(exc)
    raise AssertionError(f"expected failure containing {message}")


def fixture_git(project, *args):
    result = subprocess.run(["git", "-c", "core.hooksPath=NUL", "-C", str(project), *map(str, args)],
                            capture_output=True, timeout=30)
    assert not result.returncode, result.stderr.decode("utf-8", "replace")
    return result.stdout.decode("utf-8").strip()


def fixture_repo(directory):
    # Borrow the checkout's existing commit read-only. This uses no transport,
    # creates no commits, and keeps refs, index and worktree metadata private.
    directory.mkdir(exist_ok=True)
    fixture_git(directory, "init", "--quiet", "--template=")
    objects = fixture_git(HERE, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    (directory / ".git/objects/info/alternates").write_text(objects + "\n", encoding="utf-8", newline="\n")
    fixture_git(directory, "update-ref", "HEAD", fixture_git(HERE, "rev-parse", "--verify", "HEAD"))
    fixture_git(directory, "read-tree", "-u", "-m", "HEAD")


async def check_turns(w, temp, manage):
    repo = temp / "external-target"
    fixture_repo(repo)
    manage("-RegisterProject", "Alias", "-ProjectPath", repo)
    alternate = temp / "alternate"
    fixture_repo(alternate)
    # Directory junctions can be made without symlink privileges on Windows.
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
        calls = [call.args[1:] for call in spy.call_args_list if call.args[1:3] == ("worktree", "add")]
        assert calls == [("worktree", "add", str(tree), "codex/existing")]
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
    def fake(args, **kwargs):
        if args[0] != str(sys.executable):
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
    with patch.object(w, "resolve_codex_cli", return_value=Path(sys.executable)), \
            patch.object(subprocess, "Popen", side_effect=fake):
        await must_fail(w.start_task("新项目", "检查", True), "项目目录不存在")
        managed = await w.start_task("新项目", "创建项目")
        assert managed["project"] == str(w.PROJECTS / "新项目") and Path(managed["project"]).is_dir()
        assert managed["read_only"] is False and w.list_sessions("新项目")[0]["project"] == "新项目"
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
        passed(f"completed turn survived a forced app-server shutdown after {elapsed:.2f}s")
        assert first["project"] == first["workdir"] == str(tree) and first["turns"] == 1
        assert first["read_only"] and first["changed_files"] == ["a.txt", "b.txt"]
        assert first["usage"] == {"input_tokens": 8, "cached_input_tokens": 2, "cache_write_input_tokens": 0,
                                  "output_tokens": 3, "reasoning_output_tokens": 1}
        assert first["reply"] == "最终答复"
        assert [c.split("-")[0] for c in first["commands_run"]] == list(map(str, range(2, 22)))
        assert all(len(c) == 500 for c in first["commands_run"]) and messages[-1][1] == "本轮已完成"
        assert [step for step, msg in messages] == list(range(1, len(messages) + 1))
        assert {"会话已开始", "命令开始", "命令结束", "文件修改已上报"} <= {msg for _, msg in messages}
        project_id = "desktop-2"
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
        resumed = await w.continue_task(thread, "write", False, "high")
        assert requests("project/list") == [{"cursor": None}, {"cursor": "page2"}] and not requests("project/create")
        assert requests("thread/resume") == [{**common, "sandbox": "workspace-write", "developerInstructions": w.GUIDANCE,
                                              "excludeTurns": True, "threadId": thread}]
        assert requests("thread/metadata/update") == [{"threadId": thread, "projectId": project_id}]
        assert requests("turn/start") == [{**common, "threadId": thread, "effort": "high",
                                           "sandboxPolicy": {"type": "workspaceWrite", "networkAccess": False,
                                                             "writableRoots": [str(tree)]},
                                           "input": [{"type": "text", "text": "write"}]}]
        assert resumed["commands_run"] == ["echo ok"] and resumed["reply"] == "reply"
        assert resumed["session_id"] == thread and not resumed["read_only"] and resumed["turns"] == 2
        assert resumed["changed_files"] == ["from command.txt"] and resumed["workdir"] == str(tree)
        check_links(resumed, tree, thread)
        scenario = "failed"
        err = await must_fail(w.continue_task(thread, "check", True), thread)
        assert "a.txt" in err and "fixture failed" in err
        assert not requests("thread/metadata/update")
        assert w.list_sessions("Alias")[0] == {**saved, "updated_utc": w.list_sessions("Alias")[0]["updated_utc"],
                                              "read_only": False, "turns": 2}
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
        empty = w.list_sessions("Alias")[0]
        assert empty["turns"] == 0 and empty["title"] == "x" * 80 and empty["session_id"] == thread
        with patch.object(w, "TURN_TIMEOUT", 1.5):
            for scenario in ("stall", "stall-after-response"):
                err = await must_fail(w.continue_task(thread, "x" * 100_000), "已中止")
                assert thread in err and "changed_files=[]" in err and not w.is_locked(repo)
                assert requests("turn/interrupt") == [{"threadId": thread, "turnId": "fixture-turn"}]
            scenario = "blocked-input"
            await must_fail(w.continue_task(thread, "x" * 100_000), "已中止")
            assert calls[-1].poll() not in (None, 0) and not w.is_locked(repo)
            assert w.list_sessions("Alias")[0]["turns"] == 0
        scenario = "metadata-error"
        recovered = await w.continue_task(thread, "retry", model="resume-model")
        assert requests("thread/metadata/update") and requests("thread/resume")[0]["model"] == "resume-model"
        assert recovered["session_id"] == thread and recovered["turns"] == 1 and recovered["read_only"]
        # History uses activity time for project discovery and creation order for list_sessions.
        with w.database() as db:
            db.execute("UPDATE sessions SET updated_utc='2000-01-01' WHERE session_id=?", (thread,))
        info = next(p for p in w.list_projects() if p["project"] == "Alias")
        assert info["latest_session_id"] == thread_before_empty and w.list_sessions("Alias")[0]["session_id"] == thread
        count = len(calls)
        manage("-UnregisterProject", "Alias")
        for saved_id in (thread, thread_before_empty):
            await must_fail(w.continue_task(saved_id, "check"), "授权")
        manage("-RegisterProject", "ALIAS", "-ProjectPath", alternate)
        for saved_id in (thread, thread_before_empty):
            await must_fail(w.continue_task(saved_id, "check"), "授权")
        assert len(calls) == count
    passed("desktop handshake, project pagination/create/reuse and graceful fallback, titles and legacy thread binding")
    passed("interleaved server requests, turn items, progress, sandbox policies, git dirty baseline, failed and empty replies")
    passed("bounded stderr, broken stdin, JSON/stderr writer diagnostics, timeout cleanup, revoked/rebound external sessions")


async def call(client, name, args=None):
    result = await client.call_tool(name, args or {})
    assert not result.isError, result.content
    return result.structuredContent["result"] if name.startswith("list_") else json.loads(result.content[0].text)


async def check_transport(entry, env, w, live):
    transport = StdioServerParameters(command=entry["command"], args=entry["args"], env=env)
    async with stdio_client(transport) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == {"start_task", "continue_task", "list_sessions", "list_projects"}
        assert all("ctx" not in tool.inputSchema["properties"] for tool in tools)
        for args in ({"project": "../outside"}, {"model": "bad model"}, {"model": ""}, {"reasoning_effort": "max"},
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
        passed("stdio MCP schemas and argument rejection, global/project queries and cross-process lock probe")
        if not live:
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
        passed("real read-only round, same-session write and recall, receipt, title, turns and desktop links")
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
                proc.kill()
                proc.wait()


async def check_history(entry, env, temp, name):
    # Back up a read-only connection; run migrations only on the disposable copy.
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
    # Inherit the writable workspace ACL. Windows mkdtemp's owner-only ACL
    # can exclude the restricted token running the tests and their cleanup.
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
    with test_directory() as temp:
        env = {**inherited, "CODEX_WORKER_PROJECTS_DIR": str(temp / "projects"),
               "CODEX_WORKER_STATE_DIR": str(temp / "state"),
               "CODEX_WORKER_PROJECTS_FILE": str(temp / "config/projects.json")}
        # -I deliberately excludes the script directory from sys.path.
        sys.path.insert(0, str(HERE))
        with patch.dict(os.environ, env):
            import worker as w
            old_database(w)
            check_cli(w, temp)
            manage = check_installer(w, temp, env)
            await check_turns(w, temp, manage)
            await check_transport(entry, env, w, live)
        if history_project:
            await check_history(entry, inherited, temp, history_project)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="Also run two authenticated Codex turns")
    parser.add_argument("--project", help="Verify existing session links using a read-only database snapshot")
    options = parser.parse_args()
    try:
        asyncio.run(verify(options.live, options.project))
    except PermissionError:
        # Restricted Windows sandbox tokens disallow overlapped named pipes; fall back to anonymous pipes.
        asyncio.run(verify(options.live, options.project), loop_factory=asyncio.SelectorEventLoop)
