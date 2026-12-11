"""Antigravity stdio MCP tools for local Codex projects on Windows."""

import asyncio
import atexit
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from datetime import UTC, date, datetime
import errno
import hashlib
import json
import math
import msvcrt
import os
from pathlib import Path
from queue import Queue
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from mcp.server.fastmcp import Context, FastMCP


HERE = Path(__file__).resolve().parent
PROJECTS = Path(os.environ.get("CODEX_WORKER_PROJECTS_DIR") or HERE.parent / "projects").absolute()
STATE = Path(os.environ.get("CODEX_WORKER_STATE_DIR") or HERE / "state").absolute()
PROJECTS_FILE = Path(os.environ.get("CODEX_WORKER_PROJECTS_FILE")
                     or Path.home() / ".gemini/config/codex_worker_projects.json").absolute()
_CACHED_CLI: Path | None = None
_ROLLOUT_CTX_CACHE = {}
_ROLLOUT_CTX_LOCK = threading.Lock()
_ROLLOUT_TAIL_BYTES = 256 * 1024
TURN_TIMEOUT = 1800
RPC_TIMEOUT = 15
MODEL_LIST_TIMEOUT = 30
MESSAGE_LIMIT = 16 * 1024 * 1024
PATCH_LIMIT = 65536
INIT_PARAMS = {"clientInfo": {"name": "Codex Desktop", "version": "1.0.0"},
               "capabilities": {"experimentalApi": True}}
LIMIT_PARAMS = {"excludeResetCreditDetails": True}
QUOTA_URI = "ui://codex-worker/quota.html"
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
    "用 open_codex_quota 打开实时额度面板，get_quota 查询额度，list_models 查询可用模型。"
    "用 review_changes 在只读会话中进行原生代码审查，可指定审查模型。"
    "Git 项目可用 worktree 并行，用 list_worktrees、diff_worktree 检查后按授权 cleanup_worktree。"
    "检查实际答复和验证结果，有 quota 时一并汇报 quota.summary_line。"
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


def desktop_project_url(project: Path) -> str:
    return "codex://new?path=" + quote(str(project), safe="")


def desktop_links(project: Path | None, session_id: str) -> dict[str, str]:
    return {
        "desktop_project_url": desktop_project_url(project) if project else "",
        "desktop_chat_url": f"codex://threads/{session_id}",
    }


def compare_project_names(left, right):
    a, b = left.casefold(), right.casefold()
    return (a > b) - (a < b)


@contextmanager
def database():
    plain_path(STATE).mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(STATE / "sessions.sqlite3", timeout=15)) as db, db:
        db.create_collation("CASEFOLD", compare_project_names)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY, project TEXT NOT NULL,
            read_only INTEGER NOT NULL, created_utc TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        additions = {"title": "TEXT NOT NULL DEFAULT ''", "updated_utc": "TEXT NOT NULL DEFAULT ''",
                     "turns": "INTEGER NOT NULL DEFAULT 1", "workdir": "TEXT NOT NULL DEFAULT ''",
                     "registered_root": "TEXT NOT NULL DEFAULT ''",
                     "worktree_removed": "INTEGER NOT NULL DEFAULT 0",
                     "preferred_model": "TEXT NOT NULL DEFAULT ''", "preferred_effort": "TEXT NOT NULL DEFAULT ''",
                     "forked_from": "TEXT NOT NULL DEFAULT ''"}
        for name, definition in additions.items():
            if name not in columns:
                db.execute(f"ALTER TABLE sessions ADD COLUMN {name} {definition}")
        if "updated_utc" not in columns:
            db.execute("UPDATE sessions SET updated_utc = COALESCE(created_utc, '')")
        if "workdir" not in columns:
            # Four-column databases could only contain managed projects.
            db.execute("UPDATE sessions SET workdir = ? || project", (os.path.join(PROJECTS, ""),))
        db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project COLLATE CASEFOLD)")
        db.execute("""CREATE TABLE IF NOT EXISTS session_prefs (
            session_id TEXT PRIMARY KEY, model TEXT NOT NULL DEFAULT '', reasoning_effort TEXT NOT NULL DEFAULT '',
            updated_utc TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        yield db


@contextmanager
def session_reader():
    path = plain_path(STATE / "sessions.sqlite3")
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.create_collation("CASEFOLD", compare_project_names)
        db.row_factory = sqlite3.Row
        yield db if db.execute("SELECT 1 FROM sqlite_master WHERE name='sessions'").fetchone() else None


def session_preferences(db, session_ids):
    if not db or not session_ids or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_prefs'").fetchone():
        return {}
    placeholders = ",".join("?" for _ in session_ids)
    rows = db.execute(f"SELECT * FROM session_prefs WHERE session_id IN ({placeholders})", tuple(session_ids))
    return {row["session_id"]: dict(row) for row in rows}


def preferred_settings(record, prefs):
    return (prefs.get("model") or record.get("preferred_model") or "",
            prefs.get("reasoning_effort") or record.get("preferred_effort") or "")


def local_session(db, uid):
    row = db.execute("SELECT * FROM sessions WHERE session_id=?", (uid,)).fetchone() if db else None
    prefs = session_preferences(db, [uid]).get(uid, {})
    record = dict(row) if row else {}
    model, effort = preferred_settings(record, prefs)
    # A Desktop-only thread can have preferences without a worker project or permissions.
    return {**record, "preferred_model": model, "preferred_effort": effort}


def saved_session(session_id):
    with session_reader() as db:
        record = local_session(db, session_id)
    if "project" not in record:
        return None
    # Resume must be able to read a pre-migration database before quota preflight.
    return {"registered_root": "", "workdir": "", "title": "", "worktree_removed": 0, "forked_from": "", **record}


def desktop_db_path() -> Path | None:
    configured = os.environ.get("CODEX_WORKER_DESKTOP_DB")
    if configured == "none":
        return None
    path = Path(configured) if configured is not None else Path.home() / ".codex/state_5.sqlite"
    return path.absolute() if path.is_file() else None


@contextmanager
def desktop_reader():
    db = None
    with suppress(sqlite3.Error, OSError):
        path = desktop_db_path()
        if path:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
            db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        if db is not None:
            db.close()


def desktop_rows(db, query, params=()):
    if db is not None:
        # Desktop schema versions and table availability are independent of the worker.
        with suppress(sqlite3.Error):
            return [dict(row) for row in db.execute(query, params)]
    return []


def desktop_threads(db, session_ids=None, *, index_only=False):
    columns = {row["name"] for row in desktop_rows(db, "PRAGMA table_info(threads)")}
    if "id" not in columns:
        return []
    fields = [key for key in ("id", "project_id", "name", "title", "cwd", "rollout_path", "model", "reasoning_effort", "tokens_used",
                              "updated_at_ms", "updated_at", "forked_from_id") if key in columns]
    if index_only:
        fields = [key for key in fields if key in ("id", "project_id", "cwd", "updated_at_ms", "updated_at")]
    query = "SELECT " + ", ".join(fields) + " FROM threads"
    if session_ids is not None:
        if not session_ids:
            return []
        placeholders = ",".join("?" for _ in session_ids)
        return desktop_rows(db, query + f" WHERE id IN ({placeholders})", tuple(session_ids))
    archived = "COALESCE(archived, 0)" if "archived" in columns else "0"
    pinned = "COALESCE(is_pinned, 0)" if "is_pinned" in columns else "0"
    source = "source" if "source" in columns else "NULL"
    if {"updated_at_ms", "updated_at"} <= columns:
        updated = "COALESCE(NULLIF(updated_at_ms, 0), updated_at * 1000)"
    else:
        updated = next((key for key in ("updated_at_ms", "updated_at") if key in columns), "id")
    query += f" WHERE {archived}=0 AND ({source}='vscode' OR {pinned}!=0)"
    return desktop_rows(db, query if index_only else query + f" ORDER BY {updated} DESC, id LIMIT 500")


def desktop_thread(uid):
    with desktop_reader() as db:
        return next(iter(desktop_threads(db, [uid])), {})


def desktop_title(thread):
    title = (thread.get("name") or "").strip() or (thread.get("title") or "").strip()[:120]
    return " ".join(title.split())


def last_context_usage(tail):
    partial = (None, None)
    for line in reversed(tail.splitlines()):
        if b'"token_count"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "event_msg":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        window = info.get("model_context_window")
        window = window if type(window) is int else None
        usage = info.get("last_token_usage")
        usage = usage if isinstance(usage, dict) else {}
        used = usage.get("total_tokens")
        if type(used) is not int:
            inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
            used = inputs + outputs if type(inputs) is int and type(outputs) is int else None
        if used is not None and window is not None and window > 0:
            return used, window
        if partial == (None, None):
            partial = used, window
    return partial


def rollout_usage(rollout_path):
    if not rollout_path:
        return None, None
    path = Path(rollout_path)
    key = os.path.normcase(str(path))
    with suppress(OSError, ValueError):
        st = path.stat()
        if stat.S_ISREG(st.st_mode):
            stamp = st.st_mtime_ns, st.st_size
            with _ROLLOUT_CTX_LOCK:
                cached = _ROLLOUT_CTX_CACHE.get(key)
                if cached and cached[0] == stamp:
                    return cached[1]
            with path.open("rb", buffering=0) as stream:
                stream.seek(max(0, st.st_size - _ROLLOUT_TAIL_BYTES))
                usage = last_context_usage(stream.read(_ROLLOUT_TAIL_BYTES))
            with _ROLLOUT_CTX_LOCK:
                if key not in _ROLLOUT_CTX_CACHE and len(_ROLLOUT_CTX_CACHE) >= 1024:
                    del _ROLLOUT_CTX_CACHE[next(iter(_ROLLOUT_CTX_CACHE))]
                _ROLLOUT_CTX_CACHE[key] = stamp, usage
            return usage
    return None, None


def context_metrics(rollout_path):
    used, window = rollout_usage(rollout_path)
    percent = None
    if used is not None and window is not None and window > 0:
        percent = round(min(window, max(0, used)) / window * 100, 1)
    return {"context_used_tokens": used, "context_window_tokens": window, "context_used_percent": percent}


def desktop_path(value):
    if not value:
        return None
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    return Path(value.removeprefix("\\\\?\\"))


def path_key(path: Path) -> str:
    return hashlib.sha256(os.fsencode(str(path).casefold())).hexdigest()


class LockBusy(ValueError):
    pass


@contextmanager
def byte_lock(lock, metadata=False):
    lock.seek(0)
    try:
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


@contextmanager
def project_lock(project: Path, *, metadata: bool = False):
    plain_path(STATE).mkdir(parents=True, exist_ok=True)
    key = ("git-" if metadata else "") + path_key(project)
    with (STATE / (key + ".lock")).open("a+b") as lock, byte_lock(lock, metadata):
        yield


def is_locked(path: Path) -> bool:
    try:
        with (STATE / (path_key(path) + ".lock")).open("r+b") as lock, byte_lock(lock):
            return False
    except FileNotFoundError:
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


def git_command(directory: Path, *args: str):
    return ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=NUL", "-C", str(directory), *args]


def git(directory: Path, *args: str, check=True) -> subprocess.CompletedProcess:
    result = subprocess.run(git_command(directory, *args),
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


def repo_common(base):
    if git_path(base, "--show-toplevel") != base:
        raise ValueError("worktree 的基础目录须为 Git 仓库根目录。")
    return git_path(base, "--git-common-dir")


def worktree_members(base):
    records = git(base, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0")
    return {Path(item[9:].decode("utf-8")) for item in records if item.startswith(b"worktree ")}


def owned_worktree(base, name, common, members=None):
    """Check membership while the caller holds the common metadata lock."""
    validate_worktree(name)
    path = plain_path(worktree_parent(base) / name)
    if not path.is_dir():
        raise ValueError("指定的工作树不存在。创建工作树需要可写的新任务。")
    if members is None:
        members = worktree_members(base)
    if (path not in members or git_path(path, "--show-toplevel") != path
            or git_path(path, "--git-common-dir") != common
            or git(path, "symbolic-ref", "-q", "HEAD", check=False).stdout.rstrip()
            != ("refs/heads/codex/" + name).encode("ascii")):
        raise ValueError("工作树路径、所属仓库或当前分支与任务不匹配。")
    return path


def prepare_worktree(base: Path, name: str, *, create: bool) -> Path:
    validate_worktree(name)
    path = plain_path(worktree_parent(base) / name)
    if not path.is_dir() and not create:
        raise ValueError("指定的工作树不存在。创建工作树需要可写的新任务。")
    common = repo_common(base)
    git(base, "rev-parse", "--verify", "HEAD")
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
        return owned_worktree(base, name, common)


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


def git_head(directory):
    return git(directory, "rev-parse", "--verify", "HEAD").stdout.decode("ascii").strip()


def divergence(path, base_head, head):
    behind, ahead = git(path, "rev-list", "--left-right", "--count", f"{base_head}...{head}").stdout.split()
    return int(behind), int(ahead)


@server.tool()
def list_worktrees(project: str) -> list[dict]:
    """列出该项目下归属校验通过的工作树及其相对基础项目 HEAD 的状态。"""
    _, base, _ = resolve_project(project, must_exist=True)
    common = repo_common(base)
    parent = worktree_parent(base)
    records = []
    with project_lock(common, metadata=True):
        members = worktree_members(base)
        base_head = git_head(base)
        for member in sorted(members):
            if member.parent != parent:
                continue
            try:
                path = owned_worktree(base, member.name, common, members)
            except ValueError:
                continue
            head = git_head(path)
            behind, ahead = divergence(path, base_head, head)
            changes = dirty_paths(path)
            records.append({"worktree": path.name, "path": str(path), "branch": "codex/" + path.name,
                            "head": head, "dirty": None if changes is None else bool(changes),
                            "locked": is_locked(path), "ahead": ahead, "behind": behind})
    return records


def read_patch(directory, commands):
    # Only pipe stdout. A noisy Git warning must never block patch generation.
    data = bytearray()
    truncated = False
    for args in commands:
        with subprocess.Popen(git_command(directory, *args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            try:
                while chunk := proc.stdout.read1(min(8192, PATCH_LIMIT + 1 - len(data))):
                    data.extend(chunk)
                    if len(data) > PATCH_LIMIT:
                        truncated = True
                        break
                if not truncated:
                    code = proc.wait(timeout=60)
                    if code != 0 and not (code == 1 and "--no-index" in args):
                        raise ValueError(f"Git 无法生成工作树补丁，退出码 {code}。")
            finally:
                if proc.poll() is None:
                    proc.kill()
        if truncated:
            break
    # Invalid bytes in file contents may expand when replaced with U+FFFD.
    encoded = data.decode("utf-8", "replace").encode("utf-8")
    return encoded[:PATCH_LIMIT].decode("utf-8", "ignore"), truncated or len(encoded) > PATCH_LIMIT


@server.tool()
def diff_worktree(project: str, worktree: str, stat_only: bool = False) -> dict[str, Any]:
    """汇总自分叉点起已提交、已暂存、未暂存、未跟踪文件，并按层返回最多 64 KiB 的补丁。"""
    _, base, _ = resolve_project(project, must_exist=True)
    common = repo_common(base)
    with project_lock(common, metadata=True):
        path = owned_worktree(base, worktree, common)
        head = git_head(path)
        fork = git(path, "merge-base", git_head(base), head).stdout.decode("ascii").strip()
        flags = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color"]
        files = set()
        counts = {}
        commands = []
        for layer, revisions in (("committed", [fork, head]), ("staged", ["--cached", head]), ("unstaged", [])):
            names = git(path, *flags, "--name-only", "-z", *revisions, "--").stdout
            paths = [p.decode("utf-8") for p in names.split(b"\0") if p]
            files.update(paths)
            counts[layer] = len(paths)
            if paths:
                commands.append([*flags, *revisions, "--"])
        others = git(path, "ls-files", "--others", "--exclude-standard", "-z").stdout
        untracked = [p.decode("utf-8") for p in others.split(b"\0") if p]
        files.update(untracked)
        counts["untracked"] = len(untracked)
        if not stat_only:
            # A nested repository is one untracked directory, not a tree to traverse.
            commands.extend([*flags, "--no-index", "--", "/dev/null", p] for p in untracked
                            if not (path / p).is_dir())
        patch, truncated = ("", False) if stat_only else read_patch(path, commands)
    return {"worktree": worktree, "path": str(path), "head": head, "changed_files": sorted(files),
            "stat": counts, "patch": patch, "truncated": truncated}


@server.tool()
def cleanup_worktree(project: str, worktree: str, force: bool = False,
                     delete_branch: bool = False) -> dict[str, Any]:
    """移除受管工作树并停用其旧会话。默认保留分支，拒绝未保存改动和领先提交。"""
    _, base, _ = resolve_project(project, must_exist=True)
    validate_worktree(worktree)
    path = plain_path(worktree_parent(base) / worktree)
    common = repo_common(base)
    branch = "codex/" + worktree
    deleted, branch_error = False, None
    with project_lock(path), project_lock(common, metadata=True):
        owned_worktree(base, worktree, common)
        if not force:
            changes = dirty_paths(path)
            if changes is None or changes:
                raise ValueError("工作树有未提交改动或状态未知，无法安全清理。")
            if divergence(path, git_head(base), git_head(path))[1] > 0:
                raise ValueError("工作树有领先于基础项目的提交，无法安全清理。")
        with database() as db:
            git(base, "worktree", "remove", *(["--force"] if force else []), "--", str(path))
            marked = db.execute("UPDATE sessions SET worktree_removed=1 WHERE workdir=? COLLATE CASEFOLD",
                                (str(path),)).rowcount
        if delete_branch:
            try:
                git(base, "branch", "-D" if force else "-d", "--", branch)
                deleted = True
            except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                branch_error = str(exc)
    with suppress(OSError):
        (STATE / (path_key(path) + ".lock")).unlink(missing_ok=True)
    return {"worktree": worktree, "path": str(path), "removed": True, "sessions_marked": marked,
            "branch": branch, "branch_deleted": deleted, "branch_error": branch_error}


def validate_turn(instruction: str, reasoning_effort: Effort | None, model: str | None):
    if not instruction.strip() or len(instruction) > 100_000:
        raise ValueError("请输入 1 到 100000 字符的任务指令。")
    validate_settings(reasoning_effort, model)


def validate_settings(reasoning_effort, model):
    if reasoning_effort is not None and reasoning_effort not in EFFORTS:
        raise ValueError(f"reasoning_effort 须为 {'、'.join(EFFORTS)} 之一。")
    if model is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", model):
        raise ValueError("model 须为 1 到 64 位字母、数字、点、下划线或横线。")


def store_session_settings(db, uid, model, effort):
    current = local_session(db, uid)
    if "project" not in current and not desktop_thread(uid):
        raise ValueError("未知会话编号。")
    if model is None:
        model = current["preferred_model"]
    if effort is None:
        effort = current["preferred_effort"]
    db.execute("""INSERT INTO session_prefs(session_id, model, reasoning_effort) VALUES (?, ?, ?)
                  ON CONFLICT(session_id) DO UPDATE SET model=excluded.model,
                  reasoning_effort=excluded.reasoning_effort, updated_utc=CURRENT_TIMESTAMP""", (uid, model, effort))
    db.execute("UPDATE sessions SET preferred_model=?, preferred_effort=? WHERE session_id=?", (model, effort, uid))
    return {"session_id": uid, "model": model or None, "reasoning_effort": effort or None}


@server.tool()
def set_session_model(session_id: str, model: str | None = None,
                      reasoning_effort: Effort | Literal[""] | None = None) -> dict[str, Any]:
    """设置会话的模型或推理档位。省略的项保留原值，空字符串清空对应偏好。"""
    uid = str(UUID(session_id))
    if model is None and reasoning_effort is None:
        raise ValueError("请至少指定 model 或 reasoning_effort。")
    validate_settings(reasoning_effort or None, model or None)
    with database() as db:
        return store_session_settings(db, uid, model, reasoning_effort)


@server.tool(meta={"ui": {"visibility": ["app"]}})
def app_set_session_model(session_id: str, model: str | None = None,
                          reasoning_effort: Effort | Literal[""] | None = None) -> dict[str, Any]:
    """保存面板所选的会话模型与推理档位。"""
    return set_session_model(session_id, model, reasoning_effort)


class RpcError(Exception):
    """The server rejected a JSON-RPC request."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class QuotaExhausted(RuntimeError):
    """The task cannot start on the current ordinary account quota."""


def launch_app_server(cli, cwd):
    args = [str(cli), "--disable", "apps", "--disable", "respect_system_proxy",
            "-c", "sandbox_workspace_write.network_access=false", "app-server", "--stdio"]
    return subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)


def kill_tree(proc):
    if proc.poll() is None:
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(["taskkill.exe", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
        with suppress(OSError):
            proc.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=5)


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


class ControlConnection:
    """One stdio generation. Each blocking pipe has exactly one daemon owner."""

    def __init__(self, cli):
        plain_path(STATE).mkdir(parents=True, exist_ok=True)
        self.cli = cli
        self.proc = launch_app_server(cli, plain_path(STATE))
        self.outbox = Queue()
        self.guard = threading.Lock()
        self.closed = False
        self.next_id = 0
        self.pending = {}
        self.threads = []
        for target in (self._write, self._stderr, self._read):
            thread = threading.Thread(target=target, name=f"codex-control-{target.__name__}", daemon=True)
            self.threads.append(thread)
            thread.start()

    @staticmethod
    def _deliver(waiter, result=None, error=None):
        loop, future = waiter

        def finish():
            if not future.done():
                if error is None:
                    future.set_result(result)
                else:
                    future.set_exception(error)

        with suppress(RuntimeError):  # The requesting event loop may already have shut down.
            loop.call_soon_threadsafe(finish)

    def close(self, reason="额度查询连接已关闭。"):
        with self.guard:
            if self.closed:
                return
            self.closed = True
            for waiter in self.pending.values():
                self._deliver(waiter, error=ConnectionError(reason))
            self.pending.clear()
            # Kill while stdin is still open and the parent PID still owns its children.
            try:
                kill_tree(self.proc)
            finally:
                self.outbox.put(None)

    def _write(self):
        try:
            with self.proc.stdin as stream:
                while (message := self.outbox.get()) is not None:
                    write_message(stream, message)
        except (ValueError, OSError):
            self.close("app-server 的 stdin 已断开。")

    def _stderr(self):
        try:
            with self.proc.stderr as stream:
                read_tail(stream, bytearray())
        except (ValueError, OSError):
            self.close("app-server 的 stderr 已断开。")

    def _read(self):
        try:
            with self.proc.stdout as stream:
                while line := stream.readline(MESSAGE_LIMIT + 1):
                    if len(line) > MESSAGE_LIMIT:
                        break
                    msg = json.loads(line)
                    if "method" in msg:
                        if "id" in msg:
                            self.outbox.put({"id": msg["id"], **server_response(msg["method"])})
                        continue
                    with self.guard:
                        waiter = self.pending.pop(msg.get("id"), None)
                    if waiter:
                        if "error" in msg:
                            error = msg["error"]
                            self._deliver(waiter, error=RpcError(error.get("message") or "RPC 请求失败",
                                                                 error.get("code")))
                        elif "result" in msg:
                            self._deliver(waiter, result=msg["result"])
                        else:
                            self._deliver(waiter, error=ConnectionError("app-server 返回了无效响应。"))
                            break
        except (TypeError, ValueError, AttributeError, OSError):
            pass
        finally:
            self.close("app-server 的 stdout 已断开或响应无效。")

    async def request(self, method, params):
        loop = asyncio.get_running_loop()
        with self.guard:
            if self.closed or self.proc.poll() is not None:
                raise ConnectionError("app-server 已退出。")
            self.next_id += 1
            request_id = self.next_id
            future = loop.create_future()
            self.pending[request_id] = (loop, future)
            self.outbox.put({"id": request_id, "method": method, "params": params})
        try:
            async with asyncio.timeout(RPC_TIMEOUT):
                return await future
        finally:
            with self.guard:
                self.pending.pop(request_id, None)


class ControlClient:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.connection = None

    def close(self):
        connection, self.connection = self.connection, None
        if connection is not None:
            connection.close()

    async def _connect(self):
        cli = resolve_codex_cli()
        conn = self.connection
        if conn is None or conn.cli != cli or conn.closed or conn.proc.poll() is not None:
            self.close()
            conn = self.connection = ControlConnection(cli)
            try:
                await conn.request("initialize", INIT_PARAMS)
                conn.outbox.put({"method": "initialized"})
            except BaseException:
                self.close()
                raise
        return conn

    async def query(self, operation, *, timeout=None):
        # Retrying the whole operation keeps a model cursor on its originating connection.
        async with asyncio.timeout(timeout), self.lock:
            for attempt in range(2):
                try:
                    conn = await self._connect()
                    return await operation(conn)
                except asyncio.CancelledError:
                    self.close()
                    raise
                except (OSError, EOFError):
                    # TimeoutError (including an expired RPC) is an OSError.
                    self.close()
                    if attempt:
                        raise

    async def request(self, method, params):
        return await self.query(lambda conn: conn.request(method, params))


_control = ControlClient()


def close_control():
    _control.close()


async def aclose_control():
    async with _control.lock:
        close_control()


atexit.register(close_control)


def utc_stamp(epoch):
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def number(value):
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return None


def quota_window(raw, label, sampled):
    if not isinstance(raw, dict) or not raw:
        return None
    used = number(raw.get("usedPercent"))
    mins = number(raw.get("windowDurationMins"))
    reset = number(raw.get("resetsAt"))
    stamp = None
    if reset is not None:
        try:
            stamp = utc_stamp(reset)
        except (OSError, ValueError, OverflowError):
            reset = None
    if mins and mins > 0:
        if mins % 1440 == 0:
            label = f"{mins // 1440:g} 天窗口"
        elif mins % 60 == 0:
            label = f"{mins // 60:g} 小时窗口"
        else:
            label = f"{mins:g} 分钟窗口"
    return {"label": label, "used_percent": used,
            "remaining_percent": None if used is None else max(0, min(100, 100 - used)),
            "window_mins": mins, "resets_at": reset,
            "resets_in_seconds": None if reset is None else max(0, int(reset - sampled)), "resets_at_utc": stamp}


class QuotaSnapshot:
    """Keep the ordinary limit separate from per-model limit update notifications."""

    def __init__(self):
        self.main_id = "codex"
        self.limits = {}
        self.allowed = None
        self.reset_credits_available = None
        self.sampled = None

    def load(self, response):
        raw = response.get("rateLimits") or {}
        self.main_id = raw.get("limitId") or "codex"
        self.limits = {key: value for key, value in (response.get("rateLimitsByLimitId") or {}).items()
                       if isinstance(value, dict) and value}
        if raw:
            self.limits[self.main_id] = {**self.limits.get(self.main_id, {}), **raw}
        self.allowed = response.get("ordinaryUsageAllowed", self.limits.get(self.main_id, {}).get("ordinaryUsageAllowed"))
        self.reset_credits_available = (response.get("rateLimitResetCredits") or {}).get("availableCount")
        observed = self.limits or self.allowed is not None or self.reset_credits_available is not None
        self.sampled = int(time.time()) if observed else None

    def update(self, params):
        raw = params.get("rateLimits")
        if not isinstance(raw, dict) or not raw:
            return
        key = raw.get("limitId") or params.get("limitId") or self.main_id
        self.limits[key] = raw
        if "ordinaryUsageAllowed" in params:
            self.allowed = params["ordinaryUsageAllowed"]
        elif key == self.main_id and "ordinaryUsageAllowed" in raw:
            self.allowed = raw["ordinaryUsageAllowed"]
        self.sampled = int(time.time())

    def render(self, account=None):
        if self.sampled is None:
            return None
        account = account or {}
        main = self.limits.get(self.main_id, {})
        primary = quota_window(main.get("primary"), "主窗口", self.sampled)
        secondary = quota_window(main.get("secondary"), "次窗口", self.sampled)
        extras = []
        for key, raw in self.limits.items():
            if key != self.main_id:
                extras.append({"limit_id": raw.get("limitId") or key, "limit_name": raw.get("limitName"),
                               "model_slug": raw.get("normalModelSlug"),
                               "primary_window": quota_window(raw.get("primary"), "主窗口", self.sampled),
                               "secondary_window": quota_window(raw.get("secondary"), "次窗口", self.sampled)})
        credits = main.get("credits") or {}
        allowed = self.allowed
        windows = [w for w in (primary, secondary) if w]
        remaining = [f"{w['label']}剩余 {w['remaining_percent']:g}%" for w in windows
                     if w["remaining_percent"] is not None]
        summary = "，".join(remaining) or "窗口剩余额度未知"
        warning = message = None
        if allowed is False:
            warning = "exhausted"
            exhausted = [w for w in windows if w["used_percent"] is not None and w["used_percent"] >= 100]
            resets = []
            for w in exhausted or windows:
                reset = (f"UTC {w['resets_at_utc']} 重置，倒计时 {w['resets_in_seconds']} 秒"
                         if w["resets_at_utc"] is not None else "UTC 重置时刻及倒计时未知")
                resets.append(f"{w['label']}（{reset}）")
            message = "GPT 普通额度已耗尽：" + "；".join(resets or ["耗尽窗口、UTC 重置时刻及倒计时未知"]) + "。"
            summary = f"普通额度已耗尽，{summary}"
        elif any(w["used_percent"] is not None and w["used_percent"] >= 85 for w in windows):
            warning = "high"
            message = f"GPT 剩余额度偏低：{summary}。"
        return {"fetched_at_utc": utc_stamp(self.sampled), "fetched_at_epoch": self.sampled,
                "plan_type": main.get("planType") or account.get("planType"), "account_type": account.get("type"),
                "workspace_name": account.get("workspaceName"), "ordinary_usage_allowed": allowed,
                "rate_limit_reached_type": main.get("rateLimitReachedType"),
                "spend_control_reached": main.get("spendControlReached"), "warning": warning,
                "warning_message": message, "summary_line": summary, "primary_window": primary,
                "secondary_window": secondary, "extra_limits": extras,
                "credits": {"has_credits": credits.get("hasCredits"), "unlimited": credits.get("unlimited"),
                            "balance": credits.get("balance"), "reset_credits_available": self.reset_credits_available},
                "usage_summary": None, "daily_usage": [], "recent_sessions": []}


def usage_fields(response):
    summary = response.get("summary") or {}
    keys = {"lifetime_tokens": "lifetimeTokens", "peak_daily_tokens": "peakDailyTokens",
            "longest_running_turn_sec": "longestRunningTurnSec", "current_streak_days": "currentStreakDays",
            "longest_streak_days": "longestStreakDays"}
    totals = {name: number(summary.get(key)) for name, key in keys.items()}
    daily = []
    for entry in response.get("dailyUsageBuckets") or []:
        start = entry.get("startDate") if isinstance(entry, dict) else None
        if not isinstance(start, str):
            continue
        try:
            day = date.fromisoformat(start)
        except ValueError:
            continue
        daily.append((day, {"date": start, "tokens": number(entry.get("tokens"))}))
    daily.sort(key=lambda b: b[0])
    return totals if any(v is not None for v in totals.values()) else None, [entry for _, entry in daily[-14:]]


def worker_updated_column(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
    return "updated_utc" if "updated_utc" in columns else "created_utc"


def recent_worker_rows(db, limit):
    if db is None:
        return []
    updated = worker_updated_column(db)
    return [dict(row) for row in db.execute(f"SELECT * FROM sessions ORDER BY {updated} DESC, rowid DESC LIMIT ?",
                                            (limit,))]


def recent_sessions(rows=None):
    if rows is None:
        with session_reader() as db:
            rows = recent_worker_rows(db, 5)
    recent = []
    for row in rows:
        directory = Path(row.get("workdir") or row.get("registered_root") or PROJECTS / row["project"])
        recent.append({"session_id": row["session_id"], "project": row["project"], "title": row.get("title", ""),
                       "turns": row.get("turns", 1), "updated_utc": row.get("updated_utc") or row.get("created_utc", ""),
                       "workdir": str(directory),
                       "read_only": bool(row["read_only"]), "locked": is_locked(directory)})
    return recent


def desktop_updated_utc(row):
    millis = row.get("updated_at_ms")
    value = millis / 1000 if number(millis) else row.get("updated_at")
    if number(value) is not None:
        with suppress(OSError, ValueError, OverflowError):
            return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")
    return value if isinstance(value, str) else ""


def activity_order(stamp):
    # SQLite CURRENT_TIMESTAMP and Desktop's UTC timestamps use different separators.
    return (stamp or "").replace(" ", "T").removesuffix("Z")


def dashboard_group(name, root, *, desktop_id=None, position=None):
    return {
        "key": f"desktop:{desktop_id}" if desktop_id is not None else os.path.normcase(str(root)),
        "project": name or (root.name or str(root) if root else desktop_id),
        "path": str(root) if root else "", "desktop_position": position,
        "desktop_project_url": desktop_project_url(root) if root else "",
        "managed_by_worker": False, "locked": is_locked(root) if root else False,
        "latest_updated_utc": "", "session_count": 0, "sessions": [],
    }


def desktop_project_groups(db):
    projects = desktop_rows(db, "SELECT id, name, position FROM projects ORDER BY position ASC, id ASC")
    if not projects:
        # Older Desktop schemas have project names and roots but no sidebar position.
        projects = desktop_rows(db, "SELECT id, name FROM projects ORDER BY id")
    roots = {}
    for row in desktop_rows(db, "SELECT project_id, path FROM project_roots WHERE path != '' ORDER BY path"):
        roots.setdefault(row["project_id"], []).append(desktop_path(row["path"]))
    by_id, by_path = {}, {}
    for row in projects:
        pid = row["id"]
        paths = roots.get(pid, [])
        group = dashboard_group(row["name"], paths[0] if paths else None, desktop_id=pid, position=row.get("position"))
        by_id[pid] = group
        for path in paths:
            by_path.setdefault(os.path.normcase(str(path)), group)
    return by_id, by_path


def desktop_assignments(by_id, by_path):
    db_path = desktop_db_path()
    if db_path is None:
        return {}
    gs = {}
    with suppress(OSError, ValueError):
        gs = json.loads((db_path.parent / ".codex-global-state.json").read_text(encoding="utf-8-sig"))
    if not isinstance(gs, dict):
        return {}
    aliases = by_id.copy()
    by_host = gs.get("app-server-project-id-by-legacy-project-id-by-host") or {}
    if isinstance(by_host, dict):
        for host in sorted(by_host, key=lambda h: h not in ("local", "localhost")):
            mapping = by_host[host]
            if isinstance(mapping, dict):
                for legacy_id, app_id in mapping.items():
                    if isinstance(app_id, str) and app_id in by_id:
                        aliases.setdefault(legacy_id, by_id[app_id])
    local_projects = gs.get("local-projects") or {}
    if isinstance(local_projects, dict):
        for legacy_id, project in local_projects.items():
            if not isinstance(project, dict) or not isinstance(project.get("rootPaths"), list):
                continue
            paths = [desktop_path(p) for p in project["rootPaths"] if isinstance(p, str) and p]
            keys = [os.path.normcase(str(p)) for p in paths]
            group = aliases.get(legacy_id) or next((by_path[k] for k in keys if k in by_path), None)
            if group:
                aliases[legacy_id] = group
                for key in keys:
                    by_path.setdefault(key, group)
                if paths and not group["path"]:
                    group.update(path=str(paths[0]), desktop_project_url=desktop_project_url(paths[0]),
                                 locked=is_locked(paths[0]))
    assignments = gs.get("thread-project-assignments") or {}
    if not isinstance(assignments, dict):
        return {}
    return {uid: aliases[a["projectId"]] for uid, a in assignments.items()
            if isinstance(a, dict) and isinstance(a.get("projectId"), str) and a["projectId"] in aliases}


def dashboard_sessions():
    with desktop_reader() as desktop:
        visible = desktop_threads(desktop)
        threads = {row["id"]: row for row in visible}
        detail_ids = set(threads)
        if len(visible) == 500:
            for row in desktop_threads(desktop, index_only=True):
                threads.setdefault(row["id"], row)
        by_id, by_path = desktop_project_groups(desktop)
        workers, older, prefs = [], {}, {}
        with suppress(sqlite3.Error, OSError), session_reader() as db:
            workers = recent_worker_rows(db, 60)
            worker_ids = {row["session_id"] for row in workers}
            detail_ids.update(worker_ids)
            prefs = session_preferences(db, detail_ids)
            if len(workers) == 60:
                columns = {r["name"] for r in db.execute("PRAGMA table_info(sessions)")}
                fields = [k for k in ("session_id", "project", "registered_root", "workdir", "updated_utc", "created_utc")
                          if k in columns]
                older = {r["session_id"]: dict(r) for r in db.execute("SELECT " + ", ".join(fields) + " FROM sessions")
                         if r["session_id"] not in worker_ids}
                overlap = list(older.keys() & detail_ids)
                if overlap:
                    marks = ",".join("?" for _ in overlap)
                    workers.extend(dict(r) for r in db.execute(f"SELECT * FROM sessions WHERE session_id IN ({marks})", overlap))
                missing = list(older.keys() - threads.keys())
                for start in range(0, len(missing), 500):
                    threads.update((r["id"], r) for r in desktop_threads(desktop, missing[start:start+500], index_only=True))
            # Also enrich known worker sessions whose Desktop source is not visible in the panel.
            threads.update((row["id"], row) for row in desktop_threads(desktop, worker_ids - {r["id"] for r in visible}))

    assignments = desktop_assignments(by_id, by_path)
    groups = list(by_id.values())

    def group_for_root(name, path):
        key = os.path.normcase(str(path))
        if key not in by_path:
            by_path[key] = dashboard_group(name, path)
            groups.append(by_path[key])
        return by_path[key]

    with suppress(sqlite3.Error, OSError, ValueError):
        for entry in list_projects():
            group = group_for_root(entry["project"], desktop_path(entry["path"]))
            group["managed_by_worker"] = True
            group["locked"] |= entry["locked"]
            group["latest_updated_utc"] = max(group["latest_updated_utc"], entry["latest_updated_utc"] or "",
                                              key=activity_order)

    recent = recent_sessions(workers)
    local = {row["session_id"]: (row, summary) for row, summary in zip(workers, recent)}
    for uid, row in older.items():
        local.setdefault(uid, (row, {}))
    # Worker workdirs also identify their project for other Desktop threads in the same tree.
    for uid in dict.fromkeys((*local, *threads)):
        row, summary = local.get(uid, ({}, {}))
        thread = threads.get(uid, {})
        pid = thread.get("project_id")
        group = by_id.get(pid) or assignments.get(uid)
        directory = desktop_path(row.get("workdir") or thread.get("cwd"))
        if row:
            root = desktop_path(row.get("registered_root")) or PROJECTS / row["project"]
            directory = directory or root
            group = group or group_for_root(row["project"], root)
            by_path.setdefault(os.path.normcase(str(directory)), group)
        elif not group:
            if directory is None:
                continue
            keys = (os.path.normcase(str(p)) for p in (directory, *directory.parents))
            group = next((by_path[k] for k in keys if k in by_path), None) or group_for_root(directory.name, directory)
        if pid:
            by_id.setdefault(pid, group)
        directory = directory or desktop_path(group["path"])
        group["session_count"] += 1
        group["managed_by_worker"] |= bool(row)
        updated = max(row.get("updated_utc") or row.get("created_utc") or "", desktop_updated_utc(thread), key=activity_order)
        group["latest_updated_utc"] = max(group["latest_updated_utc"], updated, key=activity_order)
        if uid not in detail_ids:
            continue
        title = desktop_title(thread) or summary.get("title", "")
        if summary:
            summary["title"] = title
        model, effort = preferred_settings(row, prefs.get(uid, {}))
        session = {
            "session_id": uid, "project": group["project"], "title": title, "workdir": str(directory) if directory else "",
            "managed_by_worker": bool(row), "read_only": summary.get("read_only"), "turns": summary.get("turns"),
            "locked": summary["locked"] if row else bool(directory and is_locked(directory)),
            "updated_utc": updated,
            "model": model or thread.get("model"), "reasoning_effort": effort or thread.get("reasoning_effort"),
            "tokens_used": thread.get("tokens_used"), "forked_from": row.get("forked_from") or thread.get("forked_from_id") or None,
            **context_metrics(thread.get("rollout_path")), **desktop_links(directory, uid),
        }
        group["sessions"].append(session)
        group["locked"] |= session["locked"]
    for group in groups:
        group["sessions"].sort(key=lambda s: activity_order(s["updated_utc"]), reverse=True)
    positioned = [g for g in groups if g["desktop_position"] is not None]
    remaining = sorted((g for g in groups if g["desktop_position"] is None),
                       key=lambda g: activity_order(g["latest_updated_utc"]), reverse=True)
    return recent[:5], positioned + remaining


async def quota_data(include_usage):
    snapshot = QuotaSnapshot()
    snapshot.load(await _control.request("account/rateLimits/read", LIMIT_PARAMS))
    # A successful empty read still has an observation time for the panel's unknown state.
    if snapshot.sampled is None:
        snapshot.sampled = int(time.time())
    account = {}
    with suppress(RpcError, OSError, EOFError, ValueError):
        result = await _control.request("account/read", {"refreshToken": False})
        source = result.get("account") if isinstance(result, dict) else None
        if isinstance(source, dict):
            account = {key: source.get(key) for key in ("type", "planType", "workspaceName")}
    data = snapshot.render(account)
    if include_usage:
        with suppress(RpcError, OSError, EOFError, ValueError):
            result = await _control.request("account/usage/read", None)
            if isinstance(result, dict):
                data["usage_summary"], data["daily_usage"] = usage_fields(result)
        data["available_models"], data["project_groups"] = [], []
        with suppress(Exception):
            data["available_models"] = await list_models(include_hidden=False)
        with suppress(sqlite3.Error, OSError):
            data["recent_sessions"], data["project_groups"] = await asyncio.to_thread(dashboard_sessions)
    return data


@server.resource(QUOTA_URI, name="Gemini Codex MCP", mime_type="text/html;profile=mcp-app",
                 meta={"ui": {"prefersBorder": False}})
def quota_resource() -> str:
    return (HERE / "quota_app.html").read_text(encoding="utf-8")


@server.tool(meta={"ui": {"resourceUri": QUOTA_URI, "visibility": ["model", "app"]},
                   "com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "Gemini Codex MCP"},
                                                                  {"type": "global", "title": "Gemini Codex MCP"}]}})
async def open_codex_quota(include_usage: bool = True) -> dict[str, Any]:
    """打开 Gemini Codex MCP 额度与会话面板。"""
    return await quota_data(include_usage)


@server.tool(meta={"ui": {"resourceUri": QUOTA_URI, "visibility": ["model", "app"]}})
async def get_quota(include_usage: bool = True) -> dict[str, Any]:
    """读取当前额度、重置时间及可选的使用情况。"""
    return await quota_data(include_usage)


@server.tool(meta={"ui": {"visibility": ["app"]}})
async def app_refresh_quota(include_usage: bool = True) -> dict[str, Any]:
    """刷新面板上的额度快照。"""
    return await quota_data(include_usage)


def open_protocol_url(url: str):
    os.startfile(url)


def known_project_path(target):
    for entry in list_projects():
        base = Path(entry["path"])
        if target == base:
            return True
        if target.parent == worktree_parent(base) and base.is_dir():
            common = repo_common(base)
            with project_lock(common, metadata=True):
                if owned_worktree(base, target.name, common) == target:
                    return True
    with desktop_reader() as db:
        by_id, by_path = desktop_project_groups(db)
        desktop_assignments(by_id, by_path)
        if any(desktop_path(group["path"]) == target for group in by_id.values()):
            return True
        for query in ("SELECT DISTINCT path FROM project_roots", "SELECT DISTINCT cwd AS path FROM threads"):
            if any(desktop_path(row["path"]) == target for row in desktop_rows(db, query)):
                return True
    return False


@server.tool(meta={"ui": {"visibility": ["app"]}})
def app_open_in_codex(session_id: str | None = None, project_path: str | None = None) -> dict[str, Any]:
    """在本机 Codex 桌面版打开指定会话或已知项目目录。"""
    if session_id is not None:
        url = f"codex://threads/{str(UUID(session_id))}"
    else:
        target = desktop_path(project_path)
        if target is None or not target.is_absolute() or not plain_path(target).is_dir():
            raise ValueError("请指定已存在的项目绝对目录。")
        if not known_project_path(target):
            raise ValueError("未知项目目录。")
        url = desktop_project_url(target)
    open_protocol_url(url)
    return {"opened": True, "url": url}


@server.tool()
async def get_session_context(session_id: str, max_turns: int = 10) -> dict[str, Any]:
    """读取会话的上下文窗口占用、累计用量与桌面链接。max_turns 保留供旧调用方使用。"""
    uid = str(UUID(session_id))
    if not 1 <= max_turns <= 30:
        raise ValueError("max_turns 须在 1 到 30 之间。")
    with session_reader() as db:
        local = local_session(db, uid)
    desktop = desktop_thread(uid)
    total_turns = None
    thread = {}
    if not desktop:
        try:
            result = await _control.request("thread/read", {"threadId": uid, "includeTurns": False})
            thread = result["thread"]
        except (RpcError, OSError, EOFError, ValueError):
            if not desktop and "project" not in local:
                raise

    async def count_turns(conn):
        count, cursor, seen = 0, None, set()
        while True:
            page = await conn.request("thread/turns/list", {"threadId": uid, "itemsView": "notLoaded",
                                                           "limit": 100, "cursor": cursor})
            if not isinstance(page.get("data"), list):
                return None
            count += len(page["data"])
            cursor = page.get("nextCursor")
            if cursor is None:
                return count
            if cursor in seen:
                return None
            seen.add(cursor)

    with suppress(RpcError, OSError, EOFError, ValueError):
        total_turns = await _control.query(count_turns)
    directory = desktop_path(desktop.get("cwd") or thread.get("cwd") or local.get("workdir"))
    if directory is None and local.get("project"):
        directory = Path(local.get("registered_root") or PROJECTS / local["project"])
    return {"session_id": uid, "title": desktop_title(desktop) or desktop_title(thread) or local.get("title") or "",
            "cwd": str(directory) if directory else "",
            "model": local["preferred_model"] or desktop.get("model") or thread.get("model"),
            "reasoning_effort": local["preferred_effort"] or desktop.get("reasoning_effort") or thread.get("reasoningEffort"),
            "forked_from": local.get("forked_from") or thread.get("forkedFromId") or desktop.get("forked_from_id"),
            "tokens_used": desktop.get("tokens_used"), "total_turns": total_turns,
            **context_metrics(desktop.get("rollout_path") or thread.get("path")), **desktop_links(directory, uid)}


@server.tool(meta={"ui": {"visibility": ["app"]}})
async def app_get_session_context(session_id: str, max_turns: int = 10) -> dict[str, Any]:
    """读取面板会话的上下文窗口占用与用量指标。"""
    return await get_session_context(session_id, max_turns)


@server.tool()
async def list_models(include_hidden: bool = False) -> list[dict]:
    """查询当前 CLI 的模型、默认推理强度和输入模态。"""
    async def pages(conn):
        models, cursors = {}, set()
        cursor = None
        while True:
            page = await conn.request("model/list", {"cursor": cursor, "includeHidden": include_hidden})
            for item in page["data"]:
                model_id = item.get("id")
                if not model_id or model_id in models or (item.get("hidden") and not include_hidden):
                    continue
                efforts = [entry["reasoningEffort"] for entry in item.get("supportedReasoningEfforts") or []
                           if isinstance(entry, dict) and isinstance(entry.get("reasoningEffort"), str)]
                models[model_id] = {"id": model_id, "display_name": item.get("displayName"),
                                    "description": item.get("description"), "is_default": item.get("isDefault"),
                                    "default_reasoning_effort": item.get("defaultReasoningEffort"),
                                    "supported_reasoning_efforts": efforts,
                                    "input_modalities": item.get("inputModalities") or [],
                                    "hidden": bool(item.get("hidden"))}
            cursor = page.get("nextCursor")
            if not cursor or cursor in cursors:
                return list(models.values())
            cursors.add(cursor)
            if conn.cli != resolve_codex_cli():
                raise ConnectionError("模型目录查询期间 CLI 已切换。")

    return await _control.query(pages, timeout=MODEL_LIST_TIMEOUT)


class AppServerTurn:
    def __init__(self, proc, readers, writer, project, ctx):
        self.proc, self.readers, self.writer = proc, readers, writer
        self.project, self.ctx = project, ctx
        self.step = self.request_id = 0
        self.thread_id = self.turn_id = None
        self.ended = self.completed = self.writer_conflict = False
        self.handled_writer_conflict = False
        self.error = self.last_message = self.final_message = self.review_message = ""
        self.quota = QuotaSnapshot()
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
        elif kind == "exitedReviewMode":
            review = item.get("review")
            if isinstance(review, str) and review.strip():
                self.review_message = review.strip()
        elif kind == "agentMessage":
            text = item.get("text", "").strip()
            if text:
                self.last_message = text
                if item.get("phase") == "final_answer":
                    self.final_message = text

    async def notification(self, method, params):
        if method == "account/rateLimits/updated":
            self.quota.update(params)
            return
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
        while not self.ended:
            line = await loop.run_in_executor(self.readers, self.proc.stdout.readline, MESSAGE_LIMIT + 1)
            if not line:
                raise EOFError("app-server 已关闭 stdout。")
            if len(line) > MESSAGE_LIMIT:
                raise ValueError("Codex JSON 事件超过 16 MiB。")
            msg = json.loads(line)
            if "method" in msg:
                if "id" in msg:
                    await asyncio.wrap_future(self.send({"id": msg["id"], **server_response(msg["method"])}))
                else:
                    await self.notification(msg["method"], msg.get("params") or {})
            elif request_id is not None and msg.get("id") == request_id:
                if "error" in msg:
                    raise RpcError(msg["error"].get("message") or str(msg["error"]), msg["error"].get("code"))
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


async def open_task_thread(rpc, options, project_id, session_id, *, fork, fork_on_conflict):
    if session_id is None:
        result = await rpc.request("thread/start", {**options, "projectId": project_id, "ephemeral": False})
        return result["thread"], None
    params = {**options, "threadId": session_id, "excludeTurns": True}
    if not fork:
        try:
            result = await rpc.request("thread/resume", params)
        except RpcError as exc:
            if not fork_on_conflict or "already has an active writer" not in str(exc).casefold():
                raise
            rpc.error = ""
            rpc.writer_conflict = False
            rpc.handled_writer_conflict = True
        else:
            if result["thread"]["id"] != session_id:
                raise ValueError("Codex 返回了不同的会话编号。")
            return result["thread"], None
    result = await rpc.request("thread/fork", {**params, "ephemeral": False})
    if str(UUID(result["thread"]["id"])) == session_id:
        raise ValueError("Codex 未返回新的分叉会话编号。")
    return result["thread"], session_id


async def run_turn(name, base, source, project, instruction, read_only, session_id,
                   title, reasoning_effort, model, ctx, review_target=None, *, fork=False, fork_on_conflict=False):
    requested_model, requested_effort = model, reasoning_effort
    forked_from = None
    create_worktree = session_id is None
    with project_lock(project):
        if session_id:
            # Read the last successful mode under the same lock as its update.
            saved = saved_session(session_id)
            if saved is None:
                raise ValueError("会话记录已移除。")
            switching_worktree = fork and project != Path(saved["workdir"] or base)
            if saved["worktree_removed"] and not switching_worktree:
                raise ValueError("原工作树已移除，无法续接这个会话。")
            create_worktree = switching_worktree
            if read_only is None:
                read_only = bool(saved["read_only"])
            if model is None:
                model = saved["preferred_model"] or None
            if reasoning_effort is None:
                reasoning_effort = saved["preferred_effort"] or None
            validate_settings(reasoning_effort, model)
        if resolve_project(name)[1:] != (base, source):
            raise ValueError("项目授权已撤销或改绑。")
        if project != base:
            await asyncio.to_thread(prepare_worktree, base, project.name, create=not read_only and create_worktree)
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
        if review_target is not None:
            review_target = resolve_review_target(project, review_target)
        try:
            proc = launch_app_server(cli, project)
        except OSError as exc:
            raise RuntimeError(f"Codex 启动失败，session_id={session_id or '尚未创建'}，changed_files=[]。{exc}") from exc
        failure = ""
        # Anonymous pipes also work on Windows tokens that disallow overlapped named pipes.
        with proc, ThreadPoolExecutor(max_workers=2) as readers, ThreadPoolExecutor(max_workers=1) as writer:
            rpc = AppServerTurn(proc, readers, writer, project, ctx)
            stderr_job = readers.submit(read_tail, proc.stderr, tail)
            try:
                async with asyncio.timeout(TURN_TIMEOUT):
                    await rpc.request("initialize", INIT_PARAMS)
                    await asyncio.wrap_future(rpc.send({"method": "initialized"}))
                    try:
                        rpc.quota.load(await rpc.request("account/rateLimits/read", LIMIT_PARAMS))
                    except RpcError as exc:
                        if exc.code != -32601:
                            raise
                    quota = rpc.quota.render()
                    if quota and quota["ordinary_usage_allowed"] is False:
                        raise QuotaExhausted(quota["warning_message"])
                    project_id = await rpc.desktop_project(name, base)
                    options = {"cwd": str(project), "sandbox": "read-only" if read_only else "workspace-write",
                               "approvalPolicy": "never", "developerInstructions": GUIDANCE}
                    if model:
                        options["model"] = model
                    if review_target is not None and (model or reasoning_effort):
                        config = {}
                        if model:
                            config["review_model"] = model
                        if reasoning_effort:
                            config["model_reasoning_effort"] = reasoning_effort
                        options["config"] = config
                    thread, forked_from = await open_task_thread(rpc, options, project_id, session_id,
                                                                 fork=fork, fork_on_conflict=fork_on_conflict)
                    new_session = session_id is None or forked_from is not None
                    session_id = str(UUID(thread["id"]))
                    if new_session:
                        if forked_from and not fork:
                            title = f"{title or '会话'} · 续"[:80]
                        with database() as db:
                            db.execute("""INSERT INTO sessions(session_id, project, read_only, title,
                                          updated_utc, turns, workdir, registered_root, preferred_model, preferred_effort, forked_from)
                                          VALUES(?, ?, ?, ?, CURRENT_TIMESTAMP, 0, ?, ?, ?, ?, ?)""",
                                       (session_id, name, read_only, title, str(project),
                                        str(base) if source == "registered" else "", model or "", reasoning_effort or "",
                                        forked_from or ""))
                    await rpc.progress("会话已开始")
                    if forked_from:
                        if project_id:
                            await rpc.request("thread/metadata/update", {"threadId": session_id, "projectId": project_id})
                        await rpc.request("thread/name/set", {"threadId": session_id, "name": title})
                    else:
                        with suppress(RpcError):
                            if new_session:
                                await rpc.request("thread/name/set", {"threadId": session_id, "name": title})
                            elif project_id and thread.get("projectId") != project_id:
                                await rpc.request("thread/metadata/update", {"threadId": session_id, "projectId": project_id})

                    rpc.thread_id = session_id
                    if review_target is not None:
                        result = await rpc.request("review/start", {"threadId": session_id, "target": review_target})
                    else:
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
            except QuotaExhausted:
                raise
            except Exception as exc:
                failure = f"读取 Codex 结果失败：{exc}"
            finally:
                writer.submit(proc.stdin.close)
                try:
                    await asyncio.to_thread(proc.wait, timeout=3)
                except subprocess.TimeoutExpired:
                    pass
                finally:
                    await asyncio.to_thread(kill_tree, proc)
                stderr_conflict = await asyncio.wrap_future(stderr_job)
                if not rpc.handled_writer_conflict:
                    rpc.writer_conflict |= stderr_conflict

        changed = rpc.changed
        reply = rpc.review_message or rpc.final_message or rpc.last_message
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
                if not new_session and (requested_model is not None or requested_effort is not None):
                    store_session_settings(db, session_id, requested_model, requested_effort)
        except (sqlite3.Error, ValueError) as exc:
            raise RuntimeError(f"保存轮次失败，session_id={session_id}，changed_files={list(changed)}。{exc}") from exc
        return {
            "session_id": session_id, "forked_from": forked_from, "project": str(project), "workdir": str(project),
            "read_only": read_only, "turns": updated["turns"], "reply": reply, "changed_files": list(changed),
            "commands_run": list(rpc.commands), "usage": rpc.usage, "quota": rpc.quota.render(),
            **desktop_links(project, session_id),
        }


@server.tool()
async def start_task(project: str, instruction: str, read_only: bool = False, title: str | None = None,
                     reasoning_effort: Effort | None = None, model: str | None = None,
                     worktree: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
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


def session_workspace(uid):
    row = saved_session(uid)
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
    return row, name, base, source, directory


@server.tool()
async def continue_task(session_id: str, instruction: str, read_only: bool | None = None,
                        reasoning_effort: Effort | None = None, model: str | None = None,
                        ctx: Context | None = None, *, fork_on_conflict: bool = True) -> dict[str, Any]:
    """续接原目录并沿用上次权限及模型偏好。桌面写锁冲突时默认分叉续跑。"""
    uid = str(UUID(session_id))
    validate_turn(instruction, reasoning_effort, model)
    row, name, base, source, directory = session_workspace(uid)
    return await run_turn(name, base, source, directory, instruction, read_only, uid,
                          row["title"], reasoning_effort, model, ctx, fork_on_conflict=fork_on_conflict)


@server.tool()
async def fork_task(session_id: str, instruction: str, read_only: bool | None = None, title: str | None = None,
                    reasoning_effort: Effort | None = None, model: str | None = None,
                    worktree: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
    """从已有会话继承历史并在新会话执行，可指定同项目的工作树。"""
    uid = str(UUID(session_id))
    validate_turn(instruction, reasoning_effort, model)
    row, name, base, source, directory = session_workspace(uid)
    if worktree is not None:
        validate_worktree(worktree)
        directory = plain_path(worktree_parent(base) / worktree)
    title = (title or f"{row['title'] or '会话'} · 分叉").strip()[:80]
    return await run_turn(name, base, source, directory, instruction, read_only, uid,
                          title, reasoning_effort, model, ctx, fork=True)


def resolve_review_target(directory, target):
    kind = target["type"]
    if kind == "custom":
        return target
    if git_path(directory, "--show-toplevel") != directory:
        raise ValueError("审查目录必须是已授权的 Git 仓库顶层。")
    if kind == "baseBranch":
        branch = target["branch"]
        checked = git(directory, "check-ref-format", "--branch", branch, check=False)
        if checked.returncode or checked.stdout.decode("utf-8").rstrip("\r\n") != branch:
            raise ValueError("无效的审查基准分支。")
        refs = ([branch] if branch.startswith(("refs/heads/", "refs/remotes/")) else
                ["refs/heads/" + branch, "refs/remotes/" + branch])
        if not any(git(directory, "show-ref", "--verify", "--quiet", ref, check=False).returncode == 0 for ref in refs):
            raise ValueError("审查基准分支不存在。")
    elif kind == "commit":
        oid = git(directory, "rev-parse", "--verify", "--end-of-options",
                  target["sha"] + "^{commit}").stdout.decode("ascii").strip()
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid):
            raise ValueError("无法解析审查提交。")
        return {"type": "commit", "sha": oid}
    return target


@server.tool()
async def review_changes(project: str, target_type: Literal["uncommitted", "branch", "commit", "custom"] = "uncommitted",
                         branch: str | None = None, commit_sha: str | None = None, instructions: str | None = None,
                         title: str | None = None, reasoning_effort: Effort | None = None, model: str | None = None,
                         worktree: str | None = None, ctx: Context | None = None) -> dict[str, Any]:
    """在持久只读会话中审查工作区、基准分支、指定提交或自定义范围。"""
    values = {"branch": branch, "commit": commit_sha, "custom": instructions}
    if target_type not in ("uncommitted", *values):
        raise ValueError("未知的审查目标类型。")
    if any(value is not None for kind, value in values.items() if kind != target_type):
        raise ValueError("审查参数与 target_type 不匹配。")
    if target_type in values and not (values[target_type] or "").strip():
        raise ValueError("所选审查目标需要非空的 branch、commit_sha 或 instructions 对应参数。")
    targets = {"uncommitted": {"type": "uncommittedChanges"}, "branch": {"type": "baseBranch", "branch": branch},
               "commit": {"type": "commit", "sha": commit_sha}, "custom": {"type": "custom", "instructions": instructions}}
    validate_turn(instructions or "代码审查", reasoning_effort, model)
    name, base, source = resolve_project(project, must_exist=True)
    directory = base
    if worktree is not None:
        validate_worktree(worktree)
        directory = plain_path(worktree_parent(base) / worktree)
    title = (title or "代码审查").strip()[:80]
    return await run_turn(name, base, source, directory, instructions, True, None, title, reasoning_effort,
                          model, ctx, review_target=targets[target_type])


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
        rows = db.execute(sql + " ORDER BY rowid DESC LIMIT ?", [*params, limit]).fetchall()
        prefs = session_preferences(db, [row["session_id"] for row in rows])
        for row in rows:
            record = dict(row)
            record.pop("worktree_removed", None)
            registered = record.pop("registered_root")
            directory = Path(record["workdir"] or registered or PROJECTS / record["project"])
            model, effort = preferred_settings(record, prefs.get(record["session_id"], {}))
            records.append({**record, "read_only": bool(record["read_only"]), "workdir": str(directory),
                            "preferred_model": model or None, "preferred_effort": effort or None,
                            "forked_from": record["forked_from"] or None,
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
    latest = {}
    with session_reader() as db:
        if db is not None:
            updated = worker_updated_column(db)
            rows = db.execute(f"""SELECT * FROM (SELECT *, ROW_NUMBER() OVER (
                PARTITION BY project COLLATE CASEFOLD ORDER BY {updated} DESC, rowid DESC) AS rank
                FROM sessions) WHERE rank = 1""")
            latest = {row["project"].casefold(): dict(row) for row in rows}
    for key, row in latest.items():
        root = row.get("registered_root")
        projects.setdefault(key, (row["project"], Path(root) if root else PROJECTS / row["project"],
                                  "registered" if root else "managed"))
    records = []
    for key, (name, path, source) in sorted(projects.items()):
        last = latest.get(key)
        parent = worktree_parent(path)
        locked = is_locked(path) or (parent.is_dir() and any(is_locked(p) for p in parent.iterdir()))
        records.append({"project": name, "path": str(path), "source": source, "exists": path.is_dir(),
                        "locked": locked, "latest_session_id": last["session_id"] if last else None,
                        "latest_title": last.get("title", "") if last else None,
                        "latest_updated_utc": (last.get("updated_utc") or last.get("created_utc")) if last else None})
    return records


if __name__ == "__main__":
    server.run(transport="stdio")
