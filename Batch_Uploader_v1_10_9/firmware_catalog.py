"""Immutable version-labeled application BIN archive for E-Rack OTA.

Each archive artifact has an adjacent JSON provenance record written only after
compilation returns a verified app image.  Never infer fwVersion from a renamed
binary: the version is tied to the compiled source and digest in the manifest.
"""
from __future__ import annotations
from datetime import datetime
from pathlib import Path
import json
import os
import re
import shutil
import tempfile

VERSION = re.compile(r'^[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.]+)?$')
MAX_CATALOG = 1000


def validate_version(version: str) -> str:
    value=version.strip()
    if not VERSION.fullmatch(value) or len(value)>32 or '..' in value:
        raise ValueError('FW 버전 형식을 확인하세요. 예: 1.0.1, 1.9.5')
    return value


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True,exist_ok=True)
    fd, name=tempfile.mkstemp(prefix='.ota-',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(data,f,ensure_ascii=False,indent=2)
            f.flush();os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)


def archive_image(bin_path: Path, root: Path, version: str, *, source: Path|None=None,
                  fqbn: str='', provenance: Path|None=None) -> dict:
    from pc_ota_server import verify_app_bin
    version=validate_version(version)
    source_bin,digest,size=verify_app_bin(Path(bin_path))
    folder=Path(root).resolve()/version
    folder.mkdir(parents=True,exist_ok=True)
    # SHA suffix differentiates changed builds under the same fwVersion.
    # Retain '.ino.bin' so existing OTA validators recognise it as an app BIN.
    basename=re.sub(r'[^A-Za-z0-9_.-]','_',source_bin.name[:-len('.ino.bin')])
    dest=folder/f'{basename}_FW_{version}_{digest[:12]}.ino.bin'
    if dest.exists():
        existing,old_sha,old_size=verify_app_bin(dest)
        if old_sha!=digest or old_size!=size:
            raise ValueError('보관된 BIN 파일이 변경되었습니다. 기존 파일을 확인하세요: '+str(dest))
    else:
        fd,tmp=tempfile.mkstemp(prefix='.ota-bin-',suffix='.tmp',dir=folder)
        os.close(fd)
        try:
            shutil.copyfile(source_bin,tmp)
            if verify_raw_sha(Path(tmp))!=digest:
                raise RuntimeError('BIN 저장 후 SHA256 검증에 실패했습니다.')
            os.replace(tmp,dest)
        finally:Path(tmp).unlink(missing_ok=True)
    entry={
        'format': 1, 'version':version,'sha256':digest,'size':size,
        'filename':dest.name,'created_at':datetime.now().astimezone().isoformat(timespec='seconds'),
        'source_ino':str(source.resolve()) if source else '',
        'fqbn':fqbn,'compile_provenance':str(Path(provenance).resolve()) if provenance else '',
    }
    manifest=dest.with_suffix('.json')
    # Never overwrite trusted provenance for an identical archive.
    if not manifest.exists():_write_json_atomic(manifest,entry)
    return dict(entry,path=str(dest),manifest=str(manifest))


def verify_raw_sha(path: Path) -> str:
    from erack_core import sha256_file
    return sha256_file(path)


def load_catalog(root: Path) -> list[dict]:
    """Show only intact version-manifest pairs; do not trust filenames alone."""
    from pc_ota_server import verify_app_bin
    root=Path(root)
    if not root.is_dir():return []
    entries=[]
    for manifest in root.glob('*/*.ino.json'):
        try:
            data=json.loads(manifest.read_text(encoding='utf-8'))
            if not isinstance(data,dict) or data.get('format')!=1:continue
            version=validate_version(str(data['version']))
            if manifest.parent.name!=version:continue
            filename=data['filename']
            if not isinstance(filename,str) or Path(filename).name!=filename:continue
            path=manifest.parent/filename
            if manifest!=path.with_suffix('.json'):continue
            p,digest,size=verify_app_bin(path)
            if digest!=data.get('sha256') or size!=data.get('size'):continue
            if f'_FW_{version}_{digest[:12]}.ino.bin' not in p.name:continue
            entries.append(dict(data,path=str(p),manifest=str(manifest)))
        except (ValueError,KeyError,OSError,TypeError,json.JSONDecodeError):continue
    entries.sort(key=lambda e:(e['created_at'],e['version'],e['filename']),reverse=True)
    return entries[:MAX_CATALOG]


def match_catalog_bin(root: Path, image: Path) -> dict|None:
    image=Path(image).resolve()
    return next((e for e in load_catalog(root) if Path(e['path']).resolve()==image),None)
