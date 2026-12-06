#!/usr/bin/env python3
"""Training driver for the greek-page-ocr line recognizer.

Contracts (frozen): docs/data_contracts.md; design: docs/architecture/04_recognizer.md,
docs/architecture/06_training_regimes.md.

Recipe (per 04 §4.1 / 06 §6.1): AdamW(lr 6.5e-4, wd 0.05) + OneCycleLR(pct_start=0.075)
over total optimizer steps, grad clip 5.0, CTCLoss(blank=0, zero_infinity=True).
AMP: bf16 autocast on cuda only; the CTC loss is ALWAYS computed in fp32 (log_probs are
cast .float() first — documented fp16 CTC NaN history, 06 §6.4).

Model selection / early stop (patience 6): on --transfer-mix CER when given, else on val
CER. Rationale (06): selecting on train-distribution val selects fit, not transfer.

Outputs in --out-dir: train_log.csv (epoch, step, train_loss, lr, val_cer, transfer_cer,
blank_rate, wall_s), best.pt, last.pt, checkpoint_meta.json (sha256 custody).

Architectures: --arch {compact,svtrv2,svtrv2_small} (default compact) — the A/B arms of
docs/iteration_2_plan.md; registry in train/model.py, reference arm in rec/svtrv2_model.py.

Modes:
  --selftest : no data needed — for EVERY arch: build, forward shapes (T == ceil(W/4) at
               W in {64,130,250,384}), log_softmax property (train+eval), fp32 CTC
               backward finite + one optimizer step.
  --smoke    : cap 2000 rows per dataset, 2 epochs, bs 32.
"""

from __future__ import annotations

import argparse
import csv
import copy
import hashlib
import json
import math
import os
import random
import struct
import sys
import time

# Keep manifest validation independent of Torch and device initialization.
from pathlib import Path
if __package__:
    from .mix import MixError, validate, load_rows, assemble, provenance
else:
    from greekocr.train.mix import MixError, validate, load_rows, assemble, provenance

ARCH_CHOICES = (
    "compact", "a32", "b_a64", "svtrv2", "svtrv2_small",
    "t18_v", "t18_b1", "t18_b2", "t18_b3", "t18_a3", "t18_c2", "t18_c1", "t18_c3", "t18_r2_d0", "t18_custom",
)
HEAD_CHOICES = ("nfd", "precomposed", "two")


def _runtime():
    if "torch" in globals():
        return
    import numpy as np
    import torch
    import torch.nn as nn
    from greekocr.train import ckpt_io
    from greekocr.train.cer import load_codec
    from greekocr.train.ctc_health import CtcHealth
    from greekocr.train.heads import build_arm
    from greekocr.train.model import (amp_dtype_for, autocast_ctx, build_model, ceil_div, count_params,
                       masked_forward)
    globals().update({k: v for k, v in locals().items() if not k.startswith("_")})

PATIENCE = 6
GRAD_CLIP = 5.0


def no_decay_param_groups(model, weight_decay):
    """AdamW two-group split (WP-A iv): weight decay only on >=2-D weights; biases + norm (1-D) params
    get 0 decay (standard practice). Enabled by --no-decay-norm-bias; the default recipe decays all
    params (matches S16 so the masked rerun stays a clean single-variable comparison)."""
    decay, no_decay = [], []
    for p in model.parameters():
        if p.requires_grad:
            (no_decay if p.ndim <= 1 else decay).append(p)
    return [{"params": decay, "weight_decay": weight_decay},
            {"params": no_decay, "weight_decay": 0.0}]
PCT_START = 0.075


# ---------------------------------------------------------------------------
# args / setup
# ---------------------------------------------------------------------------


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    supplied = sys.argv[1:] if argv is None else argv
    if any(x.split("=", 1)[0] in ("--train-dir", "--val-dir", "--transfer-dev") for x in supplied):
        p.error("loose data directories are retired; use --mix mix.json (optional --transfer-mix)")
    p.add_argument("--mix", help="validated mix.json: the only training/validation data input")
    p.add_argument("--val-mix", default=None,
                   help="optional eval-role shared validation; concatenate split=val exactly once")
    p.add_argument("--transfer-mix", default=None, help="optional provenanced reserved-evaluation mix.json")
    p.add_argument("--selection-metric", choices=["auto", "val_cer"], default="auto",
                   help="val_cer keeps transfer monitoring out of checkpoint selection")
    p.add_argument("--transfer-final-only", action="store_true",
                   help="bind transfer provenance without epoch evaluation; final best is evaluated by readout")
    p.add_argument("--epoch-rows", type=int, help="cap assembled TRAIN rows each epoch (equal mixture exposure)")
    p.add_argument("--repeat-to-epoch-rows", action="store_true",
                   help="cycle pools to exactly epoch-rows, including budgets larger than the source pool")
    p.add_argument("--pack-bucket-tails", action="store_true",
                   help="combine width-bucket tails: exactly ceil(epoch rows / bs) batches")
    p.add_argument("--codec", help="codec vN JSON (data_contracts §1)")
    p.add_argument("--arch", choices=ARCH_CHOICES, default="compact",
                   help="architecture (iteration_2_plan §A/B): compact = arm M (default), "
                        "svtrv2 = vendored OpenOCR R-base, svtrv2_small = R-small")
    p.add_argument("--width-mult", type=float, choices=(1.0, 1.5, 2.0, 3.0), default=1.0)
    p.add_argument("--head", choices=HEAD_CHOICES, default="nfd",
                   help="P1 head arm (04 §4.4): nfd = arm B incumbent (default), "
                        "precomposed = arm A (NFC codec), two = arm C (base CTC + marks sigmoid). "
                        "precomposed/two fix --arch compact.")
    p.add_argument("--greek-only", action="store_true",
                   help="P1 pilot: train/val/transfer-dev on the Greek slice only "
                        "(script_class in {greek_mono, greek_poly}) — prereg_t1 §2.")
    p.add_argument("--out-dir", help="output dir for checkpoints/logs")
    p.add_argument("--epochs", type=int, default=20)
    p.add_argument("--bs", type=int, default=256)
    p.add_argument("--accum", type=int, default=1, help="gradient accumulation steps")
    p.add_argument("--lr", type=float, default=6.5e-4)
    p.add_argument("--beta1", type=float, default=0.9, help="AdamW beta1; beta2 stays 0.999")
    p.add_argument("--wd", type=float, default=0.05)
    # WP-A iv: optimizer recipe deltas for FUTURE runs. Defaults reproduce the S16 recipe EXACTLY so
    # S19-BKO Arm 0 (masked rerun) isolates the mask delta; opt in for T1'-era runs.
    p.add_argument("--no-decay-norm-bias", action="store_true",
                   help="WP-A iv: exclude biases + norm (1-D) params from AdamW weight decay")
    p.add_argument("--no-cycle-momentum", action="store_true",
                   help="WP-A iv: OneCycleLR cycle_momentum=False (recommended for Adam-family)")
    p.add_argument("--seed", type=int, default=0)
    # REV H.1(3) loader speedup (WP-A F3): opt-in dataloader workers + pinned memory for the TRAIN loader
    # (val/transfer stay in-process for eval reproducibility). Default 0 = the deterministic path; the
    # first-pod throughput probe decides whether to raise it.
    p.add_argument("--workers", type=int, default=0, help="train DataLoader worker processes (0 = in-process)")
    p.add_argument("--pin-memory", action="store_true", help="pin host memory for the train loader (cuda)")
    p.add_argument("--device", choices=["cuda", "mps", "cpu"], default=None, help="default: auto-detect")
    p.add_argument("--smoke", action="store_true", help="cap 2000 rows, 2 epochs, bs 32")
    p.add_argument("--segment", action="store_true", help="S1 optimizer-boundary atomic continuation")
    p.add_argument("--resume", metavar="CKPT", default=None,
                   help="resume from a checkpoint (restores model+opt+sched+global_step+RNG; S15e(b))")
    p.add_argument("--init-from", metavar="CKPT", default=None,
                   help="strict weights-only initialization; fresh optimizer/scheduler/step/RNG")
    p.add_argument("--selftest", action="store_true", help="no data: model forward/backward check")
    args = p.parse_args(argv)
    if not 0 <= args.beta1 < 1:
        p.error("--beta1 must lie in [0,1)")
    if args.width_mult != 1.0 and (args.arch != "compact" or args.head != "nfd"):
        p.error("--width-mult requires compact with --head nfd")
    if args.epoch_rows is not None and args.epoch_rows < 1:
        p.error("--epoch-rows must be positive")
    if args.repeat_to_epoch_rows and args.epoch_rows is None:
        p.error('--repeat-to-epoch-rows requires --epoch-rows')
    if args.segment and (args.init_from or args.resume or args.accum != 1):
        p.error("--segment requires scratch initialization, accum=1, and automatic segment.pt recovery")
    if args.init_from and args.resume:
        p.error("--init-from and --resume are mutually exclusive")

    if not args.selftest:
        if not args.mix:
            p.error("training data requires --mix mix.json")
        # BEFORE Torch imports, seed setting, filesystem outputs, or CUDA detection.
        validate(args.mix, role='train')
        if args.val_mix:
            validate(args.val_mix, role='eval')
        if args.transfer_mix:
            validate(args.transfer_mix, role='transfer')
        missing = [n for n, v in [("--codec", args.codec), ("--out-dir", args.out_dir)] if not v]
        if missing:
            p.error(f"required (unless --selftest): {' '.join(missing)}")
        if args.smoke:
            args.epochs, args.bs = 2, 32
    return args


def set_seeds(seed: int) -> None:
    """Seed python/numpy/torch. Full determinism is not forced
    (torch.use_deterministic_algorithms stays off); seeds are recorded in the meta json."""
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def deterministic_setup(seed):
    """The released segment policy, also used by long training."""
    _runtime()
    set_seeds(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    torch.use_deterministic_algorithms(True)


def canonical_gpu_uuid(value):
    """Map Torch's typed CUuuid/bare text and NVML's GPU-prefixed text alike."""
    from uuid import UUID
    text=str(value).strip();raw=getattr(value,'bytes',None)
    if raw is not None:
        try:return 'GPU-'+str(UUID(bytes=bytes(raw)))
        except (ValueError,TypeError):pass
    try:return 'GPU-'+str(UUID(text.removeprefix('GPU-').removeprefix('gpu-')))
    except ValueError:return text # preserve legacy symbolic identities; driver lookup still must match


def runtime_identity(device='cpu'):
    _runtime()
    import platform
    import PIL
    device=torch.device(device)
    gpu=None
    if device.type=='cuda':
        import subprocess
        props=torch.cuda.get_device_properties(device)
        uuid=canonical_gpu_uuid(getattr(props,'uuid',''))
        drivers=subprocess.check_output(['nvidia-smi','--query-gpu=uuid,driver_version',
            '--format=csv,noheader'],text=True,timeout=10)
        driver={canonical_gpu_uuid(key):version.strip() for key,version in
                (line.split(',',1) for line in drivers.splitlines())}.get(uuid)
        if not uuid or not driver:raise ValueError('CUDA GPU UUID/driver identity unavailable')
        gpu=dict(uuid=uuid,driver=driver,name=props.name,total_memory=props.total_memory,
                 capability=list(torch.cuda.get_device_capability(device)))
    return dict(python=sys.version, platform=platform.platform(), torch=str(torch.__version__),
                numpy=np.__version__, pillow=PIL.__version__, cuda=torch.version.cuda,
                cudnn=torch.backends.cudnn.version(),
                deterministic=torch.are_deterministic_algorithms_enabled(),
                deterministic_warn_only=torch.is_deterministic_algorithms_warn_only_enabled(),
                cudnn_deterministic=torch.backends.cudnn.deterministic,
                cudnn_benchmark=torch.backends.cudnn.benchmark,
                cudnn_tf32=torch.backends.cudnn.allow_tf32,
                matmul_tf32=torch.backends.cuda.matmul.allow_tf32,
                matmul_precision=torch.get_float32_matmul_precision(),
                cublas_workspace=os.environ.get('CUBLAS_WORKSPACE_CONFIG'),
                threads=torch.get_num_threads(), interop_threads=torch.get_num_interop_threads(),
                gpu=gpu,autocast_dtype=str(amp_dtype_for(device)),ctc_dtype='torch.float32',ctc_device='cpu')


def rng_state():
    _runtime()
    return dict(torch=torch.get_rng_state(), numpy=np.random.get_state(), python=random.getstate(),
                cuda=torch.cuda.get_rng_state_all() if torch.cuda.is_available() else None)


def restore_rng(state):
    _runtime()
    torch.set_rng_state(state['torch'].cpu())
    np.random.set_state(state['numpy']); random.setstate(state['python'])
    if state['cuda'] is not None:
        torch.cuda.set_rng_state_all(state['cuda'])


def atomic_torch_save(path, state):
    _runtime()
    path=Path(path); candidate=path.with_suffix(path.suffix+'.tmp')
    with candidate.open('wb') as stream:
        torch.save(state,stream);stream.flush();os.fsync(stream.fileno())
    candidate.replace(path)


def _min_ctc_frames(seq) -> int:
    if not seq:
        return 0
    repeats = sum(1 for a, b in zip(seq, seq[1:]) if a == b)
    return len(seq) + repeats


def training_loss(model, batch, device, loss_device, amp_dtype, ctc, health,
                  *, head='nfd', codec=None, arm_prec_index=None, arm_th=None, performance=None, aux_metrics=None):
    """One maintained forward/loss path, including segment CPU CTC, C3 Base-InterCTC, and health."""
    from greekocr.train.heads import nfd_ids_to_base_marks, nfd_ids_to_precomposed_ids, two_head_loss
    from greekocr.train.model import TrainWithAux
    from contextlib import nullcontext
    region=performance.region if performance else lambda *a,**k:nullcontext()
    with region('transfer',gpu=True):
        x=batch['images'].to(device,non_blocking=batch.get('non_blocking',False))
        if batch.get('channels_last'):x=x.contiguous(memory_format=torch.channels_last)
        in_lens=batch['input_lengths'].to(loss_device)
    is_aux = isinstance(model, TrainWithAux)
    with region('forward',gpu=True), autocast_ctx(device,amp_dtype):
        if is_aux:
            out, aux_lp, coarse_lens = model.forward_with_aux(x, in_lens)
        else:
            out=masked_forward(model,x,in_lens)
    if head=='two':
        base_lp,marks_lg=out
        base_t,marks_t=[],[]
        for lab in batch['labels']:
            b_ids,m=nfd_ids_to_base_marks(list(lab),arm_th)
            base_t.append(b_ids);marks_t.append(m)
        return two_head_loss(base_lp.float().to(loss_device),marks_lg.float().to(loss_device),base_t,marks_t,in_lens)
    with region('loss_transfer',gpu=True):
        lp=out.float().transpose(0,1)
        if loss_device!=device:lp=lp.to(loss_device)
    if head=='precomposed':
        seqs=[nfd_ids_to_precomposed_ids(list(lab),codec,arm_prec_index) for lab in batch['labels']]
        targets=torch.tensor([i for seq in seqs for i in seq],dtype=torch.long).to(loss_device)
        tgt_lens=torch.tensor([len(seq) for seq in seqs],dtype=torch.long).to(loss_device)
    else:
        targets=batch['targets'].to(loss_device);tgt_lens=batch['target_lengths'].to(loss_device)
        with region('health'):
            health.update_batch(batch['targets'].tolist(),batch['target_lengths'].tolist(),batch['input_lengths'].tolist())
            if health.batches%200==0:health.check_abort()
    with region('ctc_loss',gpu=loss_device.type=='cuda'):
        main_loss = ctc(lp,targets,in_lens,tgt_lens)
    if not is_aux:
        return main_loss
    if arm_th is None:
        raise ValueError("TrainWithAux requires arm_th (TwoHeadCodec)")
    coarse_cpu = coarse_lens.detach().cpu().tolist()
    feas_idx = []
    feas_targets = []
    feas_lens = []
    for k, lab in enumerate(batch['labels']):
        b_ids, _ = nfd_ids_to_base_marks(list(lab), arm_th)
        if b_ids and _min_ctc_frames(b_ids) <= int(coarse_cpu[k]):
            feas_idx.append(k)
            feas_targets.extend(b_ids)
            feas_lens.append(len(b_ids))
    feas_frac = len(feas_idx) / max(1, len(batch['labels']))
    if aux_metrics is not None:
        aux_metrics['aux_feasible_frac'] = feas_frac
        aux_metrics['aux_feasible_lines'] = len(feas_idx)
    if not feas_idx:
        return main_loss
    idx_t = torch.tensor(feas_idx, dtype=torch.long, device=aux_lp.device)
    aux_lp_f = aux_lp.index_select(0, idx_t).float().transpose(0, 1)
    if loss_device != aux_lp.device:
        aux_lp_f = aux_lp_f.to(loss_device)
    coarse_f = coarse_lens.to(loss_device).index_select(0, idx_t.to(loss_device))
    base_t = torch.tensor(feas_targets, dtype=torch.long, device=loss_device)
    base_lens = torch.tensor(feas_lens, dtype=torch.long, device=loss_device)
    with region('aux_ctc_loss',gpu=loss_device.type=='cuda'):
        aux_loss = ctc(aux_lp_f, base_t, coarse_f, base_lens)
    if aux_metrics is not None:
        aux_metrics['aux_ctc_loss'] = float(aux_loss.detach())
        aux_metrics['main_ctc_loss'] = float(main_loss.detach())
    return main_loss + model.aux_weight * aux_loss


def optimizer_update(model,opt,sched,clip,*,advance=True,performance=None):
    """Refuse nonfinite backward before touching weights, moments or schedule."""
    used_lr=opt.param_groups[0]['lr']
    from contextlib import nullcontext
    region=performance.region if performance else lambda *a,**k:nullcontext()
    with region('gradient_norm',gpu=True):
        grad=torch.nn.utils.clip_grad_norm_(model.parameters(),clip,error_if_nonfinite=True)
    with region('optimiser',gpu=True):
        opt.step()
    if advance:sched.step()
    opt.zero_grad(set_to_none=True)
    return dict(lr=used_lr,next_lr=opt.param_groups[0]['lr'],grad_norm=float(grad))


def batch_updates(model,iterator,opt,sched,ctc,health,device,loss_device,amp_dtype,
                  *,start_step=0,total_steps=None,cursor=0,accum=1,clip=GRAD_CLIP,
                  strict=False,loss_guard=None,**head_args):
    """The maintained batch loop. Yield after an update; consumers own publication.

    Accumulation and the trailing partial group retain the historical scaling.
    No epoch loss history is retained here; the legacy consumer owns its CSV list.
    """
    from contextlib import nullcontext
    performance=head_args.pop('performance',None)
    region=performance.region if performance else lambda *a,**k:nullcontext()
    pending=0;step=start_step;opt.zero_grad(set_to_none=True)
    source=iter(iterator);number=cursor-1
    while True:
        with region('next_batch'):
            try:batch=next(source)
            except StopIteration:break
        number+=1
        loss=training_loss(model,batch,device,loss_device,amp_dtype,ctc,health,performance=performance,**head_args)
        if not torch.isfinite(loss):
            health.note_nan_batch()
            if strict:raise MixError('nonfinite training loss; retained checkpoint requires inspection')
            opt.zero_grad(set_to_none=True);pending=0
            yield dict(number=number,skipped=True,step=step)
            continue
        if loss_guard:loss_guard(float(loss.detach()),step+1)
        with region('backward',gpu=True):
            (loss/accum).backward()
        pending+=1
        update={}
        if pending==accum:
            update=optimizer_update(model,opt,sched,clip,advance=total_steps is None or step<total_steps,performance=performance)
            pending=0;step+=1
        yield dict(number=number,skipped=False,step=step,loss=float(loss.detach()),**update)
    if pending:
        update=optimizer_update(model,opt,sched,clip,advance=total_steps is None or step<total_steps,performance=performance)
        yield dict(number=None,skipped=False,step=step+1,loss=None,**update)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def find_build_info(data_dir: str):
    """data_contracts §3: build_info.json sits at the dataset root, beside {train,val,reserved}/."""
    for cand in (os.path.join(data_dir, "build_info.json"),
                 os.path.join(os.path.dirname(os.path.abspath(data_dir)), "build_info.json")):
        if os.path.isfile(cand):
            return {"path": cand, "sha256": sha256_file(cand)}
    return None


def initialize_weights(model, path: str, *, arch: str, head: str, codec) -> dict:
    """Strict weights-only transfer; never inherit donor optimization or RNG state."""
    _runtime()
    if path.endswith(".safetensors"):
        sd, meta = ckpt_io.load_model_weights(path)
    else:
        # Resume wrappers contain numpy RNG arrays. Allow only these standard types;
        # weights_only=True still refuses arbitrary/custom pickle globals. No optional
        # safetensors dependency or sibling-weight ambiguity for .pt initialization.
        from numpy.core.multiarray import _reconstruct
        allowed = [_reconstruct, np.ndarray, np.dtype, type(np.dtype("uint32"))]
        if _reconstruct.__module__ != "numpy.core.multiarray":
            allowed.append((_reconstruct, "numpy.core.multiarray._reconstruct"))
        with torch.serialization.safe_globals(allowed):
            ck = torch.load(path, map_location="cpu", weights_only=True)
        sd, meta = ck["model"], ck
    expected = {"arch": arch, "head": head, "codec_version": codec.version,
                "n_classes": codec.n_classes}
    for key, value in expected.items():
        actual = meta.get(key)
        if key == "n_classes" and actual is not None:
            actual = int(actual)
        if actual != value:
            raise ValueError(f"--init-from {key}: {actual!r} != {value!r}")
    model.load_state_dict(sd, strict=True)
    return {"path": path, "sha256": sha256_file(path)}


# ---------------------------------------------------------------------------
# --selftest: no data needed
# ---------------------------------------------------------------------------


def _selftest_arch(arch: str, n_classes: int = 101) -> None:
    """One arch through the full battery: shapes, log_softmax, fp32 CTC backward + step."""
    print(f"[selftest] --- arch={arch} (n_classes={n_classes}, cpu) ---")
    torch.manual_seed(0)
    model, _ = build_model(n_classes=n_classes, arch=arch)  # prints param count
    model.to(torch.device("cpu"))

    from greekocr.train.model import model_output_stride
    stride = model_output_stride(model)
    for w in (64, 130, 250, 384):
        x = torch.rand(2, 1, 48, w) * 2 - 1  # normalized input domain [-1, 1)
        t = ceil_div(w, stride)
        for mode in ("train", "eval"):
            model.train(mode == "train")
            if mode == "train":
                out = model(x)
            else:
                with torch.no_grad():
                    out = model(x)
            assert out.shape == (2, t, n_classes), \
                f"{arch} W={w} {mode}: got {tuple(out.shape)}, want (2,{t},{n_classes})"
            lse = torch.logsumexp(out, dim=-1)
            assert torch.allclose(lse, torch.zeros_like(lse), atol=1e-4), \
                f"{arch} W={w} {mode}: output is not log_softmax"
    print(f"[selftest] {arch}: forward OK — T == ceil(W/{stride}) for W in (64, 130, 250, 384), "
          "log_softmax holds in train+eval")

    # backward through fp32 CTC (blank=0, zero_infinity=True) + one optimizer step
    model.train()
    w = 192
    x = torch.rand(4, 1, 48, w) * 2 - 1
    out = model(x)  # [B, T, C]
    t = out.shape[1]
    input_lengths = torch.tensor([t, t - 3, t - 10, t], dtype=torch.long)
    target_lengths = torch.tensor([10, 8, 5, 12], dtype=torch.long)
    targets = torch.randint(1, n_classes, (int(target_lengths.sum()),), dtype=torch.long)
    ctc = nn.CTCLoss(blank=0, zero_infinity=True)
    loss = ctc(out.float().transpose(0, 1), targets, input_lengths, target_lengths)
    assert torch.isfinite(loss), f"{arch}: CTC loss not finite: {loss}"
    opt = torch.optim.AdamW(model.parameters(), lr=1e-4, weight_decay=0.05)
    loss.backward()
    grads = [p.grad for p in model.parameters() if p.grad is not None]
    assert grads, f"{arch}: no gradients after backward"
    assert all(torch.isfinite(g).all() for g in grads), f"{arch}: non-finite gradients"
    torch.nn.utils.clip_grad_norm_(model.parameters(), GRAD_CLIP)
    opt.step()
    print(f"[selftest] {arch}: backward OK — ctc_loss={loss.item():.4f} (fp32), "
          "grads finite, opt step ran")


def _selftest_head() -> None:
    """P1 head arms (04 §4.4): the heads.py battery (build/forward/decode/loss on a synthetic codec)
    plus a real-dimension forward-shape check on the shipped codec/v1.json."""
    from greekocr.train import heads

    heads._selfcheck()  # arm A + C: build, forward, decode round-trips, arm-C dual loss + backward
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    codec = load_codec(os.path.join(root, "codec", "v1.json"))
    th = heads.build_two_head_codec(codec)
    n_prec = len(heads.derive_precomposed_atoms(codec)) + 1  # + blank
    armA = heads.PrecomposedRecognizer(n_prec)
    armC = heads.TwoHeadRecognizer(th.n_base, th.n_marks)
    for w in (64, 130, 250, 384):
        t = ceil_div(w, 4)
        x = torch.rand(2, 1, 48, w) * 2 - 1
        outA = armA(x)
        assert outA.shape == (2, t, n_prec), f"arm A W={w}: {tuple(outA.shape)} != (2,{t},{n_prec})"
        lse = torch.logsumexp(outA, dim=-1)
        assert torch.allclose(lse, torch.zeros_like(lse), atol=1e-4), f"arm A W={w}: not log_softmax"
        baseLP, markLG = armC(x)
        assert baseLP.shape == (2, t, th.n_base), f"arm C base W={w}: {tuple(baseLP.shape)}"
        assert markLG.shape == (2, t, th.n_marks), f"arm C marks W={w}: {tuple(markLG.shape)}"
    print(f"[selftest] heads: arm A (precomposed n={n_prec}) + arm C (base {th.n_base}, marks {th.n_marks}) "
          "forward OK — T == ceil(W/4); heads.py battery PASS")


def run_selftest() -> int:
    _runtime()
    for arch in ARCH_CHOICES:  # compact, svtrv2, svtrv2_small — ALL must pass
        _selftest_arch(arch)
    _selftest_head()  # P1 head arms A/C (04 §4.4)
    print(f"SELFTEST PASS ({', '.join(ARCH_CHOICES)} archs + P1 heads {', '.join(HEAD_CHOICES)})")
    return 0


# ---------------------------------------------------------------------------
# training
# ---------------------------------------------------------------------------


def load_resume(args):
    """Read the full CPU checkpoint; validate_resume owns every state check."""
    if not args.resume:
        return None
    try:
        return torch.load(args.resume, map_location="cpu", weights_only=False)
    except Exception as e:
        raise MixError(f"resume checkpoint cannot be loaded: {e}") from e


def state_tensors(value, path='state'):
    """Visit tensor occurrences, including repeated objects, without memoization."""
    if torch.is_tensor(value):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from state_tensors(item, f'{path}[{key!r}]')
        yield from state_tensors(getattr(value, '_metadata', None), path + '._metadata')
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from state_tensors(item, f'{path}[{index}]')


def tensor_storage_range(tensor):
    storage = tensor.untyped_storage()
    start = storage.data_ptr()
    # _cdata distinguishes zero-byte storages, whose data_ptr can all be zero.
    return (str(tensor.device), storage._cdata, start, start + storage.nbytes())


def assert_state_independent(value, label, *, contiguous=False):
    """Require separate full storage allocations and provably no internal overlap."""
    seen = []
    for path, tensor in state_tensors(value):
        if tensor.layout != torch.strided or tensor.is_quantized:
            raise MixError(f'{label}: unsupported tensor layout at {path}')
        # Sorted strides prove injectivity cheaply, including dense transposes
        # and ordinary slices. Unprovable exotic layouts fail closed.
        span = 1
        for stride, size in sorted((s, n) for s, n in zip(tensor.stride(), tensor.shape) if n > 1):
            if stride < span:
                raise MixError(f'{label}: internal storage overlap (or unprovable layout) at {path}')
            span += (size - 1) * stride
        if contiguous and (not tensor.is_contiguous() or tensor.storage_offset() != 0):
            raise MixError(f'{label}: tensor is not fresh contiguous storage at {path}')
        device, identity, start, end = tensor_storage_range(tensor)
        for old_device, old_identity, old_start, old_end, old_path in seen:
            if device == old_device and (identity == old_identity or (
                    start < old_end and old_start < end)):
                raise MixError(f'{label}: shared/overlapping storage at {old_path} and {path}')
        seen.append((device, identity, start, end, path))


def clone_state_tensors(value):
    """Clone each occurrence into independent storage; never preserve tensor aliases."""
    if torch.is_tensor(value):
        return value.detach().clone().contiguous()
    if isinstance(value, dict):
        result = copy.copy(value)
        result.clear()
        result.update((key, clone_state_tensors(item)) for key, item in value.items())
        if hasattr(value, '_metadata'):
            result._metadata = clone_state_tensors(value._metadata)
        return result
    if isinstance(value, list):
        return [clone_state_tensors(item) for item in value]
    if isinstance(value, tuple):
        return tuple(clone_state_tensors(item) for item in value)
    return copy.deepcopy(value)


def checkpoint_state_sha256(ck):
    """Hash canonical state, independent of pickle, pointer addresses and dict order.

    Version 2 covers EVERY checkpoint field, including the receipt snapshot and
    model's state_dict metadata. Only the top-level digest and the current epoch's
    embedded receipt digest are omitted to break their self-reference. Prior
    epoch digests remain covered. Tensors include dtype, shape and all logical
    bytes in contiguous little-endian order, strides, offsets, storage sizes and
    structural storage sharing/overlap; container/scalar types are framed.
    Unsupported values fail closed rather than being silently dropped.
    """
    payload = dict(ck)
    payload.pop('state_sha256', None)
    binding = payload.get('data_provenance')
    if isinstance(binding, dict) and isinstance(binding.get('receipt'), dict):
        binding = payload['data_provenance'] = dict(binding)
        snapshot = binding['receipt'] = dict(binding['receipt'])
        if isinstance(snapshot.get('epochs'), dict):
            epochs = snapshot['epochs'] = dict(snapshot['epochs'])
            key = str(payload.get('epoch'))
            if isinstance(epochs.get(key), dict):
                epochs[key] = dict(epochs[key])
                epochs[key].pop('state_sha256', None)

    def blob(tag, raw):
        yield tag + struct.pack('>Q', len(raw))
        yield raw

    storages = []

    def parts(value):
        if value is None:
            yield b'N'
        elif type(value) is bool:
            yield b'T' if value else b'F'
        elif type(value) is int:
            yield from blob(b'I', str(value).encode('ascii'))
        elif type(value) is float:
            yield b'D' + struct.pack('>d', value)
        elif isinstance(value, str):
            yield from blob(b'S', value.encode('utf-8'))
        elif isinstance(value, bytes):
            yield from blob(b'B', value)
        elif torch.is_tensor(value):
            if value.layout != torch.strided or value.is_quantized:
                raise MixError('unsupported checkpoint tensor layout')
            tensor = value.detach().cpu().contiguous()
            raw = tensor.reshape(-1).view(torch.uint8).numpy().tobytes()
            if sys.byteorder != 'little' and tensor.element_size() > 1:
                n = tensor.element_size()
                raw = b''.join(raw[i:i+n][::-1] for i in range(0, len(raw), n))
            yield b'X'
            yield from parts(str(tensor.dtype))
            yield from parts(tuple(tensor.shape))
            yield from parts(tuple(value.stride()))
            yield from parts(value.storage_offset())
            yield from parts(int(torch._debug_has_internal_overlap(value)))
            device, identity, start, end = tensor_storage_range(value)
            storage_id = next((i for i, old in enumerate(storages)
                               if old[:2] == (device, identity)), None)
            if storage_id is None:
                storage_id = len(storages)
                storages.append((device, identity, start, end))
            overlaps = tuple(i for i, (d, _, a, b) in enumerate(storages[:storage_id])
                             if d == device and start < b and a < end)
            # IDs are first-encounter ordinals in canonical traversal, never
            # process-specific pointers. Separate equivalent allocations agree.
            yield from parts((storage_id, end - start, overlaps))
            yield from blob(b'B', raw)
        elif isinstance(value, (np.ndarray, np.generic)):
            array = np.asarray(value)
            if array.dtype.hasobject or array.dtype.fields:
                raise MixError('unsupported checkpoint numpy dtype')
            array = array.astype(array.dtype.newbyteorder('<'), copy=False)
            yield b'A'
            yield from parts(array.dtype.str)
            yield from parts(tuple(array.shape))
            yield from blob(b'B', array.tobytes(order='C'))
        elif isinstance(value, dict):
            yield b'M' + struct.pack('>Q', len(value))
            keys = sorted((b''.join(parts(k)), k) for k in value)
            for encoded, key in keys:
                yield encoded
                yield from parts(value[key])
            yield from parts(getattr(value, '_metadata', None))
        elif isinstance(value, (list, tuple)):
            yield (b'L' if isinstance(value, list) else b'Q') + struct.pack('>Q', len(value))
            for item in value:
                yield from parts(item)
        else:
            raise MixError(f'unsupported checkpoint value type: {type(value).__name__}')

    digest = hashlib.sha256(b'greek-page-ocr/checkpoint-state/v2\0')
    for part in parts(payload):
        digest.update(part)
    return digest.hexdigest()


def validate_resume(ck, plan, receipt):
    """One fail-closed gate for donor state, planned schedule and existing custody.

    No run-output writes. Runtime initialization may use system temporary/cache
    paths before this gate. Strict restoration is part of validation: PyTorch's
    scheduler load alone accepts partial dictionaries and incompatible horizons.
    """
    try:
        if not isinstance(ck, dict):
            raise MixError("resume checkpoint must be an object")
        # Integrity is FIRST, before field validation or any live-state restore.
        # Legacy state cannot be certified after the fact: migration is none.
        recorded = ck.get('state_sha256')
        if recorded is None:
            raise MixError('legacy checkpoint missing state_sha256; migration: none, retrain')
        if ck.get('state_hash_version') != 2:
            raise MixError('unsupported checkpoint state_hash_version; migration: none, retrain')
        if (not isinstance(recorded, str) or len(recorded) != 64
                or checkpoint_state_sha256(ck) != recorded):
            raise MixError('resume checkpoint state_sha256 mismatch')
        epoch_key = str(ck.get('epoch'))
        for source, label in ((receipt, 'receipt'),
                              (ck.get('data_provenance', {}).get('receipt'), 'snapshot')):
            if (not isinstance(source, dict) or not isinstance(source.get('epochs'), dict)
                    or not isinstance(source['epochs'].get(epoch_key), dict)
                    or source['epochs'][epoch_key].get('state_sha256') != recorded):
                raise MixError(f'resume {label} epoch state_sha256 mismatch')
        args, codec = plan['args'], plan['codec']
        required = {'model', 'opt', 'sched', 'rng', 'epoch', 'args', 'global_step',
                    'best', 'bad_epochs', 'data_provenance', 'arch', 'head',
                    'codec_version', 'codec_sha256', 'n_classes', 'seed'}
        if required - ck.keys():
            raise MixError(f"incomplete resume checkpoint: {sorted(required - ck.keys())}")
        for key, value in dict(arch=args.arch, head=args.head, codec_version=codec.version,
                               n_classes=codec.n_classes, seed=args.seed,
                               codec_sha256=sha256_file(args.codec)).items():
            if ck[key] != value:
                raise MixError(f"resume checkpoint {key} mismatch")
        if type(ck['epoch']) is not int or not 1 <= ck['epoch'] <= args.epochs:
            raise MixError("resume checkpoint epoch outside training horizon")
        if not isinstance(ck['args'], dict) or ck['args'].get('epochs') != args.epochs:
            raise MixError("resume --epochs mismatch: re-run the SAME command")
        for key in ('arch', 'head', 'seed', 'bs', 'accum', 'lr', 'wd', 'greek_only', 'smoke', 'epoch_rows',
                    'pack_bucket_tails', 'no_decay_norm_bias', 'no_cycle_momentum',
                    'selection_metric', 'transfer_final_only'):
            if key not in ck['args'] or ck['args'][key] != getattr(args, key):
                raise MixError(f"resume checkpoint argument mismatch: {key}")
        if ck['args'].get('width_mult', 1.0) != args.width_mult:
            raise MixError("resume checkpoint argument mismatch: width_mult")
        if ck['args'].get('repeat_to_epoch_rows', False) != args.repeat_to_epoch_rows:
            raise MixError('resume checkpoint argument mismatch: repeat_to_epoch_rows')
        for key in ('model', 'opt', 'sched', 'rng', 'best'):
            if not isinstance(ck[key], dict):
                raise MixError(f"resume checkpoint {key} must be an object")
        if any(type(ck[k]) is not int or ck[k] < 0 for k in ('global_step', 'bad_epochs')):
            raise MixError("invalid resume counters")
        step, total = ck['global_step'], plan['total_steps']
        completed_limit = sum(plan['epoch_steps'][:ck['epoch']])
        if not 0 <= step <= completed_limit <= total:
            raise MixError("resume updates outside completed-epoch schedule")

        expected_sched = plan['sched'].state_dict()
        state = ck['sched']
        if state.keys() != expected_sched.keys():
            raise MixError(f"resume scheduler keys mismatch: missing "
                           f"{sorted(expected_sched.keys() - state.keys())}, unexpected "
                           f"{sorted(state.keys() - expected_sched.keys())}")
        # Compare every fixed field, including total_steps, all phase endpoints,
        # annealing/momentum configuration and per-group base rates. New scheduler
        # fields are fixed unless explicitly reviewed as a progress field here.
        progress_fields = {'last_epoch', '_step_count', '_last_lr'}
        for key in expected_sched.keys() - progress_fields:
            if state[key] != expected_sched[key]:
                raise MixError(f"resume scheduler {key} mismatch with planned schedule")
        if type(state['total_steps']) is not int or state['total_steps'] != total:
            raise MixError("resume scheduler total_steps mismatch with planned horizon")
        if type(state['last_epoch']) is not int or not 0 <= state['last_epoch'] <= total:
            raise MixError("resume scheduler last_epoch outside horizon")
        if state['last_epoch'] != step or type(state['_step_count']) is not int or state['_step_count'] != step + 1:
            raise MixError("resume scheduler progress differs from global_step")

        expected_opt = plan['opt'].state_dict()
        opt_state = ck['opt']
        if opt_state.keys() != expected_opt.keys() or not isinstance(opt_state['state'], dict):
            raise MixError("resume optimizer keys mismatch")
        groups = opt_state['param_groups']
        if not isinstance(groups, list) or len(groups) != len(expected_opt['param_groups']):
            raise MixError("resume optimizer parameter groups mismatch")
        params = {}
        for old, fresh, live in zip(groups, expected_opt['param_groups'], plan['opt'].param_groups):
            if not isinstance(old, dict) or old.keys() != fresh.keys() or old['params'] != fresh['params']:
                raise MixError("resume optimizer parameter group keys/parameters mismatch")
            for key in fresh.keys() - {'lr', 'betas'}:
                if old[key] != fresh[key]:
                    raise MixError(f"resume optimizer {key} mismatch")
            betas = old['betas']
            if not isinstance(betas, (tuple, list)) or len(betas) != 2 or betas[1] != fresh['betas'][1]:
                raise MixError("resume optimizer betas mismatch")
            if args.no_cycle_momentum:
                beta_ok = betas[0] == fresh['betas'][0]
            else:
                beta_ok = isinstance(betas[0], (int, float)) and fresh['base_momentum'] <= betas[0] <= fresh['max_momentum']
            if not beta_ok:
                raise MixError("resume optimizer momentum outside planned cycle")
            params.update(zip(old['params'], live['params']))
        rates = state['_last_lr']
        if not isinstance(rates, list) or len(rates) != len(groups):
            raise MixError("resume scheduler learning-rate groups mismatch")
        for rate, group in zip(rates, groups):
            if not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate < 0 or rate != group['lr']:
                raise MixError("resume scheduler/optimizer learning rates mismatch")
        # This trainer has no freezes or per-parameter schedules. If that changes,
        # deliberately update this invariant; arbitrary subsets are never valid.
        active = {param_id for param_id, param in params.items() if param.requires_grad}
        if opt_state['state'].keys() != active:
            raise MixError("resume optimizer parameter state set mismatch: missing "
                           f"{sorted(active - opt_state['state'].keys())}, unexpected "
                           f"{sorted(opt_state['state'].keys() - active)}")
        for param_id, values in opt_state['state'].items():
            expected_keys = {'step', 'exp_avg', 'exp_avg_sq'}
            if not isinstance(values, dict) or values.keys() != expected_keys:
                raise MixError("resume optimizer parameter state keys mismatch")
            counter = values['step']
            if not torch.is_tensor(counter) or counter.ndim != 0:
                raise MixError("resume optimizer step must be a scalar tensor")
            count = counter.item()
            if not math.isfinite(count) or count != int(count) or count != step:
                raise MixError("resume optimizer step differs from global_step")
            for key in ('exp_avg', 'exp_avg_sq'):
                value = values[key]
                if not torch.is_tensor(value) or value.shape != params[param_id].shape or value.dtype != params[param_id].dtype:
                    raise MixError(f"resume optimizer {key} tensor mismatch")

        if not {'torch', 'numpy', 'python', 'cuda'} <= ck['rng'].keys():
            raise MixError("incomplete resume RNG state")
        cuda_rng = ck['rng']['cuda']
        if cuda_rng is not None and (not isinstance(cuda_rng, list) or any(
                not torch.is_tensor(v) or v.dtype != torch.uint8 or v.ndim != 1 for v in cuda_rng)):
            raise MixError("invalid resume CUDA RNG state")
        if not {'metric', 'epoch'} <= ck['best'].keys():
            raise MixError("incomplete resume best state")
        best = ck['best']
        if (type(best['epoch']) is not int or not 0 <= best['epoch'] <= ck['epoch']
                or not isinstance(best['metric'], (int, float)) or math.isnan(best['metric'])
                or best['metric'] < 0 or ck['bad_epochs'] > ck['epoch']):
            raise MixError("invalid resume best/patience state")

        if not isinstance(receipt, dict) or not isinstance(receipt.get('epochs'), dict):
            raise MixError("invalid resume provenance epochs")
        current = plan['provenance']
        for key in ('mix_sha256', 'mix', 'resolved_mix', 'recipe_sha256s', 'training_schedule', 'transfer', 'validation'):
            old, new = receipt.get(key), current.get(key)
            if key == 'transfer' and isinstance(old, dict) and isinstance(new, dict):
                old = {k: v for k, v in old.items() if k != 'git_head'}
                new = {k: v for k, v in new.items() if k != 'git_head'}
            if old != new:
                raise MixError(f"resume provenance changed: {key}")
        binding = ck['data_provenance']
        if not isinstance(binding, dict):
            raise MixError("resume checkpoint lacks data_provenance binding")
        for key in ('mix_sha256', 'transfer_mix_sha256'):
            expected = current['mix_sha256'] if key == 'mix_sha256' else current.get('transfer', {}).get('mix_sha256')
            if key not in binding or binding[key] != expected:
                raise MixError(f"resume checkpoint {key} mismatch")
        snapshot = binding.get('receipt')
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('epochs'), dict):
            raise MixError("resume checkpoint lacks provenance snapshot")
        for key in ('mix_sha256', 'mix', 'resolved_mix', 'recipe_sha256s', 'training_schedule', 'transfer', 'validation'):
            if snapshot.get(key) != receipt.get(key):
                raise MixError(f"resume checkpoint receipt changed: {key}")
        for epoch in range(1, ck['epoch'] + 1):
            key = str(epoch)
            if key not in receipt['epochs'] or snapshot['epochs'].get(key) != receipt['epochs'][key]:
                raise MixError(f"resume checkpoint epoch {epoch} provenance mismatch")
        if any(not k.isdecimal() or not 1 <= int(k) <= min(args.epochs, ck['epoch'] + 1) for k in receipt['epochs']):
            raise MixError("resume provenance has incompatible future epochs")
        # Skipped nonfinite batches can reduce updates below the nominal horizon;
        # exact completed-epoch counts must agree with the existing receipt.
        for source in (receipt, snapshot):
            if not isinstance(source.get('checkpoint_updates'), dict) or str(ck['epoch']) not in source['checkpoint_updates']:
                raise MixError("invalid resume provenance checkpoint_updates")
        for source in (receipt, snapshot):
            progress = source['checkpoint_updates']
            previous = 0
            for epoch_key in sorted(progress, key=lambda k: int(k) if k.isdecimal() else -1):
                if not epoch_key.isdecimal() or not 1 <= int(epoch_key) <= ck['epoch'] + 1:
                    raise MixError("resume provenance update epoch outside horizon")
                updates = progress[epoch_key]
                limit = sum(plan['epoch_steps'][:int(epoch_key)])
                if type(updates) is not int or not previous <= updates <= limit:
                    raise MixError("resume provenance updates outside epoch schedule")
                previous = updates
            for epoch_key, updates in progress.items():
                if int(epoch_key) <= ck['epoch'] and receipt.get('checkpoint_updates', {}).get(epoch_key) != snapshot.get('checkpoint_updates', {}).get(epoch_key):
                    raise MixError("resume checkpoint receipt update history mismatch")
            if progress.get(str(ck['epoch'])) != step:
                raise MixError("resume checkpoint updates differ from existing receipt")
            if any(int(k) > ck['epoch'] for k in progress):
                raise MixError("resume receipt has a newer completed checkpoint")
        if not isinstance(receipt.get('sessions', []), list):
            raise MixError("invalid resume provenance sessions")
        next_epoch = str(ck['epoch'] + 1)
        if next_epoch in receipt['epochs'] and receipt['epochs'][next_epoch] != plan['next_epoch']['epochs'][next_epoch]:
            raise MixError(f"resume epoch {next_epoch} assembled rows differ from prior provenance")

        # Inspect the FILE state before cloning: a resealed alias is a refusal,
        # never a silent repair. Check opt and sched together for cross-aliases.
        assert_state_independent((opt_state, state), 'resume file optimizer/scheduler')
        restored_opt = clone_state_tensors(opt_state)
        restored_sched = clone_state_tensors(state)
        assert_state_independent((restored_opt, restored_sched),
                                 'resume cloned optimizer/scheduler', contiguous=True)
        try:
            plan['model'].load_state_dict(ck['model'], strict=True)
            plan['opt'].load_state_dict(restored_opt)
            plan['sched'].load_state_dict(restored_sched)
            assert_state_independent((plan['opt'].state_dict(), plan['sched'].state_dict()),
                                     'resume live optimizer/scheduler', contiguous=True)
            if any(values['step'].ndim != 0 for values in plan['opt'].state.values()):
                raise MixError('resume live optimizer step must be its own scalar tensor')
            # Recompute LR/momentum at the saved progress without a scheduler or
            # optimizer step. Equal corrupted LR fields cannot evade this check.
            with torch.optim.lr_scheduler._enable_get_lr_call(plan['sched']):
                expected_rates = plan['sched'].get_lr()
            if expected_rates != rates:
                raise MixError("resume learning rates differ from planned progress")
            if any(live['betas'] != saved['betas'] for live, saved in zip(plan['opt'].param_groups, groups)):
                raise MixError("resume momentum differs from planned progress")
            rng = ck['rng']
            torch.set_rng_state(rng['torch'].cpu())
            np.random.set_state(rng['numpy'])
            random.setstate(rng['python'])
            if rng['cuda'] is not None and torch.cuda.is_available():
                torch.cuda.set_rng_state_all(rng['cuda'])
        except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, IndexError) as e:
            raise MixError(f"resume state cannot be restored: {e}") from e
    except MixError:
        raise
    except (ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, IndexError) as e:
        raise MixError(f"invalid resume state: {e}") from e


def continue_provenance(args, current, ck, prior=None):
    """Append to an already validated receipt; this helper is not a preflight."""
    session = dict(start_epoch=1 if ck is None else ck['epoch'] + 1,
                   git_head=current['git_head'], args=copy.deepcopy(vars(args)),
                   mix_sha256=current['mix_sha256'])
    if ck is None:
        current['sessions'] = [session]
        return current
    result = copy.deepcopy(prior)
    session['resume'] = dict(path=str(Path(args.resume).resolve()), sha256=sha256_file(args.resume),
                             checkpoint_epoch=ck['epoch'])
    result.setdefault('sessions', []).append(session)
    return result


def add_epoch_provenance(receipt, report):
    for epoch, roles in report['epochs'].items():
        if epoch in receipt['epochs'] and receipt['epochs'][epoch] != roles:
            raise MixError(f"resume epoch {epoch} assembled rows differ from prior provenance")
        receipt['epochs'].setdefault(epoch, roles)


def shared_validation(args, mix):
    """E3's val contract: no quotas, repeats, synthetic rows or train fractions."""
    shared = validate(args.val_mix, role='eval')
    if shared['codec_version'] != mix['codec_version']:
        raise MixError('validation mix codec_version mismatch')
    rows = [dict(r, _component=i) for i, pool in enumerate(load_rows(shared, 'val')) for r in pool]
    ids = [r['line_id'] for r in rows]
    if (not rows or len(ids) != len(set(ids))
            or any(c['kind'] != 'real' for c in shared['components'])):
        raise MixError('shared validation requires unique real val rows')
    return rows


def training_provenance(args, mix, assembled):
    report = provenance(args.mix, mix, assembled)
    if getattr(args, 'val_mix', None):
        shared = validate(args.val_mix, role='eval')
        report['validation'] = dict(path=str(args.val_mix), sha256=sha256_file(args.val_mix),
                                    resolved_mix=shared, split='val', assembly='concatenate_once')
        for epoch, roles in assembled.items():
            if 'val' in roles:
                report['epochs'][str(epoch)]['val'] = provenance(args.val_mix, shared,
                    {epoch: {'val': roles['val']}})['epochs'][str(epoch)]['val']
    return report


def train(args: argparse.Namespace) -> int:
    invocation_started = time.perf_counter()
    mix = validate(args.mix, role='train')
    transfer_mix = validate(args.transfer_mix, role='transfer') if args.transfer_mix else None
    _runtime()
    codec = load_codec(args.codec)
    if codec.version != mix['codec_version']:
        raise MixError("--codec version differs from mix codec_version")
    ck = load_resume(args)
    start_epoch = 1  # Donor epoch is untrusted until the complete preflight.
    from greekocr.train.data import ManifestDataset, make_loader
    keep = {"greek_mono", "greek_poly"} if args.greek_only else None
    groups = {role: load_rows(mix, role) for role in ('train', 'val')
              if role != 'val' or not args.val_mix}
    if args.val_mix:
        groups['val'] = [shared_validation(args, mix)]
    if keep:
        groups = {role: [[r for r in group if r['script_class'] in keep] for group in pools]
                  for role, pools in groups.items()}
    fractions = [c['fraction'] for c in mix['components']]
    max_rows = 2000 if args.smoke else None

    def dataset(role, epoch):
        cap = args.epoch_rows if role == 'train' and args.epoch_rows is not None else max_rows
        if role == 'val' and args.val_mix:
            rows = groups['val'][0]
        else:
            rows, _ = assemble(groups[role], fractions, mix['seed'], epoch, cap,
                               exact_rows=role == 'train' and args.repeat_to_epoch_rows,
                               replay=mix.get('matched_replay') if role == 'train' else None,
                               recovery=mix.get('codec_recovery') if role == 'train' else None)
        return ManifestDataset(rows, codec.version, codec.n_classes - 1, role)

    train_ds, val_ds = dataset('train', start_epoch), dataset('val', 0)
    transfer_ds = None
    if transfer_mix:
        if transfer_mix['codec_version'] != codec.version:
            raise MixError("transfer mix codec_version mismatch")
        transfer_groups = load_rows(transfer_mix, 'reserved')
        if keep:
            transfer_groups = [[r for r in g if r['script_class'] in keep] for g in transfer_groups]
        rows, _ = assemble(transfer_groups, [c['fraction'] for c in transfer_mix['components']],
                           transfer_mix['seed'], 0, max_rows)
        transfer_ds = ManifestDataset(rows, codec.version, codec.n_classes - 1, 'reserved')
    # Compute every epoch's loader horizon without doing a model forward/step. Width
    # buckets change with the sampled rows, so OneCycle gets the actual step total.
    horizons = []
    for epoch in range(1, args.epochs + 1):
        ds = train_ds if epoch == start_epoch else dataset('train', epoch)
        _, sampler = make_loader(ds, args.bs, seed=mix['seed'], shuffle=True,
                                 pack_bucket_tails=args.pack_bucket_tails)
        horizons.append(len(sampler))
    assembled = {} if ck is not None else {1: {'train': train_ds.rows, 'val': val_ds.rows}}
    receipt = training_provenance(args, mix, assembled)
    receipt['training_schedule'] = dict(epoch_rows=args.epoch_rows,
        pack_bucket_tails=args.pack_bucket_tails, epoch_batches=horizons,
        selection_metric=args.selection_metric)
    if args.repeat_to_epoch_rows:
        receipt['training_schedule']['repeat_to_epoch_rows'] = True
    if transfer_mix:
        receipt['transfer'] = provenance(args.transfer_mix, transfer_mix,
                                          {0: {'reserved': transfer_ds.rows}})

    def write_provenance():
        path = Path(args.out_dir) / 'data_provenance.json'
        candidate = path.with_suffix('.json.tmp')
        candidate.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n")
        candidate.replace(path)

    if args.segment:deterministic_setup(args.seed)
    else:set_seeds(args.seed)
    if args.device is None:
        args.device = "cuda" if torch.cuda.is_available() else (
            "mps" if torch.backends.mps.is_available() else "cpu")
    device = torch.device(args.device)
    if device.type == "cuda" and not torch.cuda.is_available():
        print("ERROR: --device cuda but CUDA is unavailable", file=sys.stderr)
        return 1
    if device.type == "mps" and not torch.backends.mps.is_available():
        print("ERROR: --device mps but MPS is unavailable", file=sys.stderr)
        return 1
    amp_dtype = amp_dtype_for(device)
    # Native CUDA CTC backward is nondeterministic for variable-length batches.
    # Segment mode keeps fp32 CTC on CPU (differentiable device transfer), while
    # the model and optimizer stay on the requested device. No label/pad changes.
    loss_device = torch.device("cpu") if device.type == "mps" or args.segment else device
    print(f"[setup] codec={codec.version} device={device.type} data_seed={mix['seed']}")
    if args.arch == "t18_c3":
        raise ValueError("t18_c3 (Base-InterCTC) requires greekocr.train.retrain, not the legacy train.py CLI")
    model = build_arm(args.head, args.arch, codec, width_mult=args.width_mult)  # prints param count
    from greekocr.train.model import model_output_stride
    out_stride = model_output_stride(model)
    train_loader, train_sampler = make_loader(train_ds, args.bs, seed=mix['seed'], shuffle=True,
                                              num_workers=args.workers, pin_memory=args.pin_memory,
                                              pack_bucket_tails=args.pack_bucket_tails,
                                              output_stride=out_stride)
    val_loader, _ = make_loader(val_ds, args.bs, shuffle=False, output_stride=out_stride)
    transfer_loader = None
    if transfer_ds is not None and not args.transfer_final_only:
        transfer_loader, _ = make_loader(transfer_ds, args.bs, shuffle=False, output_stride=out_stride)
    select_metric = "transfer_cer" if transfer_loader is not None and args.selection_metric == 'auto' else "val_cer"
    print(f"[setup] train={len(train_ds)} rows, val={len(val_ds)} rows"
          + (f", transfer-dev={len(transfer_ds)} rows" if transfer_ds is not None else ""))
    print(f"[setup] model-select/early-stop on {select_metric} (patience {PATIENCE})")

    init_from = (initialize_weights(model, args.init_from, arch=args.arch, head=args.head,
                                    codec=codec) if args.init_from else None)
    model.to(device)
    # Per-arm training context (S15e(a)): arm A (precomposed) transcodes NFD->NFC precomposed CTC
    # targets; arm C (two) splits NFD->base+marks for two_head_loss; arm B (nfd) uses the batch's NFD
    # targets directly. All decode to NFD for the shared strict scorer.
    from greekocr.train.heads import (build_precomposed_index, build_two_head_codec, nfd_ids_to_base_marks,
                       nfd_ids_to_precomposed_ids, two_head_loss)
    arm_prec_codec = arm_prec_index = arm_th = None
    if args.head == "precomposed":
        arm_prec_codec = load_codec(f"codec/precomposed_{codec.version}.json")
        arm_prec_index = build_precomposed_index(arm_prec_codec)
    elif args.head == "two":
        arm_th = build_two_head_codec(codec)
    arm_ctx = {"head": args.head, "prec_codec": arm_prec_codec, "th": arm_th}

    # WP-A iv: opt-in optimizer recipe deltas (defaults reproduce S16 exactly).
    opt_params = (no_decay_param_groups(model, args.wd) if args.no_decay_norm_bias
                  else model.parameters())
    opt = torch.optim.AdamW(opt_params, lr=args.lr, weight_decay=args.wd, betas=(args.beta1, 0.999))
    steps_per_epoch = len(train_sampler)
    opt_steps_per_epoch = ceil_div(steps_per_epoch, args.accum)
    total_opt_steps = sum(ceil_div(n, args.accum) for n in horizons)
    sched = torch.optim.lr_scheduler.OneCycleLR(
        opt, max_lr=args.lr, total_steps=total_opt_steps, pct_start=PCT_START,
        cycle_momentum=not args.no_cycle_momentum)
    ctc = nn.CTCLoss(blank=0, zero_infinity=True)
    print(f"[setup] {steps_per_epoch} batches/epoch, accum={args.accum} -> "
          f"{opt_steps_per_epoch} opt steps/epoch, {total_opt_steps} total")
    print(f"[optim] AdamW wd={args.wd} no_decay_norm_bias={args.no_decay_norm_bias} | "
          f"OneCycleLR pct_start={PCT_START} cycle_momentum={not args.no_cycle_momentum}")

    from greekocr.train.eval_cer import evaluate  # shared greedy-decode CER pass

    build_info = {"mix": {"path": args.mix, "sha256": sha256_file(args.mix)},
                  "data_provenance": str(Path(args.out_dir) / 'data_provenance.json')}

    def save_ckpt(path: str, epoch: int) -> None:
        # Bind exact completed-epoch updates in both the existing receipt and
        # checkpoint snapshot. This writer is only reachable after the gate.
        receipt.setdefault('checkpoint_updates', {})[str(epoch)] = global_step
        checkpoint = {
            "state_hash_version": 2,
            "model": model.state_dict(),
            "opt": opt.state_dict(),
            "epoch": epoch,
            "width_mult": args.width_mult,
            "arch": args.arch,  # load-time dispatch (eval_cer.load_checkpoint)
            "head": args.head,  # P1 arm (nfd/precomposed/two)
            "codec_version": codec.version,
            "codec_sha256": sha256_file(args.codec),
            "n_classes": codec.n_classes,
            "seed": args.seed,  # S15e-cert F2: top-level so dump_preds groups by the real seed (not 0)
            "args": vars(args),
            "trainer_execution": trainer_execution,
            "data_provenance": {
                "mix_sha256": receipt['mix_sha256'],
                "transfer_mix_sha256": receipt.get('transfer', {}).get('mix_sha256'),
                "receipt": copy.deepcopy(receipt),
            },
            **({"init_from": init_from} if init_from is not None else {}),
            # S15e(b) resume state: scheduler + global_step + RNG so a killed leg resumes equivalently.
            # S15e-cert F4: also persist best/bad_epochs so a resumed leg keeps its pre-kill best + patience.
            "sched": sched.state_dict(),
            "global_step": global_step,
            "best": best,
            "bad_epochs": bad_epochs,
            "rng": rng_state(),
        }
        checkpoint['state_sha256'] = checkpoint_state_sha256(checkpoint)
        receipt['epochs'][str(epoch)]['state_sha256'] = checkpoint['state_sha256']
        checkpoint['data_provenance']['receipt'] = copy.deepcopy(receipt)
        torch.save(checkpoint, path)
        write_provenance()
        # WP-A ii: also write a weights-only safetensors sibling for SAFE inference load (no pickle),
        # bound to codec+arch+head (+codec sha256). Best-effort — skipped if safetensors is absent so
        # training never fails on it; the full-state .pt above is the resume artifact.
        st_meta = ckpt_io.build_meta(
            arch=args.arch, head=args.head, codec_version=codec.version,
            n_classes=codec.n_classes, codec_path=args.codec, seed=args.seed, epoch=epoch,
            width_mult=args.width_mult,
        )
        ckpt_io.save_safetensors(model.state_dict(), st_meta,
                                 os.path.splitext(path)[0] + ".safetensors")

    def write_meta(best: dict) -> None:
        # S15e-cert L2: a resume into a fresh out-dir where no post-resume epoch improves has best["epoch"]>0
        # (restored) but no local best.pt -> guard the sha instead of crashing after all compute is spent.
        best_pt = os.path.join(args.out_dir, "best.pt")
        meta = {
            "best_pt": best_pt,
            "best_pt_sha256": (sha256_file(best_pt) if os.path.exists(best_pt) else None),
            "best_epoch": best["epoch"],
            "best_metric": best["metric"],
            "select_metric": select_metric,
            "width_mult": args.width_mult,
            "arch": args.arch,
            "head": args.head,  # P1 arm (nfd/precomposed/two)
            "codec_version": codec.version,
            "n_classes": codec.n_classes,
            "param_count": count_params(model),
            "seed": args.seed,
            "args": vars(args),
            "build_info": build_info,  # dataset custody: sha256 of build_info.json when present
            "versions": {"torch": torch.__version__, "numpy": np.__version__,
                         "python": sys.version.split()[0]},
            "ctc_health": ctc_health.as_dict(),  # WP-A iii: feasibility/NaN/rare counters (run cumulative)
        }
        if init_from is not None:
            meta["init_from"] = init_from
        with open(os.path.join(args.out_dir, "checkpoint_meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)

    best = {"metric": math.inf, "epoch": 0}
    bad_epochs = 0
    global_step = 0
    if args.resume:
        path = Path(args.out_dir) / 'data_provenance.json'
        try:
            prior = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            raise MixError(f"resume requires an existing valid data_provenance.json: {e}") from e
        # The donor epoch selects evidence only; validate_resume checks its
        # type/range and identity before the selected rows can be published.
        donor_epoch = ck.get('epoch') if isinstance(ck, dict) else None
        next_report = {}
        if type(donor_epoch) is int and 1 <= donor_epoch <= args.epochs:
            next_report = training_provenance(args, mix, {donor_epoch + 1: {
                'train': dataset('train', donor_epoch + 1).rows, 'val': val_ds.rows}})
        plan = dict(args=args, codec=codec, model=model, opt=opt, sched=sched,
                    total_steps=total_opt_steps, epoch_steps=[ceil_div(n, args.accum) for n in horizons],
                    provenance=receipt, next_epoch=next_report)
        validate_resume(ck, plan, prior)  # THE only resume gate, before any write.
        start_epoch = ck['epoch'] + 1
        train_ds = dataset('train', start_epoch)
        receipt = continue_provenance(args, receipt, ck, prior)
        if start_epoch <= args.epochs:
            add_epoch_provenance(receipt, next_report)
        init_from = ck.get('init_from')
        global_step, best, bad_epochs = ck['global_step'], ck['best'], ck['bad_epochs']
        print(f"[resume] {args.resume}: epoch {ck['epoch']} done -> resume at {start_epoch}, "
              f"global_step={global_step}, best={best['metric']:.4f}@{best['epoch']}, bad={bad_epochs}")
    else:
        receipt = continue_provenance(args, receipt, None)

    segment = None
    if args.segment:
        from greekocr.train.s1_segment import Segment
        segment = Segment(args, sys.modules[__name__], model, opt, sched, receipt)
        if segment.saved:
            saved=segment.saved
            start_epoch=saved['epoch'] if saved['bad_epochs']<PATIENCE else args.epochs+1
            global_step=saved['global_step']
            best=saved['best'];bad_epochs=saved['bad_epochs'];receipt=saved['receipt']
    # Read flags in the process that executes the forwards, after segment setup.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from greekocr.train.bench.o5_runtime import runtime_binding as execution_binding
    trainer_execution = dict(execution_binding(device.type), ctc_device=loss_device.type,
                             workers=args.workers, pin_memory=args.pin_memory)
    os.makedirs(args.out_dir, exist_ok=True)
    write_provenance()  # full donor state passed; append session atomically
    csv_path = os.path.join(args.out_dir, "train_log.csv")
    csv_new = not os.path.exists(csv_path)
    csv_f = open(csv_path, "a", newline="", encoding="utf-8")
    timing = None
    if os.environ.get("S1_RUNTIME_QUALIFICATION") == "1":
        if not args.segment or not os.environ.get("SLURM_JOB_ID"):
            raise MixError("S1 timing requires a segment compute allocation")
        from greekocr.train.s1_timing import RuntimeTiming
        timing = RuntimeTiming(torch, device, args.out_dir, global_step, invocation_started)
    csv_w = csv.writer(csv_f)
    if csv_new:
        csv_w.writerow(["epoch", "step", "train_loss", "lr", "val_cer", "transfer_cer",
                        "blank_rate", "wall_s"])
        csv_f.flush()

    # WP-A iii: cross-run CTC health — feasibility (T>=U+R) / NaN-batch / rare-token counters +
    # compound-abort so an infeasible-alignment run (which zero_infinity would silently zero) fails
    # loud instead of training on no signal. Counters reset per run session (not restored on resume).
    ctc_health = CtcHealth()
    if segment and segment.saved:
        ctc_health.__dict__.update(segment.saved['health'])
        ctc_health.rare_ids=set(ctc_health.rare_ids)
    try:  # WP-A cert F5: warn ONCE if the weights-only sibling can't be written (silent no-op otherwise)
        import safetensors  # noqa: F401
    except ImportError:
        print("[warn] safetensors not installed — checkpoints will NOT write a weights-only .safetensors "
              "sibling; inference falls back to the pickle path (pip install safetensors). [WP-A cert F5]")
    for epoch in range(start_epoch, args.epochs + 1):
        t0 = time.time()
        model.train()
        if epoch != 1:
            train_ds = dataset('train', epoch)
            train_loader, train_sampler = make_loader(
                train_ds, args.bs, seed=mix['seed'], shuffle=True,
                num_workers=args.workers, pin_memory=args.pin_memory,
                pack_bucket_tails=args.pack_bucket_tails,
                output_stride=out_stride)
        train_sampler.set_epoch(epoch)
        epoch_report = training_provenance(args, mix, {epoch: {'train': train_ds.rows, 'val': val_ds.rows}})
        add_epoch_provenance(receipt, epoch_report)
        write_provenance()
        losses = []
        skipped = 0
        cursor=0
        if segment and segment.saved and epoch==segment.saved['epoch']:
            losses=list(segment.saved['losses']);skipped=segment.saved['skipped']
            cursor=segment.saved['batch_position']
        batch_plan=list(train_sampler) if segment else None
        batch_plan_sha=hashlib.sha256(json.dumps(batch_plan).encode()).hexdigest() if segment else None
        if segment and segment.saved and epoch==segment.saved['epoch'] and cursor:
            if segment.saved['batch_plan_sha256']!=batch_plan_sha or cursor>len(batch_plan):
                raise MixError('S1 segment draw plan mismatch')
        # Mid-epoch RNG includes the iterator base-seed; boundary RNG precedes it.
        iterator=segment.iterator(train_loader,epoch,cursor) if segment else iter(train_loader)
        for event in batch_updates(model,iterator,opt,sched,ctc,ctc_health,device,loss_device,amp_dtype,
                start_step=global_step,total_steps=total_opt_steps,cursor=cursor,accum=args.accum,
                strict=bool(segment),head=args.head,codec=codec,arm_prec_index=arm_prec_index,arm_th=arm_th):
            global_step=event['step']
            if event['number'] is None:continue  # trailing partial accumulation group
            batch_number=event['number']
            if event['skipped']:
                skipped+=1
                continue
            loss_value=event['loss']
            losses.append(loss_value)
            if timing:timing.update(global_step)
            if segment:
                segment.note(epoch,batch_number+1,batch_plan[batch_number],train_ds.rows,loss_value,global_step)
                stopping=segment.stop(global_step)
                if stopping or global_step-segment.last_save>=100 or segment.full_due(global_step):
                    checkpoint_tick = time.perf_counter()
                    segment.save(epoch,batch_number+1,global_step,best,bad_epochs,losses,skipped,
                                 ctc_health,receipt,batch_plan_sha)
                    if timing:timing.checkpoint(time.perf_counter()-checkpoint_tick)
                if stopping:
                    if timing:
                        validation = None
                        epoch_checkpoint_seconds = None
                        if global_step == 120:
                            tick = time.perf_counter()
                            val_res = evaluate(model, val_loader, codec, device, amp_dtype=amp_dtype, arm=arm_ctx)
                            timing.sync()
                            validation = dict(seconds=time.perf_counter()-tick, result=val_res)
                            tick = time.perf_counter()
                            save_ckpt(os.path.join(args.out_dir, "qualification.pt"), epoch)
                            epoch_checkpoint_seconds = time.perf_counter()-tick
                        timing.finish(global_step, trainer_execution, validation, epoch_checkpoint_seconds)
                    csv_f.close();segment.close()
                    print('[segment] durable checkpoint; planned yield exit 75',flush=True)
                    return 75
        train_loss = float(np.mean(losses)) if losses else float("nan")
        if skipped:
            print(f"[warn] epoch {epoch}: skipped {skipped} non-finite-loss batches")
        # WP-A iii: surface CTC health, then compound-abort (fails LOUD if too many samples are
        # infeasible T<U+R — which zero_infinity would silently zero — or too many NaN batches).
        _h = ctc_health.as_dict()
        if _h["infeasible"] or _h["nan_batches"]:
            print(f"[ctc-health] cumulative: infeasible={_h['infeasible']}/{_h['samples']} "
                  f"({_h['infeasible_frac']:.4%}), nan_batches={_h['nan_batches']}/{_h['batches']}")
        ctc_health.check_abort()

        val_res = evaluate(model, val_loader, codec, device, amp_dtype=amp_dtype, arm=arm_ctx)
        val_cer, blank_rate = val_res["cer"], val_res["blank_rate"]
        transfer_cer = None
        if transfer_loader is not None:
            transfer_cer = evaluate(model, transfer_loader, codec, device, amp_dtype=amp_dtype, arm=arm_ctx)["cer"]
        wall_s = time.time() - t0
        lr_now = sched.get_last_lr()[0]

        csv_w.writerow([epoch, global_step, f"{train_loss:.6f}", f"{lr_now:.8f}",
                        f"{val_cer:.6f}", "" if transfer_cer is None else f"{transfer_cer:.6f}",
                        f"{blank_rate:.6f}", f"{wall_s:.1f}"])
        csv_f.flush()

        current = transfer_cer if select_metric == 'transfer_cer' else val_cer
        improved = current < best["metric"]
        if improved:
            best = {"metric": current, "epoch": epoch}
            bad_epochs = 0
            save_ckpt(os.path.join(args.out_dir, "best.pt"), epoch)
            write_meta(best)
        else:
            bad_epochs += 1
        save_ckpt(os.path.join(args.out_dir, "last.pt"), epoch)
        if segment:
            segment.save(epoch+1,0,global_step,best,bad_epochs,[],0,ctc_health,receipt,None)
            segment.saved=None
            if int(os.environ.get('S1_FORCE_SPLIT_EPOCH', '0')) == epoch:
                csv_f.close();segment.close()
                print('[segment] durable epoch-boundary checkpoint; planned yield exit 75',flush=True)
                return 75

        print(f"[epoch {epoch}/{args.epochs}] step={global_step} train_loss={train_loss:.4f} "
              f"lr={lr_now:.2e} val_cer={val_cer:.4f}"
              + (f" transfer_cer={transfer_cer:.4f}" if transfer_cer is not None else "")
              + f" blank_rate={blank_rate:.3f} wall_s={wall_s:.1f}"
              + f" | best {select_metric}={best['metric']:.4f}@{best['epoch']}"
              + ("" if improved else f" (bad {bad_epochs}/{PATIENCE})"))

        if bad_epochs >= PATIENCE:
            print(f"[early-stop] no {select_metric} improvement for {PATIENCE} epochs")
            break

    csv_f.close()
    if segment:segment.close()
    if best["epoch"] > 0:  # best.pt exists iff at least one epoch completed
        write_meta(best)
    print(f"[done] best {select_metric}={best['metric']:.6f} @ epoch {best['epoch']} | "
          f"artifacts: {args.out_dir}/best.pt, last.pt, train_log.csv, checkpoint_meta.json")
    return 0


def evaluate_pools(model,store,pools,codec,cfg):
    """The shared evaluator/scorer, single forward per batch, RNG-neutral opt-in."""
    from .eval_cer import evaluate
    from .longdata import DrawDataset,loader
    saved=rng_state();mode=model.training;tick=time.perf_counter()
    rows=[dict(r,_component=0,_pool_index=i) for name in pools for i,r in enumerate(store.pools.get(name,[]))]
    if not rows:raise ValueError('empty evaluation panels: '+str(pools))
    ds=DrawDataset(rows,store,bounded=cfg.bounded_loader)
    batches,_=loader(ds,cfg.bs,shuffle=False,pack=False)
    device=torch.device(cfg.device)
    try:
        result=evaluate(model,batches,codec,device,amp_dtype=amp_dtype_for(device),loss_device=torch.device('cpu'))
        return dict(result,characters=result['ref_len'],rows=result['n_lines'],seconds=time.perf_counter()-tick,pools=list(pools))
    finally:
        model.train(mode)
        if cfg.eval_every_steps or cfg.pooled_dev:restore_rng(saved)


def train_longrun(store_path,config,out,*,codec_path=None,resume=None,branch=None,stop_after=None,
        model_factory=None,evaluator=None,publication_hook=None):
    """Execute only when explicitly invoked. stop_after is a CPU-test interruption."""
    from .longrun import (Config, SteadySchedule, BatchSuffix, RECIPE_SHA, DEV, TEST,
        rows_for_epoch, draw_digest, atomic_json, save, read_checkpoint, evaluate)
    from .longdata import PoolStore, DrawDataset, FreshEpochs, loader, sha, canonical
    from .augment import Strengths
    from .data import collate_strips
    from .model import configure_drop_path
    from dataclasses import asdict
    import signal
    import shutil
    legacy=sys.modules[__name__]
    cfg=(config if isinstance(config,Config) else Config(**config)).validate()
    evaluator=evaluator or evaluate
    if resume and branch:raise ValueError('resume and branch are exclusive')
    out=Path(out).resolve()
    parent=read_checkpoint(branch or resume) if (branch or resume) else None
    if branch:
        source=Path(branch).resolve()
        if out.is_relative_to(source.parent) or source.parent.is_relative_to(out):raise ValueError('branch output overlaps parent')
        if cfg.schedule!='steady' or parent.get('branch'):raise ValueError('finish only branches from steady trunk')
    # Validate immutable run identity before any output writes.
    codec_path=Path(codec_path or Path(__file__).parent/'codec/v2.1.json')
    legacy._runtime()
    codec=load_codec(str(codec_path))
    deterministic_setup(cfg.seed)
    store=PoolStore(store_path,cache_bytes=cfg.cache_bytes if cfg.bounded_loader else 0)
    input_receipts={}
    if cfg.reconstruction_receipt:
        from .public_inputs import require_reconstruction
        input_receipts['reconstruction']=require_reconstruction(cfg.reconstruction_receipt,store_path,codec_path)
    if cfg.removal_receipt:
        from .longdata import apply_removal_receipt
        input_receipts['B']=apply_removal_receipt(store,cfg.removal_receipt,cfg.suspect_policy)
    elif cfg.suspect_policy=='remove':raise ValueError('remove requires B receipt')
    if cfg.draw_policy=='filtered-pass':
        from dataclasses import replace
        cfg=replace(cfg,epoch_rows=2*sum(len(store.pools.get(n,[])) for n in ('non_parliament','parliament')))
    if cfg.accepted_generator:
        accepted=json.loads(Path(cfg.accepted_generator).read_text())
        catalog=json.loads(Path(cfg.fresh_manifest).read_text())
        fields=('binary_sha256','source_sha256','input_sha256','assets_sha256','recipe_sha256')
        if accepted.get('qualified') is not True or any(not accepted.get(k) or accepted[k]!=catalog.get(k) for k in fields):
            raise ValueError('accepted generator identity mismatch')
        input_receipts['generator']=dict(receipt_sha256=sha(cfg.accepted_generator),**accepted)
    binding_config=asdict(cfg)
    if cfg.schedule=='steady':binding_config.pop('epochs')  # operational cap only
    binding=dict(runtime=runtime_identity(cfg.device),input_receipts=input_receipts,config=binding_config,store_sha256=sha(store_path),codec_sha256=sha(codec_path),
                 population=dict(pool_counts={k:len(v) for k,v in store.pools.items()},
                                 epoch_rows=cfg.epoch_rows,fresh_quota=cfg.epoch_rows//2 if cfg.fresh_manifest else 0),
                 code_sha256={name:sha(Path(__file__).with_name(name)) for name in (
                    'train.py','longrun.py','s1_segment.py','eval_cer.py','ctc_health.py','longdata.py',
                    'augment.py','scan_augment.py','model.py','data.py','mix.py','cer.py','heads.py','public_inputs.py','fresh_synthetic.py','qualification.py')})
    if cfg.augmentation_mix:
        import cv2
        binding['runtime']['opencv']=cv2.__version__
        binding['runtime']['opencv_build_sha256']=hashlib.sha256(cv2.getBuildInformation().encode()).hexdigest()
    if cfg.fresh_manifest:
        spec=json.loads(Path(cfg.fresh_manifest).read_text())
        binding['fresh_generator_sha256']=canonical({k:v for k,v in spec.items() if k!='epochs'})
    from .qualification import require_cuda,require_memory
    if cfg.cuda_qualification_receipt:
        input_receipts['cuda_qualification_sha256']=require_cuda(cfg.cuda_qualification_receipt,binding)
    if cfg.memory_qualification_receipt:
        input_receipts['memory_qualification_sha256']=require_memory(cfg.memory_qualification_receipt,binding)
    if parent and parent['binding']!=binding:raise ValueError('resume/branch input, configuration or code mismatch')
    if parent:
        steps=math.ceil(cfg.epoch_rows/cfg.bs)
        if (type(parent['global_step']) is not int or type(parent['epoch']) is not int
            or type(parent['cursor']) is not int or parent['epoch']<1 or not 0<=parent['cursor']<=steps
            or parent['global_step']!=(parent['epoch']-1)*steps+parent['cursor']):
            raise ValueError('checkpoint training cursor mismatch')
        progress=parent['global_step']-(parent['branch']['parent_step'] if parent.get('branch') else 0)
        if parent['sched']['last_epoch']!=progress:raise ValueError('checkpoint scheduler progress mismatch')
    if out.exists() and not resume and any(out.iterdir()):raise ValueError('new output directory must be empty')
    fresh=FreshEpochs(cfg.fresh_manifest,cfg.epoch_rows//2,RECIPE_SHA) if cfg.fresh_manifest else None
    if parent and fresh:
        for epoch_key,value in parent['epoch_draws'].items():
            entry=value.get('fresh')
            if entry is not None and fresh.spec['epochs'].get(epoch_key)!=entry:raise ValueError('consumed fresh epoch receipt changed: '+epoch_key)
    model=(model_factory(codec) if model_factory else build_arm('nfd','compact',codec,width_mult=cfg.width_mult))
    configure_drop_path(model,cfg.drop_path)
    if cfg.bounded_loader:
        for module in model.modules():
            if hasattr(module,'_pe_cache'):module.cache_limit=cfg.model_cache_entries
    model.to(cfg.device)
    opt=torch.optim.AdamW(legacy.no_decay_param_groups(model,cfg.wd),lr=cfg.lr,betas=(cfg.beta1,.999))
    total=cfg.epochs*math.ceil(cfg.epoch_rows/cfg.bs)
    branch_info=(dict(parent_sha256=sha(branch),parent_step=parent['global_step'],
                      steps=cfg.finish_steps,start_lr=parent['opt']['param_groups'][0]['lr']) if branch else
                 parent.get('branch') if parent else None)
    if branch_info:
        sched=SteadySchedule(opt,cfg.steady_lr,cfg.warmup_steps,decay_steps=cfg.finish_steps,
                             start_lr=branch_info['start_lr'],floor=cfg.finish_floor)
    elif cfg.schedule=='steady':sched=SteadySchedule(opt,cfg.steady_lr,cfg.warmup_steps)
    else:sched=torch.optim.lr_scheduler.OneCycleLR(opt,max_lr=cfg.lr,total_steps=total,pct_start=.075,cycle_momentum=False)
    state=dict(schema='C1-state-v1',binding=binding,arch='compact',head='nfd',codec_version=codec.version,
               codec_sha256=sha(codec_path),n_classes=codec.n_classes,width_mult=cfg.width_mult,seed=cfg.seed,
               epoch=1,cursor=0,global_step=0,
               branch=branch_info,best=None,draw_chain='0'*64,evaluations={},epoch_draws={})
    if parent:
        model.load_state_dict(parent['model'],strict=True);opt.load_state_dict(copy.deepcopy(parent['opt']))
        if not branch:sched.load_state_dict(copy.deepcopy(parent['sched']))
        else:sched._apply()  # fresh decay, moments and batch position retained
        for key in ('epoch','cursor','global_step','draw_chain','epoch_draws'):
            state[key]=copy.deepcopy(parent[key])
        if not branch:
            state['best']=parent['best'];state['evaluations']=copy.deepcopy(parent['evaluations'])
            if parent.get('best_artifact'):state['best_artifact']=copy.deepcopy(parent['best_artifact'])
        restore_rng(parent['rng'])
    target=branch_info['parent_step']+cfg.finish_steps if branch_info else total
    out.mkdir(parents=True,exist_ok=True)
    if resume and (out/'updates.jsonl').exists():
        # A crash may leave uncommitted log records after the durable model.
        position=parent.get('log_bytes',0)
        if (out/'updates.jsonl').stat().st_size<position:raise ValueError('resume update log is truncated')
        with (out/'updates.jsonl').open('r+b') as stream:stream.truncate(position)
    health=CtcHealth()
    if parent and 'health' in parent:health.__dict__.update(copy.deepcopy(parent['health']))
    stop_requested=[False]
    previous=signal.signal(signal.SIGTERM,lambda *_:stop_requested.__setitem__(0,True))
    def checkpoint(path):
        return save(path,dict(state,model=model.state_dict(),opt=opt.state_dict(),sched=sched.state_dict(),rng=rng_state(),
            health={**health.__dict__,'rare_ids':sorted(health.rare_ids)},log_bytes=(out/'updates.jsonl').stat().st_size if (out/'updates.jsonl').exists() else 0))
    def reconcile(committed):
        # Only the durable checkpoint declares publications. Repair even on final resume.
        pending=committed.get('pending_epoch')
        if pending is not None and cfg.archive_epochs:
            path=out/('epoch-%04d.pt'%pending)
            if path.exists():
                if read_checkpoint(path)['state_sha256']!=committed['state_sha256']:
                    raise ValueError('immutable epoch checkpoint mismatch')
            else:save(path,committed)
        for key,result in committed['evaluations'].items():
            atomic_json(out/('dev-%09d.json'%int(key)),result)
        for path in out.glob('dev-*.json'):
            if str(int(path.stem[4:])) not in committed['evaluations']:path.unlink()
        best=committed.get('best_artifact')
        if best:
            source=out/best['file']
            if sha(source)!=best['sha256']:raise ValueError('committed best artifact mismatch')
            candidate=out/'best.pt.tmp';shutil.copyfile(source,candidate);candidate.replace(out/'best.pt')
        else:(out/'best.pt').unlink(missing_ok=True)
    def publish():
        committed=checkpoint(out/'last.pt')
        if publication_hook:publication_hook('last',committed)
        reconcile(committed)
        if publication_hook:publication_hook('artifacts',committed)
        state.pop('pending_epoch',None)
        return committed
    def dev_check():
        key=str(state['global_step'])
        if key in state['evaluations']:return
        result=evaluator(model,store,DEV if cfg.pooled_dev else ('seal04_dev',),codec,cfg)
        state['evaluations'][key]=result
        if state['best'] is None or result['cer']<state['best']['cer']:
            state['best']=dict(step=state['global_step'],cer=result['cer'])
            # Double buffer: preserve the currently committed best through any crash.
            slot=1-int(state.get('best_artifact',{}).get('slot',1))
            path=out/('best-slot-%d.pt'%slot)
            checkpoint(path)
            state['best_artifact']=dict(file=path.name,sha256=sha(path),slot=slot)
            if publication_hook:publication_hook('best_candidate',state)
        publish()
        atomic_json(out/('dev-%09d.json'%state['global_step']),result)
    pending_rng=parent['rng'] if parent and state['cursor'] else None
    state['loss_guard']=copy.deepcopy(parent.get('loss_guard',{})) if parent else {}
    def loss_guard(value,step):
        guard=state['loss_guard']
        baseline=guard.get('baseline',value)
        count=guard.get('consecutive',0)+1 if value>max(cfg.explosion_loss_floor,baseline*cfg.explosion_factor) else 0
        guard.update(baseline=.99*baseline+.01*value if count==0 else baseline,consecutive=count)
        if cfg.explosion_patience and count>=cfg.explosion_patience:
            raise MixError('sustained finite loss explosion at update '+str(step))
    criterion=torch.nn.CTCLoss(blank=0,zero_infinity=True)
    if resume:
        reconcile(parent)
        state.pop('pending_epoch',None)
        if parent.get('best_artifact'):state['best_artifact']=copy.deepcopy(parent['best_artifact'])
    else:checkpoint(out/'last.pt')
    try:
        while state['global_step']<target or state['cursor']==math.ceil(cfg.epoch_rows/cfg.bs):
            epoch=state['epoch'];rows,fresh_store,entry=rows_for_epoch(store,cfg,epoch,fresh)
            draw=draw_digest(rows)
            if str(epoch) in state['epoch_draws'] and (state['epoch_draws'][str(epoch)]['sha256']!=draw or state['epoch_draws'][str(epoch)].get('fresh')!=entry):
                raise ValueError('resume data draw mismatch')
            state['epoch_draws'][str(epoch)]=dict(sha256=draw,rows=len(rows),fresh=entry)
            ds=DrawDataset(rows,store,epoch=epoch,seed=cfg.seed,real_augment=cfg.real_augment,
                           bounds=Strengths(**cfg.augmentation),bounded=cfg.bounded_loader,synthetic_store=fresh_store,
                           bucket_strength=cfg.common_bucket_strength or cfg.real_augment,
                           source_profiles=cfg.augmentation_mix,calibrated_ranges=cfg.augmentation_ranges or None)
            batches,sampler=loader(ds,cfg.bs,seed=cfg.data_seed,epoch=epoch,workers=cfg.workers,bounded=cfg.bounded_loader)
            plan=list(sampler);cursor=state['cursor']
            if not 0<=cursor<=len(plan):raise ValueError('checkpoint cursor outside epoch')
            # DataLoader iterator consumes a base seed. On mid-epoch recovery,
            # build a suffix iterator then restore checkpoint RNG before forward.
            iterator=torch.utils.data.DataLoader(ds,batch_sampler=BatchSuffix(plan,cursor),collate_fn=collate_strips,
                num_workers=cfg.workers,**(dict(prefetch_factor=1 if cfg.bounded_loader else 4,persistent_workers=False,timeout=30) if cfg.workers else {}))
            it=iter(iterator)
            if pending_rng:restore_rng(pending_rng);pending_rng=None
            # Complete any eval pending at a just-committed optimizer boundary.
            if state['global_step'] and cfg.eval_every_steps and state['global_step']%cfg.eval_every_steps==0:dev_check()
            model.train()
            for event in batch_updates(model,it,opt,sched,criterion,health,torch.device(cfg.device),
                    torch.device('cpu'),amp_dtype_for(torch.device(cfg.device)),
                    start_step=state['global_step'],cursor=cursor,clip=cfg.clip,strict=True,
                    loss_guard=loss_guard):
                index=event['number']
                state['global_step']=event['step'];state['cursor']=index+1
                ids=[(rows[i]['line_id'],rows[i]['_component'],rows[i]['_pool_index']) for i in plan[index]]
                state['draw_chain']=hashlib.sha256(bytes.fromhex(state['draw_chain'])+json.dumps(ids,separators=(',',':')).encode()).hexdigest()
                # Streaming log; never retain batch losses for multi-day runs.
                record=dict(step=state['global_step'],epoch=epoch,loss=event['loss'],grad_norm=event['grad_norm'],lr=event['lr'],next_lr=event['next_lr'])
                with (out/'updates.jsonl').open('a') as stream:stream.write(json.dumps(record)+'\n')
                stopping=stop_requested[0] or (stop_after is not None and state['global_step']>=stop_after)
                if state['global_step']%cfg.durable_every==0 or stopping:checkpoint(out/'last.pt')
                if stopping:return 75
                if cfg.eval_every_steps and state['global_step']%cfg.eval_every_steps==0:dev_check()
                if state['global_step']>=target:break
            health.check_abort()
            del it,iterator,batches,ds
            if fresh_store:fresh_store.close()
            if state['cursor']==len(plan):
                if not cfg.eval_every_steps:dev_check()
                state['epoch']+=1;state['cursor']=0
                state['pending_epoch']=epoch
                publish()
            del rows,plan
        dev_check()
        # Test panels are only accessible at finishing endpoints, never trunk selection.
        if branch_info:
            results={name:evaluator(model,store,(name,),codec,cfg) for name in TEST}
            atomic_json(out/'test-report-only.json',results)
        final=publish()
        if branch_info and model_factory is None:
            from . import ckpt_io
            meta=ckpt_io.build_meta(arch='compact',head='nfd',codec_version=codec.version,
                n_classes=codec.n_classes,codec_path=str(codec_path),seed=cfg.seed,
                epoch=state['epoch']-1,width_mult=cfg.width_mult)
            ckpt_io.save_safetensors(model.state_dict(),meta,str(out/'finished.safetensors'))
        atomic_json(out/'data_provenance.json',dict(binding=binding,epoch_draws=state['epoch_draws'],
            branch=branch_info,global_step=state['global_step'],state_sha256=final['state_sha256']))
        return 0
    except (RuntimeError, ValueError) as exc:
        atomic_json(out/'numerical-or-runtime-stop.json',dict(step=state['global_step']+1,
            epoch=state['epoch'],cursor=state['cursor'],reason=str(exc),
            durable_checkpoint_sha256=sha(out/'last.pt') if (out/'last.pt').exists() else None))
        raise
    finally:
        if 'fresh_store' in locals() and fresh_store:fresh_store.close()
        store.close();signal.signal(signal.SIGTERM,previous)


def main(argv=None) -> int:
    try:
        # Explicit E3 subprocess opt-in, before parser/model construction. No parity rerun.
        if os.environ.get('E3_R01_INIT'):
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            # Keep the standalone script's flat imports: importing train.train here
            # would resolve this same file as a module instead of the namespace.
            _runtime()
            from greekocr._vendor.bench.e2_models import build_donor
            from greekocr.train import model as model_registry
            path = Path(os.environ['E3_R01_INIT'])
            donor = torch.load(path, map_location='cpu', weights_only=True)
            if (donor.get('state_hash_version') != 2
                    or donor.get('state_sha256') != checkpoint_state_sha256(donor)
                    or donor.get('arch') != 'e2_r01' or donor.get('head') != 'nfd'
                    or donor.get('n_classes') != 248
                    or donor.get('donor_provenance_sha256') != sha256_file(path.parent/'donor_provenance.json')):
                raise MixError('R01 donor digest/identity/provenance mismatch')
            config = donor['config']
            model_registry.ARCHS['e2_r01'] = lambda classes: build_donor('R01', config, classes)
            del donor
            global ARCH_CHOICES
            if 'e2_r01' not in ARCH_CHOICES:
                ARCH_CHOICES += ('e2_r01',)
        args = parse_args(argv)
        if args.selftest:
            return run_selftest()
        return train(args)
    except (MixError, ValueError, OSError) as e:
        print(f"data provenance refused: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
