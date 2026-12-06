"""@failureMode fail-closed: independent silent runner writes durable terminal receipt."""
import argparse
import os
import subprocess
from mcp_runtime import JobStore, silent_kwargs

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--store',required=True);parser.add_argument('--job',required=True)
    args=parser.parse_args();store=JobStore(args.store);row=store.get(args.job,False)
    if row['state'] not in {'STARTING','RUNNING'}:return
    command=row['command'];shell=row['shell'];env=dict(os.environ)
    env.update(PYTHONIOENCODING='utf-8',PYTHONUTF8='1',GIT_TERMINAL_PROMPT='0',SSH_ASKPASS_REQUIRE='never')
    if shell=='cmd':
        script=store.directory/(row['id']+'.cmd')
        script.write_bytes(('@echo off\r\nchcp 65001 >nul\r\n'+command+'\r\n').encode('utf-8'))
        argv=['cmd','/d','/c',str(script)]
    elif shell in {'bash','sh','gitbash'}:argv=[env.get('LOCAL_MCP_BASH','bash'),'-lc',command]
    else:
        prefix="[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false); $OutputEncoding = [Console]::OutputEncoding; "
        argv=['powershell','-NoLogo','-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-Command',prefix+command]
    try:
        store.running(row['id'])
        with open(store.directory/(row['id']+'.log'),'ab',buffering=0) as output:
            process=subprocess.Popen(argv,cwd=row['cwd'],env=env,stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,close_fds=True,**silent_kwargs())
            store.running(row['id'],process.pid);code=process.wait();os.fsync(output.fileno())
        store.finish(row['id'],code)
    except Exception as exc:
        with open(store.directory/(row['id']+'.log'),'ab') as output:output.write(('\n[runner error] '+type(exc).__name__+': '+str(exc)+'\n').encode('utf-8'))
        store.finish(row['id'],-1,str(exc))

if __name__=='__main__':main()
