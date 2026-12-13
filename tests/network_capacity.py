#!/usr/bin/env python3
"""One-shot, bounded LAN capacity probe using synthetic bytes, never a production service."""
import argparse
import json
import socket
import time

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--serve',action='store_true')
parser.add_argument('--host',required=True)
parser.add_argument('--port',type=int,default=18794)
parser.add_argument('--token',required=True)
parser.add_argument('--mib',type=int,default=128)
args=parser.parse_args()
if not 1<=args.mib<=256 or len(args.token)!=32 or not args.token.isascii():parser.error('bounded probe requires 32 ASCII token characters and 1..256 MiB')
size=args.mib*2**20
if args.serve:
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);listener.settimeout(60)
        listener.bind((args.host,args.port));listener.listen(1)
        print(json.dumps({'ready':True,'bytes':size}),flush=True)
        connection,_=listener.accept()
        with connection:
            connection.settimeout(30);token=b''
            while len(token)<32:
                part=connection.recv(32-len(token))
                if not part:raise RuntimeError('incomplete probe handshake')
                token+=part
            if token!=args.token.encode():raise RuntimeError('wrong probe identifier')
            block=bytes(range(256))*256
            for offset in range(0,size,len(block)):connection.sendall(block[:min(len(block),size-offset)])
else:
    with socket.create_connection((args.host,args.port),timeout=10) as connection:
        connection.settimeout(30);connection.sendall(args.token.encode());started=time.perf_counter();received=0
        while data:=connection.recv(256*1024):received+=len(data)
        seconds=time.perf_counter()-started
    result={'bytes':received,'seconds':seconds,'mbps':received*8/seconds/1e6,'complete':received==size,'method':'direct LAN TCP synthetic payload; excludes SSH and application'}
    print(json.dumps(result))
    if received!=size:raise RuntimeError('capacity probe truncated')
