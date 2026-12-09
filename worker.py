"""Antigravity stdio MCP tools for local Codex projects on Windows."""

import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
import errno
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from mcp.server.fastmcp import Context, FastMCP


HERE = Path(__file__).resolve().parent
PROJECTS = Path(os.environ.get("CODEX_WORKER_PROJECTS_DIR") or HERE.parent / "projects").absolute()
STATE = Path(os.environ.get("CODEX_WORKER_STATE_DIR") or HERE / "state").absolute()
PROJECTS_FILE = Path(os.environ.get("CODEX_WORKER_PROJECTS_FILE")
                     or Path.home() / ".gemini/config/codex_worker_projects.json").absolute()
_CACHED_CLI: Path | None = None
TURN_TIMEOUT = 1800
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
Effort = Literal["minimal", "low", "medium", "high", "xhigh", "max", "ultra"]

GUIDANCE = """你是 Gemini 主控委派的本机 Codex 子智能体。请遵守项目 AGENTS.md 和用户权限。
只在本轮指定的实际工作目录内工作，遵守本轮只读或可写权限。仅处理本地事务。
需要发布、推送 GitHub、发外部消息、提升权限或跨项目操作时，把需求返回给主控，
由用户本人另行授权。报告实际改动、验证和阻碍，方便主控验收并附上项目和对话链接。"""

server = FastMCP("codex_worker", instructions=(
    "先用 list_projects 和 list_sessions 找到项目与原会话。用 start_task 派发项目名、"
    "方案、验收条件和允许的改动范围。复杂任务先 read_only=True 对齐方案，经用户授权后"
    "用 continue_task(read_only=False) 同会话实施。按难度选择 reasoning_effort。"
    "Git 项目的独立任务可用不同 worktree 并行。检查实际答复和验证结果。"
    "每次汇报会话时，把 desktop_project_url 和 desktop_chat_url 原样做成"
    "「在 Codex 打开项目」和「在 Codex 打开本次对话」两个 Markdown 链接发给用户。"
))


def validate_name(name: str):
    if (not re.fullmatch(r"[\w\-][\w .\-]{0,79}", name)
            or name.endswith((" ", ".")) or Path(name).is_reserved()):
        raise ValueError("项目名须为单个文件夹名，可用中文、字母、数字、空格、点、横线及下划线。")


def plain_path(path: Path) -> Path:
    if path.resolve() != path or path.is_symlink() or path.is_junction():
        raise ValueError(f"项目路径不能经过目录链接或越界：{path}")
    return path


def registrations() -> dict[str, tuple[str, Path]]:
    try:
        raw = PROJECTS_FILE.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    mapping = json.loads(raw)
    if not isinstance(mapping, dict):
        raise ValueError("外部项目白名单应为 JSON 对象。")
    result = {}
    for name, target in mapping.items():
        validate_name(name)
        if (not isinstance(target, str) or not Path(target).is_absolute()
                or name.casefold() in result):
            raise ValueError(f"无效或重名的外部项目注册：{name}")
        result[name.casefold()] = (name, Path(target))
    return result


def managed_dirs() -> dict[str, Path]:
    result = {}
    if plain_path(PROJECTS).is_dir():
        for path in PROJECTS.iterdir():
            try:
                validate_name(path.name)
            except ValueError:
                continue
            if path.is_dir() and not path.is_symlink() and not path.is_junction():
                key = path.name.casefold()
                if key in result:
                    raise ValueError(f"托管项目名大小写折叠后重名：{path.name}")
                result[key] = path
    return result


def resolve_project(name: str, must_exist: bool = False) -> tuple[str, Path, str]:
    validate_name(name)
    registered = registrations().get(name.casefold())
    managed = managed_dirs().get(name.casefold(), PROJECTS / name)
    if registered:
        if managed.exists() or managed.is_symlink() or managed.is_junction():
            raise ValueError(f"外部项目与托管项目重名：{name}")
        canonical, target = registered
        if not plain_path(target).is_dir():
            raise ValueError(f"已注册的项目目录不存在：{target}")
        return canonical, target, "registered"
    path = plain_path(managed)
    if (must_exist or path.exists()) and not path.is_dir():
        raise ValueError(f"项目目录不存在或不是文件夹：{path}")
    return path.name, path, "managed"


def desktop_links(project: Path, session_id: str) -> dict[str, str]:
    return {
        "desktop_project_url": "codex://new?path=" + quote(str(project), safe=""),
        "desktop_chat_url": f"codex://threads/{session_id}",
    }


@contextmanager
def database():
    STATE.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(STATE / "sessions.sqlite3", timeout=15)) as db, db:
        def compare(left, right):
            a, b = left.casefold(), right.casefold()
            return (a > b) - (a < b)

        db.create_collation("CASEFOLD", compare)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY, project TEXT NOT NULL,
            read_only INTEGER NOT NULL, created_utc TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        additions = {"title": "TEXT NOT NULL DEFAULT ''", "updated_utc": "TEXT NOT NULL DEFAULT ''",
                     "turns": "INTEGER NOT NULL DEFAULT 1", "workdir": "TEXT NOT NULL DEFAULT ''",
                     "registered_root": "TEXT NOT NULL DEFAULT ''"}
        for name, definition in additions.items():
            if name not in columns:
                db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")
        if "updated_utc" not in columns:
            db.execute("UPDATE sessions SET updated_utc = COALESCE(created_utc, '')")
        if "workdir" not in columns:
            # Four-column databases could only contain managed projects.
            db.execute("UPDATE sessions SET workdir = ? || project", (os.path.join(PROJECTS, ""),))
        db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project COLLATE CASEFOLD)")
        yield db


def path_key(path: Path) -> str:
    return hashlib.sha256(os.fsencode(str(path).casefold())).hexdigest()


class LockBusy(ValueError):
    pass


@contextmanager
def project_lock(project: Path, *, metadata: bool = False):
    STATE.mkdir(parents=True, exist_ok=True)
    key = ("git-" if metadata else "") + path_key(project)
    with (STATE / (key + ".lock")).open("a+b") as lock:
        lock.seek(0)
        try:
            # Git metadata is shared briefly during setup. Execution locks fail fast.
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK if metadata else msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise LockBusy("这个项目工作目录已有任务在执行，请等该任务返回。") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def is_locked(path: Path) -> bool:
    if not (STATE / (path_key(path) + ".lock")).exists():
        return False
    try:
        with project_lock(path):
            return False
    except LockBusy:
        return True


def resolve_codex_cli() -> Path:
    global _CACHED_CLI
    configured = Path(os.environ.get("CODEX_WORKER_CLI") or ".")
    if configured.is_absolute() and configured.is_file():
        _CACHED_CLI = configured
    if _CACHED_CLI and _CACHED_CLI.is_file():
        return _CACHED_CLI
    found = shutil.which("codex.exe")
    if found and Path(found).is_file():
        _CACHED_CLI = Path(found).resolve()
        return _CACHED_CLI
    query = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
             "$p = Get-AppxPackage -Name OpenAI.Codex | Sort-Object {[version]$_.Version} "
             "-Descending | Select-Object -First 1; if ($p) { $p.InstallLocation }")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", query],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=15,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        location = Path(result.stdout.strip())
        candidate = location / "app/resources/codex.exe"
        if not result.returncode and location.is_absolute() and candidate.is_file():
            _CACHED_CLI = candidate
            return candidate
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise ValueError("未找到原生 codex.exe，请检查 PATH、Codex 桌面版或 CODEX_WORKER_CLI。")


def git(directory: Path, *args: str, check=True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                             "-c", "core.hooksPath=NUL", "-C", str(directory), *args],
                            capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    if check and result.returncode:
        raise ValueError("Git 操作失败：" + result.stderr.decode("utf-8", "replace").strip())
    return result


def git_path(directory: Path, flag: str) -> Path:
    return Path(git(directory, "rev-parse", "--path-format=absolute", flag).stdout.decode("utf-8").rstrip("\r\n"))


def validate_worktree(name: str):
    if (not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", name) or name.startswith((".", "-"))
            or ".." in name or name.endswith((".", ".lock")) or Path(name).is_reserved()):
        raise ValueError("worktree 名须为合法的 1 到 40 位 Git 分支短名。")


def worktree_parent(base: Path) -> Path:
    return STATE / "worktrees" / path_key(base)[:16]


def prepare_worktree(base: Path, name: str, *, create: bool) -> Path:
    validate_worktree(name)
    path = plain_path(worktree_parent(base) / name)
    if not path.is_dir() and not create:
        raise ValueError("指定的工作树不存在。创建工作树需要可写的新任务。")
    if git_path(base, "--show-toplevel") != base:
        raise ValueError("worktree 的基础目录须为 Git 仓库根目录。")
    git(base, "rev-parse", "--verify", "HEAD")
    common = git_path(base, "--git-common-dir")
    branch = "codex/" + name
    with project_lock(common, metadata=True):
        plain_path(path)
        if not path.exists():
            if not create:
                raise ValueError("工作树已被移除。")
            path.parent.mkdir(parents=True, exist_ok=True)
            status = git(base, "show-ref", "--verify", "--quiet", "refs/heads/" + branch, check=False)
            if status.returncode not in (0, 1):
                raise ValueError("无法核对 Git 分支。")
            args = ["-b", branch, str(path), "HEAD"] if status.returncode else [str(path), branch]
            git(base, "worktree", "add", *args)
        registered = git(base, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0")
        members = {Path(item[9:].decode("utf-8")) for item in registered if item.startswith(b"worktree ")}
        if (path not in members or git_path(path, "--show-toplevel") != path
                or git_path(path, "--git-common-dir") != common
                or git(path, "symbolic-ref", "-q", "HEAD", check=False).stdout.rstrip()
                != ("refs/heads/" + branch).encode("ascii")):
            raise ValueError("工作树路径、所属仓库或当前分支与任务不匹配。")
    return path


def dirty_paths(directory: Path) -> set[str] | None:
    if not (directory / ".git").exists():
        return None
    try:
        root = git_path(directory, "--show-toplevel")
        if root != directory:
            return None
        data = git(directory, "status", "--porcelain=v1", "-z", "--no-renames",
                   "--untracked-files=all", "--", ".").stdout
        return {(root / item[3:].decode("utf-8")).relative_to(directory).as_posix()
                for item in data.split(b"\0") if item}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def validate_turn(instruction: str, reasoning_effort: Effort | None, model: str | None):
    if not instruction.strip() or len(instruction) > 100_000:
        raise ValueError("请输入 1 到 100000 字符的任务指令。")
    if reasoning_effort is not None and reasoning_effort not in EFFORTS:
        raise ValueError(f"reasoning_effort 须为 {'、'.join(EFFORTS)} 之一。")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", model):
        raise ValueError("model 须为 1 到 64 位字母、数字、点、下划线或横线。")


class RpcError(Exception):
    """The server rejected a JSON-RPC request."""


def write_message(stream, message):
    stream.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8") + b"\n")
    stream.flush()


def server_response(method):
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                  "execCommandApproval", "applyPatchApproval"):
        return {"result": {"decision": "decline"}}
    if method == "item/tool/requestUserInput":
        return {"result": {"answers": {}}}
    if method == "item/permissions/requestApproval":
        return {"result": {"permissions": {}}}
    if method == "mcpServer/elicitation/request":
        return {"result": {"action": "decline"}}
    return {"error": {"code": -32601, "message": "Unsupported server request in headless worker"}}


def read_tail(stream, tail: bytearray):
    marker = b"already has an active writer"
    conflict = False
    while chunk := stream.read1(8192):
        conflict |= marker in (tail[-len(marker):] + chunk).lower()
        tail.extend(chunk)
        del tail[:-4096]
    return conflict


class AppServerTurn:
    def __init__(self, proc, readers, writer, project, ctx):
        self.proc, self.readers, self.writer = proc, readers, writer
        self.project, self.ctx = project, ctx
        self.step = self.request_id = 0
        self.thread_id = self.turn_id = None
        self.ended = self.completed = self.writer_conflict = False
        self.error = self.last_message = self.final_message = ""
        self.usage = None
        self.changed = {}
        self.commands = deque(maxlen=20)
        self.streamed_commands = set()

    async def progress(self, message):
        if self.ctx is not None:
            self.step += 1
            with suppress(Exception):
                await self.ctx.report_progress(self.step, message=message)

    def record_error(self, message):
        if message:
            self.error = message
            self.writer_conflict |= "already has an active writer" in message.casefold()

    async def completed_item(self, item, *, fallback=False):
        kind = item.get("type")
        if kind == "commandExecution":
            command = item.get("command")
            if isinstance(command, list):
                command = " ".join(map(str, command))
            if isinstance(command, str) and command:
                key = item.get("id") or ("command", command)
                if fallback and key in self.streamed_commands:
                    return
                if not fallback:
                    self.streamed_commands.add(key)
                self.commands.append(command[:500])
            await self.progress("命令结束")
        elif kind == "fileChange":
            previous = len(self.changed)
            for change in item.get("changes", []):
                path = change.get("path") if isinstance(change, dict) else None
                if isinstance(path, str) and path and len(self.changed) < 100:
                    absolute = (self.project / path).resolve()
                    if absolute != self.project and absolute.is_relative_to(self.project):
                        self.changed[absolute.relative_to(self.project).as_posix()] = None
            if not fallback or len(self.changed) > previous:
                await self.progress("文件修改已上报")
        elif kind == "agentMessage":
            text = item.get("text", "").strip()
            if text:
                self.last_message = text
                if item.get("phase") == "final_answer":
                    self.final_message = text

    async def notification(self, method, params):
        if method == "error":
            self.record_error((params.get("error") or {}).get("message") or params.get("message", ""))
            return
        if self.thread_id is None or params.get("threadId", self.thread_id) != self.thread_id:
            return
        turn = params.get("turn") or {}
        event_turn = params.get("turnId") or turn.get("id")
        if self.turn_id and event_turn and event_turn != self.turn_id:
            return
        if method == "turn/started":
            self.turn_id = event_turn
        elif method == "item/started" and params.get("item", {}).get("type") == "commandExecution":
            await self.progress("命令开始")
        elif method == "item/completed":
            await self.completed_item(params.get("item", {}))
        elif method == "thread/tokenUsage/updated":
            last = (params.get("tokenUsage") or {}).get("last")
            if isinstance(last, dict):
                self.usage = {"input_tokens": last.get("inputTokens", 0),
                              "cached_input_tokens": last.get("cachedInputTokens", 0),
                              "cache_write_input_tokens": last.get("cacheWriteInputTokens", 0),
                              "output_tokens": last.get("outputTokens", 0),
                              "reasoning_output_tokens": last.get("reasoningOutputTokens", 0)}
        elif method == "turn/completed":
            for item in turn.get("items", []):
                await self.completed_item(item, fallback=True)
            status = turn.get("status")
            if status == "completed":
                self.ended = self.completed = True
                await self.progress("本轮已完成")
            elif status in ("failed", "interrupted"):
                self.ended = True
                self.record_error((turn.get("error") or {}).get("message") or f"Turn {status}")

    def send(self, message):
        # Serialize writes and close on one thread, even when a pipe write stalls.
        return self.writer.submit(write_message, self.proc.stdin, message)

    async def receive(self, request_id=None):
        loop = asyncio.get_running_loop()
        limit = 16 * 1024 * 1024
        while not self.ended:
            line = await loop.run_in_executor(self.readers, self.proc.stdout.readline, limit + 1)
            if not line:
                raise EOFError("app-server 已关闭 stdout。")
            if len(line) > limit:
                raise ValueError("Codex JSON 事件超过 16 MiB。")
            msg = json.loads(line)
            if "method" in msg:
                if "id" in msg:
                    await asyncio.wrap_future(self.send({"id": msg["id"], **server_response(msg["method"])}))
                else:
                    await self.notification(msg["method"], msg.get("params") or {})
            elif request_id is not None and msg.get("id") == request_id:
                if "error" in msg:
                    raise RpcError(msg["error"].get("message") or str(msg["error"]))
                return msg["result"]

    async def request(self, method, params):
        self.request_id += 1
        await asyncio.wrap_future(self.send({"id": self.request_id, "method": method, "params": params}))
        return await self.receive(self.request_id)

    async def desktop_project(self, name, base):
        cursor = None
        with suppress(RpcError):
            while True:
                page = await self.request("project/list", {"cursor": cursor})
                for project in page["data"]:
                    if any(os.path.normcase(os.path.abspath(root["path"])) == os.path.normcase(str(base))
                           for root in project["roots"]):
                        return project["id"]
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            result = await self.request("project/create", {"idempotencyKey": f"codex-worker:{path_key(base)}",
                                                          "name": name, "roots": [{"path": str(base)}]})
            return result["project"]["id"]
        return None


async def run_turn(name, base, source, project, instruction, read_only, session_id,
                   title, reasoning_effort, model, ctx):
    with project_lock(project):
        if session_id:
            # Read the last successful mode under the same lock as its update.
            with database() as db:
                saved = db.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if saved is None:
                raise ValueError("会话记录已移除。")
            if read_only is None:
                read_only = bool(saved["read_only"])
        if resolve_project(name)[1:] != (base, source):
            raise ValueError("项目授权已撤销或改绑。")
        if project != base:
            await asyncio.to_thread(prepare_worktree, base, project.name, create=not read_only and not session_id)
        cli = await asyncio.to_thread(resolve_codex_cli)
        if read_only or session_id or source == "registered":
            if not project.is_dir():
                raise ValueError("项目目录不存在。")
        else:
            project.mkdir(parents=True, exist_ok=True)
        before = None if read_only else await asyncio.to_thread(dirty_paths, project)
        tail = bytearray()
        plain_path(project)
        if resolve_project(name, must_exist=True)[1:] != (base, source):
            raise ValueError("项目授权已撤销或改绑。")
        args = [str(cli), "--disable", "apps", "--disable", "respect_system_proxy",
                "-c", "sandbox_workspace_write.network_access=false", "app-server", "--stdio"]
        try:
            proc = subprocess.Popen(args, cwd=project, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as exc:
            raise RuntimeError(f"Codex 启动失败，session_id={session_id or '尚未创建'}，changed_files=[]。{exc}") from exc
        failure = ""
        # Anonymous pipes also work on Windows tokens that disallow overlapped named pipes.
        with proc, ThreadPoolExecutor(max_workers=2) as readers, ThreadPoolExecutor(max_workers=1) as writer:
            rpc = AppServerTurn(proc, readers, writer, project, ctx)
            stderr_job = readers.submit(read_tail, proc.stderr, tail)
            try:
                async with asyncio.timeout(TURN_TIMEOUT):
                    await rpc.request("initialize", {"clientInfo": {"name": "Codex Desktop", "version": "1.0.0"},
                                                     "capabilities": {"experimentalApi": True}})
                    await asyncio.wrap_future(rpc.send({"method": "initialized"}))
                    project_id = await rpc.desktop_project(name, base)
                    options = {"cwd": str(project), "sandbox": "read-only" if read_only else "workspace-write",
                               "approvalPolicy": "never", "developerInstructions": GUIDANCE}
                    if model:
                        options["model"] = model
                    if session_id is None:
                        result = await rpc.request("thread/start", {**options, "ephemeral": False,
                                                                   "projectId": project_id})
                        session_id = str(UUID(result["thread"]["id"]))
                        with database() as db:
                            db.execute("""INSERT INTO sessions(session_id, project, read_only, title,
                                          updated_utc, turns, workdir, registered_root)
                                          VALUES(?, ?, ?, ?, CURRENT_TIMESTAMP, 0, ?, ?)""",
                                       (session_id, name, read_only, title, str(project),
                                        str(base) if source == "registered" else ""))
                        await rpc.progress("会话已开始")
                        with suppress(RpcError):
                            await rpc.request("thread/name/set", {"threadId": session_id, "name": title})
                    else:
                        result = await rpc.request("thread/resume", {**options, "threadId": session_id,
                                                                    "excludeTurns": True})
                        thread = result["thread"]
                        if thread["id"] != session_id:
                            raise ValueError("Codex 返回了不同的会话编号。")
                        await rpc.progress("会话已开始")
                        if project_id and thread.get("projectId") != project_id:
                            with suppress(RpcError):
                                await rpc.request("thread/metadata/update", {"threadId": session_id,
                                                                            "projectId": project_id})

                    if read_only:
                        policy = {"type": "readOnly", "networkAccess": False}
                    else:
                        policy = {"type": "workspaceWrite", "writableRoots": [str(project)], "networkAccess": False}
                    params = {"threadId": session_id, "cwd": str(project), "approvalPolicy": "never",
                              "sandboxPolicy": policy, "input": [{"type": "text", "text": instruction}]}
                    if reasoning_effort:
                        params["effort"] = reasoning_effort
                    if model:
                        params["model"] = model
                    rpc.thread_id = session_id
                    result = await rpc.request("turn/start", params)
                    if not rpc.ended:
                        rpc.turn_id = (result.get("turn") or {}).get("id") or rpc.turn_id
                        await rpc.receive()
            except TimeoutError:
                failure = "任务超过 30 分钟，已中止。"
                if session_id and rpc.turn_id:
                    rpc.send({"id": rpc.request_id + 1, "method": "turn/interrupt",
                              "params": {"threadId": session_id, "turnId": rpc.turn_id}})
            except RpcError as exc:
                rpc.record_error(str(exc))
            except Exception as exc:
                failure = f"读取 Codex 结果失败：{exc}"
            finally:
                writer.submit(proc.stdin.close)
                try:
                    await asyncio.to_thread(proc.wait, timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        await asyncio.to_thread(proc.wait)
                rpc.writer_conflict |= await asyncio.wrap_future(stderr_job)

        changed = rpc.changed
        reply = rpc.final_message or rpc.last_message
        if rpc.completed:
            failure = "" if reply else "Codex 没有返回正文。"
        else:
            failure += f"Codex 未完成，退出码 {proc.returncode}。"

        if not changed and before is not None:
            after = await asyncio.to_thread(dirty_paths, project)
            if after is not None:
                changed.update(dict.fromkeys(sorted(after - before)[:100]))
        if failure:
            stderr = tail.decode("utf-8", "replace").strip()
            detail = " ".join(filter(None, (rpc.error, stderr)))
            if rpc.writer_conflict:
                detail = ("该会话正被 Codex 桌面版打开并占用写入锁。请关闭或切走该对话后重试，"
                          "或用 start_task 新建会话。 " + detail)
            raise RuntimeError(f"{failure} session_id={session_id or '尚未创建'}，"
                               f"changed_files={list(changed)}。{detail}")
        try:
            with database() as db:
                updated = db.execute("""UPDATE sessions SET turns=turns+1, read_only=?,
                                        updated_utc=CURRENT_TIMESTAMP WHERE session_id=? RETURNING turns""",
                                     (read_only, session_id)).fetchone()
                if updated is None:
                    raise ValueError("会话记录已移除。")
        except (sqlite3.Error, ValueError) as exc:
            raise RuntimeError(f"保存轮次失败，session_id={session_id}，changed_files={list(changed)}。{exc}") from exc
        return {
            "session_id": session_id, "project": str(project), "workdir": str(project),
            "read_only": read_only, "turns": updated["turns"], "reply": reply, "changed_files": list(changed),
            "commands_run": list(rpc.commands), "usage": rpc.usage, **desktop_links(project, session_id),
        }


@server.tool()
async def start_task(project: str, instruction: str, read_only: bool = False, title: str | None = None,
                     reasoning_effort: Effort | None = None, model: str | None = None,
                     worktree: str | None = None, ctx: Context | None = None) -> dict:
    """按短名委派新会话。可指定标题、模型、推理强度和独立 Git 工作树。只读任务要求目录已存在。"""
    validate_turn(instruction, reasoning_effort, model)
    name, base, source = resolve_project(project, must_exist=read_only or worktree is not None)
    directory = base
    if worktree is not None:
        validate_worktree(worktree)
        directory = plain_path(worktree_parent(base) / worktree)
    if title is None:
        first = next(line for line in instruction.splitlines() if line.strip())
        title = " ".join(first.split())
    return await run_turn(name, base, source, directory, instruction, read_only, None,
                          title.strip()[:80], reasoning_effort, model, ctx)


@server.tool()
async def continue_task(session_id: str, instruction: str, read_only: bool | None = None,
                        reasoning_effort: Effort | None = None, model: str | None = None,
                        ctx: Context | None = None) -> dict:
    """按编号续接原目录。默认沿用上次成功的权限，显式 read_only 可切换本轮权限。"""
    validate_turn(instruction, reasoning_effort, model)
    with database() as db:
        row = db.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None:
        raise ValueError("未知会话编号，请调用 list_sessions 查找本工具的会话。")
    name, base, source = resolve_project(row["project"])
    registered = row["registered_root"]
    if (source == "registered") != bool(registered) or (registered and Path(registered) != base):
        raise ValueError("项目授权已撤销或改绑，无法续接原会话。")
    directory = plain_path(Path(row["workdir"]) if row["workdir"] else base)
    if directory != base:
        if directory.parent != worktree_parent(base):
            raise ValueError("会话工作目录与当前项目授权不符。")
        validate_worktree(directory.name)
    return await run_turn(name, base, source, directory, instruction, read_only, session_id,
                          row["title"], reasoning_effort, model, ctx)


@server.tool()
def list_sessions(project: str | None = None, limit: int = 20) -> list[dict]:
    """按创建顺序倒序列出全局或单个项目的会话。limit 为 1 到 50。"""
    if not 1 <= limit <= 50:
        raise ValueError("limit 须在 1 到 50 之间。")
    sql = "SELECT * FROM sessions"
    params = []
    if project:
        name, _, _ = resolve_project(project)
        sql += " WHERE project = ? COLLATE CASEFOLD"
        params.append(name)
    with database() as db:
        records = []
        for row in db.execute(sql + " ORDER BY rowid DESC LIMIT ?", [*params, limit]):
            record = dict(row)
            registered = record.pop("registered_root")
            directory = Path(record["workdir"] or registered or PROJECTS / record["project"])
            records.append({**record, "read_only": bool(record["read_only"]), "workdir": str(directory),
                            **desktop_links(directory, row["session_id"])})
        return records


@server.tool()
def list_projects() -> list[dict]:
    """汇总托管、注册与历史项目。最近会话按最后活跃时间选取，locked 包括此项目的工作树。"""
    projects = {key: (path.name, path, "managed") for key, path in managed_dirs().items()}
    for key, (name, path) in registrations().items():
        if key in projects:
            raise ValueError(f"外部项目与托管项目重名：{name}")
        projects[key] = (name, path, "registered")
    with database() as db:
        rows = db.execute("""SELECT * FROM (SELECT *, ROW_NUMBER() OVER (
            PARTITION BY project COLLATE CASEFOLD ORDER BY updated_utc DESC, rowid DESC) AS rank
            FROM sessions) WHERE rank = 1""")
        latest = {}
        for row in rows:
            key = row["project"].casefold()
            latest[key] = row
            root = row["registered_root"]
            projects.setdefault(key, (row["project"], Path(root) if root else PROJECTS / row["project"],
                                      "registered" if root else "managed"))
    records = []
    for key, (name, path, source) in sorted(projects.items()):
        last = latest.get(key)
        parent = worktree_parent(path)
        locked = is_locked(path) or (parent.is_dir() and any(is_locked(p) for p in parent.iterdir()))
        records.append({"project": name, "path": str(path), "source": source, "exists": path.is_dir(),
                        "locked": locked, "latest_session_id": last["session_id"] if last else None,
                        "latest_title": last["title"] if last else None,
                        "latest_updated_utc": last["updated_utc"] if last else None})
    return records


if __name__ == "__main__":
    server.run(transport="stdio")
