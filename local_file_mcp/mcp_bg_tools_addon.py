"""@failureMode fail-closed: shared durable execution and bounded content search."""
from pathlib import Path
import json
import os
import re
import subprocess
import sys
import time
from mcp.types import ToolAnnotations
from mcp_runtime import JobStore, is_link_or_reparse, silent_kwargs

def register_bg_tools(mcp,resolve_path,jobs_dir,execute=None,store_getter=None,secret_guard=None):
    jobs_dir=Path(jobs_dir)
    store_getter=store_getter or (lambda:JobStore(jobs_dir))
    readonly=ToolAnnotations(readOnlyHint=True,destructiveHint=False,idempotentHint=True,openWorldHint=False)
    write=ToolAnnotations(readOnlyHint=False,destructiveHint=True,idempotentHint=True,openWorldHint=True)

    @mcp.tool(annotations=write)
    def run_background(command: str,cwd: str='',name: str='',shell: str='cmd') -> dict:
        """静默后台执行，返回持久job_id。相同name/参数复用包括已完成结果；新实验用新name。
        shell可选cmd/powershell/bash。用job_status和job_log查询，服务重启后仍可查。
        """
        if execute is not None:return execute(command,cwd=cwd,shell=shell,job_name=name,background=True)
        work=resolve_path(cwd or '.')
        row,reused=store_getter().submit(command,work,shell,name,Path(__file__).with_name('local_job_runner.py'))
        return {**store_getter().response(row,4096),'reused':reused}

    @mcp.tool(annotations=readonly)
    def job_status(job_id: str) -> dict:
        """只读查询持久任务。SUCCEEDED/FAILED有退出回执；执行体丢失为UNKNOWN，不会自动重跑。"""
        store=store_getter();row=store.get(job_id)
        return {**store.response(row,4096),'status':row['state'].lower(),'returncode':row['exit_code']}

    @mcp.tool(annotations=readonly)
    def job_log(job_id: str,tail: int=100,grep: str='',offset: int=0,limit: int=200) -> dict:
        """读取持久任务日志尾部16KiB窗口。grep/offset/limit仅作用于此窗口；大日志明确truncated。"""
        return store_getter().logs(job_id,tail,grep,offset,limit)

    @mcp.tool(annotations=readonly)
    def grep_files(root: str,pattern: str,max_results: int=50,file_pattern: str='*.py') -> dict:
        """有界正则内容搜索。统一路径/机密检查；独立静默进程匹配，超时返回incomplete。"""
        import fnmatch
        base=resolve_path(root)
        if not base.is_dir():raise ValueError('root must be a directory')
        if len(pattern)>1000:raise ValueError('pattern exceeds 1000 characters')
        re.compile(pattern)
        skip={'.git','node_modules','__pycache__','.venv','venv','.local-mcp-backups','.local-mcp-trash','.local-jobs','.locks','backups'}
        paths=[];incomplete=False;deadline=time.monotonic()+20
        for directory,dirs,files in os.walk(base,followlinks=False):
            dirs[:]=[d for d in dirs if d not in skip and not is_link_or_reparse(Path(directory,d))]
            for name in files:
                if time.monotonic()>deadline or len(paths)>=20000:incomplete=True;break
                if not fnmatch.fnmatch(name,file_pattern):continue
                path=Path(directory,name)
                try:
                    checked=resolve_path(root.rstrip('/\\')+'/'+path.relative_to(base).as_posix())
                    if secret_guard:secret_guard(checked,'grep')
                    if checked.stat().st_size<=2*1024*1024:paths.append(str(checked))
                    else:incomplete=True
                except (OSError,ValueError):incomplete=True
            if time.monotonic()>deadline or len(paths)>=20000:incomplete=True;break
        remaining=deadline-time.monotonic()
        if remaining<=0:return {'hits':[],'truncated':True,'incomplete':True,'reason':'scan deadline'}
        worker=Path(__file__).with_name('mcp_search_worker.py')
        try:
            result=subprocess.run([sys.executable,str(worker)],input=json.dumps({'paths':paths,'pattern':pattern,'limit':max(1,min(int(max_results),200))}).encode(),
                capture_output=True,timeout=remaining,**silent_kwargs())
        except subprocess.TimeoutExpired:return {'hits':[],'truncated':True,'incomplete':True,'reason':'regex/search deadline'}
        if result.returncode!=0:raise RuntimeError('Search worker failed: '+result.stderr.decode('utf-8','replace')[:300])
        data=json.loads(result.stdout);data['incomplete']=incomplete or data['truncated'];data['root']=str(base);data['pattern']=pattern
        return data

    return {'run_background':run_background,'job_status':job_status,'job_log':job_log,'grep_files':grep_files}
