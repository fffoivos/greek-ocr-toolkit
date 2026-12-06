"""Rebuild raw run inputs from the public v0.5 dataset, on an authorized worker.

No full export is run by C1 on the Mac. This copies embedded PNG payloads and
stored labels into a disk-backed store; it never re-encodes images or targets.
Optional native-rotated dev overlays and tall TRAIN exclusion disclose the recipe
change in the existing build and reconstruction JSON files.
"""
import argparse
import hashlib
import json
from pathlib import Path
from .longdata import build_store, PoolStore, sha
from .longrun import Config, rows_for_epoch, draw_digest, atomic_json

DATASET='https://huggingface.co/datasets/fffoivos/greek-ocr-lines'
API='https://huggingface.co/api/datasets/fffoivos/greek-ocr-lines'
POOLS={'non_parliament':('real','train'),'parliament':('real','train'),'synthetic':('synthetic','train'),
       'validation':('real','val'),'seal04_dev':('real','reserved'),'harvest_dev':('real','reserved'),
       'seal04_test':('real','reserved'),'harvest_test':('real','reserved')}


def download_snapshot(output):
    """Established HF pinned snapshot facility; optional dependency is explicit.

    Install greekocr/train/requirements-public.txt on the authorized worker.
    This module makes no requests unless --download is explicitly invoked.
    """
    from huggingface_hub import HfApi,snapshot_download
    info=HfApi().dataset_info('fffoivos/greek-ocr-lines',revision='v0.5',files_metadata=True)
    revision=info.sha
    tree=[dict(path=f.rfilename,type='file',size=f.size,
               lfs={'oid':f.lfs.sha256} if f.lfs else {}) for f in info.siblings]
    output=Path(output)
    snapshot_download(repo_id='fffoivos/greek-ocr-lines',repo_type='dataset',revision=revision,
                      allow_patterns=['data/**/*.parquet'],local_dir=output,max_workers=1)
    for entry in tree:
        if entry['path'].startswith('data/') and entry['path'].endswith('.parquet'):
            path=output/entry['path'];digest=entry['lfs'].get('oid')
            if not digest or sha(path)!=digest or path.stat().st_size!=entry['size']:
                raise ValueError('public LFS identity mismatch: '+entry['path'])
    atomic_json(output/'SNAPSHOT.json',dict(repo=DATASET,tag='v0.5',revision=revision,tree=tree))
    return revision


def files_from_snapshot(root):
    root=Path(root);files=[]
    for pool,(config,split) in POOLS.items():
        public_split='train' if pool in ('non_parliament','parliament','synthetic') else ('validation' if pool=='validation' else pool)
        directory=root/'data'/config/public_split
        paths=sorted(directory.glob(pool+'-part-*.parquet'))
        if not paths:raise ValueError('missing public pool '+pool)
        # Preserve source split stored in the parquet (not renamed HF config split).
        files.extend((pool,'synthetic' if config=='synthetic' else 'real',split,p) for p in paths)
    return files


def verify_released(store_path,provenance_path,*,epochs=8,snapshot_path=None):
    """Draw/reference identity is available; prepared-container SHA is not.

    Payload hashes tie the new store to the public raw files, not to inaccessible
    Clariden containers. Report any missing proof without pretending equality.
    """
    original=json.loads(Path(provenance_path).read_text())
    from .cer import load_codec
    codec_path=Path(__file__).parent/'codec/v2.1.json'
    codec=load_codec(str(codec_path))
    store=PoolStore(store_path,cache_bytes=0)
    build_path=Path(store_path).with_suffix('.json')
    changes=json.loads(build_path.read_text()).get('recipe_changes',{}) if build_path.exists() else {}
    effective_counts={k:len(v) for k,v in store.pools.items()}
    # Restore only metadata for source draw/reference verification. Changed PNGs
    # remain in the effective store and its disclosed payload/store digest.
    removed=[*changes.get('evaluation_overlay',{}).get('excluded',[]),
             *changes.get('drop_tall_training',{}).get('dropped',[])]
    for item in sorted(removed,key=lambda r:(r['pool'],r['pool_index'])):
        store.pools.setdefault(item['pool'],[]).insert(item['pool_index'],item['original_metadata'])
    expected={k:v['rows'] for k,v in original['mix']['pools'].items()}
    counts={k:len(v) for k,v in store.pools.items()}
    mismatches=[]
    for key,n in expected.items():
        if counts.get(key)!=n:mismatches.append('count:'+key)
    cfg=Config(epoch_rows=original['training_schedule']['epoch_rows'],data_seed=original['resolved_mix']['seed'])
    draws={}
    for epoch in range(1,epochs+1):
        rows,_,_=rows_for_epoch(store,cfg,epoch);digest=draw_digest(rows);draws[str(epoch)]=digest
        if digest!=original['epochs'][str(epoch)]['train']['draw_sha256']:mismatches.append('draw:'+str(epoch))
    for pool,refs in original['mix']['references'].items():
        rows=store.pools.get(pool,[])
        actual={r['line_id']:codec.decode(r['label_ids']) for r in rows}
        if actual!=refs:mismatches.append('references:'+pool)
    # The released selection digest uses the source rows' null component/index.
    val=store.pools.get('seal04_dev',[])
    selection=draw_digest(val)
    if selection!=original['epochs']['1']['val']['draw_sha256']:mismatches.append('selection_draw')
    store.close()
    snapshot=json.loads(Path(snapshot_path).read_text()) if snapshot_path else None
    store_receipt=Path(store_path).with_suffix('.json')
    built=json.loads(store_receipt.read_text()) if store_receipt.exists() else None
    inventory=[]
    if snapshot:
        for entry in snapshot['tree']:
            if entry['path'].startswith('data/') and entry['path'].endswith('.parquet'):
                digest=entry.get('lfs',{}).get('oid')
                path=Path(snapshot_path).parent/entry['path']
                if not digest or sha(path)!=digest or path.stat().st_size!=entry['size']:
                    mismatches.append('LFS:'+entry['path'])
                inventory.append(dict(path=entry['path'],sha256=digest,bytes=entry['size']))
        expected_sources={str((Path(snapshot_path).parent/e['path']).resolve()):e['sha256'] for e in inventory}
        actual_sources={e['path']:e['sha256'] for e in (built or {}).get('sources',[])}
        if actual_sources!=expected_sources:mismatches.append('store_source_inventory')
    return dict(schema='C1-release-identity-v1',store_sha256=sha(store_path),
        codec_sha256=sha(codec_path),reference_identity='codec-decoded label_ids',
        reconstruction_complete=bool(snapshot and inventory and built and snapshot.get('revision') and built.get('sha256')==sha(store_path)),
        dataset_commit=snapshot.get('revision') if snapshot else None,lfs_inventory=inventory,
        dataset_repo=snapshot.get('repo') if snapshot else None,dataset_tag=snapshot.get('tag') if snapshot else None,verified_epochs=epochs,
        snapshot_sha256=sha(snapshot_path) if snapshot_path else None,
        store_receipt_sha256=sha(store_receipt) if built else None,matched=not mismatches,mismatches=mismatches,counts=counts,
        recipe_changes=changes,effective_counts=effective_counts,
        draw_identity='original public membership before disclosed build changes' if changes else 'effective store',
        train_draw_sha256=draws,selection_draw_sha256=selection,source_provenance_sha256=sha(provenance_path),
        prepared_parquet_byte_identity='UNVERIFIED: public repackaging has different container bytes',
        png_identity='public LFS files plus per-pool framed PNG/label digest; original prepared PNG digest unavailable')


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--snapshot',required=True);p.add_argument('--out',required=True);p.add_argument('--download',action='store_true')
    p.add_argument('--released-provenance',required=True)
    p.add_argument('--evaluation-overlay',help='JSON of native-rotated replacement PNGs or exclusions; pooled dev only')
    p.add_argument('--drop-tall-training',action='store_true',help='disclosed tall real TRAIN exclusion recipe')
    p.add_argument('--line-metadata',help='native bbox metadata Parquet (required with --drop-tall-training)')
    a=p.parse_args(argv)
    if a.drop_tall_training and not a.line_metadata:p.error('--drop-tall-training requires --line-metadata')
    if a.download:download_snapshot(a.snapshot)
    build_store(files_from_snapshot(a.snapshot),a.out,evaluation_overlay=a.evaluation_overlay,
                drop_tall_training=a.drop_tall_training,line_metadata=a.line_metadata)
    result=verify_released(a.out,a.released_provenance,snapshot_path=Path(a.snapshot)/'SNAPSHOT.json')
    atomic_json(Path(a.out).with_suffix('.identity.json'),result)
    if not result['matched']:raise ValueError('released row/draw identity did not match: '+str(result['mismatches']))

if __name__=='__main__':main()


def require_reconstruction(path,store_path,codec_path):
    receipt=json.loads(Path(path).read_text())
    if (receipt.get('matched') is not True or receipt.get('reconstruction_complete') is not True
        or receipt.get('store_sha256')!=sha(store_path) or receipt.get('codec_sha256')!=sha(codec_path)
        or not receipt.get('dataset_commit') or not receipt.get('lfs_inventory')
        or receipt.get('dataset_repo')!=DATASET or receipt.get('dataset_tag')!='v0.5' or receipt.get('verified_epochs')!=8
        or receipt.get('reference_identity')!='codec-decoded label_ids'
        or not receipt.get('snapshot_sha256') or not receipt.get('store_receipt_sha256')):
        raise ValueError('successful receipt-bound public reconstruction required')
    return dict(receipt_sha256=sha(path),**receipt)
