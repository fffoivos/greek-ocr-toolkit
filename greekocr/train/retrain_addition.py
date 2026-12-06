"""Interleave new-source batches with an unchanged baseline batch stream."""

import copy
import json
from contextlib import closing

from torch.utils.data import Dataset

from .retrain_data import Draws, IndexedStore, connect, pool_rng
from .retrain_identity import checked_store, file_sha


def baseline_batches_after(step, baseline, total):
    """Number of baseline batches in the first step optimiser updates."""
    return step * baseline // total


class Cohort(Draws):
    """Use the original width planner and image loader on a dedicated cohort."""

    def __init__(self, cfg, start, draws, *, spec=None, horizon=None):
        spec = cfg["addition"] if spec is None else spec
        self.cfg = dict(cfg, line_draws=spec["draws"] if horizon is None else horizon)
        self.start, self.n, self.bs = start, draws, cfg["batch_size"]
        self.store = IndexedStore(spec["store"], cfg["cache_bytes"])
        self.script_plan = None
        self.index = IndexedStore(spec["index"], 0)
        self.member, self.count = spec["membership"], spec["lines"]
        self.script, self.source = spec["script"], spec["source"]
        from .scan_augment import validate_calibration
        self.calibration = validate_calibration(cfg["augmentation_ranges"]) if cfg.get("augmentation_ranges") else None

    def sample_member_row(self, pool_name, ordinal):
        result = self.index.db().execute("SELECT rowid FROM members WHERE pool=? AND ordinal=?",
                                         (pool_name, ordinal)).fetchone()
        if result is None:
            raise ValueError("missing frozen addition ordinal")
        rowid, = result
        row = json.loads(self.store.db().execute("SELECT metadata FROM lines WHERE id=?", (rowid,)).fetchone()[0])
        if row["split"] != "train":
            raise ValueError("non-training row in addition cohort")
        row["_rowid"] = rowid
        return row

    def draw_row(self, absolute):
        stream = self.source + "-addition|" + self.script
        rng = pool_rng(self.cfg["data_seed"], stream, absolute)
        ordinal = rng.randrange(self.count)
        result = self.index.db().execute("SELECT rowid FROM members WHERE pool=? AND ordinal=?",
                                         (self.member, ordinal)).fetchone()
        if result is None:
            raise ValueError("missing frozen addition ordinal")
        rowid, = result
        row = json.loads(self.store.db().execute("SELECT metadata FROM lines WHERE id=?", (rowid,)).fetchone()[0])
        if row["split"] != "train":
            raise ValueError("non-training row in addition cohort")
        row.update(_rowid=rowid, script_group=self.script, draw_stream=stream)
        return row,self.source,absolute,self.member,self.count,rng

    def close(self):
        super().close()
        self.index.close()

    def plan_copy(self):
        clone=copy.copy(self)
        clone.store=IndexedStore(self.store.path,self.cfg["cache_bytes"])
        clone.index=IndexedStore(self.index.path,0)
        return clone


class AdditionDraws(Dataset):
    def __init__(self, store, cfg, start):
        self.cfg, self.start, self.n = cfg,start,cfg["line_draws"]-start
        self.bs = batch = cfg["batch_size"]
        spec = cfg["addition"]
        base, extra = spec["baseline_draws"], spec["draws"]
        if (min(base,extra)<=0 or any(n%batch for n in (base,extra,start)) or self.n<0
                or base+extra!=cfg["line_draws"] or cfg.get("augmentation_mix") or cfg.get("max_padded_pixels")
                or cfg["schedule"]!="warmup_cosine"):
            raise ValueError("addition requires fixed batches, no augmentation and a valid cosine horizon")
        if (file_sha(spec["index"])!=spec["index_sha256"]
                or file_sha(spec["store_receipt"])!=spec["store_receipt_sha256"]
                or checked_store(spec["store"],spec["store_receipt"])["store_sha256"]!=spec["store_sha256"]):
            raise ValueError("frozen addition cohort or store changed")
        with closing(connect(spec["index"])) as db:
            n=db.execute("SELECT count(*) FROM members WHERE pool=?",(spec["membership"],)).fetchone()[0]
        if n!=spec["lines"]:
            raise ValueError("addition membership census changed")
        self.baseline_updates, self.total_updates = base//batch, (base+extra)//batch
        self.start_update = start//batch
        self.base_start = baseline_batches_after(self.start_update,self.baseline_updates,self.total_updates)*batch
        self.new_start = start-self.base_start
        self.base = Draws(store,dict(cfg,line_draws=base),start=self.base_start,draws=base-self.base_start)
        self.new = Cohort(cfg,self.new_start,extra-self.new_start)

    def __len__(self):
        return self.n

    def __getitem__(self,key):
        added,index=key
        return (self.new if added else self.base)[index]

    def batches(self):
        old,new = iter(self.base.batches()),iter(self.new.batches())
        used = self.base_start//self.bs
        for update in range(self.start_update+1,self.total_updates+1):
            target = baseline_batches_after(update,self.baseline_updates,self.total_updates)
            if target>used:
                yield [(False,i) for i in next(old)]
                used=target
            else:
                yield [(True,i) for i in next(new)]

    def close(self):
        self.base.close()
        self.new.close()

    def plan_copy(self):
        clone=copy.copy(self)
        clone.base=self.base.plan_copy()
        clone.new=self.new.plan_copy()
        return clone
