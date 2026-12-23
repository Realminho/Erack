"""Opt-in flash diagnostics, isolated esptool versions and safe sector-aligned app chunks."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
import os, re, struct, subprocess, sys

BAUD_CHOICES=(115200,460800,57600,38400,9600)
COMPRESSION_CHOICES=('Default','ON','OFF')
CHUNK_CHOICES=(0,16,32,64,128)
VERSION_CHOICES=('Current','5.6.0','5.1.0')
BASE=Path(__file__).resolve().parent

@dataclass(frozen=True)
class Advanced:
    compression: str='Default'
    chunk_kib: int=0
    version: str='Current'
    def __post_init__(self):
        if self.compression not in COMPRESSION_CHOICES or self.chunk_kib not in CHUNK_CHOICES or self.version not in VERSION_CHOICES:
            raise ValueError('USB 고급 옵션이 올바르지 않습니다.')
    def summary(self):
        return f'esptool={self.version} / 압축={self.compression} / 앱 분할={self.chunk_kib or "OFF"}'+(' KiB' if self.chunk_kib else '')
    def executable(self):
        if self.version=='Current': return sys.executable
        base=BASE/'.esptool_versions'/self.version
        path=base/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
        if not path.is_file(): raise RuntimeError(f'esptool {self.version} 미설치: INSTALL_ESPTOOL_VERSIONS.bat를 먼저 실행하세요.')
        return str(path)
    def check(self):
        exe=self.executable()
        if self.version!='Current':
            opts={'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0)} if os.name=='nt' else {}
            result=subprocess.run([exe,'-c','import importlib.metadata as m; print(m.version("esptool"))'],capture_output=True,text=True,timeout=20,**opts)
            if result.returncode or result.stdout.strip()!=self.version:
                raise RuntimeError(f'esptool {self.version} 설치/버전 검증 실패. 설치 BAT를 다시 실행하세요.')
        return self

_ACTIVE=ContextVar('usb_advanced',default=Advanced())
def current(): return _ACTIVE.get()
@contextmanager
def job(options):
    token=_ACTIVE.set(options or Advanced())
    try: yield
    finally: _ACTIVE.reset(token)

def size_from_flash_id(output):
    m=re.search(r'Detected flash size\s*:\s*(\d+)\s*(KB|MB|GB|KiB|MiB|GiB)\b',output,re.I)
    if not m: raise RuntimeError('Flash 용량 확인 실패: flash-id 결과에서 실제 용량을 읽을 수 없습니다.')
    return int(m[1])*1024**{'k':1,'m':2,'g':3}[m[2][0].lower()]

def sector_end(offset,length): return offset+((length+4095)//4096)*4096

def split_plan(image,nvs,folder,chunk_kib):
    """Only known Arduino split images, not merged images. Snapshot app and validate all ranges before writing."""
    if chunk_kib not in CHUNK_CHOICES[1:]: raise ValueError('분할 크기 오류')
    parts=dict(image.parts)
    if len(parts)!=len(image.parts) or set(parts)!={0,0x8000,0xe000,0x10000}:
        raise ValueError('분할 기록은 bootloader/partition/boot_app0/app 4개 BIN을 가진 Arduino 빌드만 지원합니다. 병합 BIN은 일반 업로드를 선택하세요.')
    table=Path(parts[0x8000]).read_bytes()
    entries=[]
    for pos in range(0,min(len(table),0xc00),32):
        row=table[pos:pos+32]
        if len(row)<32: break
        magic,typ,sub,off,size=struct.unpack_from('<HBBII',row)
        if magic in (0xffff,0xebeb): break
        if magic!=0x50aa or not size or off<0x9000 or off%4096 or size%4096: raise ValueError('파티션 테이블 주소/크기 오류')
        entries.append((off,off+size,typ,sub,row[12:28].split(b'\0')[0]))
    if not entries: raise ValueError('파티션 테이블 없음')
    ordered=sorted(entries)
    if any(a[1]>b[0] for a,b in zip(ordered,ordered[1:])): raise ValueError('파티션 중복')
    app=Path(parts[0x10000]).read_bytes(); off=0x10000
    slot=[e for e in entries if e[0]==off and e[2]==0]
    if not app or app[0]!=0xe9 or len(slot)!=1 or sector_end(off,len(app))>slot[0][1]: raise ValueError('앱 이미지/파티션 크기 검증 실패')
    nv_off,nv_path=nvs[0]; nv_len=Path(nv_path).stat().st_size
    if not any(e[0]==nv_off and e[1]==nv_off+nv_len and e[2:]==(1,2,b'nvs') for e in entries): raise ValueError('NVS 파티션 범위 불일치')
    boot0_len=Path(parts[0xe000]).stat().st_size
    if not any(e[0]==0xe000 and e[2:4]==(1,0) and sector_end(0xe000,boot0_len)<=e[1] for e in entries): raise ValueError('boot_app0 / otadata 범위 불일치')
    ranges=sorted((o,sector_end(o,Path(p).stat().st_size)) for o,p in (*image.parts,*nvs))
    if any(a[1]>b[0] for a,b in zip(ranges,ranges[1:])) or any(a==b for a,b in ranges): raise ValueError('기록 영역 겹침 또는 빈 BIN')
    # Bootloader and partition table cannot erase data partitions.
    if ranges[0][1]>0x8000 or sector_end(0x8000,len(table))>min(e[0] for e in entries): raise ValueError('부트 영역 범위 오류')
    folder=Path(folder); folder.mkdir(parents=True,exist_ok=True)
    full=folder/'app_full.bin';full.write_bytes(app)
    stages=[(f'부트 파일 {hex(o)}',((o,parts[o]),),False) for o in (0,0x8000,0xe000)]
    step=chunk_kib*1024;count=(len(app)+step-1)//step
    for i,start in enumerate(range(0,len(app),step),1):
        path=folder/f'chunk_{i:04d}.bin';path.write_bytes(app[start:start+step])
        stages.append((f'앱 블록 {i}/{count} @ {off+start:#x}',((off+start,path),),False))
    stages.append(('전체 앱 이미지 검증',((off,full),),True))
    stages.append(('NVS 기록',nvs,False))
    return stages,max(max(e[1] for e in entries),max(e[1] for e in ranges))
