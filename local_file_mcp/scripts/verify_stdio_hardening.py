"""@failureMode fail-closed: isolated actual MCP protocol, restart and job continuity."""
import argparse
import asyncio
from datetime import timedelta
import io
import json
import logging
from pathlib import Path
import sys
import tempfile
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from protocol_fixture import SDK_MAJOR, build_fixture, unpack

async def verify(base, *, check_background=True):
    bundle, root, env = build_fixture(base)
    if check_background:
        (bundle/'access-policy.json').write_text(json.dumps({'local_workdirs':'all_roots','local_commands':'unrestricted'}))
    (root/'hello.py').write_text('print("protocol hit")\n',encoding='utf-8')
    (root/'.env').write_text('TOKEN=fixture_only\n')
    params=StdioServerParameters(command=sys.executable,args=[str(bundle/'server_plus.py')],env=env,cwd=bundle)
    # The client must allow the Windows process broker to finish its own timeout
    # and report a launch error before the protocol deadline expires.
    timeout = 45.0 if SDK_MAJOR >= 2 else timedelta(seconds=45)
    diagnostics=io.StringIO();handler=logging.StreamHandler(diagnostics)
    logger=logging.getLogger('mcp.client.stdio');logger.addHandler(handler)
    command=f'"{sys.executable}" -c "import time; time.sleep(2); print(42)"'
    stderr_path = base / 'stderr.log'
    first = None
    job_checks = {'background_job_checked': check_background}
    try:
        with stderr_path.open('w', encoding='utf-8') as stderr:
            async with stdio_client(params,errlog=stderr) as (reader,writer):
                async with ClientSession(reader,writer,read_timeout_seconds=timeout) as client:
                    await client.initialize();tools=await client.list_tools()
                    if check_background:
                        first=unpack(await client.call_tool('run_background',{'command':command,'cwd':'main','name':'protocol-persist'}))
                        assert first['state'] in {'STARTING','RUNNING'}
                    read=unpack(await client.call_tool('read_file',{'path':'hello.py'}));assert 'protocol hit' in read['content']
                    grep=unpack(await client.call_tool('grep_files',{'root':'main','pattern':'protocol hit'}));assert len(grep['hits'])==1,grep
                    secret=unpack(await client.call_tool('grep_files',{'root':'main','pattern':'TOKEN','file_pattern':'*'}));assert not secret['hits'],secret
            # Reconnect to a new server process with the same fixture directory.
            async with stdio_client(params,errlog=stderr) as (reader,writer):
                async with ClientSession(reader,writer,read_timeout_seconds=timeout) as client:
                    await client.initialize()
                    if first is None:
                        read = unpack(await client.call_tool('read_file', {'path': 'hello.py'}))
                        assert 'protocol hit' in read['content']
                    else:
                        for _ in range(60):
                            status=unpack(await client.call_tool('job_status',{'job_id':first['job_id']}))
                            if status['state'] in {'SUCCEEDED','FAILED','UNKNOWN'}:break
                            await asyncio.sleep(.1)
                        assert status['state']=='SUCCEEDED' and status['exit_code']==0,status
                        log=unpack(await client.call_tool('job_log',{'job_id':first['job_id']}));assert '42' in log['log'],log
                        retry=unpack(await client.call_tool('run_background',{'command':command,'cwd':'main','name':'protocol-persist'}))
                        assert retry['job_id']==first['job_id'] and retry['reused'] and retry['state']=='SUCCEEDED',retry
                        job_checks.update(background_survived_stdio_restart=True,
                                          completed_retry_reused=True, exit_code=status['exit_code'])
        assert not diagnostics.getvalue(),diagnostics.getvalue()
        events=[json.loads(line) for line in (bundle/'session-events.jsonl').read_text().splitlines()]
        assert sum(e.get('method')=='initialize' for e in events)==2
        assert any(e.get('method')=='tools/call' and e['initialized'] for e in events)
        return {'initialized_twice':True,'tool_count':len(tools.tools),'grep_found_expected_file':True,
            'grep_secret_guard':True,'session_trace_verified':True,'parser_diagnostics':diagnostics.getvalue(),
            **job_checks}
    except Exception:
        if stderr_path.is_file():
            with stderr_path.open('rb') as stderr:
                stderr.seek(max(0, stderr_path.stat().st_size - 4000))
                sys.stderr.write(stderr.read().decode('utf-8', errors='replace'))
        raise
    finally:logger.removeHandler(handler)

if __name__=='__main__':
    parser = argparse.ArgumentParser(description='Check the local MCP server over stdio.')
    parser.add_argument('--file-tools-only', action='store_true',
                        help='Check file tools and reconnect without starting a background worker.')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='mcp-stdio-check-') as temp:
        print(json.dumps(asyncio.run(verify(Path(temp), check_background=not args.file_tools_only))))
