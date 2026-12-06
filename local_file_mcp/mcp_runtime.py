"""@failureMode fail-closed: durable task identity; UNKNOWN is never auto-relaunched.
Stdlib-only at import time so independent runners do not depend on the MCP SDK.
"""
from __future__ import annotations
import contextlib
import contextvars
import ctypes
import functools
import glob
import hashlib
import inspect
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
import threading
import uuid
from datetime import datetime, timezone

WARNINGS=contextvars.ContextVar('mcp_warnings',default=None)
CALL_CACHE=contextvars.ContextVar('mcp_call_cache',default=None)
TERMINAL={'SUCCEEDED','FAILED','UNKNOWN'}
def now():return datetime.now(timezone.utc).isoformat()

def is_link_or_reparse(path):
    """Handle Windows junctions on Python versions predating Path.is_junction()."""
    try:
        info = Path(path).lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def reject_link_components(path):
    absolute = Path(os.path.abspath(path))
    for part in (*reversed(absolute.parents), absolute):
        if is_link_or_reparse(part):
            raise ValueError('路径不能包含符号链接或 NTFS 目录联接。')


def invalid_windows_component(name):
    if os.name != "nt":
        return False
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return ":" in name or name.endswith((" ", ".")) or PureWindowsPath(name).is_reserved()


def silent_kwargs():
    if os.name!='nt':return {'start_new_session':True}
    info=subprocess.STARTUPINFO();info.dwFlags|=subprocess.STARTF_USESHOWWINDOW;info.wShowWindow=0
    return {'creationflags':subprocess.CREATE_NO_WINDOW,'startupinfo':info}

def spawn_independent(argv,cwd=None):
    """Leave kill-on-close parent jobs; Windows uses the WMI process broker.
    No elevation, prompts or console. A launch failure keeps the durable reservation.
    """
    if os.name!='nt':
        proc=subprocess.Popen(argv,cwd=cwd,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,close_fds=True,**silent_kwargs())
        pid=proc.pid
        threading.Thread(target=proc.wait,daemon=True,name='mcp-independent-reaper').start()
        return pid
    def ps_literal(value):return "'"+str(value).replace("'","''")+"'"
    argv=list(argv)
    gui_python=Path(argv[0]).with_name('pythonw.exe')
    if not gui_python.is_file():raise OSError('pythonw.exe required for silent independent launch')
    argv[0]=str(gui_python)
    commandline=subprocess.list2cmdline([str(x) for x in argv])
    script=("$ErrorActionPreference='Stop';"
        "$si=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property "
        "@{ShowWindow=[uint16]0};"
        "$r=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
        "@{CommandLine="+ps_literal(commandline)+";CurrentDirectory="+ps_literal(cwd or os.getcwd())+
        ";ProcessStartupInformation=$si};"
        "$r | Select-Object ReturnValue,ProcessId | ConvertTo-Json -Compress")
    result=subprocess.run(['powershell','-NoLogo','-NoProfile','-NonInteractive','-Command',script],
        stdin=subprocess.DEVNULL,capture_output=True,timeout=20,**silent_kwargs())
    if result.returncode:raise OSError('Silent independent process broker failed: '+decode(result.stderr)[-400:])
    receipt=json.loads(result.stdout)
    if receipt.get('ReturnValue')!=0 or not receipt.get('ProcessId'):raise OSError('Independent launch denied: '+str(receipt.get('ReturnValue')))
    return int(receipt['ProcessId'])

def warn(message):
    print('[mcp warning] '+message,file=sys.stderr,flush=True)
    target=WARNINGS.get()
    if target is not None:target.append(message)

def policy(config_dir):
    path=Path(config_dir)/'access-policy.json'
    cache=CALL_CACHE.get();key=('policy',str(path))
    if cache is not None and key in cache:return cache[key]
    if not path.exists():return {}
    try:
        data=json.loads(path.read_text(encoding='utf-8-sig'))
        if not isinstance(data,dict):raise ValueError('policy must be an object')
        if cache is not None:cache[key]=data
        return data
    except (OSError,ValueError) as exc:raise ValueError('Invalid access-policy.json; execution denied') from exc

def configured_ssh_hosts(home=None):
    base=(Path(home) if home else Path.home())/'.ssh';seen=set();hosts=[]
    def visit(path):
        key=os.path.normcase(str(path.absolute()))
        if key in seen:return
        if len(seen)>=256:raise ValueError('Too many SSH Include files')
        seen.add(key)
        if not path.is_file():return
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            lex=shlex.shlex(line,posix=True);lex.whitespace_split=True;lex.commenters='#';lex.escape=''
            fields=list(lex)
            if not fields:continue
            directive=fields[0].lower().rstrip('=');values=fields[1:]
            if '=' in fields[0]:directive,first=fields[0].split('=',1);directive=directive.lower();values=[first]+values
            values=[v for v in values if v and v!='=']
            if directive=='host':hosts.extend(h for h in values if h and not h.startswith('-') and not any(c in h for c in '*?![]'))
            elif directive=='include':
                for pattern in values:
                    p=Path(os.path.expandvars(os.path.expanduser(pattern)))
                    if not p.is_absolute():p=base/p
                    for found in sorted(glob.glob(str(p))):visit(Path(found))
    visit(base/'config')
    return list(dict.fromkeys(hosts))

def decode(data):
    for encoding in ['utf-8-sig','gb18030','cp1252']:
        try:return data.decode(encoding)
        except UnicodeDecodeError:pass
    return data.decode('utf-8','replace')

def tail_bytes(path,limit=128*1024):
    try:
        with open(path,'rb') as f:
            f.seek(0,os.SEEK_END);size=f.tell();start=max(0,size-limit);f.seek(start);data=f.read(limit)
        return data,size,start>0
    except FileNotFoundError:return b'',0,False

def run_bounded(argv,timeout,limit=128*1024,capture_output=True,**options):
    """Drain both pipes while retaining only a bounded tail, including on timeout."""
    options.setdefault('stdin',subprocess.DEVNULL)
    process=subprocess.Popen(argv,stdout=subprocess.PIPE,stderr=subprocess.PIPE,**options)
    buffers=[bytearray(),bytearray()];sizes=[0,0];locks=[threading.Lock(),threading.Lock()]
    def drain(pipe,index):
        try:
            while True:
                chunk=pipe.read(65536)
                if not chunk:break
                with locks[index]:
                    sizes[index]+=len(chunk);buffers[index].extend(chunk)
                    if len(buffers[index])>limit:del buffers[index][:-limit]
        finally:pipe.close()
    workers=[threading.Thread(target=drain,args=(pipe,i),daemon=True) for i,pipe in enumerate((process.stdout,process.stderr))]
    for worker in workers:worker.start()
    expired=False
    try:code=process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        expired=True;process.kill();code=process.wait(timeout=2)
    for worker in workers:worker.join(.2)
    with locks[0],locks[1]:out,err=bytes(buffers[0]),bytes(buffers[1]);counts=list(sizes)
    if expired:raise subprocess.TimeoutExpired(argv,timeout,output=out,stderr=err)
    result=subprocess.CompletedProcess(argv,code,out,err)
    result.stdout_truncated=counts[0]>limit;result.stderr_truncated=counts[1]>limit
    result.capture_partial=any(w.is_alive() for w in workers)
    return result

def atomic_json(path,data):
    path=Path(path);tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp')
    try:
        with open(tmp,'w',encoding='utf-8',newline='\n') as f:
            json.dump(data,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        if tmp.exists():tmp.unlink()

def process_identity(pid):
    if not pid:return None
    if os.name=='nt':
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.OpenProcess.argtypes=[ctypes.c_ulong,ctypes.c_int,ctypes.c_ulong];kernel.OpenProcess.restype=ctypes.c_void_p
        kernel.GetProcessTimes.argtypes=[ctypes.c_void_p]+[ctypes.c_void_p]*4
        kernel.GetExitCodeProcess.argtypes=[ctypes.c_void_p,ctypes.c_void_p];kernel.CloseHandle.argtypes=[ctypes.c_void_p]
        handle=kernel.OpenProcess(0x1000,False,int(pid))
        if not handle:return None
        try:
            code=ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle,ctypes.byref(code)) or code.value!=259:return None
            values=[ctypes.c_ulonglong() for _ in range(4)]
            if not kernel.GetProcessTimes(handle,*[ctypes.byref(v) for v in values]):return None
            return str(values[0].value)
        finally:kernel.CloseHandle(handle)
    try:
        text=Path(f'/proc/{int(pid)}/stat').read_text();rest=text[text.rfind(')')+2:].split()
        return None if rest[0]=='Z' else rest[19]
    except OSError:return None

@contextlib.contextmanager
def file_transaction(config_dir,timeout=15):
    """One interprocess mutation lane; readers and command tasks remain independent."""
    root=Path(config_dir)/'.locks';root.mkdir(exist_ok=True,parents=True)
    with open(root/'file-mutations.lock','a+b') as f:
        deadline=time.monotonic()+timeout
        while True:
            try:
                f.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic()>=deadline:raise TimeoutError('File mutation lock timeout')
                time.sleep(.02)
        try:
            # Windows permits locking a byte beyond EOF. Seed a new lock file
            # only while we own that byte, so concurrent first use also waits.
            if os.fstat(f.fileno()).st_size == 0:
                f.write(b'0')
                f.flush()
            yield
        finally:
            f.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(f,fcntl.LOCK_UN)

CORE_SOURCE_FILES = (
    'server_plus.py',
    'mcp_runtime.py',
    'mcp_bg_tools_addon.py',
    'local_job_runner.py',
    'mcp_remote_jobs.py',
    'mcp_http_auth.py',
    'mcp_http_server.py',
    'mcp_http_compat.py',
    'mcp_http_safety.py',
    'mcp_sdk_compat.py',
    'mcp_session_trace.py',
    'mcp_search_worker.py',
)


def source_digest(config_dir):
    """Hash the source set used by the running MCP instance."""
    root = Path(config_dir)
    digest = hashlib.sha256()
    for name in CORE_SOURCE_FILES:
        data = (root / name).read_bytes()
        digest.update(name.encode('utf-8'))
        digest.update(b'\0')
        digest.update(len(data).to_bytes(8, 'big'))
        digest.update(data)
    return digest.hexdigest()


def make_mcp(name,config_getter):
    import anyio
    from mcp_sdk_compat import install_v1_cancellation_response_guard
    install_v1_cancellation_response_guard()
    try:
        from mcp.server.mcpserver import MCPServer as BaseMCP
    except ModuleNotFoundError:
        from mcp.server.fastmcp import FastMCP as BaseMCP
    writes={'create_file','edit_file','copy_file','move_file','create_directory','delete_path','restore_path','empty_trash'}
    class ThreadedMCP(BaseMCP):
        async def run_stdio_async(self):
            from mcp.server.stdio import stdio_server
            from mcp_session_trace import SessionTrace,ReceiveTrace,SendTrace
            trace=SessionTrace(config_getter(),self.instance_id)
            async with stdio_server() as (reader,writer):
                lowlevel=getattr(self,'_lowlevel_server',None) or getattr(self,'_mcp_server')
                await lowlevel.run(ReceiveTrace(reader,trace),SendTrace(writer,trace),
                    lowlevel.create_initialization_options())
        def tool(self,**options):
            def decorate(fn):
                @functools.wraps(fn)
                def direct(*args,**kwargs):
                    messages=[];token=WARNINGS.set(messages)
                    cache_token=CALL_CACHE.set({}) if CALL_CACHE.get() is None else None
                    try:
                        if hasattr(self,'source_consistent') and not self.source_consistent():
                            raise RuntimeError('MCP source drift detected; restart the service before issuing tool calls')
                        runtime=self.runtime_info() if hasattr(self,'runtime_info') else None
                        with file_transaction(config_getter()) if fn.__name__ in writes else contextlib.nullcontext():result=fn(*args,**kwargs)
                        if messages and isinstance(result,dict):result={**result,'warnings':messages}
                        if runtime and isinstance(result,dict):result={**result,'runtime':runtime}
                        return result
                    finally:
                        WARNINGS.reset(token)
                        if cache_token is not None:CALL_CACHE.reset(cache_token)
                @functools.wraps(fn)
                async def dispatch(*args,**kwargs):
                    if not hasattr(self,'_runtime_limiters'):
                        self._runtime_limiters=(anyio.CapacityLimiter(8),anyio.CapacityLimiter(4))
                    control=fn.__name__ in {'job_status','job_log','workspace_info','list_roots','ssh_list_hosts'}
                    return await anyio.to_thread.run_sync(functools.partial(direct,*args,**kwargs),limiter=self._runtime_limiters[int(control)])
                import typing
                hints=typing.get_type_hints(fn);signature=inspect.signature(fn)
                dispatch.__annotations__=hints
                dispatch.__signature__=signature.replace(parameters=[p.replace(annotation=hints.get(p.name,p.annotation)) for p in signature.parameters.values()],return_annotation=hints.get('return',signature.return_annotation))
                self.add_tool(dispatch,**options)
                return direct
            return decorate
    server=ThreadedMCP(name)
    server.instance_id=uuid.uuid4().hex
    server.started_at=now()
    server.source_digest=source_digest(config_getter())
    server.source_files=CORE_SOURCE_FILES
    server.source_consistent=lambda: source_digest(config_getter()) == server.source_digest
    return server

class JobStore:
    def __init__(self,directory):
        self.directory=Path(directory);self.directory.mkdir(parents=True,exist_ok=True);self.db=self.directory/'jobs.sqlite3'
        with file_transaction(self.directory), self.connection() as c:
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, request_key TEXT UNIQUE NOT NULL, fingerprint TEXT NOT NULL,
                command TEXT NOT NULL, cwd TEXT NOT NULL, shell TEXT NOT NULL, state TEXT NOT NULL,
                runner_pid INTEGER, runner_identity TEXT, child_pid INTEGER, exit_code INTEGER,
                submitted_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, error TEXT)''')
    @contextlib.contextmanager
    def connection(self):
        c=sqlite3.connect(self.db,timeout=15);c.row_factory=sqlite3.Row;c.execute('PRAGMA busy_timeout=15000')
        try:
            with c:yield c
        finally:c.close()
    def get(self,identifier,reconcile=True):
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}',str(identifier)) or identifier in {'.','..'}:raise ValueError('Invalid job_id')
        with self.connection() as c:row=c.execute('SELECT * FROM jobs WHERE id=? OR request_key=?',(identifier,identifier)).fetchone()
        if row is None:raise ValueError('Unknown job_id; legacy logs remain available through read_file')
        row=dict(row)
        if reconcile and row['state'] in {'STARTING','RUNNING'}:
            alive=process_identity(row['runner_pid']);expected=row['runner_identity']
            age=(datetime.now(timezone.utc)-datetime.fromisoformat(row['submitted_at'])).total_seconds()
            if (expected and alive!=expected) or (not expected and age>15 and not alive):
                with self.connection() as c:c.execute("UPDATE jobs SET state='UNKNOWN',error=? WHERE id=? AND state IN ('STARTING','RUNNING')",('Runner lost; inspect artifacts before explicitly creating another attempt',row['id']))
                return self.get(row['id'],False)
        return row
    def submit(self,command,cwd,shell,request_key,runner):
        fingerprint=hashlib.sha256(json.dumps([command,str(cwd),shell],ensure_ascii=False).encode()).hexdigest();key=request_key or 'auto_'+fingerprint[:24]
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}',key) or key in {'.','..'}:raise ValueError('Invalid job_name')
        with self.connection() as c:
            c.execute('BEGIN IMMEDIATE');existing=c.execute('SELECT * FROM jobs WHERE request_key=?',(key,)).fetchone()
            if existing:
                if existing['fingerprint']!=fingerprint:raise ValueError('job_name belongs to different command/cwd/shell; use a new name')
                return dict(existing),True
            if (self.directory/(key+'.pid')).exists() or (self.directory/(key+'.log')).exists():raise ValueError('Legacy job exists with this name; inspect it and use a new attempt name')
            jid=uuid.uuid4().hex
            c.execute('INSERT INTO jobs(id,request_key,fingerprint,command,cwd,shell,state,submitted_at) VALUES(?,?,?,?,?,?,?,?)',(jid,key,fingerprint,command,str(cwd),shell,'STARTING',now()))
        try:
            pid=spawn_independent([sys.executable,str(runner),'--store',str(self.directory),'--job',jid])
            identity=process_identity(pid)
            with self.connection() as c:c.execute("UPDATE jobs SET runner_pid=?,runner_identity=? WHERE id=? AND state='STARTING'",(pid,identity,jid))
        except Exception as exc:
            self.finish(jid,-1,'Runner launch failed: '+type(exc).__name__);raise
        return self.get(jid),False
    def running(self,jid,child_pid=None):
        with self.connection() as c:c.execute("UPDATE jobs SET state='RUNNING',runner_pid=?,runner_identity=?,child_pid=?,started_at=? WHERE id=? AND state IN ('STARTING','RUNNING')",(os.getpid(),process_identity(os.getpid()),child_pid,now(),jid))
    def finish(self,jid,code,error=None):
        state='SUCCEEDED' if code==0 else 'FAILED';finished=now()
        with self.connection() as c:c.execute('UPDATE jobs SET state=?,exit_code=?,finished_at=?,error=? WHERE id=?',(state,code,finished,error,jid))
        try:atomic_json(self.directory/(jid+'.done.json'),{'job_id':jid,'state':state,'exit_code':code,'finished_at':finished,'error':error})
        except OSError as exc:
            with self.connection() as c:c.execute('UPDATE jobs SET error=? WHERE id=?',('Terminal receipt is in SQLite; sidecar write failed: '+type(exc).__name__,jid))
    def response(self,row,output_limit=16*1024):
        raw,size,truncated=tail_bytes(self.directory/(row['id']+'.log'),output_limit);body=decode(raw)
        if len(body.encode('utf-8'))>output_limit:body=body.encode('utf-8')[-output_limit:].decode('utf-8','ignore');truncated=True
        return {'ok':row['state'] not in {'FAILED','UNKNOWN'},'state':row['state'],'job':row['id'],'job_id':row['id'],'name':row['request_key'],'pid':row['runner_pid'],'exit_code':row['exit_code'],'cwd':row['cwd'],'shell':row['shell'],'log':str(self.directory/(row['id']+'.log')),'done_marker':str(self.directory/(row['id']+'.done.json')),'stdout':body,'output':body,'truncated':truncated,'log_size_bytes':size,'error':row['error'],'submitted_at':row['submitted_at'],'finished_at':row['finished_at']}
    def logs(self,identifier,tail=100,grep='',offset=0,limit=200):
        row=self.get(identifier);path=self.directory/(row['id']+'.log');cap=16*1024;raw,size,truncated=tail_bytes(path,cap);text=decode(raw)
        if truncated and '\n' in text:text=text.split('\n',1)[1]
        lines=text.splitlines();filtered=[x for x in lines if not grep or grep.casefold() in x.casefold()]
        tail=max(0,min(int(tail),1000));offset=max(0,int(offset));limit=max(1,min(int(limit),1000))
        selected=filtered[-tail:] if tail and not grep and offset==0 else filtered[offset:offset+limit]
        body='\n'.join(selected);encoded=body.encode('utf-8')
        if len(encoded)>cap:body=encoded[:cap].decode('utf-8','ignore');truncated=True
        return {'job_id':row['id'],'state':row['state'],'status':row['state'].lower(),'returncode':row['exit_code'],'log':body,'returned':len(selected),'truncated':truncated,'window_bytes':len(raw),'log_size_bytes':size,'total_lines':None if truncated else len(lines),'matched_in_window':len(filtered),'scope':'tail window; grep and offset apply only within this bounded window'}
