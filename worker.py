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
from tempfile import NamedTemporaryFile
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
Effort = Literal["low", "medium", "high", "xhigh"]

GUIDANCE = """你是 Gemini 主控委派的本机 Codex 子智能体。请遵守项目 AGENTS.md 和用户权限。
只在本轮指定的实际工作目录内工作，遵守本轮只读或可写权限。仅处理本地事务。
需要发布、推送 GitHub、发外部消息、提升权限或跨项目操作时，把需求返回给主控，
由用户本人另行授权。报告实际改动、验证和阻碍，方便主控验收并附上项目和对话链接。
以下是 Gemini 的任务：

"""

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
    if reasoning_effort is not None and reasoning_effort not in ("low", "medium", "high", "xhigh"):
        raise ValueError("reasoning_effort 须为 low、medium、high 或 xhigh。")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", model):
        raise ValueError("model 须为 1 到 64 位字母、数字、点、下划线或横线。")


def write_prompt(stream, instruction):
    try:
        with stream:
            stream.write((GUIDANCE + instruction).encode("utf-8"))
            stream.flush()
    except OSError:
        pass  # A CLI that exits early can still explain why on either output pipe.


def read_tail(stream, tail: bytearray):
    marker = b"already has an active writer"
    conflict = False
    while chunk := stream.read1(8192):
        conflict |= marker in (tail[-len(marker):] + chunk).lower()
        tail.extend(chunk)
        del tail[:-4096]
    return conflict


async def run_turn(name, base, source, project, instruction, read_only, session_id,
                   title, reasoning_effort, model, ctx):
    with project_lock(project), NamedTemporaryFile(dir=STATE, prefix="reply-", suffix=".txt",
                                                   delete_on_close=False) as reply_file:
        reply_file.close()  # Windows: let the CLI open the output by name.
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
        output = Path(reply_file.name)
        mode = "read-only" if read_only else "workspace-write"
        args = [str(cli), "--disable", "apps", "--disable", "respect_system_proxy", "-a", "never",
                "exec", "-s", mode, "-C", str(project), "-c", "sandbox_workspace_write.network_access=false"]
        if reasoning_effort:
            args += ["-c", f'model_reasoning_effort="{reasoning_effort}"']
        if model:
            args += ["-m", model]
        if session_id:
            args.append("resume")
        args += ["--skip-git-repo-check", "--json", "-o", str(output)]
        if session_id:
            args.append(session_id)
        args.append("-")

        changed = {}
        commands = deque(maxlen=20)
        usage = None
        completed = False
        error = ""
        writer_conflict = False
        tail = bytearray()

        loop = asyncio.get_running_loop()

        async def read_events(stream, pipes):
            nonlocal session_id, usage, completed, error, writer_conflict
            step = 0
            max_line = 16 * 1024 * 1024
            while raw := await loop.run_in_executor(pipes, stream.readline, max_line + 1):
                if len(raw) > max_line:
                    raise ValueError("Codex JSON 事件超过 16 MiB。")
                event = json.loads(raw)
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                item = event.get("item")
                item = item if isinstance(item, dict) else {}
                message = ""
                if kind == "thread.started":
                    returned_id = str(UUID(event.get("thread_id", "")))
                    if session_id and session_id != returned_id:
                        raise ValueError("Codex 返回了不同的会话编号。")
                    if not session_id:
                        session_id = returned_id
                        with database() as db:
                            db.execute("""INSERT INTO sessions(session_id, project, read_only, title,
                                          updated_utc, turns, workdir, registered_root)
                                          VALUES(?, ?, ?, ?, CURRENT_TIMESTAMP, 0, ?, ?)""",
                                       (returned_id, name, read_only, title, str(project),
                                        str(base) if source == "registered" else ""))
                    message = "会话已开始"
                elif kind in ("item.started", "item.completed") and item.get("type") == "command_execution":
                    command = item.get("command")
                    if kind == "item.completed" and isinstance(command, str):
                        commands.append(command[:500])
                    message = "命令开始" if kind == "item.started" else "命令结束"
                elif kind == "item.completed" and item.get("type") in ("file_change", "patch", "patch_apply"):
                    changes = item.get("changes")
                    for change in changes if isinstance(changes, list) else [item]:
                        path = change.get("path") if isinstance(change, dict) else None
                        if isinstance(path, str) and path and len(changed) < 100:
                            absolute = Path(os.path.normpath(project / path))
                            if absolute.is_relative_to(project) and absolute != project:
                                changed[absolute.relative_to(project).as_posix()] = None
                    message = "文件修改已上报"
                elif kind == "turn.completed":
                    completed = True
                    usage = event.get("usage") if isinstance(event.get("usage"), dict) else None
                    message = "本轮已完成"
                elif kind in ("error", "turn.failed"):
                    detail = event.get("error") or event.get("message", "")
                    error = str(detail.get("message", "") if isinstance(detail, dict) else detail)
                    writer_conflict |= "already has an active writer" in error.casefold()
                if message and ctx is not None:
                    step += 1
                    with suppress(Exception):
                        await ctx.report_progress(step, message=message)

        plain_path(project)
        if resolve_project(name, must_exist=True)[1:] != (base, source):
            raise ValueError("项目授权已撤销或改绑。")
        try:
            proc = subprocess.Popen(args, cwd=project, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError as exc:
            raise RuntimeError(f"Codex 启动失败，session_id={session_id or '尚未创建'}，changed_files=[]。{exc}") from exc
        failure = ""
        # Dedicated readers also work on Windows tokens that disallow named
        # overlapped pipes. Each turn can make progress independently of other turns.
        with proc, ThreadPoolExecutor(max_workers=3) as pipes:
            stdout_job = asyncio.create_task(read_events(proc.stdout, pipes))
            stderr_job = loop.run_in_executor(pipes, read_tail, proc.stderr, tail)
            stdin_job = loop.run_in_executor(pipes, write_prompt, proc.stdin, instruction)
            jobs = (stdout_job, stderr_job, stdin_job)
            try:
                async with asyncio.timeout(TURN_TIMEOUT):
                    done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_EXCEPTION)
                    for job in done:
                        job.result()
                    code = await loop.run_in_executor(pipes, proc.wait)
                if code or not completed or not session_id:
                    failure = f"Codex 未完成，退出码 {code}。"
                elif not output.is_file() or not (reply := output.read_text(encoding="utf-8").strip()):
                    failure = "Codex 没有返回正文。"
            except TimeoutError:
                failure = "任务超过 30 分钟，已中止。"
            except Exception as exc:
                failure = f"读取 Codex 结果失败：{exc}"
            finally:
                if proc.poll() is None:
                    proc.kill()
                stdout_job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                if not stderr_job.cancelled() and not stderr_job.exception():
                    writer_conflict |= stderr_job.result()

        if not changed and before is not None:
            after = await asyncio.to_thread(dirty_paths, project)
            if after is not None:
                changed.update(dict.fromkeys(sorted(after - before)[:100]))
        if failure:
            stderr = tail.decode("utf-8", "replace").strip()
            detail = error or stderr
            if writer_conflict or "already has an active writer" in stderr.casefold():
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
            "commands_run": list(commands), "usage": usage, **desktop_links(project, session_id),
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
