"""Offline B1 training-line scan and exact trainer removal receipt.

python -m greekocr.labelfix.longtrain_worker --store inputs.sqlite \
  --model public-model/x1 --policy policy.json --out B
Use --snapshot public-data to build a missing store with C's existing builder.
The resulting inputs.sqlite is the exact file the trainer must consume.
"""
from __future__ import annotations
import argparse
from collections import Counter, defaultdict
import io
import json
from pathlib import Path
import sqlite3
import time
from PIL import Image
from .longtrain_flag import ReleasedAligner, text_flags, ink_flags, selected, RULES, TEXT_RULES

POOLS=('non_parliament','parliament')


def scan(store_path, model, policy, output, *, batch_size=16, device='cpu', threads=4, limit=None):
    from greekocr.train.longdata import sha
    output=Path(output);output.mkdir(parents=True,exist_ok=True)
    if (output/'removal.json').exists():
        raise ValueError('refusing to overwrite removal.json')
    if any(r not in RULES or r.startswith('models_') for clause in policy['clauses'] for r in clause):
        raise ValueError('worker policy must use known text/ink rules; only x1 is available')
    if not policy['clauses'] or any(not c for c in policy['clauses']):
        raise ValueError('empty removal policy')
    start=time.monotonic()
    needs_ink=any(r.startswith('ink_') for c in policy['clauses'] for r in c)
    if needs_ink:
        aligner=ReleasedAligner(model,device=device,threads=threads)
        codec=aligner.codec
    else:
        from greekocr.train.cer import load_codec
        codec=load_codec(str(Path(model)/'codec.json'))
        aligner=None
    db=sqlite3.connect('file:'+str(Path(store_path).resolve())+'?mode=ro',uri=True)
    db.execute('PRAGMA cache_size=-8192');db.execute('PRAGMA mmap_size=0')
    before={p:db.execute('SELECT count(*) FROM lines WHERE pool=?',(p,)).fetchone()[0] for p in POOLS}
    cursor=db.execute('SELECT pool,metadata,'+('png' if needs_ink else 'NULL')+' FROM lines WHERE pool IN (?,?) ORDER BY id',POOLS)
    removed=[];counts=defaultdict(Counter);seen=set();processed=0
    try:
        with (output/'flags.jsonl').open('w') as stream:
            while True:
                batch=cursor.fetchmany(min(batch_size,limit-processed) if limit else batch_size)
                if not batch:break
                rows=[];images=[]
                for pool,metadata,png in batch:
                    row=json.loads(metadata)
                    if row['split']!='train' or row['_kind']!='real':raise ValueError('non-real/non-TRAIN row in removal pool')
                    key=(pool,row['line_id'])
                    if key in seen:raise ValueError('duplicate train identity')
                    seen.add(key)
                    # Match what C actually trains; Parquet's stored target IDs are authoritative.
                    label=codec.decode(row['label_ids'])
                    rows.append((pool,row,label))
                    if needs_ink:
                        with Image.open(io.BytesIO(png)) as im:images.append(im.convert('L').copy())
                alignments=aligner.align_batch(images) if needs_ink else [None]*len(rows)
                for j,((pool,row,label),al) in enumerate(zip(rows,alignments)):
                    flags=text_flags(label)
                    ink,stats=ink_flags(label,images[j],al) if needs_ink else ([],{})
                    flags+=ink
                    drop=selected(flags,policy)
                    source=row.get('source_dataset','unknown')
                    counts[source]['lines']+=1
                    counts[source]['flagged']+=bool(flags)
                    counts[source]['removed']+=drop
                    for rule in {f['rule'] for f in flags}:counts[source][rule]+=1
                    if drop:removed.append(dict(pool=pool,line_id=row['line_id']))
                    if flags:
                        stream.write(json.dumps(dict(pool=pool,line_id=row['line_id'],source=source,
                            label=label,flags=flags,remove=drop,ink=stats),ensure_ascii=False)+'\n')
                processed+=len(batch)
                if processed%1024<batch_size:print(json.dumps(dict(processed=processed,seconds=time.monotonic()-start)),flush=True)
                if limit and processed>=limit:break
    finally:db.close()
    evaluated=list(TEXT_RULES)+(['ink_claim_no_ink','ink_unclaimed'] if needs_ink else [])
    totals=Counter({r:0 for r in evaluated})
    for row in counts.values():
        for rule in evaluated:row.setdefault(rule,0)
        totals.update(row)
    stats=dict(processed=processed,expected=sum(before.values()),complete=processed==sum(before.values()),
               seconds=time.monotonic()-start,evaluated_rules=evaluated,by_source=dict(counts),totals=dict(totals),policy=policy)
    (output/'counts.json').write_text(json.dumps(stats,indent=2,ensure_ascii=False)+'\n')
    # A bounded probe must never masquerade as the complete training removal list.
    if stats['complete']:
        after={p:before[p]-sum(r['pool']==p for r in removed) for p in POOLS}
        receipt=dict(schema='B-removal-v1',input_store_sha256=sha(store_path),before_counts=before,
                     after_counts=after,removed=removed)
        (output/'removal.json').write_text(json.dumps(receipt,indent=2)+'\n')
    return stats


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--store',required=True,type=Path)
    p.add_argument('--snapshot',type=Path,help='existing v0.5 local snapshot; build store only if missing')
    p.add_argument('--model',required=True,type=Path);p.add_argument('--policy',required=True,type=Path)
    p.add_argument('--out',required=True,type=Path);p.add_argument('--device',default='cpu')
    p.add_argument('--threads',type=int,default=4);p.add_argument('--batch-size',type=int,default=16)
    p.add_argument('--limit',type=int,help='small probe only; incomplete probes do not emit removal.json')
    a=p.parse_args(argv)
    if a.threads<1 or a.batch_size<1 or a.limit is not None and a.limit<1:p.error('positive threads/batch-size/limit required')
    if not a.store.exists():
        if not a.snapshot:p.error('missing --store needs --snapshot')
        from greekocr.train.public_inputs import files_from_snapshot
        from greekocr.train.longdata import build_store
        build_store(files_from_snapshot(a.snapshot),a.store)
    result=scan(a.store,a.model,json.loads(a.policy.read_text()),a.out,
                device=a.device,threads=a.threads,batch_size=a.batch_size,limit=a.limit)
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':main()
