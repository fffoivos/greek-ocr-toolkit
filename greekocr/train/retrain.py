"""November run orchestration using train.batch_updates (no new numerical path)."""
import argparse
import copy
import json
import math
import os
from pathlib import Path
import signal
import time
import torch
from . import train as legacy
from .longrun import atomic_json
from .longdata import canonical,sha
from .retrain_configs import validate
from .retrain_data import Draws,draw_loader,IndexedStore
from .retrain_eval import evaluate,inference_dtype


class Schedule:
    """Update-indexed rates: first used rate >0; last used rate = peak/1000."""
    def __init__(self,opt,cfg,total):
        self.opt=opt;self.cfg=cfg;self.total=total;self.completed=0;self.apply()
    def rate(self,index):
        c=self.cfg;b=c['batch_size']
        if self.total==1:return c['peak_lr']*c['floor_ratio']
        warm=min(c['warmup_updates'],max(0,self.total-1)) if 'warmup_updates' in c else min(math.ceil(c['warmup_line_draws']/b),math.floor(self.total*.1),max(0,self.total-1))
        if warm and index<warm:return c['peak_lr']*(index+1)/warm
        if c['schedule']=='steady_finish':
            finish=min(math.ceil(c['finish_line_draws']/b),self.total-warm)
            decay_start=self.total-finish
            if index<decay_start:return c['peak_lr']
        else:decay_start=warm
        t=min(1,max(0,(index-decay_start)/max(1,self.total-1-decay_start)))
        return c['peak_lr']*(c['floor_ratio']+(1-c['floor_ratio'])*.5*(1+math.cos(math.pi*t)))
    def apply(self):
        for g in self.opt.param_groups:g['lr']=self.rate(min(self.completed,self.total-1))
    def step(self):self.completed+=1;self.apply()
    def state_dict(self):return dict(completed=self.completed,total=self.total)
    def load_state_dict(self,s):
        if s['total']!=self.total:raise ValueError('schedule horizon changed')
        self.completed=s['completed'];self.apply()


def runtime_binding(device):
    """Numerical compatibility is strict; host and GPU UUIDs are provenance."""
    identity=copy.deepcopy(legacy.runtime_identity(device))
    provenance={k:identity.pop(k) for k in ('host','platform') if k in identity}
    import socket
    provenance.setdefault('host',socket.gethostname())
    gpu=identity.get('gpu')
    if isinstance(gpu,dict):
        for k in ('uuid','index','pci_bus_id'):
            if k in gpu:provenance['gpu_'+k]=gpu.pop(k)
    import cv2
    identity['opencv']=cv2.__version__
    from importlib.metadata import version
    identity['libraries']={name:version(name) for name in ('rapidfuzz','pyarrow','safetensors')}
    return identity,provenance


def configure_cuda_memory(cfg):
    fraction=cfg.get('cuda_memory_fraction')
    if fraction is not None:
        if not 0<float(fraction)<=1:raise ValueError('cuda_memory_fraction must be in (0,1]')
        if torch.device(cfg['device']).type=='cuda':torch.cuda.set_per_process_memory_fraction(float(fraction))


def run(store_path,cfg,out,*,resume=None,stop_after=None,model_factory=None,rehearsal=False,branch=None,codec_path=None,store_receipt=None,branch_parent=None,fork_steps=()):
    from .retrain_identity import RUNTIME_ENVIRONMENT,check_numerical_runtime,ctc_scope
    contract=cfg.get('numerical_runtime')
    # Capture the launch environment before config validation imports OpenCV,
    # whose loader adds its own library path for subprocesses.
    launch_environment={key:os.environ.get(key) for key in RUNTIME_ENVIRONMENT} if contract is not None else None
    from .cer import load_codec
    from .ctc_health import CtcHealth
    from .retrain_eval import final_panels,validate_manifest
    cfg=copy.deepcopy(cfg);validate(cfg,launch=True)
    if codec_path is not None or bool(branch)!=bool(branch_parent) or (branch and resume):
        raise ValueError('fork requires an approved parent identity and a fresh branch directory')
    if fork_steps:
        unit=cfg['width_window_batches']
        horizon=cfg['line_draws']//cfg['batch_size']
        if (cfg['schedule']!='steady_finish' or cfg['finish_line_draws']!=0 or cfg.get('max_padded_pixels')
                or any(step<=cfg['warmup_updates'] or step>horizon
                       or (step%unit and not cfg.get('length_mix')) for step in fork_steps)):
            raise ValueError('fork checkpoints require an aligned fixed-update flat trunk')
    if not rehearsal and torch.device(cfg['device']).type=='cuda' and store_receipt is None:
        raise ValueError('production CUDA runs require a verified store receipt')
    legacy._runtime();legacy.deterministic_setup(cfg['seed'])
    from .retrain_performance import configure_runtime
    configure_runtime(cfg)
    runtime=None
    if not rehearsal or contract is not None:
        runtime,provenance=runtime_binding(cfg['device'])
        runtime['ctc_device']=cfg.get('ctc_device','cpu')
        if cfg.get('training_precision')=='fp32':runtime['autocast_dtype']='None'
        if contract is not None:
            runtime['ctc_scope']=ctc_scope(cfg)
            runtime['environment']=launch_environment
            check_numerical_runtime(cfg,runtime)
    else:provenance={'mode':'processor rehearsal'}
    if 'cuda_memory_fraction' not in cfg:
        if os.environ.get('GH200_CUDA_MEMORY_FRACTION'):cfg['cuda_memory_fraction']=float(os.environ['GH200_CUDA_MEMORY_FRACTION'])
    configure_cuda_memory(cfg)
    codec_path=Path(store_path).parent/'codec.json'
    if not codec_path.exists():
        if cfg.get('require_store_codec') or cfg.get('expected_codec_sha256'):
            raise FileNotFoundError(f'missing required store codec: {codec_path}')
        codec_path=Path(__file__).with_name('codec')/'v2.1.json'
    codec_digest=sha(codec_path)
    if cfg.get('expected_codec_sha256') and codec_digest!=cfg['expected_codec_sha256']:
        raise ValueError(f"codec SHA mismatch: expected {cfg['expected_codec_sha256']}, got {codec_digest}")
    codec=load_codec(str(codec_path))
    manifest_path=Path(store_path).parent/cfg['eval_manifest'];manifest=json.loads(manifest_path.read_text())
    validate_manifest(manifest,cfg)
    from .retrain_identity import checked_store,code_identity,completion_record,validate_resume
    store_digest=checked_store(store_path,store_receipt)['store_sha256'] if store_receipt else sha(store_path)
    binding=dict(config=cfg,store_sha256=store_digest,evaluation_sha256=sha(manifest_path),codec_sha256=codec_digest,
                 code=code_identity())
    if cfg.get('script_shares') is not None:
        from .retrain_scripts import validate_index_source
        validate_index_source(Path(store_path).parent/cfg['script_index'],store_digest)
        binding[cfg['script_index']]=sha(Path(store_path).parent/cfg['script_index'])
    if not rehearsal:
        for name in (cfg['removal_receipt'],cfg['subset_manifest'],'inputs.json'):
            f=Path(store_path).parent/name
            receipt=json.loads(f.read_text());binding[name]=sha(f)
            if name==cfg['removal_receipt'] and receipt.get('input_store_sha256')!=binding['store_sha256']:raise ValueError('removal receipt/store mismatch')
    if runtime is not None:binding['runtime']=runtime
    binding['inference_precision']='bf16' if inference_dtype(cfg) else 'fp32'
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    if resume:validate_resume(out,resume)
    parent=torch.load(resume,map_location='cpu',weights_only=False) if resume else None
    if parent and (parent['binding']!=binding or list(parent['binding']['config']['pools'])!=list(cfg['pools'])):raise ValueError('resume binding changed')
    if not resume and any(out.iterdir()):raise ValueError('new run directory must be empty')
    lineage=None
    if branch:
        from .retrain_wsd import load_fork
        parent,lineage=load_fork(branch,branch_parent,binding,store_path,out)
    atomic_json(out/'config.json',cfg);atomic_json(out/'binding.json',binding)
    import shutil
    shutil.copy2(codec_path,out/'codec.json')
    from .model import TrainWithAux, build_from_config
    model=model_factory(codec) if model_factory else build_from_config(cfg,codec,training=True)
    for m in model.modules():
        if hasattr(m,'_pe_cache'):m.cache_limit=16
    model.to(cfg['device'])
    is_aux = isinstance(model, TrainWithAux)
    arm_th = None
    if is_aux:
        from .heads import build_two_head_codec
        arm_th = build_two_head_codec(codec)
    from .retrain_performance import configure,DrawSchedule,prepare_batch,training_ctc
    configure(cfg,model)
    opt=torch.optim.AdamW(legacy.no_decay_param_groups(model,cfg['weight_decay']),
        lr=cfg['peak_lr'],betas=(cfg['beta1'],cfg['beta2']),eps=cfg.get('epsilon',1e-8))
    total=math.ceil(cfg['line_draws']/cfg['batch_size']);budget=cfg.get('max_padded_pixels')
    sched=DrawSchedule(opt,cfg) if budget else Schedule(opt,cfg,total);health=CtcHealth()
    state=dict(step=0,draws=0,best=None,binding=binding,health={},schema='T2-state-v1',clipped_updates=0,coverage={})
    if parent:
        if is_aux:
            model.serve.load_state_dict(parent['model'], strict=True)
            if 'aux_model' not in parent:
                raise ValueError('full-state resume/fork of TrainWithAux requires aux_model state')
            model.aux.load_state_dict(parent['aux_model'], strict=True)
        else:
            model.load_state_dict(parent['model'], strict=True)
        opt.load_state_dict(parent['opt'])
        if branch:
            sched.completed=parent['step'];sched.apply()
        else:sched.load_state_dict(parent['sched'])
        legacy.restore_rng(parent['rng']);state.update({k:parent[k] for k in state if k not in ('binding',)})
        health.__dict__.update(parent['health'])
        if branch:
            state['best']=None
            state['fork_parent']=lineage
        elif parent.get('fork_parent'):
            state['fork_parent']=parent['fork_parent']
        if not branch and (out/'curves.jsonl').exists():
            with (out/'curves.jsonl').open('r+b') as f:f.truncate(parent['curve_bytes'])
    state['hosts']=list(parent.get('hosts',[])) if parent else []
    state['hosts'].append(provenance)
    atomic_json(out/'hosts.json',state['hosts'])
    draw_cfg=cfg
    if not cfg.get('length_mix') and (state.get('fork_parent') or cfg.get('full_terminal_window')):
        from .retrain_wsd import branch_draw_config
        draw_cfg=branch_draw_config(cfg)
    if cfg.get('length_mix'):
        from .retrain_length import LengthDraws
        ds=LengthDraws(store_path,cfg,state['draws'])
    elif cfg.get('addition'):
        from .retrain_addition import AdditionDraws
        ds=AdditionDraws(store_path,cfg,state['draws'])
    else:
        ds=Draws(store_path,draw_cfg,start=state['draws'],draws=cfg['line_draws']-state['draws'])
    store=IndexedStore(store_path,cfg['cache_bytes']);stop=[False]
    from .retrain_coverage import Coverage
    coverage=Coverage(out/'draw-ledger.sqlite',state['step'],state['coverage'])
    prior=signal.signal(signal.SIGTERM,lambda *_:stop.__setitem__(0,True))
    def _serve_sd():
        return model.serve_state_dict() if is_aux else model.state_dict()
    def checkpoint(name):
        coverage.commit()
        atomic_json(out/'health.json',health.as_dict())
        payload=dict(state,model=_serve_sd(),opt=opt.state_dict(),sched=sched.state_dict(),
          rng=legacy.rng_state(),health=copy.deepcopy(health.__dict__),curve_bytes=(out/'curves.jsonl').stat().st_size)
        if is_aux:
            payload['aux_model']=model.aux_state_dict()
        legacy.atomic_torch_save(out/name,payload)
    def checkpoint_eval(name):
        if not cfg.get('eval_checkpoint_weights_only'):
            return checkpoint(name)
        legacy.atomic_torch_save(out/name,dict(
            schema='T18-eval-weights-v1',
            step=state['step'],
            draws=state['draws'],
            binding=binding,
            model=_serve_sd(),
        ))
    interval=max(1,round(total*cfg['evaluation_fraction']));tick=time.perf_counter()
    batches=draw_loader(ds);iterator=iter(batches)
    composition={};batch_metrics={};aux_metrics={};batch_digest=[None];completed_draws=[state['draws']]
    def tracked():
        import hashlib
        from .retrain_data import batch_composition
        source=iterator
        if draw_cfg is not cfg:
            from itertools import islice
            source=islice(iterator,(cfg['line_draws']-state['draws'])//cfg['batch_size'])
        for batch in source:
            coverage.add(batch['draw_records'],state['step']+1)
            composition.clear();composition.update(batch_composition(batch['draw_records']))
            batch_metrics.clear();batch_metrics.update(prepare_batch(batch,cfg))
            if cfg.get('log_batch_sha'):
                h=hashlib.sha256()
                h.update(batch['images'].numpy().tobytes())
                h.update(batch['input_lengths'].numpy().tobytes())
                h.update(batch['targets'].numpy().tobytes())
                h.update(batch['target_lengths'].numpy().tobytes())
                h.update(canonical(batch['draw_records']).encode())
                batch_digest[0]=h.hexdigest()
            completed_draws[0]+=len(batch['draw_records'])
            if budget:sched.prepare(len(batch['draw_records']))
            yield batch
    try:
        with (out/'curves.jsonl').open('a') as curve:
            model.train()
            updates=legacy.batch_updates(model,tracked(),opt,sched,training_ctc(cfg),health,
               torch.device(cfg['device']),torch.device(cfg['device'] if cfg.get('ctc_device')=='cuda' else 'cpu'),
               None if cfg.get('training_precision')=='fp32' else inference_dtype(cfg),
               start_step=state['step'],total_steps=None if budget else total,clip=cfg['clip'],strict=True,
               arm_th=arm_th,aux_metrics=aux_metrics if is_aux else None)
            for update in updates:
                state['step']=update['step'];state['draws']=completed_draws[0]
                state['coverage']=coverage.snapshot()
                state['clipped_updates']+=int(update['grad_norm']>cfg['clip'])
                update.update(unclipped_grad_norm=update['grad_norm'],clipped=update['grad_norm']>cfg['clip'],
                    clipped_update_share=state['clipped_updates']/state['step'],coverage=state['coverage'],composition=dict(composition))
                if budget:update.update(batch_metrics)
                if is_aux and aux_metrics:
                    update.update(aux_metrics);aux_metrics.clear()
                if batch_digest[0] is not None:
                    update['batch_sha256']=batch_digest[0]
                if os.environ.get('GH200_HEARTBEAT'):
                    from gh200_runner.status import heartbeat
                    heartbeat(os.environ['GH200_HEARTBEAT'],samples=state['draws'],step=state['step'],elapsed=time.perf_counter()-tick,resumable_files=['last.pt','best.pt','draw-ledger.sqlite','curves.jsonl','binding.json','config.json','codec.json'])
                curve.write(json.dumps(dict(update,draws=state['draws'],elapsed=time.perf_counter()-tick,lines_per_second=(state['draws']-(parent['draws'] if parent else 0))/max(1e-9,time.perf_counter()-tick)))+'\n');curve.flush()
                eval_due=(state['draws']//max(1,round(cfg['line_draws']*cfg['evaluation_fraction'])) > (state['draws']-batch_metrics['batch_lines'])//max(1,round(cfg['line_draws']*cfg['evaluation_fraction']))) if budget else state['step']%interval==0
                if eval_due or state['draws']==cfg['line_draws']:
                    result=evaluate(model,store,manifest['panels'],codec,cfg,out/f'eval-{state["step"]:07d}.jsonl')
                    value=result['selection']['cer']
                    if state['best'] is None or value<state['best']['cer']:
                        state['best']={'cer':value,'step':state['step']};checkpoint('best.pt')
                    checkpoint_eval(f'checkpoint-{state["step"]:07d}.pt')
                if state['step'] in fork_steps:
                    from .retrain_wsd import publish_fork
                    checkpoint(f'fork-{state["step"]:07d}.pt')
                    publish_fork(out,binding,state['step'],state['draws'])
                if state['step']%cfg['durable_every']==0 or stop[0] or stop_after and state['step']>=stop_after:checkpoint('last.pt')
                if stop[0] or stop_after and state['step']>=stop_after:return 75
        checkpoint('last.pt');checkpoint('final.pt')
        full=manifest['panels'] if cfg.get('final_evaluation')=='selection' else final_panels(store,cfg)
        evaluate(model,store,full,codec,cfg,out/'last-per-line.jsonl')
        if cfg.get('scoring_policy')!='fixed-endpoint-v1' or cfg.get('score_best_full') and state['best']['step']!=state['step']:
            best=torch.load(out/'best.pt',map_location='cpu',weights_only=False)
            (model.serve if is_aux else model).load_state_dict(best['model'], strict=True)
            evaluate(model,store,full,codec,cfg,out/'best-per-line.jsonl')
        elif state['best']['step']==state['step']:
            # Same checkpoint: copy the exact scores without a second inference.
            shutil.copy2(out/'last-per-line.jsonl',out/'best-per-line.jsonl')
            shutil.copy2(out/'last-per-line.summary.json',out/'best-per-line.summary.json')
        atomic_json(out/'complete.json',completion_record(out,binding,dict(step=state['step'],draws=state['draws'],best=state['best'],health=health.as_dict(),rehearsal=rehearsal,
            coverage=state['coverage'],clipped_updates=state['clipped_updates'],clipped_update_share=state['clipped_updates']/state['step'],
            evaluation_phase=cfg.get('evaluation_phase','available'),pending_panels=manifest.get('pending_panels',[]))))
        return 0
    finally:
        signal.signal(signal.SIGTERM,prior);store.close();ds.close();coverage.close()
        # Explicit shutdown also covers early stop before iterator exhaustion.
        if 'updates' in locals():updates.close()
        if hasattr(iterator,'_shutdown_workers'):iterator._shutdown_workers()
        elif hasattr(iterator,'close'):iterator.close()
        del iterator,batches


def main():
    p=argparse.ArgumentParser();p.add_argument('--store',required=True);p.add_argument('--config',required=True);p.add_argument('--out',required=True)
    p.add_argument('--batch-size',type=int,required=True);p.add_argument('--num-workers',type=int,required=True)
    p.add_argument('--cuda-memory-fraction',type=float)
    p.add_argument('--full-eleni-validation',action='store_true');p.add_argument('--score-best-full',action='store_true')
    p.add_argument('--store-receipt');p.add_argument('--resume');p.add_argument('--stop-after',type=int);p.add_argument('--rehearsal',action='store_true')
    p.add_argument('--branch');p.add_argument('--branch-parent');p.add_argument('--fork-steps',type=int,nargs='*',default=())
    torch.set_num_threads(1);torch.set_num_interop_threads(1)
    a=p.parse_args();cfg=json.loads(Path(a.config).read_text());cfg.update(batch_size=a.batch_size,num_workers=a.num_workers)
    if a.cuda_memory_fraction is not None:cfg['cuda_memory_fraction']=a.cuda_memory_fraction
    if a.full_eleni_validation:cfg['full_eleni_validation']=True
    if a.score_best_full:cfg['score_best_full']=True
    if a.rehearsal:cfg['device']='cpu'
    return run(a.store,cfg,a.out,resume=a.resume,stop_after=a.stop_after,rehearsal=a.rehearsal,store_receipt=a.store_receipt,
               branch=a.branch,branch_parent=a.branch_parent,fork_steps=a.fork_steps)
if __name__=='__main__':raise SystemExit(main())
