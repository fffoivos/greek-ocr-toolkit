"""Explicit training options; no numerical changes unless selected in config."""
import math
import torch
from .retrain import Schedule


class DrawSchedule(Schedule):
    """Budget mode: evaluate the existing schedule at a fractional reference update.

    Each update uses its starting line-draw position (plus one reference batch for
    the first warm-up rate); last update is forced to the existing floor. This is
    deliberately a changed optimiser cadence, never scientific equivalence.
    """
    def __init__(self,opt,cfg):
        self.draws=0;self.batch_lines=cfg['batch_size']
        super().__init__(opt,cfg,math.ceil(cfg['line_draws']/cfg['batch_size']))
    def apply(self):
        index=(self.total-1 if self.draws+self.batch_lines>=self.cfg['line_draws'] else self.draws/self.cfg['batch_size'])
        for g in self.opt.param_groups:g['lr']=self.rate(index)
    def prepare(self,lines):self.batch_lines=lines;self.apply()
    def step(self):self.draws+=self.batch_lines;self.completed+=1;self.apply()
    def state_dict(self):return dict(super().state_dict(),draws=self.draws,batch_lines=self.batch_lines)
    def load_state_dict(self,s):
        self.draws=s['draws'];self.batch_lines=s['batch_lines'];super().load_state_dict(s)


def configure_runtime(cfg):
    if cfg.get('tf32'):
        torch.set_float32_matmul_precision('high');torch.backends.cuda.matmul.allow_tf32=True
    if cfg.get('cudnn_benchmark'):torch.backends.cudnn.benchmark=True


def configure(cfg,model):
    configure_runtime(cfg)
    if cfg.get('channels_last'):model.to(memory_format=torch.channels_last)
    if cfg.get('compile_model'):model.forward=torch.compile(model.forward,dynamic=cfg.get('compile_dynamic',False))
    return model


def prepare_batch(batch,cfg):
    batch['non_blocking']=cfg.get('pin_memory',False)
    batch['channels_last']=cfg.get('channels_last',False)
    return dict(batch_lines=len(batch['draw_records']),padded_pixels=batch['images'].numel(),
                padded_width=batch['images'].shape[-1],budget_split=len(batch['draw_records'])<cfg['batch_size'])


class _ScopedCTC(torch.autograd.Function):
    """Permit only CTC's backward while the surrounding graph stays strict."""
    @staticmethod
    def forward(ctx,lp,targets,input_lengths,target_lengths,blank,zero_infinity):
        enabled=torch.are_deterministic_algorithms_enabled()
        warn=torch.is_deterministic_algorithms_warn_only_enabled()
        try:
            torch.use_deterministic_algorithms(False)
            with torch.enable_grad():
                x=lp.detach().requires_grad_(True)
                loss=torch.nn.functional.ctc_loss(x,targets,input_lengths,target_lengths,
                    blank=blank,zero_infinity=zero_infinity)
            ctx.input=x;ctx.loss=loss
            return loss.detach()
        finally:torch.use_deterministic_algorithms(enabled,warn_only=warn)

    @staticmethod
    def backward(ctx,gradient):
        enabled=torch.are_deterministic_algorithms_enabled()
        warn=torch.is_deterministic_algorithms_warn_only_enabled()
        try:
            torch.use_deterministic_algorithms(False)
            result=torch.autograd.grad(ctx.loss,ctx.input,gradient)[0]
            return result,None,None,None,None,None
        finally:
            ctx.input=None;ctx.loss=None
            torch.use_deterministic_algorithms(enabled,warn_only=warn)


class ScopedCTCLoss(torch.nn.Module):
    def forward(self,lp,targets,input_lengths,target_lengths):
        return _ScopedCTC.apply(lp,targets,input_lengths,target_lengths,0,True)


def training_ctc(cfg):
    from .retrain_identity import ctc_scope
    if ctc_scope(cfg)=='ctc-only':
        return ScopedCTCLoss()
    return torch.nn.CTCLoss(blank=0,zero_infinity=True)
