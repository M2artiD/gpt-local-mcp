"""@failureMode fail-closed: durable remote reservation; lost receipts never cause replay.
Remote target requires POSIX shell, bash, nohup and Linux /proc.
"""
import hashlib
import re
import shlex

END='---MCP_LOG_END---'
START='---MCP_LOG_START---'

def quote_path(path):
    if '\x00' in path or '\n' in path or '\r' in path:raise ValueError('Invalid remote path')
    return '"$HOME"/'+shlex.quote(path[2:]) if path.startswith('~/') else shlex.quote(path)

def identity(command,name=''):
    fingerprint=hashlib.sha256(command.encode('utf-8')).hexdigest()
    name=name or 'v2_job_'+fingerprint[:16]
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',name) or name in {'.','..'}:raise ValueError('Invalid log_name')
    return name,fingerprint

def state_function():
    return r'''
state() {
  STATE=UNKNOWN; EXIT_CODE=; P=
  if [ -d "$CLAIM" ] && [ -s "$CLAIM/fingerprint" ]; then
    FP=$(cat "$CLAIM/fingerprint")
    P=$(cat "$BASE.pid" 2>/dev/null)
    if [ -f "$CLAIM/done" ]; then
      EXIT_CODE=$(cat "$CLAIM/done")
      case "$EXIT_CODE" in ''|*[!0-9-]*) STATE=UNKNOWN;;
        0) STATE=SUCCEEDED;; *) STATE=FAILED;; esac
    elif [ -n "$P" ] && [ -d "/proc/$P" ] &&
      tr '\0' ' ' < "/proc/$P/cmdline" 2>/dev/null | grep -qF -- "MCP_JOB=$NAME.$FP"; then
      STATE=RUNNING
    fi
  fi
}
'''

def launcher(command,name=''):
    name,fp=identity(command,name)
    runner='\n'.join([
        f'export MCP_JOB={name}.{fp}',
        'set +e',
        '('+command+'\n)',
        'RC=$?',
        f'CLAIM="$HOME/.mcp-jobs/{name}.claim"',
        'printf "%s\\n" "$RC" > "$CLAIM/done.tmp" && mv -f "$CLAIM/done.tmp" "$CLAIM/done"',
        'exit "$RC"'])
    script='\n'.join([
        'umask 077; mkdir -p "$HOME/.mcp-jobs" || exit 1',
        f'NAME={shlex.quote(name)}; BASE="$HOME/.mcp-jobs/$NAME"; CLAIM="$BASE.claim"',
        state_function(),
        'REUSED=1',
        'if mkdir "$CLAIM" 2>/dev/null; then',
        '  REUSED=0',
        f'  if [ -e "$BASE.pid" ] || [ -e "$BASE.log" ]; then echo STATE=LEGACY; echo {shlex.quote(END)}; exit 2; fi',
        f'  printf "%s\\n" {shlex.quote(fp)} > "$CLAIM/fingerprint" || exit 1',
        f'  printf "%s\\n" {shlex.quote(command)} > "$CLAIM/command" || exit 1',
        f'  nohup bash -lc {shlex.quote(runner)} > "$BASE.log" 2>&1 < /dev/null &',
        '  printf "%s\\n" "$!" > "$BASE.pid"',
        'else',
        f'  if [ ! -s "$CLAIM/fingerprint" ]; then echo STATE=UNKNOWN; echo {shlex.quote(END)}; exit 2; fi',
        f'  if [ "$(cat "$CLAIM/fingerprint" 2>/dev/null)" != {shlex.quote(fp)} ]; then',
        f'    echo STATE=CONFLICT; echo {shlex.quote(END)}; exit 2',
        '  fi',
        'fi',
        'state',
        'printf "STATE=%s\\nEXIT_CODE=%s\\nPID=%s\\nREUSED=%s\\n" "$STATE" "$EXIT_CODE" "$P" "$REUSED"',
        f'echo {shlex.quote(END)}'])
    return name,script

def query(path,lines=80,grep='',wait=0,cap=100*1024):
    base=path[:-4] if path.endswith('.log') else path
    script='\n'.join([
        f'LOG={quote_path(path)}; BASE={quote_path(base)}; CLAIM="$BASE.claim"; NAME=${{BASE##*/}}',
        state_function(),
        f'D={max(0,min(int(wait),60))}; S=$(date +%s)',
        'state',
        'while [ "$STATE" = RUNNING ] && [ $(( $(date +%s) - S )) -lt "$D" ]; do sleep 1; state; done',
        'printf "STATE=%s\\nEXIT_CODE=%s\\nPID=%s\\n" "$STATE" "$EXIT_CODE" "$P"',
        '[ -f "$LOG" ] || { echo LOG_MISSING=1; exit 3; }',
        'printf "LOG_BYTES=%s\\n" "$(wc -c < "$LOG")"',
        f'echo {shlex.quote(START)}',
        f'tail -n {max(1,min(int(lines),400))} -- "$LOG"'+(f' | grep -F -- {shlex.quote(grep[:1000])}' if grep else '')+f' | tail -c {int(cap)}',
        f'printf "\\n%s\\n" {shlex.quote(END)}'])
    return script

def parse(result,cap=100*1024):
    output=result.get('stdout','');header=output.split(START,1)[0]
    fields=dict(re.findall(r'^(STATE|EXIT_CODE|PID|REUSED|LOG_BYTES)=(.*)$',header,re.M))
    complete=output.rstrip().endswith(END)
    state=fields.get('STATE','UNKNOWN') if complete else 'UNKNOWN'
    try:code=int(fields['EXIT_CODE'])
    except (KeyError,ValueError):code=None
    body=output.split(START,1)[1] if START in output else ''
    if complete:body=body.rsplit(END,1)[0]
    body=body.removeprefix('\n').removesuffix('\n')
    raw=body.encode('utf-8');size=int(fields.get('LOG_BYTES','0') or '0')
    return {'ok':bool(result.get('ok')) and complete and state not in {'FAILED','UNKNOWN','CONFLICT','LEGACY'},
        'state':state,'exit_code':code,'pid':fields.get('PID',''),'reused':fields.get('REUSED')=='1',
        'partial':not complete,'output':raw[-cap:].decode('utf-8','ignore'),
        'truncated':size>len(raw) or len(raw)>cap,'log_size_bytes':size,
        'stderr':result.get('stderr','')[-4000:],'phase':result.get('phase'),
        'error':result.get('error') or (None if complete else 'Remote response incomplete; retry same job identity')}
