"""Completed moves notify Batch Uploader on this PC, without shared DB writes."""
import json
import os
import uuid
import time
from pathlib import Path


def publish_move_hint(moves, endpoint, directory=None):
    if moves.phase not in ('DONE','ROLLED_BACK') or not endpoint or not moves.expected:return None
    if directory is None:
        docs=Path.home()/'Documents'
        directory=(docs if docs.exists() else Path.home())/'ERackUploader_Results'/'controller_location_sync'
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    keys=set(moves.expected)
    for step in moves.original_steps:keys.update((step.source,step.target))
    obj={'completed_at':time.time(),'endpoint':list(endpoint),'keys':sorted('/'.join(k) for k in keys),
         'final':{'/'.join(k):m for k,m in moves.expected.items()}}
    path=directory/(uuid.uuid4().hex+'.json');tmp=path.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(obj,ensure_ascii=False),encoding='utf-8');os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)
    return path
