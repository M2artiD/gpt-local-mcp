"""@failureMode fail-closed — all mutations use a temporary fixture."""
import asyncio
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

PROJECT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT))
import mcp_bg_tools_addon as addon
from mcp_runtime import CORE_SOURCE_FILES, source_digest

class Hardening(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='mcp-hardening-')
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name);self.root=self.base/'workspace';self.root.mkdir()
        self.home = self.base / 'home'
        self.home.mkdir()
        env = {
            'USERPROFILE': str(self.home), 'HOME': str(self.home),
            'APPDATA': str(self.home / 'appdata'), 'LOCALAPPDATA': str(self.home / 'local'),
            'LOCAL_MCP_SSH_HOSTS': '', 'LOCAL_MCP_ROOTS': '', 'LOCAL_MCP_ROOT': '',
        }
        environment = patch.dict(os.environ, env)
        environment.start()
        self.addCleanup(environment.stop)
        self.config=self.base/'config';self.config.mkdir()
        (self.config/'roots.txt').write_text(f'main={self.root}',encoding='utf-8')
        (self.config/'local-workdirs.txt').write_text(str(self.root),encoding='utf-8')
        (self.config/'access-policy.json').write_text(json.dumps({'profile':'trusted-owner','ssh_hosts':'configured','local_workdirs':'all_roots','local_commands':'unrestricted'}))
        for n in CORE_SOURCE_FILES:
            if (PROJECT/n).exists():shutil.copy2(PROJECT/n,self.config/n)
        spec=importlib.util.spec_from_file_location('tested_server',PROJECT/'server_plus.py')
        self.s=importlib.util.module_from_spec(spec);spec.loader.exec_module(self.s)
        self.s.CONFIG_DIR=self.config;self.s.LOCAL_JOBS_DIR=self.base/'jobs';self.s.AUDIT_PATH=str(self.base/'audit.jsonl')
        self.s.STRICT=True;self.s.ALLOW_SECRETS=False
        self.s.mcp.source_digest=source_digest(self.config)

    def exec(self,cmd,name='test',**kwargs):
        return self.s.local_exec(cmd,cwd='main',shell='cmd',job_name=name,timeout_s=5,**kwargs)

    def test_completed_request_returns_original_receipt(self):
        a=self.exec('echo tick>>count.txt');b=self.exec('echo tick>>count.txt')
        self.assertEqual(len((self.root/'count.txt').read_text().splitlines()),1)
        self.assertEqual(a['job'],b['job'])

    def test_same_name_different_command_is_rejected(self):
        self.exec('echo first')
        with self.assertRaises(ValueError):self.exec('echo second')

    def test_concurrent_same_request_launches_once(self):
        with ThreadPoolExecutor(3) as ex:
            results=list(ex.map(lambda _:self.exec('echo tick>>count.txt'),range(3)))
        self.assertTrue(all(x['exit_code']==0 for x in results))
        self.assertEqual(len((self.root/'count.txt').read_text().splitlines()),1)

    def test_local_failure_has_exit_code(self):
        r=self.exec('exit 7');self.assertFalse(r['ok']);self.assertEqual(r['exit_code'],7)

    def test_status_survives_new_store_instance(self):
        r=self.exec('echo done');self.assertEqual(self.s.job_status(r['job'])['state'],'SUCCEEDED')

    def test_status_is_bounded_and_can_recover_log(self):
        from mcp_runtime import JobStore
        command=f'"{sys.executable}" -c "print(\'Z\'*16000)"'
        first=self.exec(command,name='recover-large')
        self.assertEqual(first['exit_code'],0)
        # A recreated store simulates reconnecting from another conversation.
        status=JobStore(self.s.LOCAL_JOBS_DIR).get(first['job'])
        bounded=JobStore(self.s.LOCAL_JOBS_DIR).response(status,4096)
        self.assertTrue(bounded['truncated'])
        self.assertLessEqual(len(bounded['stdout'].encode()),4096)
        self.assertEqual(first['job'],bounded['job_id'])
        recovered=self.s.job_log(first['job'],tail=2)
        self.assertIn('ZZZZ',recovered['log'])
        replay=self.exec(command,name='recover-large')
        self.assertTrue(replay['reused'])
        self.assertEqual(replay['job'],first['job'])

    def test_log_paths_are_rejected(self):
        with self.assertRaises(ValueError):self.s.job_log('../outside')

    def test_ssh_capture_is_bounded(self):
        from mcp_runtime import run_bounded,silent_kwargs
        r=run_bounded([sys.executable,'-c',"import sys; print('A'*100000); print('B'*100000,file=sys.stderr)"],timeout=5,limit=128,**silent_kwargs())
        self.assertEqual(r.returncode,0);self.assertTrue(r.stdout_truncated and r.stderr_truncated)
        self.assertLessEqual(len(r.stdout),128);self.assertLessEqual(len(r.stderr),128)

    def test_output_truncation_is_visible(self):
        command=f'"{sys.executable}" -c "print(\'A\'*1000)"'
        with patch.object(self.s,'MAX_SSH_OUTPUT',128):r=self.exec(command)
        self.assertEqual(r['exit_code'],0)
        self.assertTrue(r['truncated']);self.assertLessEqual(len(r['stdout'].encode()),128)

    def test_shell_child_has_no_console(self):
        if os.name!='nt':self.skipTest('Windows only')
        command=f'"{sys.executable}" -c "import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())"'
        self.assertEqual(self.exec(command)['stdout'].strip(),'0')

    def test_powershell_child_has_no_console(self):
        if os.name!='nt':self.skipTest('Windows only')
        command=f"& '{sys.executable}' -c 'import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())'"
        r=self.s.local_exec(command,cwd='main',shell='powershell',job_name='ps-console',timeout_s=8)
        self.assertEqual(r['exit_code'],0);self.assertEqual(r['stdout'].strip(),'0')

    def test_copy_failure_preserves_existing_destination(self):
        (self.root/'src').write_text('new');(self.root/'dst').write_text('original')
        real=self.s.shutil.copy2
        def failing(source,destination,*args,**kwargs):
            if '.local-mcp-backups' in str(destination):return real(source,destination,*args,**kwargs)
            Path(destination).write_text('partial');raise OSError('injected interrupted copy')
        with patch.object(self.s.shutil,'copy2',side_effect=failing):
            with self.assertRaises(OSError):self.s.copy_file('src','dst',overwrite=True)
        self.assertEqual((self.root/'dst').read_text(),'original')

    def test_move_failure_preserves_existing_destination(self):
        (self.root/'src').write_text('new');(self.root/'dst').write_text('original')
        with patch.object(self.s.shutil,'move',side_effect=PermissionError('injected')),patch.object(self.s.os,'replace',side_effect=PermissionError('injected')):
            with self.assertRaises(OSError):self.s.move_file('src','dst',overwrite=True)
        self.assertEqual((self.root/'dst').read_text(),'original');self.assertTrue((self.root/'src').exists())

    def test_all_configured_ssh_aliases_are_discovered(self):
        home=self.home;(home/'.ssh').mkdir(parents=True)
        (home/'.ssh/config').write_text('Host machine-a\n  HostName HOST\nInclude extra.conf\nHost *\n  BatchMode yes\n')
        (home/'.ssh/extra.conf').write_text('Host machine-b machine-c\n  HostName HOST\n')
        with patch.object(Path,'home',return_value=home):
            self.assertTrue({'machine-a','machine-b','machine-c'}<=set(self.s._ssh_allowlist()))

    def test_all_roots_are_valid_command_workdirs(self):
        restricted=self.root/'restricted';restricted.mkdir()
        (self.config/'local-workdirs.txt').write_text(str(restricted))
        self.assertEqual(self.exec('echo allowed')['exit_code'],0)

    def test_clean_configuration_disables_command_and_account_tools(self):
        (self.config / 'access-policy.json').unlink()
        with self.assertRaisesRegex(ValueError, '(?i)disabled|禁用'):
            self.exec('echo unreachable')
        self.assertEqual(self.s.ssh_list_hosts()['allowed_hosts'], [])
        with patch.object(self.s, '_tunnel_profile', side_effect=AssertionError('account profile accessed')):
            self.assertFalse(self.s.accounts_status()['enabled'])

    def test_empty_roots_does_not_fall_back_to_stale_environment(self):
        (self.config/'roots.txt').write_text('')
        with patch.dict(os.environ,{'LOCAL_MCP_ROOTS':'stale=F:\\'}):
            with self.assertRaises(ValueError):self.s.list_roots()

    def test_unreadable_config_does_not_fall_back(self):
        original=Path.read_text
        def denied(path,*args,**kwargs):
            if path==self.config/'roots.txt':raise PermissionError('injected')
            return original(path,*args,**kwargs)
        with patch.object(Path,'read_text',denied):
            with self.assertRaises(ValueError):self.s.list_roots()

    def test_runtime_identity_and_config_digest_are_shared(self):
        a=self.s.workspace_info();b=self.s.list_roots();c=self.s.ssh_list_hosts()
        self.assertEqual(a['runtime']['instance_id'],b['runtime']['instance_id'])
        self.assertEqual(a['runtime']['config_digest'],c['runtime']['config_digest'])
        self.assertEqual(a['roots'],b['roots'])

    def test_backend_sets_mcp_runtime_environment(self):
        backend=(PROJECT/'backend_service.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("$env:MCP_STDIO_SEND_INITIALIZED_NOTIFICATION = 'true'",backend)
        self.assertIn("$env:MCP_MAX_CONCURRENT_REQUESTS = '20'",backend)

    def test_backend_runtime_is_switchable_and_process_selector_is_port_scoped(self):
        backend=(PROJECT/'backend_service.ps1').read_text(encoding='utf-8-sig')
        selector=(PROJECT/'mcp_service_process.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('mcp-backend-runtime.txt',backend)
        self.assertIn("@('auto','v1','v2')",backend)
        self.assertIn('mcp2-venv',backend)
        self.assertIn('Get-NetTCPConnection -State Listen -LocalPort 18181',selector)
        self.assertIn('ParentProcessId',selector)
        self.assertIn('$seen',selector)

    def test_loopback_http_transport_has_independent_backend_supervisor(self):
        entry=(PROJECT/'mcp_http_server.py').read_text(encoding='utf-8')
        service=(PROJECT/'tunnel_service.ps1').read_text(encoding='utf-8-sig')
        backend=(PROJECT/'backend_service.ps1').read_text(encoding='utf-8-sig')
        selector=(PROJECT/'mcp_service_process.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("host = '127.0.0.1'",entry)
        self.assertIn("transport=\"streamable-http\"",entry)
        self.assertIn("$BackendTaskName = 'LocalFileMCP-Backend'",service)
        self.assertIn('Start-LocalMcpHttp',backend)
        self.assertIn('Start-AgentDockOuter',backend)
        self.assertNotIn('Stop-LocalMcpHttp',service)
        self.assertNotIn('Stop-AgentDockOuter',service)
        self.assertIn('Get-LocalMcpHttpProcess',selector)

    def test_restart_waits_for_operational_channel_not_just_health(self):
        helper=(PROJECT/'service_restart_helper.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('/readyz',helper)
        self.assertIn('probe_status',helper)
        self.assertIn('$stableChecks -ge 3',helper)
        self.assertNotIn('stopping HTTP MCP',helper)
        self.assertIn('Get-LocalMcpTunnelSupervisorProcess',helper)
        self.assertNotIn('Stop-ScheduledTask -TaskName $TaskName',helper)

    def test_supervisors_are_single_instance(self):
        backend=(PROJECT/'backend_service.ps1').read_text(encoding='utf-8-sig')
        tunnel=(PROJECT/'tunnel_service.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('LocalFileMCP-BackendSupervisor',backend)
        self.assertIn('LocalFileMCP-TunnelSupervisor',tunnel)

    def test_profile_setup_routes_through_agentdock_http_transport(self):
        setup=(PROJECT/'setup_profile.ps1').read_text(encoding='utf-8-sig')
        template=(PROJECT/'config/pinned-mcp-profile.example.yaml').read_text(encoding='utf-8-sig')
        self.assertIn('pinned-mcp-profile.example.yaml',setup)
        self.assertIn('http://127.0.0.1:18765/mcp',template)
        self.assertNotIn('mcp.commands',template)

    def test_backup_failure_prevents_overwrite(self):
        p=self.root/'file.txt';p.write_text('original')
        with patch.object(self.s.shutil,'copy2',side_effect=PermissionError('injected')):
            with self.assertRaises(OSError):self.s.create_file('file.txt','changed',overwrite=True)
        self.assertEqual(p.read_text(),'original')

    def test_audit_failure_is_visible(self):
        with patch.object(self.s,'AUDIT_PATH',str(self.base/'absent/audit')):
            with contextlib.redirect_stderr(io.StringIO()):r=self.s.create_file('file.txt','x')
        self.assertTrue(r.get('warnings'))

    def test_concurrent_edits_keep_both_changes(self):
        p=self.root/'file.txt';p.write_text('A=0\nB=0\n')
        with ThreadPoolExecutor(2) as ex:
            futures=[ex.submit(self.s.edit_file,'file.txt',a,b) for a,b in [('A=0','A=1'),('B=0','B=1')]]
            [f.result() for f in futures]
        self.assertEqual(p.read_text(),'A=1\nB=1\n')

    def test_stale_edit_hash_rejected(self):
        (self.root/'file.txt').write_text('x')
        with self.assertRaises(ValueError):self.s.edit_file('file.txt','x','y',expected_sha256='0'*64)

    def test_edit_write_limit_enforced(self):
        (self.root/'file.txt').write_text('x')
        with patch.object(self.s,'MAX_WRITE_BYTES',8):
            with self.assertRaises(ValueError):self.s.edit_file('file.txt','x','y'*100)

    def test_edit_preserves_crlf(self):
        p=self.root/'file.txt';p.write_bytes(b'x\r\ny\r\n')
        self.s.edit_file('file.txt','x','z');self.assertEqual(p.read_bytes(),b'z\r\ny\r\n')

    def chunks(self,content,encoding,cap=16):
        (self.root/'file.txt').write_bytes(content.encode(encoding));result=[];pos=0
        with patch.object(self.s,'MAX_RESPONSE_BYTES',cap):
            for _ in range(100):
                r=self.s.read_file('file.txt',start_byte=pos,max_bytes=cap,encoding=encoding)
                result.append(r['content'])
                if r['eof']:return ''.join(result)
                self.assertGreater(r['next_byte'],pos);pos=r['next_byte']
        self.fail('cursor did not terminate')

    def test_gb18030_pagination_is_lossless(self):self.assertEqual(self.chunks('中'*20,'gb18030'),'中'*20)
    def test_utf8_pagination_is_lossless(self):self.assertEqual(self.chunks('中'*20,'utf-8',4),'中'*20)
    def test_utf16_pagination_is_lossless(self):self.assertEqual(self.chunks('中'*20,'utf-16',16),'中'*20)
    def test_default_utf8_detection_stays_stable(self):
        p=self.root/'file.txt';p.write_text('中'*6,encoding='utf-8');out='';pos=0
        for _ in range(20):
            r=self.s.read_file('file.txt',start_byte=pos,max_bytes=4);out+=r['content'];pos=r['next_byte']
            if r['eof']:break
        self.assertEqual(out,'中'*6)

    def test_base64_content_respects_response_cap(self):
        (self.root/'binary').write_bytes(b'\x00'*100)
        with patch.object(self.s,'MAX_RESPONSE_BYTES',24):r=self.s.read_file('binary',allow_binary=True)
        self.assertLessEqual(len(r['content'].encode()),24)

    def test_search_scan_limit_is_visible(self):
        for i in range(3):(self.root/f'{i}.txt').write_text('x')
        with patch.object(self.s,'SEARCH_MAX_FILES',1):r=self.s.search_files('absent','main')
        self.assertTrue(r['limited'])

    def test_walk_limit_is_visible(self):
        for i in range(3):(self.root/f'{i}.txt').write_text('x')
        with patch.object(self.s,'WALK_MAX_ENTRIES',1):r=self.s.list_files('main')
        self.assertTrue(r['truncated_or_limited'])

    def test_slow_tool_does_not_block_control_loop(self):
        (self.root/'file.txt').write_text('x');original=self.s._read_bytes
        def slow(*a,**kw):time.sleep(.3);return original(*a,**kw)
        async def run():
            started=time.monotonic();times=[]
            async def heartbeat():await asyncio.sleep(.05);times.append(time.monotonic()-started)
            with patch.object(self.s,'_read_bytes',slow):
                await asyncio.gather(self.s.mcp.call_tool('read_file',{'path':'file.txt'}),heartbeat())
            return times[0]
        self.assertLess(asyncio.run(run()),.2)

    def test_partial_remote_log_is_not_complete(self):
        with patch.object(self.s,'_ssh_allowlist',lambda:['HOST']),patch.object(self.s,'_ssh_run_checked',return_value={'ok':False,'phase':'run','stdout':'STATE=RUNNING\n','stderr':'cut'}):
            r=self.s.read_remote_log('HOST',path='~/.mcp-jobs/test.log')
        self.assertFalse(r['ok']);self.assertTrue(r.get('partial'))

if __name__=='__main__':unittest.main()
