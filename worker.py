"""Antigravity stdio MCP tools for local Codex projects on Windows."""

import asyncio
from contextlib import closing, contextmanager
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote
from uuid import UUID

from mcp.server.fastmcp import FastMCP


HERE = Path(__file__).resolve().parent
PROJECTS = HERE.parent / "projects"
STATE = HERE / "state"
GUIDANCE = """你是 Gemini 主控委派的本机 Codex 子智能体。请执行下面任务，遵守项目的
AGENTS.md 和用户权限。只在本项目内工作。只读任务保持只读。仅处理本地事务。
需要发布、推送 GitHub、发外部消息、提升权限或跨项目操作时，把需求返回给主控，
由用户本人另行授权。报告实际改动、实际验证和阻碍。以下是 Gemini 的任务：

"""

server = FastMCP("codex_worker", instructions=(
    "你是 Gemini 主控。用户要你委派 Codex 时，用 start_task 派发明确的项目名、"
    "方案、验收条件和允许的改动范围。新项目按名自动创建。检查返回结果，"
    "需要返工时用 continue_task 续接同一个 session_id。遗失编号可用 list_sessions 找回。"
    "每次派单、续接和查询后，把 desktop_project_url 和 desktop_chat_url 原样做成"
    "「在 Codex 打开项目」和「在 Codex 打开本次对话」两个 Markdown 链接发给用户。"
    "由用户点击链接打开桌面版，派单过程中保持在 Gemini。"
))


def project_dir(name: str) -> Path:
    if (not re.fullmatch(r"[\w\-][\w .\-]{0,79}", name)
            or name.endswith((" ", ".")) or Path(name).is_reserved()):
        raise ValueError("项目名须为单个文件夹名，可用中文、字母、数字、空格、点、横线及下划线。")
    path = PROJECTS / name
    if path.resolve() != path or path.is_junction() or PROJECTS.is_junction():
        raise ValueError("项目路径需位于 projects 内，且不能使用目录链接。")
    return path


def desktop_links(project: Path, session_id: str) -> dict[str, str]:
    return {
        "desktop_project_url": "codex://new?path=" + quote(str(project), safe=""),
        "desktop_chat_url": f"codex://threads/{session_id}",
    }


@contextmanager
def database():
    STATE.mkdir(exist_ok=True)
    with closing(sqlite3.connect(STATE / "sessions.sqlite3")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY, project TEXT NOT NULL,
            read_only INTEGER NOT NULL, created_utc TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        yield db


@contextmanager
def project_lock(project: Path):
    STATE.mkdir(exist_ok=True)
    key = hashlib.sha256(os.fsencode(str(project).casefold())).hexdigest()
    with (STATE / (key + ".lock")).open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ValueError("这个项目已有任务在执行，请等该任务返回。") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


async def run_turn(project: Path, instruction: str, read_only: bool, session_id: str | None):
    if not instruction.strip() or len(instruction) > 100_000:
        raise ValueError("请输入 1 到 100000 字符的任务指令。")
    cli = Path(os.environ["CODEX_WORKER_CLI"])
    if not cli.is_absolute() or not cli.is_file():
        raise ValueError("找不到 Codex 可执行文件，请重新运行 install.ps1。")
    with project_lock(project), TemporaryDirectory(prefix="codex-worker-") as temp:
        if read_only or session_id:
            if not project.is_dir():
                raise ValueError("项目不存在，创建项目请用 start_task 并允许写入。")
        else:
            project.mkdir(parents=True, exist_ok=True)
        output = Path(temp) / "reply.txt"
        mode = "read-only" if read_only else "workspace-write"
        args = [str(cli), "--disable", "apps", "--disable", "respect_system_proxy",
                "-a", "never", "-s", mode, "-C", str(project),
                "-c", "sandbox_workspace_write.network_access=false", "exec"]
        if session_id:
            args.append("resume")
        args += ["--skip-git-repo-check", "--json", "-o", str(output)]
        if session_id:
            args.append(session_id)
        args.append("-")
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=project, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        completed = False
        error = ""
        try:
            proc.stdin.write((GUIDANCE + instruction).encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            async with asyncio.timeout(1800):
                async for raw in proc.stdout:
                    event = json.loads(raw)
                    kind = event.get("type")
                    if kind == "thread.started":
                        returned_id = str(UUID(event["thread_id"]))
                        if session_id and session_id != returned_id:
                            raise RuntimeError("Codex 返回了不同的会话编号。")
                        if not session_id:
                            with database() as db:
                                db.execute("INSERT INTO sessions(session_id, project, read_only) VALUES(?, ?, ?)",
                                           (returned_id, project.name, read_only))
                            session_id = returned_id
                    elif kind == "turn.completed":
                        completed = True
                    elif kind == "turn.failed":
                        error = event.get("error", {}).get("message", "Codex 执行失败")
                    elif kind == "error":
                        error = event.get("message", "")
                code = await proc.wait()
        except TimeoutError as exc:
            raise RuntimeError(f"任务超过 30 分钟，已中止。会话 {session_id or '尚未创建'}。") from exc
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if code or not completed or not session_id or not output.is_file():
            raise RuntimeError(f"Codex 未完成。会话 {session_id or '尚未创建'}。"
                               f"{error or f'退出码 {code}，请检查 Codex 登录和网络。'}")
        reply = output.read_text(encoding="utf-8").strip()
        if not reply:
            raise RuntimeError(f"Codex 没有返回正文。会话 {session_id}。")
        return {
            "session_id": session_id, "project": str(project), "reply": reply,
            **desktop_links(project, session_id),
        }


@server.tool()
async def start_task(project: str, instruction: str, read_only: bool = False) -> dict:
    """按短项目名委派 Codex。允许写入时自动创建目录，检查已有项目可设 read_only。汇报时附上返回的项目和对话链接。"""
    return await run_turn(project_dir(project), instruction, read_only, None)


@server.tool()
async def continue_task(session_id: str, instruction: str) -> dict:
    """按编号继续原 Codex 对话，沿用原项目和权限。汇报时附上返回的项目和对话链接。"""
    with database() as db:
        row = db.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    if row is None:
        raise ValueError("未知会话编号，请调用 list_sessions 查找本工具的会话。")
    return await run_turn(project_dir(row["project"]), instruction, bool(row["read_only"]), session_id)


@server.tool()
def list_sessions(project: str) -> list[dict]:
    """列出项目最近创建的 20 个 Codex 会话和桌面版链接。可用 session_id 续接。"""
    path = project_dir(project)
    with database() as db:
        rows = db.execute("""SELECT session_id, project, read_only, created_utc FROM sessions
                             ORDER BY rowid DESC""")
        matches = []
        for row in rows:
            if row["project"].casefold() == path.name.casefold():
                project_path = path.with_name(row["project"])
                matches.append({**dict(row), **desktop_links(project_path, row["session_id"])})
                if len(matches) == 20:
                    break
    return matches


if __name__ == "__main__":
    server.run(transport="stdio")
