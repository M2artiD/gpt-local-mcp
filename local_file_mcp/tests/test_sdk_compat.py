"""Regression tests for MCP SDK lifecycle and outer/inner deadline invariants."""
import asyncio
import json
from importlib.metadata import version
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

import server_plus
from mcp.types import ErrorData

ROOT=Path(__file__).resolve().parents[1]


class SDKCompatTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows AgentDock integration')
    def test_agentdock_deadline_has_margin_over_sync_ssh_budget(self):
        with tempfile.TemporaryDirectory(prefix='mcp-registry-') as temp:
            fixture = Path(temp)
            for name in ('common.ps1', 'configure.ps1'):
                shutil.copyfile(ROOT / 'agentdock' / name, fixture / name)
            env = dict(os.environ, APPDATA=temp, LOCALAPPDATA=temp, USERPROFILE=temp, HOME=temp)
            env.pop('AGENTDOCK_BINARY', None)
            env.pop('PSMODULEPATH', None)
            result = subprocess.run(
                ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                 '-File', str(fixture / 'configure.ps1'), '-EnrollHost', '-SkipHealthCheck'],
                cwd=fixture, env=env, capture_output=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            config = json.loads((fixture/'runtime/home/mcp/servers.json').read_text(encoding='utf-8-sig'))
        self.assertEqual(len(config['servers']),1)
        upstream=config['servers'][0]
        self.assertEqual(upstream['name'],'local_file_mcp')
        self.assertEqual(upstream['transport'],'streamable_http')
        self.assertEqual(upstream['url'],'http://127.0.0.1:18181/mcp')
        self.assertEqual(upstream['header_env']['X-Local-MCP-Token'], 'LOCAL_MCP_HTTP_TOKEN')
        self.assertNotIn('local_mcp_token=', upstream['url'])
        margin_ms=upstream['timeout_ms']-server_plus.SSH_SYNC_TIMEOUT_CAP*1000
        self.assertGreaterEqual(margin_ms,15_000)

    def test_interactive_response_windows_are_transport_safe(self):
        self.assertLessEqual(server_plus.MAX_SSH_OUTPUT,16*1024)
        self.assertLessEqual(server_plus.MAX_RESPONSE_BYTES,32*1024)

    def test_session_trace_accepts_v2_plain_message_shape(self):
        from types import SimpleNamespace
        from mcp_session_trace import SessionTrace
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            trace=SessionTrace(tmp,'probe')
            trace.record('in',SimpleNamespace(message=SimpleNamespace(id=7,method='tools/call')))
            row=json.loads((Path(tmp)/'session-events.jsonl').read_text(encoding='utf-8').strip())
            self.assertEqual(row['request_id'],7)
            self.assertEqual(row['method'],'tools/call')

    def test_v1_cancelled_request_does_not_double_respond(self):
        if int(version('mcp').split('.',1)[0]) >= 2:
            self.skipTest('v1-only guard')
        from mcp.shared.session import RequestResponder

        class FakeSession:
            def __init__(self): self.responses=[]
            async def _send_response(self,request_id,response): self.responses.append((request_id,response))

        async def scenario():
            session=FakeSession()
            responder=RequestResponder(1,None,object(),session,lambda _:None)
            with responder:
                await responder.cancel()
                await responder.respond(ErrorData(code=0,message='late result'))
            self.assertEqual(len(session.responses),1)

            clean=FakeSession()
            duplicate=RequestResponder(2,None,object(),clean,lambda _:None)
            with duplicate:
                await duplicate.respond(ErrorData(code=0,message='first'))
                with self.assertRaises(AssertionError):
                    await duplicate.respond(ErrorData(code=0,message='second'))
        asyncio.run(scenario())


if __name__=='__main__': unittest.main()
