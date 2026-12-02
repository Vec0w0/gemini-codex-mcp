"""Check the registered Antigravity tool; --live exercises two real Codex turns."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def check_links(record, directory, thread):
    assert record["desktop_chat_url"] == f"codex://threads/{thread}"
    link = urlsplit(record["desktop_project_url"])
    assert (link.scheme, link.netloc, link.path) == ("codex", "new", "")
    assert parse_qs(link.query) == {"path": [str(directory)]}


async def check_history(client, project):
    listing = await client.call_tool("list_sessions", {"project": project})
    assert not listing.isError, listing.content
    records = listing.structuredContent["result"]
    assert records, f"No recorded sessions for {project}"
    for record in records:
        directory = Path(__file__).resolve().parents[1] / "projects" / record["project"]
        check_links(record, directory, record["session_id"])
    return [record["session_id"] for record in records]


async def verify(live, history_project):
    config = Path.home() / ".gemini/config/mcp_config.json"
    entry = json.loads(config.read_text(encoding="utf-8-sig"))["mcpServers"]["codex_worker"]
    transport = StdioServerParameters(command=entry["command"], args=entry["args"],
                                      env={**os.environ, **entry["env"]})
    async with stdio_client(transport) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert names == {"start_task", "continue_task", "list_sessions"}, names
        blocked = await client.call_tool("start_task", {"project": "../outside", "instruction": "check"})
        assert blocked.isError
        unknown = await client.call_tool("continue_task", {"session_id": str(uuid4()), "instruction": "check"})
        assert unknown.isError
        print("PASS: tool discovery, project boundary, unknown session", flush=True)
        if history_project:
            sessions = await check_history(client, history_project)
            print(f"PASS: desktop links for {len(sessions)} saved session(s)", flush=True)
        if not live:
            return

        tag = uuid4().hex[:10]
        memory = uuid4().hex[:12]
        project = "联调样例-" + tag
        proof = Path(__file__).resolve().parents[1] / "projects" / project / "receipt.txt"
        result = await client.call_tool("start_task", {
            "project": project,
            "instruction": f"在当前项目创建 receipt.txt，内容只写 {tag}。"
                           f"记住会话口令 {memory}，不要把口令写入文件。完成后只回复 DONE。",
        })
        assert not result.isError, result.content
        value = json.loads(result.content[0].text)
        assert proof.read_text(encoding="utf-8-sig").strip() == tag
        thread = value["session_id"]
        check_links(value, proof.parent, thread)
        print(f"PASS: project and file created, session {thread}", flush=True)
        assert thread in await check_history(client, project)
        answer = await client.call_tool("continue_task", {
            "session_id": thread, "instruction": "上一轮让我记住的会话口令是什么？只回复口令，不使用工具。"
        })
        assert not answer.isError, answer.content
        final = json.loads(answer.content[0].text)
        assert final["session_id"] == thread and memory in final["reply"]
        check_links(final, proof.parent, thread)
        print(f"PASS: same-session recall; proof file: {proof}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--project", help="Check desktop links for existing sessions without a model call")
    options = parser.parse_args()
    asyncio.run(verify(options.live, options.project))
