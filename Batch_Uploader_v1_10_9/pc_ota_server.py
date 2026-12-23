"""Deliberately narrow read-only single-image HTTP server for private LAN OTA.

WCS mode remains the default. PC direct mode is an opt-in firmware extension
that provides a local /api/file/<random> file to one or more selected cells.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import ipaddress
from pathlib import Path
import secrets
import socket
import threading
import time
from urllib.request import Request, build_opener, ProxyHandler, HTTPSHandler


def private_ip(value: str) -> str:
    try:
        parsed=ipaddress.IPv4Address(value.strip())
    except (ValueError,ipaddress.AddressValueError) as exc:
        raise ValueError('PC 서버 주소는 10.x / 172.16-31.x / 192.168.x 대역의 IPv4여야 합니다.') from exc
    if not parsed.is_private or parsed.is_loopback or parsed.is_link_local or parsed.is_multicast or parsed.is_unspecified:
        raise ValueError('OTA 다운로드 서버에는 사설 LAN IPv4 주소만 사용할 수 있습니다.')
    # ipaddress's is_private includes other reserved nets. Restrict to RFC1918.
    if not (parsed in ipaddress.IPv4Network('10.0.0.0/8') or
            parsed in ipaddress.IPv4Network('172.16.0.0/12') or
            parsed in ipaddress.IPv4Network('192.168.0.0/16')):
        raise ValueError('OTA 다운로드 서버에는 RFC1918 사설 LAN IPv4만 입력하세요.')
    return str(parsed)


def suggest_pc_ip(broker: str) -> str:
    """Find likely outbound address without sending traffic."""
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sk:
            sk.connect((broker, 11883))
            return private_ip(sk.getsockname()[0])
    except (OSError,ValueError):
        return ''


def verify_app_bin(image: Path) -> tuple[Path,str,int]:
    p=Path(image).resolve()
    if not p.is_file() or p.name.endswith('.merged.bin') or not p.name.endswith('.ino.bin'):
        raise ValueError('OTA에는 Arduino에서 컴파일한 앱 *.ino.bin을 사용하세요. merged.bin/부트로더는 불가합니다.')
    length=p.stat().st_size
    if length<4096 or length>16*1024*1024:
        raise ValueError('BIN 크기가 비정상적입니다. 컴파일 앱 BIN을 확인하세요.')
    with p.open('rb') as f:
        if f.read(1)!=b'\xe9':
            raise ValueError('ESP32 앱 BIN 헤더(0xE9)가 없습니다.')
    h=hashlib.sha256()
    with p.open('rb') as f:
        for chunk in iter(lambda:f.read(256*1024),b''):h.update(chunk)
    return p,h.hexdigest(),length


class _BulkThreadingHTTPServer(ThreadingHTTPServer):
    # 200 Wi-Fi clients may establish TCP nearly simultaneously.
    request_queue_size = 256
    daemon_threads = True
    allow_reuse_address = True


class FirmwareServer:
    """One file, one random path; use stop() to close once clients finish."""
    def __init__(self, image: Path, bind_ip: str, port: int, tls=None, trust=None):
        self.tls=tls;self.trust=trust
        self.image,self.sha256,self.size=verify_app_bin(image)
        self.ip=private_ip(bind_ip)
        if not 1024<=int(port)<=65535:
            raise ValueError('PC HTTP Port는 1024~65535 범위로 입력하세요.')
        self.port=int(port)
        self.path='/api/file/'+secrets.token_hex(20)
        self.server=None
        self.thread=None
        self.downloads=0
        self._mutex=threading.Lock()
        self._active={}
        self._bytes_sent=0
        self._get_count=0
        self._file_mtime_ns=self.image.stat().st_mtime_ns

    @property
    def url(self) -> str:
        return f'{"https" if self.tls else "http"}://{self.ip}:{self.port}{self.path}'

    def probe(self, timeout: float = 4.0) -> int:
        """Check local listener and Content-Length without downloading the BIN.

        Deliberately bypass Windows proxy settings for private LAN addresses.
        This proves the *PC* can access the service, not that ESP Wi-Fi can.
        """
        if not self.server:
            raise ValueError('HTTP 파일 서버가 실행 중이지 않습니다.')
        opener=build_opener(ProxyHandler({}),HTTPSHandler(context=self.trust)) if self.tls else build_opener(ProxyHandler({}))
        with opener.open(Request(self.url, method='HEAD'), timeout=timeout) as response:
            count=int(response.headers.get('Content-Length', '-1'))
            if response.status!=200 or count!=self.size:
                raise ValueError(f'HTTP 파일 검사 실패: 응답 {response.status}, 크기 {count}/{self.size}')
            return count

    def progress_snapshot(self):
        # Count bytes handed to the HTTP socket, not verified on ESP flash.
        with self._mutex:
            return self._bytes_sent,self.downloads,tuple((n,started) for n,started in self._active.values())

    def transfer_snapshot(self):
        """Atomic counters for sequential Controller jobs; socket writes, not ESP flash ACK."""
        with self._mutex:
            return self._get_count,self._bytes_sent,self.downloads,len(self._active)

    def start(self):
        if self.server:return
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def _serve_firmware(self, *, head_only: bool):
                if self.path!=owner.path:
                    self.send_error(404,'Not Found');return
                try:
                    with owner.image.open('rb') as stream:
                        stat=owner.image.stat()
                        if stat.st_size!=owner.size or stat.st_mtime_ns!=owner._file_mtime_ns:
                            self.send_error(409,'Firmware file changed; restart OTA server');return
                        self.send_response(200)
                        self.send_header('Content-Type','application/octet-stream')
                        self.send_header('Content-Length',str(owner.size))
                        self.send_header('Cache-Control','no-store')
                        self.send_header('X-Content-Type-Options','nosniff')
                        self.end_headers()
                        if head_only:return
                        token=object()
                        started=time.monotonic()
                        with owner._mutex:
                            owner._get_count+=1
                            owner._active[token]=(0,started)
                        sent=0
                        try:
                            while buf:=stream.read(64*1024):
                                self.wfile.write(buf)
                                sent+=len(buf)
                                with owner._mutex:
                                    owner._bytes_sent+=len(buf)
                                    owner._active[token]=(sent,started)
                            with owner._mutex:owner.downloads+=1
                        finally:
                            with owner._mutex:owner._active.pop(token,None)
                except (BrokenPipeError,ConnectionResetError):pass
            def do_GET(self):self._serve_firmware(head_only=False)
            def do_HEAD(self):self._serve_firmware(head_only=True)
            def log_message(self, fmt, *args):pass
        self.server=_BulkThreadingHTTPServer((self.ip,self.port),Handler)
        if self.tls:
            try:self.server.socket=self.tls.wrap_socket(self.server.socket,server_side=True)
            except BaseException:self.server.server_close();self.server=None;raise
        self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,name='E-Rack OTA HTTP',daemon=True)
        self.thread.start()

    def request(self, version: str) -> dict:
        if not self.server:
            raise ValueError('먼저 PC HTTP 서버를 시작하세요.')
        # PC OTA now uses the same explicit absolute URL as WCS OTA.
        return {'version':version,'url':self.url,
                'sha256':self.sha256}

    def legacy_request(self, version: str) -> dict:
        """First OTA for v1.9.8 boards: legacy path/port/host/sha256."""
        if not self.server:
            raise ValueError('먼저 PC HTTP 서버를 시작하세요.')
        return {'version':version,'path':self.path,'port':self.port,
                'host':self.ip,'sha256':self.sha256}

    def stop(self):
        if not self.server:return
        srv=self.server;self.server=None
        srv.shutdown();srv.server_close()
        if self.thread:self.thread.join(timeout=3)
        self.thread=None
