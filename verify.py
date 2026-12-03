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


# A real child process exercises Windows pipes, CLI flags and output files without a model or login.
FAKE_CLI = r"""
import json, os, sys, time
from pathlib import Path
scenario, thread, *args = sys.argv[1:]
def send(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)
def item(kind, body):
    send(kind, item=body)
if scenario == "stderr":
    sys.stderr.buffer.write(b"discard-this-prefix" + b"x" * 200000 + b"END-OF-STDERR")
    sys.exit(3)
send("thread.started", thread_id=thread)
if scenario == "stall":
    time.sleep(60)
if scenario == "writer":
    sys.stderr.buffer.write(b"already has an active writer\n" + b"x" * 6000)
    sys.exit(2)
if scenario == "json-writer":
    send("turn.failed", error={"message": "already has an active writer"})
    sys.exit(2)
sys.stdin.buffer.read()
cmd = {"type": "command_execution", "command": "first"}
item("item.started", cmd)
for i in range(22):
    item("item.completed", dict(cmd, command=str(i) + "-" * 600))
if scenario in ("events", "failed"):
    item("item.completed", {"type":"file_change", "changes":[{"path":"a.txt"},
         {"path":os.path.abspath("a.txt")}, {"path":"../outside"}, {}, {"path":"b.txt"}]})
if scenario == "failed":
    send("turn.failed", error={"message":"fixture failed"})
    sys.exit(1)
if scenario == "fallback":
    Path("from command.txt").write_text("ok", encoding="utf-8")
send("turn.completed", usage={"input_tokens":8, "cached_input_tokens":2, "output_tokens":3})
Path(args[args.index("-o") + 1]).write_text("" if scenario == "empty" else "reply", encoding="utf-8")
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
        calls.append(args)
        return launch([sys.executable, "-I", "-B", "-X", "utf8", "-u", "-c", FAKE_CLI,
                       scenario, thread, *args[1:]], **kwargs)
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
        thread = str(uuid4())
        first = await w.start_task("ALIAS", "\n  第一行    标题\n后文", True, reasoning_effort="low",
                                   model="example-model", worktree="existing", ctx=Progress())
        assert first["project"] == first["workdir"] == str(tree) and first["turns"] == 1
        assert first["read_only"] and first["changed_files"] == ["a.txt", "b.txt"]
        assert first["usage"] == {"input_tokens": 8, "cached_input_tokens": 2, "output_tokens": 3}
        assert [c.split("-")[0] for c in first["commands_run"]] == list(map(str, range(2, 22)))
        assert all(len(c) == 500 for c in first["commands_run"]) and messages[-1][1] == "本轮已完成"
        assert [step for step, msg in messages] == list(range(1, len(messages) + 1))
        assert calls[-1][calls[-1].index("-s") + 1] == "read-only" and 'model_reasoning_effort="low"' in calls[-1]
        assert calls[-1][calls[-1].index("-m") + 1] == "example-model"
        saved, = w.list_sessions("alias")
        assert saved["project"] == "Alias" and saved["title"] == "第一行 标题"
        check_links(saved, Path(saved["workdir"]), thread)
        with w.project_lock(tree):
            await must_fail(w.continue_task(thread, "check"), "已有任务")
        scenario = "fallback"
        (tree / "pre-existing.txt").write_text("dirty")
        resumed = await w.continue_task(thread, "write", False, "high")
        assert calls[-1].index("-s") < calls[-1].index("resume") and "workspace-write" in calls[-1]
        assert resumed["session_id"] == thread and not resumed["read_only"] and resumed["turns"] == 2
        assert resumed["changed_files"] == ["from command.txt"] and resumed["workdir"] == str(tree)
        check_links(resumed, tree, thread)
        scenario = "failed"
        err = await must_fail(w.continue_task(thread, "check", True), thread)
        assert "a.txt" in err and "fixture failed" in err
        assert w.list_sessions("Alias")[0] == {**saved, "updated_utc": w.list_sessions("Alias")[0]["updated_utc"],
                                              "read_only": False, "turns": 2}
        for scenario in ("json-writer", "writer"):
            err = await must_fail(w.continue_task(thread, "check"), "请关闭或切走")
            assert "start_task" in err and "workspace-write" in calls[-1]
        scenario = "stderr"
        err = await must_fail(w.continue_task(thread, "x" * 100_000), "END-OF-STDERR")
        assert "discard-this-prefix" not in err and err.count("x") < 4096
        scenario = "empty"
        thread_before_empty = thread
        thread = str(uuid4())
        await must_fail(w.start_task("Alias", "empty", True, "x" * 85), "没有返回正文")
        empty = w.list_sessions("Alias")[0]
        assert empty["turns"] == 0 and empty["title"] == "x" * 80 and empty["session_id"] == thread
        scenario = "stall"
        with patch.object(w, "TURN_TIMEOUT", 0.5):
            err = await must_fail(w.continue_task(thread, "x" * 100_000), "已中止")
            assert thread in err and "changed_files=[]" in err and not w.is_locked(repo)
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
    passed("JSON events, progress, CLI flags, git dirty baseline, same-session mode/turns, failed and empty replies")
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
