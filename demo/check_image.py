"""Exercise MCP stdio through Docker after building the synthetic demo image."""

import asyncio
import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def check() -> None:
    # Windows Docker uses the normal installation directories to locate Compose.
    keys = ("ProgramFiles", "ProgramData", "APPDATA", "LOCALAPPDATA", "COMPOSE_PROJECT_NAME")
    params = StdioServerParameters(
        command="docker",
        args=["compose", "run", "--rm", "--no-deps", "-T", "tools"],
        env={key: os.environ[key] for key in keys if key in os.environ},
    )
    async with (
        asyncio.timeout(90),
        stdio_client(params) as (reader, writer),
        ClientSession(reader, writer) as session,
    ):
        await session.initialize()
        tools = (await session.list_tools()).tools
        assert {tool.name for tool in tools} == {
            "search_saved_mail",
            "get_task_evidence",
            "list_pending_changes",
        }
        result = await session.call_tool("list_pending_changes", {})
        assert not result.isError
        print("The isolated MCP container returned the three read-only tools and a pending list.")


if __name__ == "__main__":
    asyncio.run(check())
