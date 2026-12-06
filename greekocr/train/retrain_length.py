"""Fixed-horizon batch streams for the T16 length forks."""

from bisect import bisect_left
from collections import defaultdict
from contextlib import closing
from fractions import Fraction
import json
from pathlib import Path

from .retrain_addition import Cohort
from .retrain_data import Draws, IndexedStore, connect
from .retrain_identity import checked_store, digest, file_sha, stat_identity
from .retrain_scripts import SCRIPT_MAP, ScriptDrawPlan


class BatchMix:
    """A repeating interleave with exact counts per cycle and absolute cursors."""

    def __init__(self, weights):
        if not weights or any(n<=0 for n in weights):
            raise ValueError("positive mix weights required")
        events=sorted((Fraction(i,n),s) for s,n in enumerate(weights) for i in range(1,n+1))
        self.weights=tuple(weights)
        self.order=tuple(s for _,s in events)
        self.positions=defaultdict(list)
        for i,s in enumerate(self.order):
            self.positions[s].append(i)

    def prefix(self, updates):
        cycles,remainder=divmod(updates,len(self.order))
        return [cycles*n+bisect_left(self.positions[s],remainder) for s,n in enumerate(self.weights)]

    def sources(self,start,end):
        return (self.order[i%len(self.order)] for i in range(start,end))


def plan_lengths(spec,batch,width):
    counts=BatchMix(spec["weights"]).prefix(spec["planning_updates"])
    return [-(-n//width)*width*batch for n in counts]


def validate_mix(spec):
    if file_sha(spec["supplement_index"])!=spec["supplement_sha256"]:
        raise ValueError("synthetic extension index changed")
    for p,identity in spec["fresh_stores"].items():
        if stat_identity(p)!=identity:
            raise ValueError("fresh synthetic store stat changed")
    stores=set()
    for e in spec["additions"]:
        if (file_sha(e["index"])!=e["index_sha256"]
                or file_sha(e["store_receipt"])!=e["store_receipt_sha256"]):
            raise ValueError("addition input binding changed")
        with closing(connect(e["index"])) as db:
            actual=db.execute("SELECT count(*) FROM members WHERE pool=?",(e["membership"],)).fetchone()[0]
        if actual!=e["lines"]:
            raise ValueError("addition membership changed")
        if e["store"] not in stores:
            if checked_store(e["store"],e["store_receipt"])["store_sha256"]!=e["store_sha256"]:
                raise ValueError("addition source store changed")
            stores.add(e["store"])


def mix_prefix(parent,child,prefix):
    spec=parent["length_mix"];batch=parent["batch_size"]
    if (prefix<=0 or prefix%batch or prefix>min(parent["line_draws"],child["line_draws"])
            or parent["script_index"]!=child["script_index"]):
        raise ValueError("invalid length fork prefix")
    validate_mix(spec)
    mix=BatchMix(spec["weights"])
    return dict(draws=prefix,stream_updates=mix.prefix(prefix//batch),
                fixed_width_plan=plan_lengths(spec,batch,parent["width_window_batches"]),
                mix_sha256=digest(spec),data_seed=parent["data_seed"])


class LengthPlan(ScriptDrawPlan):
    def __init__(self,store,cfg):
        self.supplement=IndexedStore(cfg["length_mix"]["supplement_index"],0)
        self.routes=cfg["length_mix"]["routes"]
        self.fresh={}
        super().__init__(store,cfg)

    def member_db(self,name):
        return self.supplement.db() if name in self.routes else super().member_db(name)

    def fresh_store(self,path):
        if path not in self.fresh:
            self.fresh[path]=IndexedStore(path,self.store.cache_bytes)
        return self.fresh[path]

    def member_row(self,name,index):
        if name not in self.routes:
            return super().member_row(name,index)
        rowid, = self.member_db(name).execute("SELECT rowid FROM members WHERE pool=? AND ordinal=?",
                                               (name,index)).fetchone()
        path=self.routes[name]
        src=self.store if path==self.store.path else self.fresh_store(path)
        raw=src.db().execute("SELECT metadata FROM lines WHERE id=?",(rowid,)).fetchone()[0]
        row=json.loads(raw)
        if row["split"]!="train":
            raise ValueError("synthetic extension is not TRAIN")
        if src is not self.store:
            row["_store"]=path
            pool,script,_,_=json.loads(name)
            row["script_class"]=next(cls for cls,s in SCRIPT_MAP.items() if s==script)
            row["source_dataset"]=row.get("source_dataset") or row.get("source") or row.get("route") or pool
            row["document"]=row.get("document") or row.get("document_id") or row.get("source_doc_id") or row.get("doc_id")
        return dict(row,_rowid=rowid)

    def close(self):
        super().close()
        self.supplement.close()
        for store in self.fresh.values():
            store.close()

    def __getstate__(self):
        state=super().__getstate__()
        state.update(fresh={},supplement=IndexedStore(self.supplement.path,0))
        return state


class LengthBaseline(Draws):
    def make_script_plan(self,cfg):
        return LengthPlan(self.store,cfg)

    def draw_image(self,row):
        if "_store" in row:
            return self.script_plan.fresh_store(row["_store"]).image(row["_rowid"])
        return super().draw_image(row)


class LengthDraws:
    def __init__(self,store,cfg,start):
        self.cfg,self.start=cfg,start
        self.n=cfg["line_draws"]-start
        self.bs=batch=cfg["batch_size"]
        spec=cfg["length_mix"]
        if (self.n<0 or start%batch or self.n%batch
                or cfg.get("max_padded_pixels") or cfg["line_draws"]//batch>spec["planning_updates"]):
            raise ValueError("invalid fixed-horizon length plan")
        if cfg.get("augmentation_mix"):
            from .scan_augment import validate_source_profiles
            validate_source_profiles(cfg["augmentation_mix"])
            if cfg["augmentation_mix"].get("synthetic"):
                raise ValueError("synthetic has accepted generator degradation only")
        validate_mix(spec)
        self.mix=BatchMix(spec["weights"])
        a=self.mix.prefix(start//batch)
        b=self.mix.prefix(cfg["line_draws"]//batch)
        sizes=[(x*batch,(y-x)*batch,h)
               for x,y,h in zip(a,b,plan_lengths(spec,batch,cfg["width_window_batches"]),strict=True)]
        cursor,count,horizon=sizes[0]
        self.streams=[LengthBaseline(store,dict(cfg,line_draws=horizon),start=cursor,draws=count)]
        self.streams.extend(Cohort(cfg,offset,n,spec=specification,horizon=h)
                            for (offset,n,h),specification in zip(sizes[1:],spec["additions"],strict=True))

    def __len__(self):
        return self.n

    def __getitem__(self,key):
        stream,index=key
        return self.streams[stream][index]

    def batches(self):
        its=[iter(stream.batches()) for stream in self.streams]
        for s in self.mix.sources(self.start//self.bs,(self.start+self.n)//self.bs):
            yield [(s,i) for i in next(its[s])]

    def plan_copy(self):
        import copy
        result=copy.copy(self)
        result.streams=[s.plan_copy() for s in self.streams]
        return result

    def close(self):
        for s in self.streams:
            s.close()
