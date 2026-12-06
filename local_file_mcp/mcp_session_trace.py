"""Bounded wire diagnostics: method/id/state only; never arguments or result bodies."""
import json
from pathlib import Path
import threading
from anyio.abc import ObjectReceiveStream,ObjectSendStream
from mcp_runtime import now,warn

class SessionTrace:
    def __init__(self,directory,instance_id):
        self.path=Path(directory)/'session-events.jsonl';self.instance_id=instance_id
        self.pending={};self.initialized=False;self.lock=threading.Lock()

    def record(self,direction,item):
        event={'ts':now(),'instance_id':self.instance_id,'direction':direction,'initialized':self.initialized}
        if isinstance(item,Exception):event.update(event='parse_error',error_type=type(item).__name__)
        else:
            message=item.message
            root=getattr(message,'root',message)
            request_id=getattr(root,'id',None);method=getattr(root,'method',None)
            event.update(request_id=request_id,method=method)
            if direction=='in' and method and request_id is not None:
                event['duplicate_inflight_id']=request_id in self.pending
                self.pending[request_id]=method
            if direction=='out' and request_id is not None:
                previous=self.pending.pop(request_id,None);event['request_method']=previous
                error=getattr(root,'error',None)
                if error is not None:event['error_code']=error.code
                if previous=='initialize' and error is None:self.initialized=True
        try:
            with self.lock:
                if self.path.exists() and self.path.stat().st_size>4*1024*1024:
                    self.path.replace(self.path.with_suffix('.jsonl.1'))
                with self.path.open('a',encoding='utf-8') as f:f.write(json.dumps(event,ensure_ascii=True)+'\n')
        except OSError as exc:warn('Session trace write failed: '+type(exc).__name__)

class ReceiveTrace(ObjectReceiveStream):
    def __init__(self,stream,trace):self.stream=stream;self.trace=trace
    async def receive(self):
        value=await self.stream.receive();self.trace.record('in',value);return value
    async def aclose(self):await self.stream.aclose()

class SendTrace(ObjectSendStream):
    def __init__(self,stream,trace):self.stream=stream;self.trace=trace
    async def send(self,value):
        self.trace.record('out',value);await self.stream.send(value)
    async def aclose(self):await self.stream.aclose()
