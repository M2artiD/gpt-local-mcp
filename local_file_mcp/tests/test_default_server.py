"""Exercise the entry point installed for desktop MCP clients."""
from datetime import timedelta
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from scripts.protocol_fixture import PROJECT, SDK_MAJOR, build_fixture, unpack


class DefaultServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_server_reads_from_configured_workspace(self):
        with tempfile.TemporaryDirectory(prefix="mcp-default-stdio-") as tmp:
            bundle, workspace, env = build_fixture(Path(tmp))
            entry = bundle / "server.py"
            shutil.copyfile(PROJECT / entry.name, entry)
            env["LOCAL_MCP_ROOT"] = str(workspace)

            sample = "第一行\n第二行"
            (workspace / "sample.txt").write_text(sample, encoding="utf-8")
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(entry)],
                env=env,
                cwd=bundle,
            )
            timeout = 20.0 if SDK_MAJOR >= 2 else timedelta(seconds=20)

            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer, read_timeout_seconds=timeout) as client:
                    await client.initialize()
                    names = {tool.name for tool in (await client.list_tools()).tools}
                    self.assertTrue({"workspace_info", "list_files", "read_file"} <= names)
                    self.assertTrue({"local_exec", "ssh_exec"}.isdisjoint(names))

                    info = unpack(await client.call_tool("workspace_info"))
                    self.assertEqual(Path(info["workspace"]), workspace.resolve())
                    file = unpack(await client.call_tool("read_file", {"path": "sample.txt"}))
                    self.assertEqual(file["content"], sample)
