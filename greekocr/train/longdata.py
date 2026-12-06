"""Disk-backed exact public row pools; bounded PNG LRU, no decoded image cache.

The SQLite artifact is built once, in source-file order. Repeated epoch draws
reference metadata; PNG bytes are read only for the current batch. Connections
are opened per process, bounded by SQLite cache_size and mmap_size=0.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
from collections import OrderedDict

import numpy as np
from PIL import Image
from torch.utils.data import Dataset
from .augment import augment, Strengths
from .data import collate_strips, WidthBucketBatchSampler, PackedWidthBatchSampler


def sha(path):
    h=hashlib.sha256()
    with open(path,'rb') as stream:
        for block in iter(lambda:stream.read(1<<20), b''): h.update(block)
    return h.hexdigest()


def canonical(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


class PoolStore:
    def __init__(self, path, *, cache_bytes=4<<20):
        self.path=str(Path(path).resolve())
        self.cache_bytes=cache_bytes
        if cache_bytes < 0: raise ValueError('negative cache budget')
        self.cache=OrderedDict();self.cached_bytes=0;self.connection=None;self.pid=None
        self.pools={}
        # Never retain the PNG column while indexing metadata.
        for key,pool,metadata in self.db().execute('SELECT id,pool,metadata FROM lines ORDER BY id'):
            row=json.loads(metadata);row['_rowid']=key
            self.pools.setdefault(pool,[]).append(row)
        self.close()

    def db(self):
        if self.connection is None or self.pid != os.getpid():
            self.close()
            self.connection=sqlite3.connect('file:'+self.path+'?mode=ro',uri=True)
            self.connection.execute('PRAGMA cache_size=-2048')
            self.connection.execute('PRAGMA mmap_size=0')
            self.pid=os.getpid()
        return self.connection

    def image(self, rowid):
        if rowid in self.cache:
            data=self.cache.pop(rowid);self.cache[rowid]=data;return data
        value=self.db().execute('SELECT png FROM lines WHERE id=?',(rowid,)).fetchone()
        if value is None: raise ValueError('missing row '+str(rowid))
        data=value[0]
        if len(data)<=self.cache_bytes:
            while self.cache and self.cached_bytes+len(data)>self.cache_bytes:
                _,old=self.cache.popitem(last=False);self.cached_bytes-=len(old)
            self.cache[rowid]=data;self.cached_bytes+=len(data)
        return data

    def close(self):
        if self.connection is not None:self.connection.close()
        self.connection=None;self.pid=None;self.cache.clear();self.cached_bytes=0

    def __getstate__(self):
        state=dict(self.__dict__);state.update(connection=None,pid=None,cache=OrderedDict(),cached_bytes=0)
        return state


class DrawDataset(Dataset):
    def __init__(self, rows, store, *, epoch=0, seed=0, real_augment=0., bounds=None,
                 bounded=True, synthetic_store=None, bucket_strength=None, source_profiles=None, calibrated_ranges=None):
        from .scan_augment import validate_source_profiles, validate_calibration
        self.source_profiles=validate_source_profiles(source_profiles or {})
        self.calibrated_ranges=validate_calibration(calibrated_ranges) if calibrated_ranges else None
        self.rows=rows;self.store=store;self.synthetic_store=synthetic_store
        self.explicit_bounds=bounds
        self.epoch=epoch;self.seed=seed;self.strength=real_augment;self.bounds=bounds or Strengths()
        # This is the only eager mode. Off reproduces resident-PNG legacy loading.
        self.eager=None if bounded else [self._png(row) for row in rows]
        bucket_strength=real_augment if bucket_strength is None else bucket_strength
        self.widths=np.asarray([min(2560,max(64,round(r['width']*(1+self.bounds.stretch*bucket_strength))))
            if bucket_strength and r['_kind']=='real' else r['width'] for r in rows],dtype=np.int64)
        from .scan_augment import planned_margin,needs_donor,is_v3
        self.margin_draws=[];self.donor_draws=[]
        counts={};self.occurrences=[]
        for row in rows:
            key=(row['_component'],row['_pool_index'])
            self.occurrences.append(counts.get(key,0));counts[key]=counts.get(key,0)+1
        v3_cal=is_v3(self.calibrated_ranges)
        for i,row in enumerate(rows):
            spec=self._profile(row)
            active=bool(spec and spec['profile']!='off' and spec['strength'])
            draws_margin=bool(active and planned_margin(seed,epoch,row['line_id'],self.occurrences[i],spec['profile'],spec.get('margin'),self.calibrated_ranges))
            self.margin_draws.append(draws_margin)
            self.donor_draws.append(bool(active and needs_donor(seed,epoch,row['line_id'],self.occurrences[i],spec['profile'],spec.get('margin'),self.calibrated_ranges)))
            if active:
                stretch_use=(0. if spec['profile']=='margin_only'
                             else self.calibrated_ranges['real_light']['stretch'] if (v3_cal and spec['profile']=='real_light' and bounds is None)
                             else self.bounds.stretch)
                self.widths[i]=min(2560,max(64,round(row['width']*(1+stretch_use*spec['strength']))))
                if draws_margin:self.widths[i]=2560

    def _profile(self,row):
        # Most specific source wins, then named pool, then kind, then wildcard.
        for key in (row.get('source_dataset'),row.get('pool'),row.get('_kind'),'*'):
            if key in self.source_profiles:return self.source_profiles[key]
        return None

    def _png(self,row):
        store=self.synthetic_store if row.get('_fresh') else self.store
        return store.image(row['_rowid'])

    def __len__(self):return len(self.rows)

    def __getitem__(self,i):
        row=self.rows[i]
        with Image.open(io.BytesIO(self.eager[i] if self.eager is not None else self._png(row))) as im:
            if im.mode!='L' or im.size!=(row['width'],48):raise ValueError('strip PNG contract mismatch')
            arr=np.asarray(im).copy()
        spec=self._profile(row)
        if spec is not None:
            if spec['profile']!='off' and spec['strength']:
                donor=None
                if self.donor_draws[i] and len(self.rows)>1:
                    # Donors come only from this training dataset, never calibration
                    # validation pixels. Duplicate occurrences are not distinct lines.
                    from .augment import draw_seed
                    start=draw_seed(self.seed,self.epoch,row['line_id'],self.occurrences[i])%len(self.rows)
                    for offset in range(len(self.rows)):
                        j=(start+offset)%len(self.rows)
                        if self.rows[j]['line_id']!=row['line_id']:
                            with Image.open(io.BytesIO(self.eager[j] if self.eager is not None else self._png(self.rows[j]))) as im:
                                donor=np.asarray(im.convert('L')).copy()
                            break
                arr,_=augment(arr,seed=self.seed,epoch=self.epoch,line_id=row['line_id'],
                    occurrence=self.occurrences[i],strength=spec['strength'],bounds=self.explicit_bounds,label_ids=row['label_ids'],
                    profile=spec['profile'],calibration=self.calibrated_ranges,margin=spec.get('margin'),donor_image=donor)
        elif self.strength and row['_kind']=='real':
            arr,_=augment(arr,seed=self.seed,epoch=self.epoch,line_id=row['line_id'],
                occurrence=self.occurrences[i],strength=self.strength,bounds=self.bounds,label_ids=row['label_ids'])
        return dict(image=arr,width=arr.shape[1],label=np.asarray(row['label_ids'],dtype=np.int64),
                    script_class=row['script_class'])


def loader(dataset, bs, *, seed=0, epoch=0, workers=0, bounded=False, shuffle=True, pack=True, output_stride=4):
    import torch
    from .data import make_loader
    batches,sampler=make_loader(dataset,bs,seed=seed,shuffle=shuffle,num_workers=workers,
        pack_bucket_tails=pack,bounded=bounded,output_stride=output_stride)
    sampler.set_epoch(epoch)
    return batches,sampler


def build_store(files, output, *, evaluation_overlay=None, drop_tall_training=False, line_metadata=None):
    """files = [(pool, kind, original split, local parquet)]. PNGs are copied exactly.

    Optional dev replacement/exclusion and real TRAIN tall-crop removal are
    disclosed in the existing build JSON. Off preserves the original store bytes.
    Uses small Arrow batches and one transaction. Atomic publication. Metadata is
    canonical JSON; no label normalization or text re-encoding.
    """
    import pyarrow.parquet as pq
    from .vertical import load_overlay, training_boxes, tall_reason, TRAIN_POOLS, DROP_RULE
    files=list(files)
    overlay=load_overlay(evaluation_overlay) if evaluation_overlay else {}
    # A pooled-dev build may carry the separate validation exclusions.
    if not any(pool=='validation' for pool,_,_,_ in files):
        overlay={k:v for k,v in overlay.items() if not (v['pool']=='validation' and v['action']=='exclude')}
    boxes=training_boxes(line_metadata) if drop_tall_training else {}
    changes={}
    if evaluation_overlay:
        changes['evaluation_overlay']=dict(path=str(Path(evaluation_overlay).resolve()),sha256=sha(evaluation_overlay),applied=[],excluded=[])
    if drop_tall_training:
        changes['drop_tall_training']=dict(rule=DROP_RULE,dropped=[],counts={})
        if line_metadata:changes['drop_tall_training']['line_metadata']=dict(path=str(Path(line_metadata).resolve()),sha256=sha(line_metadata))
    positions={};seen=set()
    output=Path(output)
    if output.exists():raise ValueError('refusing to overwrite store')
    temp=output.with_suffix(output.suffix+'.tmp')
    if temp.exists():raise ValueError('stale store candidate')
    output.parent.mkdir(parents=True,exist_ok=True)
    db=sqlite3.connect(temp)
    db.execute('CREATE TABLE lines(id INTEGER PRIMARY KEY,pool TEXT,metadata TEXT,png BLOB)')
    db.execute("CREATE UNIQUE INDEX real_identity ON lines(pool,json_extract(metadata,'$.line_id')) WHERE json_extract(metadata,'$._kind')='real'")
    identities={};sources=[];counts={}
    try:
        for pool,kind,split,file in files:
            sources.append(dict(pool=pool,kind=kind,split=split,path=str(Path(file).resolve()),sha256=sha(file)))
            h=identities.setdefault(pool,hashlib.sha256())
            for batch in pq.ParquetFile(file).iter_batches(batch_size=64):
                for row in batch.to_pylist():
                    if row.get('pool',pool)!=pool or row['split']!=split:
                        raise ValueError('public pool/split mismatch')
                    png=row.pop('image_png',None)
                    image=row.pop('image',None)
                    if png is None:png=image['bytes'] if isinstance(image,dict) else image
                    if not isinstance(png,bytes):raise ValueError('missing embedded PNG bytes')
                    if row['codec_version']!='v2.1' or not row['label_ids'] or not 1<=min(row['label_ids'])<=max(row['label_ids'])<266:
                        raise ValueError('codec/labels mismatch')
                    if not 64<=row['width']<=2560:raise ValueError('width mismatch')
                    with Image.open(io.BytesIO(png)) as im:
                        if im.mode!='L' or im.size!=(row['width'],48):raise ValueError('PNG contract mismatch')
                    row['_kind']=kind
                    position=positions.get(pool,0);positions[pool]=position+1
                    entry=overlay.get(row['line_id'])
                    if entry is not None:
                        if pool!=entry['pool'] or kind!='real':raise ValueError('overlay pool mismatch')
                        if row['line_id'] in seen:raise ValueError('duplicate overlay line')
                        seen.add(row['line_id'])
                        change=dict(pool=pool,line_id=row['line_id'],pool_index=position,original_metadata=dict(row))
                        if entry['action']=='exclude':
                            changes['evaluation_overlay']['excluded'].append(change)
                            continue
                        png=entry['_png']
                        with Image.open(io.BytesIO(png)) as im:row['width']=im.width
                        row['applied_ops']=[*row.get('applied_ops',[]),'native_clockwise_then_unchanged_H48_resize']
                        # The importer retains its existing polarity convention.
                        changes['evaluation_overlay']['applied'].append(change)
                    if drop_tall_training and pool in TRAIN_POOLS and kind=='real' and split=='train':
                        reason=tall_reason(row,png,boxes.get(row['line_id']))
                        if reason:
                            delta=changes['drop_tall_training']
                            delta['dropped'].append(dict(pool=pool,line_id=row['line_id'],reason=reason,pool_index=position,original_metadata=dict(row)))
                            delta['counts'][pool]=delta['counts'].get(pool,0)+1
                            continue
                    record=json.dumps(row,sort_keys=True,ensure_ascii=False,separators=(',',':'))
                    # Length framing avoids ambiguous concatenation.
                    payload=json.dumps([row['line_id'],row['width'],row['label_ids']],ensure_ascii=False,separators=(',',':')).encode()
                    for part in (payload,png):h.update(len(part).to_bytes(8,'big'));h.update(part)
                    db.execute('INSERT INTO lines(pool,metadata,png) VALUES(?,?,?)',(pool,record,png))
                    counts[pool]=counts.get(pool,0)+1
        if seen!=set(overlay):raise ValueError('overlay lines absent from inputs: '+str(sorted(set(overlay)-seen)))
        db.commit();db.close();temp.replace(output)
    except BaseException:
        db.close();temp.unlink(missing_ok=True);raise
    receipt=dict(schema='C1-store-v1',path=str(output.resolve()),sha256=sha(output),sources=sources,
                 counts=counts,payload_sha256={k:v.hexdigest() for k,v in identities.items()})
    if changes:receipt['recipe_changes']=changes
    output.with_suffix('.json').write_text(json.dumps(receipt,indent=2)+'\n')
    return receipt


class FreshEpochs:
    """Immutable, prebuilt epoch pools. Never silently recycle a fixed pool."""
    def __init__(self,path,quota,recipe_sha,binary_sha=None):
        self.path=Path(path);self.spec=json.loads(self.path.read_text());self.quota=quota
        # G2 refreshes the released-size pool; exposure uses the released cycles.
        self.pool_rows=self.spec.get('pool_rows') if self.spec.get('reproduction') else None
        self.identity=canonical({k:v for k,v in self.spec.items() if k!='epochs'})
        if self.spec.get('recipe_sha256')!=recipe_sha:raise ValueError('fresh recipe identity mismatch')
        if binary_sha and self.spec.get('binary_sha256')!=binary_sha:raise ValueError('fresh binary mismatch')
        if not self.spec.get('binary_sha256') or not self.spec.get('source_sha256') or not self.spec.get('input_sha256'):
            raise ValueError('fresh generator/input provenance missing')
        seeds=[entry['seeds'] for entry in self.spec['epochs'].values()]
        flat=[s for block in seeds for s in block]
        if len(flat)!=len(set(flat)):raise ValueError('fresh seed blocks overlap')

    def open(self,epoch,cache_bytes):
        current=json.loads(self.path.read_text())
        if canonical({k:v for k,v in current.items() if k!='epochs'})!=self.identity:raise ValueError('fresh generator binding changed')
        for key,old in self.spec['epochs'].items():
            if current['epochs'].get(key)!=old:raise ValueError('published fresh epoch changed')
        seeds=[seed for entry in current['epochs'].values() for seed in entry['seeds']]
        if len(seeds)!=len(set(seeds)):raise ValueError('fresh seed blocks overlap')
        self.spec=current
        entry=self.spec['epochs'].get(str(epoch))
        if entry is None:raise ValueError('fresh epoch not prepared: '+str(epoch))
        path=(self.path.parent/entry['store']).resolve()
        if sha(path)!=entry['sha256']:raise ValueError('fresh store changed')
        store=PoolStore(path,cache_bytes=cache_bytes)
        rows=[r for p in store.pools.values() for r in p]
        enough=len(rows)==self.pool_rows if self.pool_rows is not None else len(rows)>=self.quota
        if not enough or any(r['_kind']!='synthetic' or r['split']!='train' for r in rows):
            store.close();raise ValueError('fresh epoch needs enough synthetic TRAIN rows without repeat')
        ids=[r['line_id'] for r in rows]
        if len(ids)!=len(set(ids)):raise ValueError('duplicate fresh render identities')
        return store,[dict(r,_fresh=True) for r in rows],entry


def apply_removal_receipt(store,path,policy):
    """B supplies exact TRAIN identities and counts; C only validates/applies them."""
    spec=json.loads(Path(path).read_text())
    if spec.get('schema')!='B-removal-v1' or spec.get('input_store_sha256')!=sha(store.path):
        raise ValueError('B removal receipt input mismatch')
    names=('non_parliament','parliament')
    before={name:len(store.pools.get(name,[])) for name in names}
    if spec.get('before_counts')!=before:raise ValueError('B before counts mismatch')
    removals={(r['pool'],r['line_id']) for r in spec['removed']}
    if len(removals)!=len(spec['removed']):raise ValueError('duplicate B removal identity')
    available={(name,r['line_id']) for name in names for r in store.pools.get(name,[])}
    if not removals<=available:raise ValueError('unknown/non-TRAIN B removal identity')
    after={name:before[name]-sum(pool==name for pool,_ in removals) for name in names}
    if spec.get('after_counts')!=after or sum(after.values())<1:raise ValueError('B after counts mismatch')
    if policy=='remove':
        for name in names:store.pools[name]=[r for r in store.pools.get(name,[]) if (name,r['line_id']) not in removals]
    return dict(receipt_sha256=sha(path),before_counts=before,filtered_counts=after,
                used_counts=after if policy=='remove' else before,policy=policy,flagged=len(removals))


def apply_text_rule_flags(store, path, *, dataset_revision=None, enabled=False):
    """Opt-in Eleni TRAIN pool overlay; never changes the backing SQLite/shards.

    Call immediately after PoolStore construction, before selecting pool rows.
    ``path`` is TEXT_RULE_FLAGS.json with its sibling Parquet. Pin training data
    to ``dataset_revision`` (the source revision in that JSON); the metadata
    publication commit is a separate revision. Partial training stores are OK.
    Off does not read the list. All validation precedes any pool mutation.
    """
    before = {p: len(store.pools.get(p, [])) for p in ('clean', 'flagged')}
    if not enabled:
        return dict(enabled=False, moved=0, before_counts=before, used_counts=before)
    import pyarrow.parquet as pq
    path = Path(path)
    spec = json.loads(path.read_text())
    if (spec.get('schema') != 'eleni-text-rule-flags-v1'
            or spec.get('dataset') != 'fffoivos/greek-ocr-eleni-lines'
            or not dataset_revision or spec.get('dataset_revision') != dataset_revision
            or spec.get('split') != 'train'):
        raise ValueError('text-rule flags dataset revision/binding mismatch')
    payload = spec['parquet']
    if payload['file'] != 'TEXT_RULE_FLAGS.parquet':
        raise ValueError('text-rule flags payload name mismatch')
    parquet = path.parent / payload['file']
    if sha(parquet) != payload['sha256']:
        raise ValueError('text-rule flags payload hash mismatch')
    table = pq.read_table(parquet, use_threads=False)
    meta = table.schema.metadata or {}
    for name in ('schema', 'dataset', 'dataset_revision', 'split', 'rule_version'):
        if meta.get(name.encode()) != str(spec[name]).encode():
            raise ValueError('text-rule flags Parquet binding mismatch')
    flags = table.to_pylist()
    if len(flags) != spec['rows'] or len({r['line_id'] for r in flags}) != len(flags):
        raise ValueError('text-rule flags count/duplicate identity mismatch')
    for r in flags:
        if (r['pool'] not in before or not r['rules']
                or 'rho_missing_rough' in r['rules']
                or not set(r['rules']) <= set(spec['included_rules'])
                or r['rule_version'] != spec['rule_version']):
            raise ValueError('text-rule flags invalid row')
    lookup = {r['line_id']: r for r in flags}
    available = set()
    for pool, rows in store.pools.items():
        for row in rows:
            flag = lookup.get(row.get('line_id'))
            if flag is None:
                continue
            if row['line_id'] in available:
                raise ValueError('text-rule flags duplicate store identity')
            available.add(row['line_id'])
            if (pool not in before or row.get('split') != 'train'
                    or row.get('sitting') != flag['sitting'] or row.get('year') != flag['year']
                    or pool == 'clean' and flag['pool'] != 'clean'):
                raise ValueError('text-rule flags non-TRAIN/pool/identity mismatch')
    moved = [dict(r, pool='flagged', _text_rule_flags=lookup[r['line_id']]['rules'],
                  _text_rule_version=spec['rule_version'])
             for r in store.pools.get('clean', []) if r['line_id'] in lookup]
    clean = [r for r in store.pools.get('clean', []) if r['line_id'] not in lookup]
    if moved:
        store.pools['clean'] = clean
        store.pools['flagged'] = store.pools.get('flagged', []) + moved
    after = {p: len(store.pools.get(p, [])) for p in before}
    assert sum(after.values()) == sum(before.values())
    return dict(enabled=True, moved=len(moved), matched=len(available),
                dataset_revision=dataset_revision, rule_version=spec['rule_version'],
                receipt_sha256=sha(path), parquet_sha256=payload['sha256'],
                before_counts=before, used_counts=after)
