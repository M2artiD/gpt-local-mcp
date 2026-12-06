"""@failureMode fail-closed: execute generated POSIX scripts only in isolated HOME."""
import os
from pathlib import Path
import subprocess
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
import mcp_remote_jobs as remote
from mcp_runtime import silent_kwargs

if os.name == 'nt':
    git = shutil.which('git')
    BASH = Path(git).resolve().parents[1] / 'bin/bash.exe' if git else None
else:
    bash = shutil.which('bash')
    BASH = Path(bash) if bash else None

@unittest.skipUnless(BASH and BASH.is_file(),'Bash required for local POSIX execution')
class RemoteJobs(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='mcp-remote-test-')
        self.addCleanup(self.temp.cleanup)
        self.home=Path(self.temp.name)

    def run_script(self,script):
        env=dict(os.environ,HOME=self.home.as_posix(),MSYS_NO_PATHCONV='1')
        env.pop('BASH_ENV', None)
        r=subprocess.run([str(BASH),'--noprofile','--norc','-c',script],env=env,
            cwd=self.home,stdin=subprocess.DEVNULL,capture_output=True,timeout=10,**silent_kwargs())
        return remote.parse({'ok':r.returncode==0,'stdout':r.stdout.decode('utf-8','replace'),'stderr':r.stderr.decode('utf-8','replace')})

    def complete(self,name):
        for _ in range(60):
            r=self.run_script(remote.query(f'~/.mcp-jobs/{name}.log'))
            if r['state'] in {'SUCCEEDED','FAILED'}:return r
            time.sleep(.05)
        self.fail('No terminal receipt: '+str(r))

    def test_completed_remote_request_does_not_repeat(self):
        name,script=remote.launcher('echo tick >> "$HOME/count.txt"; echo done','once')
        self.run_script(script);self.assertEqual(self.complete(name)['exit_code'],0)
        self.assertTrue(self.run_script(script)['reused'])
        self.assertEqual((self.home/'count.txt').read_text().splitlines(),['tick'])

    def test_remote_exit_failure_is_durable(self):
        name,script=remote.launcher('echo failure; exit 7','failed')
        self.run_script(script);r=self.complete(name)
        self.assertFalse(r['ok']);self.assertEqual(r['state'],'FAILED');self.assertEqual(r['exit_code'],7)

    def test_remote_concurrent_submission_runs_once(self):
        name,script=remote.launcher('echo tick >> "$HOME/count.txt"; sleep 0.2','concurrent')
        with ThreadPoolExecutor(3) as pool:list(pool.map(lambda _:self.run_script(script),range(3)))
        self.complete(name);self.assertEqual((self.home/'count.txt').read_text().splitlines(),['tick'])

    def test_remote_name_conflict_cannot_execute(self):
        name,script=remote.launcher('echo first','conflict');self.run_script(script);self.complete(name)
        r=self.run_script(remote.launcher('touch "$HOME/should-not-exist"','conflict')[1])
        self.assertFalse(r['ok']);self.assertFalse((self.home/'should-not-exist').exists())

    def test_remote_lost_receipt_is_unknown_and_no_replay(self):
        name,fp=remote.identity('echo unexpected','lost')
        claim=self.home/'.mcp-jobs'/f'{name}.claim';claim.mkdir(parents=True)
        (claim/'fingerprint').write_text(fp)
        r=self.run_script(remote.launcher('echo unexpected',name)[1])
        self.assertEqual(r['state'],'UNKNOWN');self.assertFalse(r['ok'])
        self.assertFalse((self.home/'.mcp-jobs'/f'{name}.pid').exists())

    def test_path_spaces_and_shell_syntax_are_literal(self):
        file=self.home/'file space; touch BAD.log';file.write_text('read literal\n')
        r=self.run_script(remote.query(file.as_posix()))
        self.assertEqual(r['output'].strip(),'read literal');self.assertFalse((self.home/'BAD.log').exists())

    def test_bad_job_name_is_rejected(self):
        with self.assertRaises(ValueError):remote.launcher('true','../escape')

    def test_missing_end_marker_is_partial(self):
        r=remote.parse({'ok':False,'stdout':'STATE=SUCCEEDED\n---MCP_LOG_START---\nincomplete'})
        self.assertTrue(r['partial']);self.assertEqual(r['state'],'UNKNOWN');self.assertFalse(r['ok'])

if __name__=='__main__':unittest.main()
