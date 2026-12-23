#!/usr/bin/env python3
"""Self-contained TCP + MQTT 3.1.1 CONNACK diagnostic for the E-Rack test broker.
No paho dependency; tests the actual MQTT handshake, not merely whether TCP is open.
"""
import argparse
import json
import socket
import struct
import uuid
from pathlib import Path

RC={0:'Accepted',1:'Unacceptable protocol version',2:'Identifier rejected',
    3:'Server unavailable',4:'Bad user name or password',5:'Not authorized'}


def _encode_len(value):
    buf=bytearray()
    while True:
        octet=value%128
        value//=128
        if value: octet|=128
        buf.append(octet)
        if not value: return bytes(buf)


def _read_exact(sock,n):
    result=b''
    while len(result)<n:
        packet=sock.recv(n-len(result))
        if not packet: raise ConnectionError('Broker closed TCP before CONNACK')
        result+=packet
    return result


def diagnose(host,port,timeout=3.0):
    result={'host':host,'port':port,'tcp':False,'mqtt':False,'summary':'unknown','reason':''}
    try:
        with socket.create_connection((host,port),timeout=timeout) as sock:
            sock.settimeout(timeout)
            result['tcp']=True
            client_id='erack-diagnostic-'+uuid.uuid4().hex[:12]
            cid=client_id.encode('utf-8')
            variable_header=b'\x00\x04MQTT\x04\x02\x00\x3c'
            payload=struct.pack('!H',len(cid))+cid
            sock.sendall(b'\x10'+_encode_len(len(variable_header)+len(payload))+variable_header+payload)
            head=_read_exact(sock,2)
            if head!=b'\x20\x02':
                raise ValueError('Expected MQTT CONNACK (20 02); got '+head.hex(' '))
            flags,rc=_read_exact(sock,2)
            result['connack_rc']=rc
            result['reason']=RC.get(rc,f'Unknown return code {rc}')
            if rc==0:
                result['mqtt']=True
                result['summary']='MQTT CONNECT ACCEPTED'
                try:sock.sendall(b'\xe0\x00')
                except OSError: pass
            else:
                result['summary']='MQTT CONNECT REJECTED'
                result['reason']+=f' (rc={rc})'
    except (OSError,ValueError,ConnectionError) as exc:
        result['reason']=f'{type(exc).__name__}: {exc}'
        result['summary']='TCP CONNECT FAILED' if not result['tcp'] else 'MQTT HANDSHAKE FAILED'
    return result


def format_results(r):
    return ('Host: {host}:{port}\n'
            'TCP: {tcp}\n'
            'MQTT 3.1.1 (anonymous): {mqtt}\n'
            'Result: {summary}\n'
            'Details: {reason}\n\n'
            'TCP FAILED -> IP, listener or firewall problem.\n'
            'TCP OK / MQTT FAILED -> broker configuration or authentication problem.\n'
            'MQTT OK / Controller DISCONNECTED -> inspect Controller event log/callback.').format(
                **{**r,'tcp':'PASS' if r['tcp'] else 'FAIL', 'mqtt':'PASS' if r['mqtt'] else 'FAIL'})


def main():
    p=argparse.ArgumentParser(description='E-Rack TCP + MQTT 3.1.1 connection diagnostic')
    p.add_argument('--host',default=None)
    p.add_argument('--port',default=None,type=int)
    p.add_argument('--timeout',type=float,default=3.)
    args=p.parse_args()
    settings=Path(__file__).with_name('wcs_settings.json')
    try: cfg=json.loads(settings.read_text(encoding='utf-8'))
    except (OSError,ValueError): cfg={}
    host=args.host or str(cfg.get('broker') or '127.0.0.1')
    port=args.port or int(cfg.get('port') or 11883)
    r=diagnose(host,port,args.timeout)
    print(format_results(r))
    return 0 if r['mqtt'] else 1

if __name__=='__main__':
    raise SystemExit(main())
