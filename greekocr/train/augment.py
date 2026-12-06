"""Stateless, mild real-strip augmentation. Disabled is an exact no-op.

Geometry never deliberately clips source ink. This is a pixel guard, not a
semantic proof that every mark remains readable; review the C1 gallery.
"""
from dataclasses import dataclass, asdict
import hashlib
import json
import math
import numpy as np
from PIL import Image, ImageFilter


@dataclass(frozen=True)
class Strengths:
    stretch: float = .10
    curve_px: float = .6
    rotation_deg: float = .25
    rotation_end_px: float = .6
    shear: float = .01
    shift_px: float = .5
    blur_px: float = .25
    noise_255: float = 1.
    contrast: float = .04

    def __post_init__(self):
        if any(not math.isfinite(v) or v < 0 for v in asdict(self).values()):
            raise ValueError('augmentation bounds must be finite and nonnegative')
        if self.stretch >= 1 or self.contrast >= 1:
            raise ValueError('stretch/contrast must be below one')


def draw_seed(seed, epoch, line_id, occurrence):
    raw = json.dumps([seed, epoch, line_id, occurrence], ensure_ascii=False).encode()
    return int.from_bytes(hashlib.sha256(raw).digest()[:16], 'little')


def _legacy_augment(image, *, seed, epoch, line_id, occurrence=0, strength=1., bounds=None, label_ids=None, _return_map=False):
    """Return (uint8 H48 image, diagnostic). No global RNG is touched.

    Use a smooth baseline arch, width scaling, small rotation and horizontal
    shear in one inverse bilinear resampling. Reject geometry touching an ink
    boundary. Displacements taper to zero at crop edges; no global height scaling.
    """
    if not math.isfinite(strength) or not 0 <= strength <= 2:
        raise ValueError('strength must be in [0,2]')
    if strength == 0:
        return image, {'enabled': False, 'fallback': False}
    b = bounds or Strengths()
    r = np.random.default_rng(draw_seed(seed, epoch, line_id, occurrence))
    h, w = image.shape
    if h != 48 or image.dtype != np.uint8:
        raise ValueError('expected H48 uint8 image')
    stretch = 1 + r.uniform(-b.stretch, b.stretch) * strength
    nw = int(np.clip(round(w * stretch), 64, 2560))
    if label_ids is not None:
        from .ctc_health import required_blanks
        need=len(label_ids)+required_blanks(label_ids)
        if (nw+3)//4 < need:
            return image,dict(enabled=True,fallback=True,reason='CTC infeasible augmented width',need=need)
    scale = nw / w
    angle = r.uniform(-1, 1) * min(math.radians(b.rotation_deg) * strength,
                                         2 * b.rotation_end_px * strength / nw)
    slope = math.tan(angle)
    curve = r.uniform(-b.curve_px, b.curve_px) * strength
    shear = r.uniform(-b.shear, b.shear) * strength
    shift = r.uniform(-b.shift_px, b.shift_px) * strength
    bg = float(np.median(np.concatenate([image[0], image[-1], image[:, -1]])))
    # Relative contrast supports both polarities. Guard all discernible ink,
    # including faint marks; no morphology/connected-component deletion.
    ink_y, ink_x = np.nonzero(abs(image.astype(float) - bg) > 8)
    # Anchor the geometry to all four crop edges. Real crops contain texture
    # and marks at the edges; a hard margin guard would reject almost every
    # draw. Taper displacement smoothly to zero instead of inventing margins.
    dx = ink_x * (nw-1)/(w-1) + shear*(ink_y-(h-1)/2)*np.sin(np.pi*ink_x/(w-1))
    displacement = slope*(dx-(nw-1)/2)+curve*(1-(2*dx/(nw-1)-1)**2)+shift
    dy = ink_y + displacement*np.sin(np.pi*ink_y/(h-1))
    limit = (h-1)/(2*np.pi)  # keep inverse warp a contraction; no folds
    fallback = bool(abs(slope)*(nw-1)/2+abs(curve)+abs(shift) >= limit
        or abs(shear)*(h-1)/2*np.pi/(nw-1)>=.5
        or (len(dx) and (dx.min() < -1e-6 or dx.max() > nw-1+1e-6 or dy.min() < -1e-6 or dy.max() > h-1+1e-6)))
    if fallback:
        return image, dict(enabled=True, fallback=True, reason='geometry would clip ink or fold')
    yy, xx = np.mgrid[:h, :nw].astype(np.float32 if _return_map else float)
    # Vertical warp depends on output x. Horizontal shear follows source y.
    displacement = slope*(xx-(nw-1)/2)+curve*(1-(2*xx/(nw-1)-1)**2)+shift
    sy = yy.copy()
    for _ in range(8):
        sy = yy-displacement*np.sin(np.pi*sy/(h-1))
    sx = xx.copy()
    for _ in range(8):
        sx = xx-shear*(sy-(h-1)/2)*np.sin(np.pi*sx/(nw-1))
    sx *= (w-1)/(nw-1)
    sy = np.clip(sy,0,h-1)
    sx = np.clip(sx,0,w-1)
    if _return_map and b.blur_px == b.noise_255 == b.contrast == 0:
        # Profiles reuse this same geometry with OpenCV's deterministic fixed-
        # point bilinear kernel. Legacy callers retain their original arithmetic.
        import cv2
        maps=(sx.astype(np.float32),sy.astype(np.float32))
        out=cv2.remap(image,*maps,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        return out,dict(enabled=True,fallback=False,width_scale=scale,curve_px=curve,
            rotation_rad=angle,shear=shear,shift_px=shift,blur_px=0.,contrast=1.,_map=maps)
    x0, y0 = np.floor(sx).astype(int), np.floor(sy).astype(int)
    fx, fy = sx-x0, sy-y0
    source = image.astype(float)
    def sample(x, y):
        return np.where((x>=0)&(x<w)&(y>=0)&(y<h), source[np.clip(y,0,h-1),np.clip(x,0,w-1)], bg)
    out = ((1-fx)*(1-fy)*sample(x0,y0) + fx*(1-fy)*sample(x0+1,y0)
           + (1-fx)*fy*sample(x0,y0+1) + fx*fy*sample(x0+1,y0+1))
    sigma = r.uniform(0,b.blur_px)*strength
    out = np.asarray(Image.fromarray(np.clip(np.rint(out),0,255).astype('uint8')).filter(
        ImageFilter.GaussianBlur(sigma)), dtype=float)
    contrast = 1+r.uniform(-b.contrast,b.contrast)*strength
    out = (out-bg)*contrast+bg
    out += r.normal(0,r.uniform(0,b.noise_255)*strength,out.shape)
    diagnostic = dict(enabled=True, fallback=False,
        width_scale=scale, curve_px=curve, rotation_rad=angle, shear=shear,
        shift_px=shift, blur_px=sigma, contrast=contrast)
    if _return_map:
        diagnostic['_map'] = (sx.astype(np.float32), sy.astype(np.float32))
    return np.clip(np.rint(out),0,255).astype('uint8'), diagnostic


def augment(image, *, seed, epoch, line_id, occurrence=0, strength=1., bounds=None,
            label_ids=None, profile=None, calibration=None, operations=None, geometry=True,
            photometric=True, margin=None, donor_image=None):
    """Legacy calls stay byte-identical; profiles opt into guarded scan augmentation.

    ``calibration`` is a range mapping (JSON-compatible), never a mutable path.
    ``operations`` is an isolation/diagnostic override; ordinary draws choose 1–3.
    """
    if profile is None:
        return _legacy_augment(image, seed=seed, epoch=epoch, line_id=line_id,
            occurrence=occurrence, strength=strength, bounds=bounds, label_ids=label_ids)
    from .scan_augment import augment_profile
    return augment_profile(image, seed=seed, epoch=epoch, line_id=line_id,
        occurrence=occurrence, strength=strength, bounds=bounds, label_ids=label_ids,
        profile=profile, calibration=calibration, operations=operations, geometry=geometry,
        photometric=photometric, margin=margin, donor_image=donor_image)
