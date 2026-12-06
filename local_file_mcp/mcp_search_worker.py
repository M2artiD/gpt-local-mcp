"""@failureMode fail-closed: subprocess regex worker; parent enforces timeout."""
import json
import os
from pathlib import Path
import re
import sys

def main():
    request=json.load(sys.stdin);pattern=re.compile(request['pattern']);limit=request['limit'];hits=[];truncated=False;used=0
    for name in request['paths']:
        path=Path(name)
        if path.is_symlink() or (hasattr(os.path,'isjunction') and os.path.isjunction(path)):continue
        try:
            with open(path,'rb') as stream:raw=stream.read(2*1024*1024+1)
            if len(raw)>2*1024*1024:truncated=True;continue
            from mcp_runtime import decode
            for line_number,line in enumerate(decode(raw).splitlines(),1):
                if pattern.search(line):
                    hit=f'{path}:{line_number}:{line.strip()[:200]}';used+=len(hit.encode('utf-8'))
                    if used>100*1024:truncated=True;break
                    hits.append(hit)
                    if len(hits)>=limit:truncated=True;break
        except OSError:truncated=True
        if len(hits)>=limit or used>100*1024:break
    print(json.dumps({'hits':hits,'truncated':truncated},ensure_ascii=True))

if __name__=='__main__':main()
