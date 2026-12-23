"""Compile an existing OTA-capable E-Rack sketch without relabeling or replacing its headers."""
from pathlib import Path
import re
import sys
import tempfile

BATCH = Path(__file__).resolve().parents[1] / 'Batch_Uploader_v1_10_9'
if str(BATCH) not in sys.path:
    sys.path.append(str(BATCH))
from portable_defaults import default_cli
from erack_core import compile_sketch, verify_ota_partition, sha256_file
from firmware_catalog import archive_image
from arduino_dependencies import check_dependencies, install_known_missing, save_report
from controller_local_ota import inspect_image

DEFAULT_INO = BATCH / 'firmware' / 'ESP32_ERack_240x960' / 'ESP32_ERack_240x960.ino'
DEFAULT_FQBN = 'esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc'
SOURCE_EXTS = {'.ino','.h','.hpp','.c','.cc','.cpp','.s'}

def sketch_version(path):
    p = Path(path).resolve()
    if not p.is_file() or p.suffix.lower() != '.ino':
        raise ValueError('E-Rack INO 파일을 선택하세요.')
    code = p.read_text(encoding='utf-8-sig')
    versions = re.findall(r'^\s*#define\s+FW_VERSION\s+"([0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5})"\s*(?://[^\n]*)?$',code,re.M)
    if len(versions) != 1 or not all(x in code for x in ('rackWcsERackId','rackWcsTopicSync','ErackOTA::commandTopic()','ErackOTA::handleCommand(topic,msg)','ErackOTA::poll(rackWcsMqtt)')):
        raise ValueError('FW_VERSION 및 기존 E-Rack WCS OTA 코드가 있는 INO만 지원합니다.')
    return versions[0]

def source_inputs(source, extra):
    files = set()
    for root in {source.parent, extra}:
        if root is None: continue
        files.update(p for p in root.iterdir() if p.is_file() and p.suffix.lower() in SOURCE_EXTS)
        if (root/'src').is_dir():
            files.update(p for p in (root/'src').rglob('*') if p.is_file())
    return tuple(sorted((str(p.resolve()),sha256_file(p)) for p in files))

def resolve_headers(source, bundled=DEFAULT_INO):
    source=Path(source).resolve(); bundled=Path(bundled).resolve()
    local = any(p.is_file() and p.suffix.lower() in SOURCE_EXTS- {'.ino'} for p in source.parent.iterdir()) or (source.parent/'src').is_dir()
    if local:
        return source.parent
    if sketch_version(source)==sketch_version(bundled):
        return bundled.parent
    raise ValueError('구버전/다른 버전 INO는 해당 버전의 원본 헤더를 같은 폴더에 두세요. 다른 버전 헤더를 자동 혼합하지 않습니다.')

def build_ino(source, version, cli=None, fqbn=DEFAULT_FQBN, output_root=None, auto_install=False, log=lambda _msg:None):
    source=Path(source).resolve()
    if sketch_version(source)!=version:
        raise ValueError('목표 FW 버전과 INO의 FW_VERSION이 다릅니다. 원본 버전을 임의 변경하지 않습니다.')
    headers=resolve_headers(source)
    inputs=source_inputs(source,headers)
    cli=cli or default_cli(BATCH)
    docs=Path.home()/'Documents'
    root=Path(output_root or ((docs if docs.exists() else Path.home())/'ERackController_Results')).resolve()
    root.mkdir(parents=True,exist_ok=True)
    job=Path(tempfile.mkdtemp(prefix='ino-ota-',dir=root))
    log(f'컴파일 폴더: {job}\nArduino CLI: {cli}\n헤더: {headers}\nFQBN: {fqbn}')
    report=check_dependencies(source,cli,fqbn,headers,log)
    if auto_install and report.installable and not report.missing_custom:
        report=install_known_missing(report,log)
    save_report(report,job/'arduino_dependency_report.txt')
    if report.missing_custom or report.installable or report.install_errors:
        raise RuntimeError('헤더/라이브러리 검사 실패: '+str(job/'arduino_dependency_report.txt'))
    log('Arduino CLI 컴파일 중 (최대 900초, 완료 시 실제 결과 표시)')
    # Existing sketch already contains OTA hooks; do NOT inject or overwrite headers.
    image=compile_sketch(source,fqbn,cli,job/'build',log=log,extra_source_dir=headers,enable_ota=False)
    slots=verify_ota_partition(image)
    # OTA requires an app only, not bootloader/merged. Permit a merged build
    # only if a unique standalone app was also emitted by the compiler.
    apps=list((job/'build').glob('*.ino.bin'))
    if not apps: apps=list((job/'build'/'sketch_source'/source.stem).glob('build/*/*.ino.bin'))
    if len(apps)!=1: raise RuntimeError('컴파일 결과에서 앱 BIN을 하나만 식별할 수 없습니다.')
    p,digest,size,_=inspect_image(apps[0],version)
    if size>min(slots['slots'].values()): raise RuntimeError('앱 BIN이 OTA 파티션보다 큽니다.')
    if source_inputs(source,headers)!=inputs or sketch_version(source)!=version:
        raise RuntimeError('컴파일 중 원본 INO/헤더 변경 감지. OTA 중단.')
    entry=archive_image(p,root/'OTA_BIN',version,source=source,fqbn=fqbn,provenance=job/'build'/'firmware_provenance.json')
    if inspect_image(entry['path'],version)[1:]!=(digest,size,True):
        raise RuntimeError('보관 BIN 검증 실패')
    log(f'컴파일 완료: {entry["path"]}\nSHA256: {digest}')
    return entry
