"""Bounded retraining store, group subsets, and deterministic pool-local draws.

No Python metadata population, expanded epoch plan, or decoded-image cache. The
SQLite membership B-tree is the random-access index; its pager is capped at 2MiB.
"""
import gzip
import hashlib
import io
import json
import math
from pathlib import Path
import random
import sqlite3
from collections import Counter, OrderedDict

import numpy as np
from PIL import Image
from torch.utils.data import Dataset
from .longdata import canonical, sha


def connect(path, write=False):
    db=sqlite3.connect(str(path) if write else 'file:'+str(Path(path).resolve())+'?mode=ro',uri=not write)
    db.execute('PRAGMA cache_size=-2048');db.execute('PRAGMA mmap_size=0')
    return db


class IndexedStore:
    def __init__(self,path,cache_bytes=4<<20):
        self.path=str(Path(path).resolve());self.cache_bytes=cache_bytes
        self.connection=None;self.pid=None;self.cache=OrderedDict();self.cached_bytes=0
    def db(self):
        import os
        if self.connection is None or self.pid!=os.getpid():
            self.close();self.connection=connect(self.path);self.pid=os.getpid()
        return self.connection
    def count(self,pool):
        return self.db().execute('SELECT count(*) FROM members WHERE pool=?',(pool,)).fetchone()[0]
    def row(self,pool,index):
        r=self.db().execute('SELECT l.id,l.metadata FROM members m JOIN lines l ON l.id=m.rowid WHERE m.pool=? AND m.ordinal=?',(pool,int(index))).fetchone()
        if r is None:raise IndexError((pool,index))
        return dict(json.loads(r[1]),_rowid=r[0],pool=pool)
    def rows(self,pool):
        for rowid,meta in self.db().execute('SELECT l.id,l.metadata FROM members m JOIN lines l ON l.id=m.rowid WHERE m.pool=? ORDER BY m.ordinal',(pool,)):
            yield dict(json.loads(meta),_rowid=rowid,pool=pool)
    def image(self,rowid):
        if rowid in self.cache:
            b=self.cache.pop(rowid);self.cache[rowid]=b;return b
        b=self.db().execute('SELECT png FROM lines WHERE id=?',(int(rowid),)).fetchone()[0]
        if len(b)<=self.cache_bytes:
            while self.cache and self.cached_bytes+len(b)>self.cache_bytes:
                _,old=self.cache.popitem(last=False);self.cached_bytes-=len(old)
            self.cache[rowid]=b;self.cached_bytes+=len(b)
        return b
    def close(self):
        if self.connection is not None:self.connection.close()
        self.connection=None;self.pid=None;self.cache.clear();self.cached_bytes=0
    def __getstate__(self):
        d=dict(vars(self));d.update(connection=None,pid=None,cache=OrderedDict(),cached_bytes=0);return d


def create(path):
    db=connect(path,True)
    db.executescript('''CREATE TABLE lines(id INTEGER PRIMARY KEY,pool TEXT,metadata TEXT,png BLOB);
    CREATE TABLE members(pool TEXT,ordinal INTEGER,rowid INTEGER,PRIMARY KEY(pool,ordinal)) WITHOUT ROWID;
    CREATE INDEX line_identity ON lines(pool,json_extract(metadata,'$.line_id'));
    CREATE TABLE groups(pool TEXT,group_id TEXT,stratum TEXT,n INTEGER,PRIMARY KEY(pool,group_id)) WITHOUT ROWID;''')
    return db


def add(db,pool,row,png):
    row=dict(row,pool=pool)
    if row.get('split') in ('test','harvest_test','seal04_test'):raise ValueError('test split forbidden')
    with Image.open(io.BytesIO(png)) as im:
        if im.mode!='L' or im.height!=48 or not 64<=im.width<=2560:raise ValueError('H48 contract')
        row['width']=im.width
    if not row.get('label_ids'):raise ValueError('empty labels')
    row['image_sha256']=hashlib.sha256(png).hexdigest()
    row['raster_version']=row.get('raster_version') or ('native-overlay' if row.get('vertical_overlay') else 'source-crop')
    group=str(row.get('sitting') or row.get('source_doc_id') or row.get('document') or row.get('book_id') or row['line_id'])
    row['group_id']=group
    stratum=str(row.get('year','unknown')) if pool.startswith('eleni') else str(row.get('route',row.get('source_dataset','unknown')))
    cur=db.execute('INSERT INTO lines(pool,metadata,png) VALUES(?,?,?)',(pool,json.dumps(row,ensure_ascii=False),png))
    db.execute('INSERT INTO members VALUES(?,COALESCE((SELECT max(ordinal)+1 FROM members WHERE pool=?),0),?)',(pool,pool,cur.lastrowid))
    db.execute('INSERT INTO groups VALUES(?,?,?,1) ON CONFLICT(pool,group_id) DO UPDATE SET n=n+1',(pool,group,stratum))


def quotas(n,shares):
    exact={p:n*v for p,v in shares.items()};q={p:math.floor(v) for p,v in exact.items()}
    for p in sorted(q,key=lambda p:(-(exact[p]-q[p]),p))[:n-sum(q.values())]:q[p]+=1
    return q


def pool_rng(seed,pool,cursor):
    return random.Random(f'{seed}:{pool}:{cursor}')


def nested_groups(groups, targets=(300000,1000000), seed=20261118):
    """Whole-group nested choices, proportional by year/route, with overshoot.

    Each stratum has one hash-seeded order, shared by all sizes. Membership is
    thus nested even when a sitting/document crosses the target boundary.
    """
    strata={}
    for group,stratum,n in groups:strata.setdefault(stratum,[]).append((group,n))
    totals={s:sum(n for _,n in gg) for s,gg in strata.items()};total=sum(totals.values())
    for s in strata:strata[s].sort(key=lambda g:canonical([seed,s,g[0]]))
    # Interleave each stratum's fixed random order by fraction of that
    # stratum already included. A shared global prefix keeps all sizes nested
    # and overshoots by at most the last whole group, rather than one per year.
    import heapq
    heap=[(0.,canonical([seed,s]),s,0) for s in strata]
    heapq.heapify(heap);order=[];drawn=Counter()
    while heap:
        _,tie,s,i=heapq.heappop(heap);g,n=strata[s][i]
        order.append((g,s,n));drawn[s]+=n
        if i+1<len(strata[s]):heapq.heappush(heap,(drawn[s]/totals[s],tie,s,i+1))
    result={}
    for target in targets:
        selected=[];counts=Counter();size=0
        for group,s,n in order:
            if size>=target:break
            selected.append(group);counts[s]+=n;size+=n
        result[str(target)]={'groups':selected,'counts_by_stratum':dict(counts),'lines':size,'target':target}
    result['all']={'groups':[g for g,_,_ in order], 'counts_by_stratum':totals,'lines':total,'target':total}
    return result


def materialize_subsets(path,pool,out):
    out=Path(out);out.mkdir(parents=True,exist_ok=True);db=connect(path,True)
    groups=list(db.execute('SELECT group_id,stratum,n FROM groups WHERE pool=?',(pool,)))
    spec=nested_groups(groups)
    for size,entry in spec.items():
        name=f'{pool}-{size}';db.execute('DELETE FROM members WHERE pool=?',(name,))
        db.execute('CREATE TEMP TABLE chosen(g TEXT PRIMARY KEY)');db.executemany('INSERT INTO chosen VALUES(?)',[(g,) for g in entry['groups']])
        db.execute('''INSERT INTO members SELECT ?,row_number() OVER(ORDER BY l.id)-1,l.id FROM lines l
                    JOIN chosen c ON c.g=json_extract(l.metadata,'$.group_id') WHERE l.pool=?''',(name,pool))
        f=out/(name+'.ids.txt.gz')
        with gzip.open(f,'wt') as stream:
            for (line_id,) in db.execute('''SELECT json_extract(l.metadata,'$.line_id') FROM members m
                            JOIN lines l ON l.id=m.rowid WHERE m.pool=? ORDER BY m.ordinal''',(name,)):
                stream.write(line_id+'\n')
        entry['ids_file']=f.name;entry['ids_sha256']=sha(f)
        entry['counts_by_decade']=dict(Counter())
        if pool=='eleni':
            dec=Counter()
            for year,n in entry['counts_by_stratum'].items():
                dec[str(int(year)//10*10) if year.isdigit() else year]+=n
            entry['counts_by_decade']=dict(sorted(dec.items()))
        db.execute('DROP TABLE chosen')
    db.commit();db.close();return spec


class Draws(Dataset):
    """Exact window quotas followed by optional released width-bucket batching.

    Without width_window_batches, quotas remain per batch. Otherwise one bounded
    window's metadata is read for its width permutation. Pool cursors, window
    seeds and completed-output draws fully determine restart; no epoch plan or
    population metadata is retained. PNG/worker queues remain bounded separately.
    """
    def __init__(self,path,cfg,start=0,draws=None):
        self.store=IndexedStore(path,cfg['cache_bytes']);self.cfg=cfg;self.start=start
        self.n=cfg['line_draws'] if draws is None else draws;self.bs=cfg['batch_size']
        self.pool_names={p:(p+'-'+cfg[p+'_subset'] if p in ('eleni','digital') else
                           'old_real-'+cfg['removal_policy'] if p=='old_real' else
                           'synthetic_'+cfg['synthetic_mode']) for p in cfg['pools']}
        self.counts={p:self.store.count(name) for p,name in self.pool_names.items()}
        self.fresh_names={}
        self.script_plan=None
        if cfg.get('script_shares') is not None:
            self.script_plan=self.make_script_plan(cfg)
            self.calibration=None
            from .scan_augment import validate_calibration
            if cfg['augmentation_ranges']:self.calibration=validate_calibration(cfg['augmentation_ranges'])
            self.store.close()
            return
        period=cfg.get('fresh_period_line_draws',0)
        if period and cfg['synthetic_mode']=='fresh' and 'synthetic' in self.pool_names:
            for epoch in range(1,math.ceil(cfg['line_draws']/period)+1):
                name=f'synthetic_fresh_{epoch:04d}'
                count=self.store.count(name)
                if not count:raise ValueError('unprepared fresh period '+name)
                self.fresh_names[epoch]=(name,count)
            self.counts['synthetic']=self.fresh_names[1][1]
        if not all(self.counts.values()):raise ValueError('empty training pool '+str(self.counts))
        from .scan_augment import validate_calibration
        self.calibration=validate_calibration(cfg['augmentation_ranges']) if cfg['augmentation_ranges'] else None
        self.store.close()
    def __len__(self):return self.n
    def make_script_plan(self,cfg):
        from .retrain_scripts import ScriptDrawPlan
        return ScriptDrawPlan(self.store,cfg)
    def draw_image(self,row):
        return self.store.image(row['_rowid'])
    def sample_member_row(self,pool_name,ordinal):
        return self.script_plan.member_row(pool_name,ordinal) if self.script_plan else self.store.row(pool_name,ordinal)
    def close(self):
        self.store.close()
        if self.script_plan:self.script_plan.close()
    def plan_copy(self):
        import copy
        clone=copy.copy(self);clone.store=IndexedStore(self.store.path,self.cfg['cache_bytes'])
        if self.script_plan:
            clone.script_plan=copy.copy(self.script_plan)
            clone.script_plan.__dict__.update(self.script_plan.__getstate__())
            clone.script_plan.store=clone.store
        return clone
    def draw_row(self,absolute):
        """Canonical draw order, before width permutation; no raster decoding."""
        if self.script_plan:return self.script_plan.draw_row(absolute)
        unit=self.bs*self.cfg.get('width_window_batches',1)
        step=absolute//unit;slot=absolute%unit
        n=min(unit,self.cfg['line_draws']-step*unit)
        q=quotas(n,self.cfg['pools']);pool=None
        for p,k in q.items():
            if slot<k:pool=p;break
            slot-=k
        if pool is None:raise IndexError(absolute)
        cursor=step*quotas(unit,self.cfg['pools'])[pool]+slot
        seed=self.cfg['data_seed'];r=pool_rng(seed,pool,cursor)
        pool_name=self.pool_names[pool];pool_count=self.counts[pool]
        if pool=='synthetic' and self.fresh_names:
            from fractions import Fraction
            share=Fraction(str(self.cfg['pools'][pool]))
            period=cursor*share.denominator//(share.numerator*self.cfg['fresh_period_line_draws'])+1
            pool_name,pool_count=self.fresh_names[period]
        row=self.store.row(pool_name,r.randrange(pool_count))
        return row,pool,cursor,pool_name,pool_count,r
    def batches(self):
        """Bounded stateless windows; indices address canonical draws.

        PackedWidthBatchSampler is the released --pack-bucket-tails policy.
        Rebuild only the current window when resuming; skip completed batches.
        """
        window=self.bs*self.cfg.get('width_window_batches',1)
        budget=self.cfg.get('max_padded_pixels')
        if not budget and self.start%self.bs:raise ValueError('resume must be at an update boundary')
        from .data import PackedWidthBatchSampler
        for base in range(self.start//window*window,self.start+self.n,window):
            n=min(window,self.cfg['line_draws']-base)
            if self.cfg.get('width_window_batches'):
                widths=[self.draw_row(i)[0]['width'] for i in range(base,base+n)]
                sampler=PackedWidthBatchSampler(widths,self.bs,seed=self.cfg['data_seed'],shuffle=True)
                sampler.set_epoch(base//window)
                plan=list(sampler)
                # Stage 2 windows are full. For generic partial windows, keep
                # the sole short batch last, so draw cursor arithmetic holds.
                plan.sort(key=lambda b:len(b)!=self.bs)
            else:plan=[list(range(i,min(i+self.bs,n))) for i in range(0,n,self.bs)]
            offset=base
            for batch in plan:
                pieces=[batch]
                if budget:
                    # Include the frozen 128px halo; use worst-case width when
                    # augmentation can change the image geometry.
                    width=2560 if self.cfg.get('augmentation_mix') else max(widths[i] if self.cfg.get('width_window_batches') else self.draw_row(base+i)[0]['width'] for i in batch)
                    limit=int(budget)//(48*(width+128))
                    if limit<1:raise ValueError('max_padded_pixels cannot fit one padded line')
                    pieces=[batch[i:i+limit] for i in range(0,len(batch),limit)]
                for piece in pieces:
                    if offset<self.start<offset+len(piece):raise ValueError('resume cursor is inside a budget batch')
                    if offset>=self.start:yield [base+i-self.start for i in piece]
                    offset+=len(piece)
    def __getitem__(self,index):
        absolute=index+self.start;step=absolute//self.bs
        row,pool,cursor,pool_name,pool_count,r=self.draw_row(absolute)
        with Image.open(io.BytesIO(self.draw_image(row))) as im:arr=np.asarray(im).copy()
        spec=(self.cfg.get('augmentation_mix') or {}).get(pool)
        if spec and spec.get('profile','off')!='off' and spec['strength']:
            from .augment import augment
            from .scan_augment import needs_donor
            donor=None
            if needs_donor(self.cfg['seed'],step,row['line_id'],absolute,spec['profile'],spec.get('margin'),self.calibration) and pool_count>1:
                j=r.randrange(pool_count);d=self.sample_member_row(pool_name,j)
                if d['line_id']==row['line_id']:d=self.sample_member_row(pool_name,(j+1)%pool_count)
                with Image.open(io.BytesIO(self.draw_image(d))) as im:donor=np.asarray(im).copy()
            arr,_=augment(arr,seed=self.cfg['seed'],epoch=step,line_id=row['line_id'],occurrence=absolute,
                          label_ids=row['label_ids'],profile=spec['profile'],strength=spec['strength'],
                          calibration=self.calibration,margin=spec.get('margin'),donor_image=donor)
        group=next(((key,str(row[key])) for key in ('sitting','source_doc_id','document','book_id') if row.get(key)),None)
        return dict(image=arr,width=arr.shape[1],label=np.asarray(row['label_ids'],dtype=np.int64),script_class=row['script_class'],pool=pool,line_id=row['line_id'],group_id=(group[0]+':'+group[1]) if group else None,pool_cursor=cursor,script_group=row.get('script_group'),draw_stream=row.get('draw_stream'),source_dataset=row.get('source_dataset') or pool,width_bucket=((arr.shape[1]+127)//128)*128)


def collate_draws(samples, output_stride=4):
    from .data import collate_strips
    batch=collate_strips(samples, output_stride=output_stride)
    batch['draw_records']=[{k:s[k] for k in ('pool','line_id','group_id','pool_cursor','source_dataset','width_bucket','script_group','draw_stream')} for s in samples]
    return batch



def batch_composition(records):
    """Composition of exactly the batch yielded to the optimiser (not a plan)."""
    from collections import Counter
    return dict(lines=len(records),pools=dict(Counter(r['pool'] for r in records)),
                sources=dict(Counter(r['source_dataset'] for r in records)),
                scripts=dict(Counter(r.get('script_group') for r in records if r.get('script_group'))),
                source_scripts=dict(Counter(r.get('draw_stream') for r in records if r.get('draw_stream'))),
                width_buckets=dict(Counter(str(r['width_bucket']) for r in records)),
                source_width_buckets=dict(Counter(r['source_dataset']+'|'+str(r['width_bucket']) for r in records)))

def worker_init(_):
    import cv2
    cv2.setNumThreads(1)
    if 'torch' in __import__('sys').modules:
        import torch
        torch.set_num_threads(1)


_worker_dataset=None


def _init_background(dataset):
    global _worker_dataset
    worker_init(0);_worker_dataset=dataset


def _prepare_batch(indices):
    # Return numpy/ordinary Python only. Torch tensors would make multiprocessing
    # use shared-memory IPC, which is unavailable in the processor-only sandbox.
    return [_worker_dataset[i] for i in indices]


class BackgroundBatches:
    def __init__(self,ds,*,output_stride=None):
        from .model import cfg_output_stride
        self.dataset=ds;self.prefetch_factor=ds.cfg['prefetch_batches']
        self.output_stride=int(output_stride) if output_stride is not None else cfg_output_stride(ds.cfg)
    def __len__(self):
        if self.dataset.cfg.get('max_padded_pixels'):raise TypeError('budget batches have variable count; report progress by line draws')
        return math.ceil(len(self.dataset)/self.dataset.bs)
    def __iter__(self):
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor
        from collections import deque
        ds=self.dataset;cfg=ds.cfg;pending=deque();indices_iter=iter(prefetched_plans(ds) if cfg.get('prefetch_width_plans',True) else ds.batches());exhausted=False
        executor=ProcessPoolExecutor(max_workers=cfg['num_workers'],mp_context=multiprocessing.get_context('spawn'),
                                     initializer=_init_background,initargs=(ds,))
        try:
            limit=max(1,cfg['num_workers']*cfg['prefetch_batches'])
            while not exhausted or pending:
                while not exhausted and len(pending)<limit:
                    indices=next(indices_iter,None)
                    if indices is None:exhausted=True;break
                    pending.append(executor.submit(_prepare_batch,indices))
                if pending:yield collate_draws(pending.popleft().result(), output_stride=self.output_stride)
        finally:
            for future in pending:future.cancel()
            executor.shutdown(wait=True,cancel_futures=True)
            if hasattr(indices_iter,'close'):indices_iter.close()


def draw_loader(ds,*,output_stride=None):
    from functools import partial
    import torch
    from torch.utils.data import DataLoader
    from .model import cfg_output_stride
    c=ds.cfg
    stride=int(output_stride) if output_stride is not None else cfg_output_stride(c)
    collate_fn=collate_draws if stride==4 else partial(collate_draws,output_stride=stride)
    if c.get('loader')=='torch':
        kwargs=dict(num_workers=c['num_workers'],collate_fn=collate_fn,pin_memory=c.get('pin_memory',False),
                    generator=torch.Generator().manual_seed(c['data_seed']),worker_init_fn=worker_init)
        if c['num_workers']:kwargs.update(prefetch_factor=c['prefetch_batches'],multiprocessing_context='spawn')
        return DataLoader(ds,batch_sampler=prefetched_plans(ds) if c.get('prefetch_width_plans',True) else ds.batches(),**kwargs)
    if c['num_workers']:return BackgroundBatches(ds,output_stride=stride)
    return DataLoader(ds,batch_sampler=ds.batches(),num_workers=0,
                      collate_fn=collate_fn,pin_memory=False,generator=torch.Generator().manual_seed(c['data_seed']))


def prefetched_plans(ds):
    """One future width window overlaps training; independent read-only connection.

    At most two windows of integer indices are retained. Producer is a thread,
    so it cannot consume parent Torch/NumPy RNG; Draws uses local seeded RNGs.
    Generator.close() joins it and closes its own store even on early stop.
    """
    from concurrent.futures import ThreadPoolExecutor
    clone=ds.plan_copy()
    plan=iter(clone.batches());window=ds.bs*ds.cfg.get('width_window_batches',1)
    remaining=min(window-ds.start%window,ds.n)
    def next_window(n):
        result=[];count=0
        try:
            while count<n:
                item=next(plan,None)
                if item is None:break
                result.append(item);count+=len(item)
            return result
        finally:
            clone.close()
    executor=ThreadPoolExecutor(max_workers=1)
    future=executor.submit(next_window,remaining)
    try:
        while True:
            items=future.result()
            if not items:break
            future=executor.submit(next_window,window)
            yield from items
    finally:
        future.cancel();executor.shutdown(wait=True,cancel_futures=True)
        # SQLite connections must be closed on their creating thread, so the
        # producer releases it at each window below instead of in the consumer.
