"""Opt-in private-LAN OTA. Reuse the Batch Uploader's restricted HTTP server.
A snapshot is served, not a mutable user-selected file. No public HTTP URLs.
"""
import errno
import ssl
import ipaddress
from datetime import datetime, timedelta, timezone
import json
import shutil
import sys
import tempfile
from pathlib import Path

_BATCH = Path(__file__).resolve().parents[1] / 'Batch_Uploader_v1_10_9'
if str(_BATCH) not in sys.path:
    sys.path.append(str(_BATCH))
from pc_ota_server import FirmwareServer, private_ip, suggest_pc_ip, verify_app_bin


def inspect_image(path, version):
    p, digest, size = verify_app_bin(Path(path))
    with p.open('rb') as f:
        header = f.read(36)
    if header[12:14] != b'\x09\x00' or header[32:36] != b'\x32\x54\xcd\xab':
        raise ValueError('ESP32-S3 앱 이미지 헤더 / 앱 설명자 확인 실패 (merged/bootloader 불가)')
    manifest = p.with_suffix('.json')
    verified = False
    if manifest.exists():
        data = json.loads(manifest.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or any(data.get(k) != v for k,v in dict(format=1,filename=p.name,sha256=digest,size=size,version=version).items()):
            raise ValueError('BIN 보관 manifest의 버전 / 파일명 / SHA256 / 크기가 일치하지 않습니다.')
        verified = True
    return p, digest, size, verified


def local_tls(ip,folder):
    """Short-lived per-job self-signed certificate. PC trusts only this cert."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError as exc:raise RuntimeError('로컬 HTTPS OTA에는 cryptography 패키지가 필요합니다. RUN_CONTROLLER.bat로 다시 실행하세요.') from exc
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,ip)])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
          .not_valid_after(now+timedelta(days=1)).add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]),critical=False).sign(key,hashes.SHA256()))
    folder=Path(folder);cp=folder/'cert.pem';kp=folder/'key.pem'
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM));kp.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);ctx.minimum_version=ssl.TLSVersion.TLSv1_2;ctx.load_cert_chain(str(cp),str(kp))
    trust=ssl.create_default_context(cafile=str(cp))
    return ctx,trust

class LocalImage:
    def __init__(self, path, version, ip, first_port=18080, https=False):
        self.source,self.sha256,self.size,self.manifest_verified=inspect_image(path,version)
        self.version=version
        self.ip=private_ip(ip)
        self._temp=tempfile.TemporaryDirectory(prefix='erack-controller-ota-')
        self.server=None
        try:
            snapshot=Path(self._temp.name)/self.source.name
            shutil.copyfile(self.source,snapshot)
            if verify_app_bin(snapshot)[1:]!=(self.sha256,self.size):
                raise ValueError('BIN 복사 중 원본이 변경되었습니다.')
            tls,trust=local_tls(self.ip,self._temp.name) if https else (None,None)
            for port in range(first_port,min(first_port+20,65536)):
                s=FirmwareServer(snapshot,self.ip,port,tls=tls,trust=trust)
                try:s.start()
                except OSError as exc:
                    if exc.errno==errno.EADDRINUSE or getattr(exc,'winerror',None)==10048:continue
                    raise
                self.server=s;break
            if self.server is None:raise ValueError('로컬 HTTP 포트 20개가 이미 사용 중입니다.')
            self.probe()
        except BaseException:
            self.stop();raise
    @property
    def url(self):return self.server.url if self.server else ''
    def probe(self):
        if self.server is None:raise ValueError('로컬 OTA 서버 중지 상태')
        return self.server.probe()
    def request(self,version):
        if version!=self.version or not self.server:raise ValueError('로컬 BIN 목표 버전/서버 불일치')
        return {"version":version,"url":self.url} if self.url.startswith("https://") else self.server.request(version)
    def stop(self):
        if self.server:self.server.stop();self.server=None
        if self._temp:self._temp.cleanup();self._temp=None
