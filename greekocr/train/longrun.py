"""Opt-in C1 runner. Ordinary `greekocr.train.train` defaults remain unchanged.

Example (future authorized machine):
 python -m greekocr.train.longrun --store inputs.sqlite --config arm.json --out arm
 python -m greekocr.train.longrun --store inputs.sqlite --config arm.json --out finish8 --branch arm/epoch-0008.pt

No provisioning, network, shell launch or spending code lives here. Mac tests use
CPU toys only. Checkpoints are trusted local full-state PyTorch artifacts.
"""
import argparse
from dataclasses import dataclass, asdict, field
import hashlib
import json
import math
import os
from pathlib import Path

import torch
from . import train as legacy
from .augment import Strengths
from .cer import load_codec
from .longdata import sha
from .mix import assemble

RECIPE_SHA='2f228950e9a508b5e130e82ce5b89de2b911be4a23872c3acc7f53e83c59dce7'
X1_BINARY_SHA='f0f625a48302341aa088bf87c046e192595ec1fcf733c92f4d6cf97437acfd0f'
DEV=('seal04_dev','harvest_dev')
TEST=('seal04_test','harvest_test')


@dataclass
class Config:
    # Released x1 recipe, with separate opt-in deltas.
    epochs: int=8
    bs: int=256
    epoch_rows: int=1586454
    seed: int=0
    data_seed: int=20261015
    lr: float=.001557039425821051
    beta1: float=.9276696010439821
    wd: float=.025859000361282754
    clip: float=5.
    width_mult: float=1.
    schedule: str='onecycle'
    steady_lr: float=.0007785197129105255
    warmup_steps: int=2000
    finish_steps: int=6198
    finish_floor: float=.01
    real_augment: float=0.
    augmentation: dict=field(default_factory=dict)
    augmentation_mix: dict=field(default_factory=dict)
    augmentation_ranges: dict=field(default_factory=dict)
    drop_path: float=0.
    bounded_loader: bool=False
    cache_bytes: int=4<<20
    model_cache_entries: int=16
    workers: int=0
    eval_every_steps: int=0  # zero = epoch CER, released selection set
    pooled_dev: bool=False
    fresh_manifest: str|None=None
    durable_every: int=100
    archive_epochs: bool=True
    device: str='cpu'
    # Zero patience disables the finite-explosion pilot guard for released-off parity.
    explosion_patience: int=0
    explosion_factor: float=10.
    explosion_loss_floor: float=20.
    purpose: str='infrastructure-qualification'
    reconstruction_receipt: str|None=None
    removal_receipt: str|None=None
    suspect_policy: str='keep'
    draw_policy: str='released-size'
    accepted_generator: str|None=None
    common_bucket_strength: float=0.
    cuda_qualification_receipt: str|None=None
    memory_qualification_receipt: str|None=None


    def validate(self):
        for k in ('epochs','bs','epoch_rows','finish_steps','durable_every'):
            if type(getattr(self,k)) is not int or getattr(self,k)<1:raise ValueError(k+' must be positive integer')
        if self.schedule not in ('onecycle','steady'):raise ValueError('unknown schedule')
        if self.epoch_rows%2:raise ValueError('epoch_rows must be even for half-synthetic policy')
        if not 0<=self.drop_path<1 or not 0<=self.real_augment<=2:raise ValueError('regularization out of range')
        if self.workers<0 or self.cache_bytes<0 or self.model_cache_entries<0 or self.eval_every_steps<0 or self.warmup_steps<0:
            raise ValueError('negative loader/schedule setting')
        if not 0<self.finish_floor<=1 or min(self.lr,self.steady_lr)<=0:raise ValueError('invalid learning rate')
        if not 0<=self.beta1<1 or self.wd<0 or self.clip<=0:raise ValueError('invalid optimizer setting')
        if any(isinstance(v,float) and not math.isfinite(v) for v in asdict(self).values()):raise ValueError('nonfinite config')
        if self.explosion_patience<0 or self.explosion_factor<=1 or self.explosion_loss_floor<=0:raise ValueError('explosion guard')
        if self.purpose not in ('infrastructure-qualification','scientific'):raise ValueError('purpose')
        if self.suspect_policy not in ('keep','remove') or self.draw_policy not in ('released-size','filtered-pass'):raise ValueError('data policy')
        if not 0<=self.common_bucket_strength<=2:raise ValueError('bucket strength')
        if self.purpose=='scientific' and not all((self.reconstruction_receipt,self.removal_receipt,self.fresh_manifest,self.accepted_generator,self.cuda_qualification_receipt,self.memory_qualification_receipt)):
            raise ValueError('scientific run requires reconstruction, B receipt, accepted fresh generator, target CUDA and memory qualification')
        Strengths(**self.augmentation)
        from .scan_augment import validate_source_profiles, validate_calibration
        validate_source_profiles(self.augmentation_mix)
        if self.augmentation_ranges:validate_calibration(self.augmentation_ranges)
        return self


class BatchSuffix:
    def __init__(self,plan,cursor):self.plan=plan;self.cursor=cursor
    def __iter__(self):return iter(self.plan[self.cursor:])
    def __len__(self):return len(self.plan)-self.cursor


class SteadySchedule:
    """Rates used by update k+1; completed counts are never horizon-scaled."""
    def __init__(self,opt,peak,warmup,*,start_step=0,decay_steps=None,start_lr=None,floor=.01):
        self.opt=opt;self.peak=peak;self.warmup=warmup;self.last_epoch=start_step
        self.decay_steps=decay_steps;self.start_lr=peak if start_lr is None else start_lr;self.floor=floor
        self._apply()
    def rate(self):
        if self.decay_steps is not None:
            fraction=min(1,self.last_epoch/self.decay_steps)
            end=self.peak*self.floor
            return end+(self.start_lr-end)*.5*(1+math.cos(math.pi*fraction))
        return self.peak*(.04+.96*min(1,self.last_epoch/self.warmup)) if self.warmup else self.peak
    def _apply(self):
        for g in self.opt.param_groups:g['lr']=self.rate()
    def step(self):self.last_epoch+=1;self._apply()
    def get_last_lr(self):return [g['lr'] for g in self.opt.param_groups]
    def state_dict(self):
        return {k:v for k,v in vars(self).items() if k!='opt'}
    def load_state_dict(self,state):
        for key in ('peak','warmup','decay_steps','start_lr','floor'):
            if state[key]!=getattr(self,key):raise ValueError('scheduler configuration mismatch: '+key)
        self.last_epoch=state['last_epoch'];self._apply()


# Public compatibility names; one implementation with released Segment.
rng_state=legacy.rng_state
restore_rng=legacy.restore_rng

def draw_digest(rows):
    h=hashlib.sha256();h.update(b'[')
    for i,row in enumerate(rows):
        if i:h.update(b',')
        h.update(json.dumps([row['line_id'],row.get('_component'),row.get('_pool_index')],
                            ensure_ascii=False,separators=(',',':')).encode())
    h.update(b']');return h.hexdigest()


def atomic_json(path,value):
    path=Path(path);tmp=path.with_suffix(path.suffix+'.tmp')
    with tmp.open('w') as stream:
        json.dump(value,stream,indent=2,ensure_ascii=False,allow_nan=False);stream.write('\n');stream.flush();os.fsync(stream.fileno())
    tmp.replace(path)


def save(path,state):
    state=dict(state,state_hash_version=2)
    state['state_sha256']=legacy.checkpoint_state_sha256(state)
    legacy.atomic_torch_save(path,state)
    return state


def read_checkpoint(path):
    legacy._runtime()
    state=torch.load(path,map_location='cpu',weights_only=False)
    if state.get('schema')!='C1-state-v1' or state.get('state_sha256')!=legacy.checkpoint_state_sha256(state):
        raise ValueError('checkpoint digest/schema mismatch')
    return state


def rows_for_epoch(store,cfg,epoch,fresh=None):
    names=['non_parliament','parliament','synthetic']
    groups=[store.pools.get(name,[]) for name in names]
    real_count=sum(len(g) for g in groups[:2])
    if not real_count:raise ValueError('missing real training pools')
    fresh_store=None;entry=None
    if fresh:
        fresh_store,groups[2],entry=fresh.open(epoch,cfg.cache_bytes)
    fractions=[len(groups[0])/real_count/2,len(groups[1])/real_count/2,.5]
    rows,counts=assemble(groups,fractions,cfg.data_seed,epoch,cfg.epoch_rows,exact_rows=True)
    if fresh and fresh.pool_rows is None and counts[2]>len(groups[2]):raise ValueError('fresh pool would repeat')
    return rows,fresh_store,entry


def evaluate(model,store,pools,codec,cfg):
    from .train import evaluate_pools
    return evaluate_pools(model,store,pools,codec,cfg)


def run(*args,**kwargs):
    """Compatibility entry point; the maintained trainer owns execution."""
    if len(args)>1 and isinstance(args[1],dict) and args[1].get('programme')=='retrain-t0':
        from .retrain import run as retrain
        return retrain(*args,**kwargs)
    return legacy.train_longrun(*args,**kwargs)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--store',required=True);p.add_argument('--config',required=True);p.add_argument('--out',required=True)
    p.add_argument('--resume');p.add_argument('--branch');p.add_argument('--codec')
    a=p.parse_args(argv)
    return run(a.store,json.loads(Path(a.config).read_text()),a.out,resume=a.resume,branch=a.branch,codec_path=a.codec)

if __name__=='__main__':raise SystemExit(main())
