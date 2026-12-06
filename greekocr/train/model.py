"""Compact SVTRv2-style CTC line recognizer (PyTorch only) + the arch registry (incl. T18 specs).

Contracts (frozen): docs/data_contracts.md §2 (strip: H=48, T = ceil(W/output_stride)),
docs/architecture/04_recognizer.md (design rationale), briefs/T18_architecture_plan_v5.md.

Architectures — same interface, selected via build_model(..., arch=..., arch_spec=...):
  compact      : this file's SVTRv2CTC (arm M, ours from-memory) — the default (byte-identical).
  t18_v        : 2D-PE + Late-RCTC-H3 (Q-43a)
  t18_b1       : 1D-RoPE(t) (no RowEmb) + Late-RCTC-H3 (Q-43b)
  t18_b2       : 1D-RoPE(t) + Late-RCTC-H6 (Q-44)
  t18_b3       : 1D-RoPE(t) + Early-RCTC-H6 (Q-45)
  t18_a3       : DWConv 3x3 (Q-46)
  t18_c2       : Stage-1 Diacritic Lane (Q-47)
  t18_c1       : 2T Temporal-SR CTC head, output_stride=2 (Q-48)
  t18_c3       : compact serve graph + train-only Base-Letter InterCTC wrapper (Q-49)
  t18_r2_d0    : zero-winner fallback deep compact [3,6,7] (half_rf=119 < 128)
  t18_custom   : arbitrary composed arch_spec (for Round 1.5 / Round 2 Arch*)
  svtrv2       : vendored OpenOCR SVTRv2 encoder + RCTC decoder, base dims
  svtrv2_small : same, dims scaled to match compact's capacity
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import math
from typing import Any, Dict, Iterable, Optional, Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.checkpoint import checkpoint as _torch_checkpoint

from greekocr.train.cer import load_codec

STRIP_HEIGHT = 48  # data_contracts §2
STRIDE = 4  # Default T = ceil(W / STRIDE) — the frozen stride contract (C1 uses output_stride=2)
DET_PAD_MARGIN = 128  # WP-A F1: right own-background halo (px) >= max conv half-RF (119px).

T18_SPEC_DEFAULTS: Dict[str, Any] = {
    "depths": [3, 6, 3],
    "local_kernel": 7,
    "pos_embed": "2d",          # "2d" | "rope1d"
    "pool": "mean",             # "mean" | "rctc"
    "pool_stage": "late",       # "late" | "early"
    "down2_stride_h": 2,        # 2 (H=3) | 1 (H=6)
    "diacritic_lane": False,    # C2: Stage-1 DWConv(12,1) + zero-init Linear(c1->c3)
    "output_stride": 4,         # 4 (T) | 2 (2T temporal-SR CTC head, C1)
    "inter_ctc_base": False,    # C3: train-only base-letter InterCTC at down2
    "inter_ctc_weight": 0.3,
    "sdpa_chunk_size": 32,
    "sdpa_ckpt_min_tokens": 1024,
}

T18_NAMED_SPECS: Dict[str, Dict[str, Any]] = {
    "t18_v": {"pool": "rctc", "pool_stage": "late", "pos_embed": "2d", "down2_stride_h": 2},
    "t18_b1": {"pool": "rctc", "pool_stage": "late", "pos_embed": "rope1d", "down2_stride_h": 2},
    "t18_b2": {"pool": "rctc", "pool_stage": "late", "pos_embed": "rope1d", "down2_stride_h": 1},
    "t18_b3": {"pool": "rctc", "pool_stage": "early", "pos_embed": "rope1d", "down2_stride_h": 1},
    "t18_a3": {"local_kernel": 3},
    "t18_c2": {"diacritic_lane": True},
    "t18_c1": {"output_stride": 2},
    "t18_c3": {"inter_ctc_base": True, "inter_ctc_weight": 0.3},
    "t18_r2_d0": {"depths": [3, 6, 7]},
}


def ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def normalize_arch_spec(arch: str = "compact", arch_spec: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolve named T18 arch + optional override dict into a canonical, validated spec."""
    spec = copy.deepcopy(T18_SPEC_DEFAULTS)
    if arch in T18_NAMED_SPECS:
        spec.update(copy.deepcopy(T18_NAMED_SPECS[arch]))
    if arch_spec:
        unknown = set(arch_spec) - set(T18_SPEC_DEFAULTS)
        if unknown:
            raise ValueError(f"unknown arch_spec keys: {sorted(unknown)}")
        spec.update(copy.deepcopy(arch_spec))
    depths = list(spec["depths"])
    if len(depths) != 3 or any(not isinstance(d, int) or d < 1 for d in depths):
        raise ValueError(f"arch_spec.depths must be 3 positive ints, got {depths!r}")
    spec["depths"] = depths
    if spec["local_kernel"] not in (3, 7):
        raise ValueError(f"arch_spec.local_kernel must be 3 or 7, got {spec['local_kernel']!r}")
    if spec["pos_embed"] not in ("2d", "rope1d"):
        raise ValueError(f"arch_spec.pos_embed must be '2d' or 'rope1d', got {spec['pos_embed']!r}")
    if spec["pool"] not in ("mean", "rctc"):
        raise ValueError(f"arch_spec.pool must be 'mean' or 'rctc', got {spec['pool']!r}")
    if spec["pool_stage"] not in ("late", "early"):
        raise ValueError(f"arch_spec.pool_stage must be 'late' or 'early', got {spec['pool_stage']!r}")
    if spec["pool_stage"] == "early" and spec["pool"] != "rctc":
        raise ValueError("early pool_stage requires pool='rctc'")
    if spec["down2_stride_h"] not in (1, 2):
        raise ValueError(f"arch_spec.down2_stride_h must be 1 or 2, got {spec['down2_stride_h']!r}")
    if spec["output_stride"] not in (2, 4):
        raise ValueError(f"arch_spec.output_stride must be 2 or 4, got {spec['output_stride']!r}")
    spec["diacritic_lane"] = bool(spec["diacritic_lane"])
    spec["inter_ctc_base"] = bool(spec["inter_ctc_base"])
    spec["inter_ctc_weight"] = float(spec["inter_ctc_weight"])
    spec["sdpa_chunk_size"] = int(spec["sdpa_chunk_size"])
    spec["sdpa_ckpt_min_tokens"] = int(spec["sdpa_ckpt_min_tokens"])
    if spec["sdpa_chunk_size"] < 1 or spec["sdpa_ckpt_min_tokens"] < 1:
        raise ValueError("sdpa_chunk_size and sdpa_ckpt_min_tokens must be >= 1")
    return spec


def conv_half_rf(depths: Tuple[int, int, int] | list[int], local_kernel: int) -> int:
    """Exact horizontal conv receptive-field radius (px) for stem + stage1 + down1 + stage2 + down2."""
    d1, d2 = int(depths[0]), int(depths[1])
    k = int(local_kernel)
    # stem: 2 x Conv3x3 stride 2 -> rf=7, jump=4
    rf, jump = 7, 4
    rf += d1 * (k - 1) * jump
    rf += 2 * jump  # down1 Conv3x3 stride (2,1)
    rf += d2 * (k - 1) * jump
    rf += 2 * jump  # down2 Conv3x3 stride (2,1)
    return (rf - 1) // 2


def assert_wp_a_rf(spec: Dict[str, Any]) -> int:
    """Hard WP-A invariant: local horizontal conv half-RF must stay strictly below DET_PAD_MARGIN."""
    hrf = conv_half_rf(spec["depths"], spec["local_kernel"])
    if hrf >= DET_PAD_MARGIN:
        raise ValueError(
            f"WP-A RF violation: half_rf={hrf}px >= DET_PAD_MARGIN={DET_PAD_MARGIN}px "
            f"(depths={spec['depths']}, local_kernel={spec['local_kernel']})"
        )
    return hrf


def is_compact_default_spec(spec: Dict[str, Any]) -> bool:
    """True iff spec is mathematically identical to legacy compact SVTRv2CTC."""
    return (
        list(spec["depths"]) == [3, 6, 3]
        and spec["local_kernel"] == 7
        and spec["pos_embed"] == "2d"
        and spec["pool"] == "mean"
        and spec["pool_stage"] == "late"
        and spec["down2_stride_h"] == 2
        and not spec["diacritic_lane"]
        and spec["output_stride"] == 4
        and not spec["inter_ctc_base"]
    )


def cfg_arch_and_spec(cfg: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Extract (arch, arch_spec) from a trainer config dict cleanly (defaulting to compact)."""
    arch = cfg.get("arch", "compact")
    spec = cfg.get("arch_spec")
    return arch, spec


def resolve_r2_arch_spec(winners: Iterable[str], target: str = "R2-W") -> Dict[str, Any]:
    """M4: Canonical versioned resolver for v5 §2.3 R2-W / R2-D / R2-D0 compositions & depths."""
    w = set(winners)
    valid = {"V", "B1", "B2", "B3", "A3", "C1", "C2", "C3"}
    unknown = w - valid
    if unknown:
        raise ValueError(f"unknown Round-1 winner arms: {sorted(unknown)}")
    vertical = w & {"V", "B1", "B2", "B3"}
    if len(vertical) > 1:
        raise ValueError(f"at most one vertical winner allowed, got {sorted(vertical)}")
    spec = copy.deepcopy(T18_SPEC_DEFAULTS)
    if "V" in w:
        spec.update(pool="rctc", pool_stage="late", pos_embed="2d", down2_stride_h=2)
    elif "B1" in w:
        spec.update(pool="rctc", pool_stage="late", pos_embed="rope1d", down2_stride_h=2)
    elif "B2" in w:
        spec.update(pool="rctc", pool_stage="late", pos_embed="rope1d", down2_stride_h=1)
    elif "B3" in w:
        spec.update(pool="rctc", pool_stage="early", pos_embed="rope1d", down2_stride_h=1)
    if "A3" in w:
        spec["local_kernel"] = 3
    if "C1" in w:
        spec["output_stride"] = 2
    if "C2" in w:
        spec["diacritic_lane"] = True
    if "C3" in w:
        spec["inter_ctc_base"] = True
    if target == "R2-W":
        spec["depths"] = [3, 6, 3]
    elif target == "R2-D0":
        if w:
            raise ValueError(f"R2-D0 fallback target requires empty winners, got {sorted(w)}")
        spec["depths"] = [3, 6, 7]
    elif target == "R2-D":
        if "A3" in w:
            spec["depths"] = [5, 10, 6] if vertical else [6, 9, 6]
        else:
            spec["depths"] = [3, 6, 7]
    else:
        raise ValueError(f"unknown R2 target: {target!r}")
    spec = normalize_arch_spec("t18_custom", spec)
    assert_wp_a_rf(spec)
    return spec


def cfg_output_stride(cfg: Optional[Dict[str, Any]]) -> int:
    """Return output_stride (4 or 2) for a config or binding dict, rejecting spec contradictions."""
    if not cfg:
        return STRIDE
    arch, spec = cfg_arch_and_spec(cfg)
    derived = (
        int(normalize_arch_spec(arch, spec)["output_stride"])
        if (arch in T18_NAMED_SPECS or arch == "t18_custom" or spec)
        else STRIDE
    )
    if "output_stride" in cfg and cfg["output_stride"] is not None:
        explicit = int(cfg["output_stride"])
        if explicit != derived:
            raise ValueError(f"config output_stride={explicit} contradicts arch/arch_spec stride={derived}")
        return explicit
    return derived


def model_output_stride(model: nn.Module) -> int:
    if hasattr(model, "serve") and hasattr(model.serve, "output_stride"):
        return int(model.serve.output_stride)
    return int(getattr(model, "output_stride", STRIDE))


class ConvBNAct(nn.Module):
    """3x3 Conv + BatchNorm + GELU (stem and downsample unit)."""

    def __init__(self, c_in: int, c_out: int, stride) -> None:
        super().__init__()
        self.conv = nn.Conv2d(c_in, c_out, kernel_size=3, stride=stride, padding=1)
        self.bn = nn.BatchNorm2d(c_out)
        self.act = nn.GELU()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.act(self.bn(self.conv(x)))


def drop_path(x, rate, training):
    """Per-sample stochastic residual branch; rate zero consumes no RNG."""
    if rate == 0 or not training:
        return x
    keep = 1 - rate
    mask = x.new_empty((x.shape[0],) + (1,) * (x.ndim - 1)).bernoulli_(keep)
    return x * mask / keep


def configure_drop_path(model, rate=0.):
    if not math.isfinite(rate) or not 0 <= rate < 1:
        raise ValueError('drop-path must be in [0,1)')
    blocks = [m for m in model.modules() if isinstance(m, (LocalBlock, GlobalBlock, RoPEGlobalBlock))]
    if rate and not blocks:
        raise ValueError('drop-path supports compact/T18 residual blocks only')
    for i, block in enumerate(blocks):
        block.drop_path_rate = rate * ((i + 1) / len(blocks))
    return model


class LocalBlock(nn.Module):
    """ConvNeXt-style block: DWConv(k x k) + LN (channels-last) + MLP(4x, GELU) + residual."""

    def __init__(self, c: int, kernel_size: int = 7) -> None:
        super().__init__()
        self.dwconv = nn.Conv2d(c, c, kernel_size=kernel_size, padding=kernel_size // 2, groups=c)
        self.norm = nn.LayerNorm(c)
        self.fc1 = nn.Linear(c, 4 * c)
        self.fc2 = nn.Linear(4 * c, c)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        residual = x
        x = self.dwconv(x)
        x = x.permute(0, 2, 3, 1)  # -> channels-last [B,H,W,C]
        x = self.norm(x)
        x = self.fc2(F.gelu(self.fc1(x)))
        x = x.permute(0, 3, 1, 2)  # -> [B,C,H,W]
        return residual + drop_path(x, getattr(self, "drop_path_rate", 0.), self.training)


class RCTCVerticalPool(nn.Module):
    """Content-weighted vertical attention pool across H rows (Q-43a..Q-45).

    Uses 1-D query q [C] (no-decay under no_decay_param_groups), parameterless pre-LN
    F.layer_norm(x, (C,)) (elementwise_affine=False -> 0 extra params), fc_kv Linear(C, 2C),
    and 1/sqrt(C) scaling. Total params = C + 2*C^2 + 2*C = 296,064 at C=384.
    """

    def __init__(self, c: int) -> None:
        super().__init__()
        self.c = c
        self.q = nn.Parameter(torch.empty(c))
        nn.init.normal_(self.q, std=0.02)
        self.fc_kv = nn.Linear(c, 2 * c, bias=True)

    def forward(self, x_bhtc: torch.Tensor) -> torch.Tensor:
        # x_bhtc: [B, H, T, C] -> [B, T, C]
        b, h, t, c = x_bhtc.shape
        y = F.layer_norm(x_bhtc, (c,))
        kv = self.fc_kv(y).reshape(b, h, t, 2, c)
        k, v = kv[..., 0, :], kv[..., 1, :]
        scores = (k * self.q).sum(dim=-1) * (c ** -0.5)  # [B, H, T]
        weights = F.softmax(scores, dim=1)               # [B, H, T]
        return (weights.unsqueeze(-1) * v).sum(dim=1)    # [B, T, C]


class DiacriticLane(nn.Module):
    """Stage-1 4px high-res vertical feature residual path (Q-47, arm C2).

    DWConv2d(c1, c1, (12, 1), groups=c1) [Kaiming init] -> Linear(c1 -> c3) [zero-init ONLY on Linear]
    returned in 4D NCHW [B, c3, 1, T] to broadcast cleanly across H in {1, 3, 6} before flatten(2).
    """

    def __init__(self, c1: int, c3: int) -> None:
        super().__init__()
        self.dwconv = nn.Conv2d(c1, c1, kernel_size=(12, 1), groups=c1, bias=True)
        self.proj = nn.Linear(c1, c3, bias=True)
        nn.init.zeros_(self.proj.weight)
        nn.init.zeros_(self.proj.bias)

    def forward(self, stage1_feat: torch.Tensor) -> torch.Tensor:
        # stage1_feat: [B, c1, 12, T] -> [B, c3, 1, T]
        u = self.dwconv(stage1_feat)                       # [B, c1, 1, T]
        u = self.proj(u.squeeze(2).transpose(1, 2))        # [B, T, c3]
        return u.transpose(1, 2).unsqueeze(2)              # [B, c3, 1, T]


def _rope_1d_cos_sin(t: int, head_dim: int, device, dtype, base: float = 10000.0):
    """Horizontal 1D-RoPE tables [1, 1, t, head_dim//2] for pure horizontal column phase."""
    half = head_dim // 2
    inv_freq = 1.0 / (base ** (torch.arange(0, half, device=device, dtype=torch.float32) / half))
    pos = torch.arange(t, device=device, dtype=torch.float32)
    freqs = torch.outer(pos, inv_freq)  # [t, half]
    return freqs.cos().to(dtype=dtype)[None, None, :, :], freqs.sin().to(dtype=dtype)[None, None, :, :]


def _apply_rope_1d(x: torch.Tensor, h: int, t: int, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    """Apply shared column phase 1D-RoPE(t) to [B, heads, h*t, head_dim] (zero vertical row tags)."""
    b, heads, n, d = x.shape
    x_ht = x.reshape(b, heads, h, t, d)
    half = d // 2
    x1, x2 = x_ht[..., :half], x_ht[..., half:]
    # cos/sin: [1, 1, t, half] -> broadcast over [B, heads, h, t, half]
    c = cos.unsqueeze(2)
    s = sin.unsqueeze(2)
    out = torch.cat((x1 * c - x2 * s, x1 * s + x2 * c), dim=-1)
    return out.reshape(b, heads, n, d)


def _sdpa_slice(q: torch.Tensor, k: torch.Tensor, v: torch.Tensor, allow_mask: Optional[torch.Tensor]) -> torch.Tensor:
    return F.scaled_dot_product_attention(q, k, v, attn_mask=allow_mask)


class RoPEGlobalBlock(nn.Module):
    """Pre-LN transformer block with pure horizontal 1D-RoPE(t) and per-slice checkpointed SDPA.

    Per-slice checkpointing (H1): when training with N >= sdpa_ckpt_min_tokens (default 1024,
    covering both H=3 deep [3,6,7]/[6,9,6] at W=2560 and H=6 B2), EACH B_chunk=32 slice is
    wrapped in its OWN torch.utils.checkpoint boundary so backward recomputes and frees one
    slice at a time rather than holding all 8 fp32 score tensors simultaneously (~124 GiB).
    """

    def __init__(
        self,
        c: int,
        n_heads: int = 8,
        mlp_ratio: int = 4,
        use_rope: bool = True,
        sdpa_chunk_size: int = 32,
        sdpa_ckpt_min_tokens: int = 1024,
    ) -> None:
        super().__init__()
        assert c % n_heads == 0 and (c // n_heads) % 2 == 0
        self.c = c
        self.n_heads = n_heads
        self.head_dim = c // n_heads
        self.use_rope = use_rope
        self.sdpa_chunk_size = int(sdpa_chunk_size)
        self.sdpa_ckpt_min_tokens = int(sdpa_ckpt_min_tokens)
        self.norm1 = nn.LayerNorm(c)
        self.qkv = nn.Linear(c, 3 * c, bias=True)
        self.proj = nn.Linear(c, c, bias=True)
        # H1: Match nn.MultiheadAttention exact init (Xavier uniform QKV weight, default Linear proj weight,
        # zero QKV & proj biases) so V (MHA) -> B1 (RoPEGlobalBlock) isolates 1D-RoPE without init confounds!
        nn.init.xavier_uniform_(self.qkv.weight)
        nn.init.zeros_(self.qkv.bias)
        nn.init.zeros_(self.proj.bias)
        self.norm2 = nn.LayerNorm(c)
        self.fc1 = nn.Linear(c, mlp_ratio * c)
        self.fc2 = nn.Linear(mlp_ratio * c, c)

    @staticmethod
    def _safe_sdpa_mask(allow_mask: torch.Tensor) -> torch.Tensor:
        # M3: Safe self-sentinel ONLY for queries that have zero allowed keys (dead pad queries).
        dead_q = ~allow_mask.any(dim=-1, keepdim=True)
        if dead_q.any():
            n = allow_mask.shape[-1]
            diag = torch.eye(n, dtype=torch.bool, device=allow_mask.device)[None, None, :, :]
            allow_mask = allow_mask | (dead_q & diag)
        return allow_mask

    def _mlp(self, x: torch.Tensor) -> torch.Tensor:
        return self.fc2(F.gelu(self.fc1(self.norm2(x))))

    def forward(
        self,
        x: torch.Tensor,
        key_padding_mask: Optional[torch.Tensor] = None,
        attn_mask: Optional[torch.Tensor] = None,
        *,
        h: int = 3,
        t: int = 1,
        rope_cos: Optional[torch.Tensor] = None,
        rope_sin: Optional[torch.Tensor] = None,
    ) -> torch.Tensor:
        b, n, c = x.shape
        y = self.norm1(x)
        qkv = self.qkv(y).reshape(b, n, 3, self.n_heads, self.head_dim).permute(2, 0, 3, 1, 4)
        q, k, v = qkv[0], qkv[1], qkv[2]  # each [B, heads, N, head_dim]
        if self.use_rope:
            if rope_cos is None or rope_sin is None:
                rope_cos, rope_sin = _rope_1d_cos_sin(t, self.head_dim, x.device, q.dtype)
            q = _apply_rope_1d(q, h, t, rope_cos, rope_sin)
            k = _apply_rope_1d(k, h, t, rope_cos, rope_sin)

        # Build explicit SDPA bool mask with PyTorch convention: True == ALLOW.
        # key_padding_mask is [B, N] bool where True == right-pad (DISALLOW).
        allow_mask: Optional[torch.Tensor] = None
        if key_padding_mask is not None:
            # Since valid_T >= 1, every row has >= h >= 1 allowed keys in global attention.
            allow_key = (~key_padding_mask)[:, None, None, :]  # [B, 1, 1, N]
            allow_mask = allow_key
        if attn_mask is not None:
            # attn_mask follows MHA convention True == DISALLOW -> invert to True == ALLOW.
            allow_win = (~attn_mask)[None, None, :, :]  # [1, 1, N, N]
            allow_mask = allow_win if allow_mask is None else (allow_mask & allow_win)
            allow_mask = self._safe_sdpa_mask(allow_mask)

        step = min(self.sdpa_chunk_size, 16) if n >= 3000 else self.sdpa_chunk_size
        use_slice_ckpt = self.training and torch.is_grad_enabled() and n >= self.sdpa_ckpt_min_tokens
        use_eval_slice = (not use_slice_ckpt) and n >= self.sdpa_ckpt_min_tokens and b > step
        if use_slice_ckpt:
            chunks = []
            for s in range(0, b, step):
                e = min(b, s + step)
                m_s = None if allow_mask is None else (allow_mask[s:e] if allow_mask.shape[0] > 1 else allow_mask)
                chunks.append(_torch_checkpoint(_sdpa_slice, q[s:e], k[s:e], v[s:e], m_s, use_reentrant=False))
            attn_out = torch.cat(chunks, dim=0)
        elif use_eval_slice:
            # B3: Bounded eval memory on wide H6 batches (no checkpointing needed in no_grad eval).
            chunks = []
            for s in range(0, b, step):
                e = min(b, s + step)
                m_s = None if allow_mask is None else (allow_mask[s:e] if allow_mask.shape[0] > 1 else allow_mask)
                chunks.append(_sdpa_slice(q[s:e], k[s:e], v[s:e], m_s))
            attn_out = torch.cat(chunks, dim=0)
        else:
            attn_out = _sdpa_slice(q, k, v, allow_mask)

        out = self.proj(attn_out.transpose(1, 2).reshape(b, n, c))
        x = x + drop_path(out, getattr(self, "drop_path_rate", 0.), self.training)
        if use_slice_ckpt:
            mlp_out = _torch_checkpoint(self._mlp, x, use_reentrant=False)
        else:
            mlp_out = self._mlp(x)
        x = x + drop_path(mlp_out, getattr(self, "drop_path_rate", 0.), self.training)
        return x


class GlobalBlock(nn.Module):
    """Pre-LN transformer block: MHSA (8 heads) + MLP (ratio 4) over [B, N, C] tokens."""

    def __init__(self, c: int, n_heads: int = 8, mlp_ratio: int = 4) -> None:
        super().__init__()
        self.norm1 = nn.LayerNorm(c)
        self.attn = nn.MultiheadAttention(c, n_heads, batch_first=True)
        self.norm2 = nn.LayerNorm(c)
        self.fc1 = nn.Linear(c, mlp_ratio * c)
        self.fc2 = nn.Linear(mlp_ratio * c, c)

    def forward(self, x: torch.Tensor, key_padding_mask=None, attn_mask=None) -> torch.Tensor:
        y = self.norm1(x)
        out = self.attn(y, y, y, key_padding_mask=key_padding_mask, attn_mask=attn_mask,
                        need_weights=False)[0]
        if attn_mask is not None:
            out = torch.nan_to_num(out, nan=0.0)
        x = x + drop_path(out, getattr(self, "drop_path_rate", 0.), self.training)
        x = x + drop_path(self.fc2(F.gelu(self.fc1(self.norm2(x)))),
                          getattr(self, "drop_path_rate", 0.), self.training)
        return x


def sincos_pos_embed_2d(h: int, w: int, dim: int) -> torch.Tensor:
    """Sinusoidal 2D positional encoding, [h*w, dim] (row-major: index = y*w + x)."""
    assert dim % 4 == 0, "PE dim must be divisible by 4"
    d_axis = dim // 2

    def axis(n: int) -> torch.Tensor:
        pos = torch.arange(n, dtype=torch.float32)
        k = torch.arange(d_axis // 2, dtype=torch.float32)
        omega = torch.exp(-math.log(10000.0) * k / (d_axis // 2))
        ang = pos[:, None] * omega[None, :]  # [n, d_axis/2]
        return torch.cat([torch.sin(ang), torch.cos(ang)], dim=1)  # [n, d_axis]

    emb_h = axis(h)  # [h, d_axis]
    emb_w = axis(w)  # [w, d_axis]
    pe = torch.zeros(h, w, dim, dtype=torch.float32)
    pe[..., :d_axis] = emb_h[:, None, :]
    pe[..., d_axis:] = emb_w[None, :, :]
    return pe.reshape(h * w, dim)


ENC_DIM = 256  # compact encoder feature width (the P1 head arms in heads.py build on this)


class SVTRv2CTC(nn.Module):
    def __init__(
        self,
        n_classes: int,
        with_head: bool = True,
        attn_window: Optional[int] = None,
        height_collapse: bool = False,
        width_mult: float = 1.0,
        arch_spec: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__()
        if n_classes < 2:
            raise ValueError(f"n_classes must be >= 2 (blank + atoms), got {n_classes}")
        if attn_window is not None and attn_window < 1:
            raise ValueError(f"attn_window must be >= 1 or None, got {attn_window}")
        if width_mult not in (1.0, 1.5, 2.0, 3.0):
            raise ValueError("width_mult must be 1.0, 1.5, 2.0 or 3.0")

        spec = normalize_arch_spec("compact", arch_spec)
        self.half_rf = assert_wp_a_rf(spec)
        self.arch_spec = spec
        self.width_mult = float(width_mult)
        c0, c1, c2, c3 = (int(c * width_mult) for c in (48, 64, 128, 256))
        self.enc_dim = c3
        self.n_classes = n_classes
        self.output_stride = int(spec["output_stride"])
        self.attn_window = attn_window
        self._winmask_cache: dict = {}

        d1, d2, d3 = spec["depths"]
        k_local = spec["local_kernel"]
        down2_sh = spec["down2_stride_h"]
        self._expected_down2_h = 6 if down2_sh == 1 else 3

        self.stem = nn.Sequential(ConvBNAct(1, c0, stride=2), ConvBNAct(c0, c1, stride=2))
        self.stage1 = nn.Sequential(*[LocalBlock(c1, kernel_size=k_local) for _ in range(d1)])
        self.down1 = ConvBNAct(c1, c2, stride=(2, 1))
        self.stage2 = nn.Sequential(*[LocalBlock(c2, kernel_size=k_local) for _ in range(d2)])
        self.down2 = ConvBNAct(c2, c3, stride=(down2_sh, 1))
        self.hcollapse = nn.Conv2d(c3, c3, kernel_size=(3, 1)) if height_collapse else None

        # Optional T18 modules constructed AFTER shared compact trunk+head so C2/RCTC/C1 never shift
        # the RNG initialization stream of shared stem/stage1/stage2/stage3/norm/head weights (H1)!
        self._use_rope = spec["pos_embed"] == "rope1d"
        self._pool_stage = spec["pool_stage"]
        use_sdpa_blocks = self._use_rope or down2_sh == 1 or d3 > 3
        self._use_sdpa_blocks = use_sdpa_blocks
        if use_sdpa_blocks:
            self.stage3 = nn.ModuleList([
                RoPEGlobalBlock(
                    c3,
                    n_heads=8,
                    mlp_ratio=4,
                    use_rope=self._use_rope,
                    sdpa_chunk_size=spec["sdpa_chunk_size"],
                    sdpa_ckpt_min_tokens=spec["sdpa_ckpt_min_tokens"],
                )
                for _ in range(d3)
            ])
        else:
            self.stage3 = nn.ModuleList([GlobalBlock(c3, n_heads=8, mlp_ratio=4) for _ in range(d3)])

        self.norm = nn.LayerNorm(c3)
        self.head = nn.Linear(c3, n_classes) if with_head else None
        # Construct T18 add-ons after shared compact layers so shared weights stay seed-aligned!
        self.diacritic_lane = DiacriticLane(c1, c3) if spec["diacritic_lane"] else None
        self.rctc_pool = RCTCVerticalPool(c3) if spec["pool"] == "rctc" else None
        self.upsample_2t = nn.Linear(c3, 2 * c3, bias=True) if self.output_stride == 2 else None
        self._pe_cache: dict = {}

    def _trim_cache(self, cache):
        limit = getattr(self, 'cache_limit', None)
        if limit is not None:
            while len(cache) > limit:
                del cache[next(iter(cache))]

    def _pos_embed(self, h: int, w: int, device, dtype) -> torch.Tensor:
        key = (h, w)
        pe = self._pe_cache.get(key)
        if pe is None:
            pe = sincos_pos_embed_2d(h, w, self.enc_dim).unsqueeze(0)
            self._pe_cache[key] = pe
            self._trim_cache(self._pe_cache)
        return pe.to(device=device, dtype=dtype)

    def _frame_key_padding_mask(self, input_lengths, h: int, t: int, device) -> torch.Tensor:
        il = input_lengths.to(device=device).clamp(min=1, max=t)
        t_idx = torch.arange(t, device=device)
        frame_pad = t_idx[None, :] >= il[:, None]
        return frame_pad[:, None, :].expand(il.shape[0], h, t).reshape(il.shape[0], h * t)

    def _window_attn_mask(self, h: int, t: int, device) -> torch.Tensor:
        key = (h, t)
        m = self._winmask_cache.get(key)
        if m is None:
            r = self.attn_window // 2
            ti = torch.arange(t)
            allow = (ti[:, None] - ti[None, :]).abs() <= r
            m = ~allow.repeat(h, h)
            self._winmask_cache[key] = m
            self._trim_cache(self._winmask_cache)
        return m.to(device=device)

    def coarse_lengths(self, input_lengths: Optional[torch.Tensor]) -> Optional[torch.Tensor]:
        """Convert external output_stride lengths to internal coarse stride-4 lengths.

        Exact for all integers w >= 1: ceil(ceil(w/2)/2) == ceil(w/4).
        """
        if input_lengths is None:
            return None
        if self.output_stride == 2:
            return (input_lengths + 1) // 2
        return input_lengths

    def encode(self, x: torch.Tensor, input_lengths=None, *, return_down2: bool = False):
        """Encoder trunk -> normed per-frame features [B, T_out, C], T_out = ceil(W/output_stride)."""
        assert x.dim() == 4 and x.shape[1] == 1, f"expected [B,1,48,W], got {tuple(x.shape)}"
        assert x.shape[2] == STRIP_HEIGHT, f"strip height must be {STRIP_HEIGHT}, got {x.shape[2]}"
        w_in = x.shape[3]
        t_expected = ceil_div(w_in, STRIDE)

        ckpt_local = (
            self.training
            and torch.is_grad_enabled()
            and w_in >= 1024
            and (len(self.stage1) + len(self.stage2) > 9 or self._expected_down2_h == 6 or len(self.stage3) > 3)
        )
        x = self.stem(x)     # [B, c1, 12, T_coarse]
        if ckpt_local:
            for blk in self.stage1:
                x = _torch_checkpoint(blk, x, use_reentrant=False)
            s1 = x
        else:
            s1 = self.stage1(x)  # [B, c1, 12, T_coarse]
        x = self.down1(s1)   # [B, c2, 6, T_coarse]
        if ckpt_local:
            for blk in self.stage2:
                x = _torch_checkpoint(blk, x, use_reentrant=False)
        else:
            x = self.stage2(x)
        x = self.down2(x)    # [B, c3, H_down2, T_coarse]

        b, c, h, t = x.shape
        assert (
            h == self._expected_down2_h and t == t_expected
        ), f"stride contract violated: got H={h}, T={t}, expected H={self._expected_down2_h}, T=ceil({w_in}/4)={t_expected}"

        down2_pooled = x.mean(dim=2).transpose(1, 2) if return_down2 else None

        if self.hcollapse is not None:
            x = self.hcollapse(x)  # [B, c3, 1, T]
            b, c, h, t = x.shape

        # Early RCTC (B3): collapse H -> 1 in 4D NCHW BEFORE DiacriticLane and flatten(2).
        if self.rctc_pool is not None and self._pool_stage == "early":
            pooled = self.rctc_pool(x.permute(0, 2, 3, 1))  # [B, T, c3]
            x = pooled.transpose(1, 2).unsqueeze(2)          # [B, c3, 1, T]
            b, c, h, t = x.shape

        # C2 Diacritic Lane: broadcast in 4D NCHW [B, c3, 1, T] across h in {1, 3, 6} BEFORE flatten(2).
        if self.diacritic_lane is not None:
            x = x + self.diacritic_lane(s1)

        x = x.flatten(2).transpose(1, 2)  # [B, h*T, c3], row-major (h*T + t)
        if not self._use_rope:
            x = x + self._pos_embed(h, t, x.device, x.dtype)

        coarse_lens = self.coarse_lengths(input_lengths)
        kpm = self._frame_key_padding_mask(coarse_lens, h, t, x.device) if coarse_lens is not None else None
        wmask = self._window_attn_mask(h, t, x.device) if self.attn_window is not None else None

        if self._use_sdpa_blocks:
            rope_cos = rope_sin = None
            if self._use_rope:
                rope_cos, rope_sin = _rope_1d_cos_sin(t, self.stage3[0].head_dim, x.device, x.dtype)
            for blk in self.stage3:
                x = blk(x, kpm, wmask, h=h, t=t, rope_cos=rope_cos, rope_sin=rope_sin)
        else:
            for blk in self.stage3:
                x = blk(x, kpm, wmask)

        x_bhtc = x.reshape(b, h, t, c)
        if self.rctc_pool is not None and self._pool_stage == "late":
            x = self.rctc_pool(x_bhtc)       # [B, T, c3]
        else:
            x = x_bhtc.mean(dim=1)           # [B, T, c3] (identity if h==1)

        if self.upsample_2t is not None:
            # C1: 2T temporal super-resolution + exact odd-canvas crop ceil_div(W_canvas, 2).
            x = self.upsample_2t(x).reshape(b, 2 * t, c)
            x = x[:, :ceil_div(w_in, 2), :]

        feats = self.norm(x)
        if return_down2:
            return feats, down2_pooled
        return feats

    def forward(self, x: torch.Tensor, input_lengths=None) -> torch.Tensor:
        feats = self.encode(x, input_lengths)
        if self.head is None:
            raise RuntimeError("SVTRv2CTC built with with_head=False; use encode() + an external head")
        return F.log_softmax(self.head(feats), dim=-1)


class BaseInterCTCAux(nn.Module):
    """Train-only Base-Letter Intermediate CTC head at down2 (Q-49, arm C3).

    Exact param count at C=384, n_base=264: LN(384) [768] + Linear(384->264) [101,640] = 102,408
    (101,376 decayed, 1,032 no-decay). Zero serving cost.
    """

    def __init__(self, c: int, n_base: int) -> None:
        super().__init__()
        self.norm = nn.LayerNorm(c)
        self.head = nn.Linear(c, n_base)
        self.n_base = n_base

    def forward(self, down2_pooled: torch.Tensor) -> torch.Tensor:
        return F.log_softmax(self.head(self.norm(down2_pooled)), dim=-1)


class TrainWithAux(nn.Module):
    """Training wrapper separating serve weights (self.serve) from train-only aux weights (self.aux).

    In eval/serve calls (`forward`), delegates directly to `self.serve` so eval_cer/retrain_eval
    see the exact serve log-probs. In training, `forward_with_aux` returns (main_lp, aux_lp, coarse_lens).
    """

    def __init__(self, serve: SVTRv2CTC, aux: BaseInterCTCAux, aux_weight: float = 0.3) -> None:
        super().__init__()
        self.serve = serve
        self.aux = aux
        self.aux_weight = float(aux_weight)
        self.output_stride = serve.output_stride
        self.enc_dim = serve.enc_dim
        self.n_classes = serve.n_classes

    def forward(self, x: torch.Tensor, input_lengths=None) -> torch.Tensor:
        return self.serve(x, input_lengths=input_lengths)

    def forward_with_aux(self, x: torch.Tensor, input_lengths=None):
        feats, down2_pooled = self.serve.encode(x, input_lengths=input_lengths, return_down2=True)
        main_lp = F.log_softmax(self.serve.head(feats), dim=-1)
        aux_lp = self.aux(down2_pooled)
        coarse_lens = self.serve.coarse_lengths(input_lengths)
        return main_lp, aux_lp, coarse_lens

    def serve_state_dict(self):
        return self.serve.state_dict()

    def aux_state_dict(self):
        return self.aux.state_dict()


def masked_forward(model, x, input_lengths=None):
    """Call the model, passing input_lengths ONLY to forwards that accept it (WP-A)."""
    cls = type(model)
    ok = getattr(cls, "_accepts_input_lengths", None)
    if ok is None:
        ok = "input_lengths" in inspect.signature(model.forward).parameters
        cls._accepts_input_lengths = ok
    if ok and input_lengths is not None:
        return model(x, input_lengths=input_lengths)
    return model(x)


def count_params(model: nn.Module) -> int:
    return sum(p.numel() for p in model.parameters())


def _build_svtrv2(n_classes: int, variant: str) -> nn.Module:
    """Lazy import of the vendored reference arm (rec/): the compact path stays free of it."""
    import os
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    from greekocr._vendor.rec.svtrv2_model import SVTRv2RCTC

    return SVTRv2RCTC(n_classes, variant=variant)


ARCHS = {
    "compact": SVTRv2CTC,
    "a32": lambda n_classes: SVTRv2CTC(n_classes, attn_window=32),
    "b_a64": lambda n_classes: SVTRv2CTC(n_classes, attn_window=64, height_collapse=True),
    "svtrv2": lambda n_classes: _build_svtrv2(n_classes, "base"),
    "svtrv2_small": lambda n_classes: _build_svtrv2(n_classes, "small"),
    "t18_v": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_v", arch_spec)),
    "t18_b1": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_b1", arch_spec)),
    "t18_b2": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_b2", arch_spec)),
    "t18_b3": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_b3", arch_spec)),
    "t18_a3": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_a3", arch_spec)),
    "t18_c2": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_c2", arch_spec)),
    "t18_c1": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_c1", arch_spec)),
    "t18_c3": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_c3", arch_spec)),
    "t18_r2_d0": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_r2_d0", arch_spec)),
    "t18_custom": lambda n_classes, width_mult=1.0, arch_spec=None: SVTRv2CTC(
        n_classes, width_mult=width_mult, arch_spec=normalize_arch_spec("t18_custom", arch_spec)),
}
T18_ARCH_CHOICES = tuple(k for k in ARCHS if k.startswith("t18_"))
ARCH_CHOICES = tuple(ARCHS.keys())


def build_model(
    codec_path: Optional[str] = None,
    n_classes: Optional[int] = None,
    arch: str = "compact",
    verbose: bool = True,
    width_mult: float = 1.0,
    arch_spec: Optional[Dict[str, Any]] = None,
):
    """Build the serve-only recognizer. Exactly one of codec_path / n_classes decides head size."""
    codec = None
    if codec_path is not None:
        codec = load_codec(codec_path)
        if n_classes is not None and n_classes != codec.n_classes:
            raise ValueError(f"n_classes {n_classes} != codec n_classes {codec.n_classes}")
        n_classes = codec.n_classes
    if n_classes is None:
        raise ValueError("need --codec (or explicit n_classes) to size the head")
    if arch not in ARCHS:
        raise ValueError(f"unknown arch {arch!r}; choices: {', '.join(ARCH_CHOICES)}")
    is_t18 = arch.startswith("t18_") or arch_spec is not None
    if width_mult != 1.0 and arch != "compact" and not is_t18:
        raise ValueError("width_mult is supported only for compact and t18_* architectures")
    if is_t18:
        spec = normalize_arch_spec(arch, arch_spec)
        model = SVTRv2CTC(n_classes, width_mult=width_mult, arch_spec=spec)
    elif arch == "compact":
        model = SVTRv2CTC(n_classes, width_mult=width_mult)
    else:
        model = ARCHS[arch](n_classes)
    if verbose:
        n = count_params(model)
        print(f"[model] arch={arch}: n_classes={n_classes}, params={n:,} ({n / 1e6:.2f}M)")
    return model, codec


def build_from_config(cfg: Dict[str, Any], codec, *, training: bool = False, verbose: bool = False) -> nn.Module:
    """Canonical binding-to-model constructor for training (with aux) vs serve/eval/export."""
    arch, raw_spec = cfg_arch_and_spec(cfg)
    width_mult = float(cfg.get("width_mult", 1.0))
    serve, _ = build_model(
        n_classes=codec.n_classes,
        arch=arch,
        width_mult=width_mult,
        arch_spec=raw_spec,
        verbose=verbose,
    )
    if training and (arch.startswith("t18_") or raw_spec is not None):
        spec = normalize_arch_spec(arch, raw_spec)
        if spec.get("inter_ctc_base"):
            from greekocr.train.heads import build_two_head_codec
            th = build_two_head_codec(codec)
            aux = BaseInterCTCAux(serve.enc_dim, th.n_base)
            return TrainWithAux(serve, aux, aux_weight=spec["inter_ctc_weight"])
    return serve


def amp_dtype_for(device: torch.device):
    """bf16 autocast on cuda when supported; fp32 (no autocast) on cpu/mps."""
    if device.type == "cuda" and torch.cuda.is_bf16_supported():
        return torch.bfloat16
    return None


def autocast_ctx(device: torch.device, dtype):
    if dtype is None:
        return contextlib.nullcontext()
    return torch.autocast(device_type=device.type, dtype=dtype)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Build the model and print its parameter count.")
    ap.add_argument("--codec", required=True, help="codec vN JSON (data_contracts §1)")
    ap.add_argument("--arch", choices=ARCH_CHOICES, default="compact")
    ap.add_argument("--width-mult", type=float, choices=(1.0, 1.5, 2.0, 3.0), default=1.0)
    args = ap.parse_args()
    build_model(codec_path=args.codec, arch=args.arch, width_mult=args.width_mult)
