"""Bounded, short-lived result coalescing; callers bind live scope and revisions.

No authorization decision is cached. Results are flat SQL values and copied on
return. The caller still performs its normal final live permission/version check.
"""
from collections import OrderedDict
import json
import sqlite3
import threading
import time


class QueryCache:
    def __init__(self,ttl=1,entries=64,bytes_limit=16*1024*1024,flights=32):
        self.ttl=ttl;self.entries=entries;self.bytes_limit=bytes_limit;self.flights=flights
        self.lock=threading.Lock();self.ready=OrderedDict();self.pending={};self.bytes=0

    def read(self,key,load,wait=2):
        with self.lock:
            now=time.monotonic()
            for old,(expires,_,size) in list(self.ready.items()):
                if expires<=now:
                    self.ready.pop(old);self.bytes-=size
            cached=self.ready.get(key)
            if cached:
                self.ready.move_to_end(key)
                return [dict(row) for row in cached[1]]
            flight=self.pending.get(key)
            leader=flight is None
            if leader:
                if len(self.pending)>=self.flights:raise sqlite3.OperationalError('query cache busy')
                flight={'event':threading.Event()};self.pending[key]=flight
        if not leader:
            if not flight['event'].wait(wait) or 'rows' not in flight:
                raise sqlite3.OperationalError('query cache busy')
            return [dict(row) for row in flight['rows']]
        try:
            rows=[dict(row) for row in load()]
            size=len(json.dumps(rows,ensure_ascii=False).encode())
            with self.lock:
                if size<=self.bytes_limit:
                    while self.ready and (len(self.ready)>=self.entries or self.bytes+size>self.bytes_limit):
                        _,(_,_,removed)=self.ready.popitem(last=False);self.bytes-=removed
                    self.ready[key]=(time.monotonic()+self.ttl,rows,size);self.bytes+=size
                flight['rows']=rows
            return [dict(row) for row in rows]
        finally:
            with self.lock:
                self.pending.pop(key,None);flight['event'].set()


library=QueryCache()
