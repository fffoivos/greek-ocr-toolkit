"""G1: stateless ink/paper/scanner menus, with arithmetic mark-topology & readability guards.

Only existing dependencies. No model, files, global RNG or global thread settings.
Ranges are H48 units. Calibrated ranges travel in the run config and its binding.

v3 (opt-in via calibration 'severity_weights'; v2 calibrations stay byte-identical):
- 4-stratum severity mixture matching linefactory recipe.v5 (severity 0 = crisp pass-through on
  both real_light and scan_look; severities 1..3 = [0..1/3], [1/3..2/3], [2/3..1] envelopes).
- Explicit real_light envelope (paper stains/rollers, illumination gradient/gutter shadow,
  mirrored donor verso bleed-through, 4px-moated sub-mark specks, matched-tone neighbour spill,
  sinusoidal baseline wobble, stroke/uneven_ink/blur/noise/contrast, plus loose-crop geometry).
- Equal margin firing probability (default 0.35) shared across 'margin_only', 'real_light',
  and 'scan_look' on the identical draw RNG tick, eliminating crop-rate confounds across arms.
- Whole-chain readability gate (contrast, edge sharpness, SNR) evaluated on label pixels before
  neighbour spill and margin paper, stepping strength down by half up to 4 times.
"""
from dataclasses import replace
import io
import math
import cv2
import numpy as np
from PIL import Image, ImageFilter
from .augment import Strengths, draw_seed, _legacy_augment

# Pre-v3 defaults preserved for byte-identical v2 fallback when calibration is None.
CAPS_V2 = dict(stroke=.7, uneven_ink=.7, ink_spread=.75, defects=.14,
               paper=100., lighting=40., showthrough=.10, specks=.001, neighbor=.12,
               blur=.8, lowres=.45, jpeg=55., levels=.65, threshold=.25,
               grid=1.5, noise=8., contrast=.12, curve_px=4., rotation_end_px=4., rotation_deg=1., margin=1.)
# Conservative safety caps; any measured v2 or v3 calibration must fit inside CAPS.
CAPS = dict(CAPS_V2, lighting=44., showthrough=.22, specks=.004, neighbor=.20,
            blur=1.25, grid=1.6, noise=12., contrast=.30, rotation_deg=1.6)
DEFAULT_RANGES = dict(CAPS_V2)

SCAN = ('stroke','uneven_ink','ink_spread','defects','paper','lighting',
        'showthrough','specks','neighbor','blur','lowres','jpeg','levels','threshold','grid','margin')
REAL = ('stroke','blur','noise','contrast','grid')
PROFILES = {'scan_look': SCAN, 'real_light': REAL}
ALL_PROFILES = (*PROFILES, 'margin_only')
STAGE = {n:i for i,names in enumerate((SCAN[:4],SCAN[4:9],SCAN[9:]+('noise','contrast'))) for n in names}

# v3 menus, geometry caps, and validation schemas.
REAL_V3 = ('stroke','uneven_ink','paper','lighting','showthrough','specks','neighbor',
           'blur','noise','contrast','grid')
REAL_V3_GEOMETRY = ('stretch','shear','shift_px','curve_px','rotation_deg','rotation_end_px')
GEOMETRY_CAPS = dict(stretch=.25, shear=.12, shift_px=3.,
                     curve_px=CAPS['curve_px'], rotation_deg=CAPS['rotation_deg'], rotation_end_px=CAPS['rotation_end_px'])
READABILITY_KEYS = {'min_contrast_255':(0.,255.),'min_sharpness':(0.,6.),'min_snr':(0.,1000.)}
V3_KEYS = {'schema_version','severity_weights','real_light','readability','margin_prob'}
LOCAL_BG_OPS = ('paper','lighting','showthrough')
SEVERITY_BANDS = {1:(.22,.48),2:(.48,.75),3:(.75,1.)}
DEFAULT_MARGIN_PROB = 0.35
READABILITY_RETRIES = 4


def is_v3(calibration):
    return calibration is not None and 'severity_weights' in calibration


class _FrozenDict(dict):
    def _immutable(self,*args,**kwargs):raise TypeError('validated calibration is immutable')
    __setitem__=__delitem__=clear=pop=popitem=setdefault=update=__ior__=_immutable
    def __reduce__(self):return (_freeze,(dict(self),))


def _freeze(value):
    if isinstance(value,dict):return _FrozenDict({k:_freeze(v) for k,v in value.items()})
    if isinstance(value,(list,tuple)):return tuple(_freeze(v) for v in value)
    return value


def validate_calibration(calibration):
    if isinstance(calibration,_FrozenDict):return calibration
    value = dict(DEFAULT_RANGES if calibration is None else calibration)
    optional={'base_samples','ink_sources','margin_shares'}|V3_KEYS
    if set(value)-optional==set(CAPS)-{'margin'}:value['margin']=CAPS['margin']
    if set(value)-optional != set(CAPS):
        raise ValueError('calibration must specify exactly the G1 range keys plus empirical data')
    for name in CAPS:
        v=value[name]
        if type(v) not in (int,float) or not math.isfinite(v) or not 0 <= v <= CAPS[name]:
            raise ValueError('invalid calibrated bound: '+name)
    if 'base_samples' in value and not isinstance(value['base_samples'],list):raise ValueError('empirical rows must be a list')
    if 'ink_sources' in value and not isinstance(value['ink_sources'],dict):raise ValueError('source ink must be a mapping')
    if 'margin_shares' in value and (not isinstance(value['margin_shares'],list) or not value['margin_shares']):raise ValueError('margin shares must be a nonempty list')
    for row in value.get('base_samples',[]):
        if not isinstance(row,dict):raise ValueError('invalid empirical row')
        for key,lo,hi in [('contrast_255',0,255),('paper_255',0,255),('sharpness',0,6),
                          ('background_noise_255',0,30),('skew_deg',-15,15),('width',64,2560)]:
            v=row.get(key)
            if type(v) not in (int,float) or not math.isfinite(v) or not lo<=v<=hi:
                raise ValueError('invalid empirical '+key)
        for key in ('source','period','line_id'):
            if not isinstance(row.get(key),str):raise ValueError('invalid empirical identity')
    if 'base_samples' in value and not value['base_samples']:raise ValueError('empty empirical base')
    for source,row in value.get('ink_sources',{}).items():
        if not isinstance(source,str) or not isinstance(row,dict) or set(row)!={'stroke','ink_spread','defects','uneven_ink'}:
            raise ValueError('invalid source ink ranges')
        if any(type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=CAPS[k] for k,v in row.items()):
            raise ValueError('invalid source ink range')
    if any(type(v) not in (int,float) or not math.isfinite(v) or not 0<v<=1 for v in value.get('margin_shares',[])):
        raise ValueError('invalid margin extent share')
    if set(value)&V3_KEYS:
        if not {'severity_weights','real_light','readability'}<=set(value):
            raise ValueError('v3 calibration needs severity_weights, real_light and readability')
        if 'margin_prob' in value:
            mp=value['margin_prob']
            if type(mp) not in (int,float) or not math.isfinite(mp) or not 0<mp<=1:
                raise ValueError('invalid margin_prob')
        w=value['severity_weights']
        if (not isinstance(w,list) or len(w)!=4 or any(type(x) not in (int,float) or not math.isfinite(x) or x<0 for x in w)
                or abs(sum(w)-1)>1e-6):
            raise ValueError('severity_weights must be four nonnegative shares summing to one')
        env=value['real_light']
        if not isinstance(env,dict) or set(env)!=set(REAL_V3)|set(REAL_V3_GEOMETRY):
            raise ValueError('real_light envelope must name exactly the v3 real operations and geometry')
        for k,v in env.items():
            cap=CAPS[k] if k in CAPS else GEOMETRY_CAPS[k]
            if type(v) not in (int,float) or not math.isfinite(v) or not 0<=v<=cap:
                raise ValueError('invalid real_light bound: '+k)
        floors=value['readability']
        if not isinstance(floors,dict) or set(floors)!=set(READABILITY_KEYS):
            raise ValueError('readability floors must name exactly '+', '.join(sorted(READABILITY_KEYS)))
        if any(type(v) not in (int,float) or not math.isfinite(v) or not READABILITY_KEYS[k][0]<=v<=READABILITY_KEYS[k][1]
               for k,v in floors.items()):
            raise ValueError('invalid readability floor')
        rows=value.get('base_samples',[])
        if any(row['contrast_255']<floors['min_contrast_255'] or row['sharpness']<floors['min_sharpness'] for row in rows):
            raise ValueError('v3 base_samples must pass the readability floors (filter the calibration)')
    return _freeze(value)


def readability(image):
    """Image-only legibility proxies: ink/paper contrast, edge sharpness, contrast/noise."""
    s=_photo_stats(image)
    return dict(contrast_255=s['contrast_255'],sharpness=s['sharpness'],
                snr=s['contrast_255']/max(.5,s['background_noise_255']))


def readable(source,out,floors):
    """Never below the floors, unless the source itself already was; then never worse than 90% of it."""
    a=readability(source);b=readability(out)
    spec={'contrast_255':'min_contrast_255','sharpness':'min_sharpness','snr':'min_snr'}
    need={k:(floors[fk] if a[k]>=floors[fk] else .9*a[k]) for k,fk in spec.items()}
    below=[k for k,fk in spec.items() if a[k]<floors[fk]]
    failed=[k for k in need if b[k]<need[k]]
    return not failed,dict(measured=b,required=need,failed=failed,source_below_floor=below)


def validate_source_profiles(profiles):
    """Pool/source_dataset overrides in the trainer's mix config; exact keys only."""
    if not isinstance(profiles,dict):raise ValueError('source augmentation must be a mapping')
    for source, spec in profiles.items():
        if not isinstance(source,str) or not source or not isinstance(spec,dict):raise ValueError('invalid source profile')
        if not {'profile','strength'}<=set(spec) or set(spec)-{'profile','strength','margin'} or spec['profile'] not in (*ALL_PROFILES,'off'):
            raise ValueError('invalid source augmentation profile')
        if 'margin' in spec and type(spec['margin']) is not bool:raise ValueError('margin must be boolean')
        if type(spec['strength']) not in (int,float) or not math.isfinite(spec['strength']) or not 0<=spec['strength']<=2:
            raise ValueError('source augmentation strength must be in [0,2]')
    return profiles


def _dark(image):
    """Polarity-independent relative optical density, robust to paper tone."""
    a=image.astype(np.float32)
    edges=np.concatenate((a[0],a[-1],a[:,0],a[:,-1]))
    light=bool(np.median(edges)>=127.5)
    a=a if light else 255-a
    bg=float(np.percentile(a,85)); ink=float(np.percentile(a,5))
    return np.clip((bg-a)/max(16.,bg-ink),0,1), light


def _components(image, level, density=None):
    d=_dark(image)[0] if density is None else density
    _, labels, stats, _=cv2.connectedComponentsWithStats((d>level).astype(np.uint8),8)
    return labels,stats


def _guard_density(image,reference=None,local_bg=False):
    # Foreground core instead of global p05: antialiasing changes the fraction
    # of dark pixels, and p05 can move into the edge ramp of a thin font.
    a=image.astype(np.float32)
    edges=np.concatenate((a[0],a[-1],a[:,0],a[:,-1]))
    if np.median(edges)<127.5:a=255-a
    if reference is not None:
        bg,ink=reference
        return np.maximum((bg-a)/max(16.,bg-ink),0)
    if local_bg:
        # Smooth column-window background (p85 over +-24px) for illumination/stain ops
        # so wide gradients don't masquerade as ink while locally erased/fused marks still fail.
        _,w=a.shape;xs=list(range(0,w,16))
        if xs[-1]!=w-1:xs.append(w-1)
        cols=np.asarray([np.percentile(a[:,max(0,x-24):min(w,x+25)],85) for x in xs],dtype=np.float32)
        bg_x=np.interp(np.arange(w,dtype=np.float32),np.asarray(xs,dtype=np.float32),cols)[None,:]
        span=max(16.,float(np.percentile(bg_x-a,99)))
        return np.maximum((bg_x-a)/span,0)
    bg=float(np.percentile(a,85));ink=float(np.percentile(a,1))
    return np.maximum((bg-a)/max(16.,bg-ink),0)


class MarkGuard:
    """Match separate top components at the middle optical-density threshold.

    A one-pixel search tolerance and a 0.15..5 area ratio allow antialiasing and
    fractional morphology. Middle density uses a foreground core estimate and
    the mark tone transfer, rather than a changing whole-image dark-pixel share.
    A shared output component for a mark/body or two marks is always rejected.
    """
    def __init__(self,image,maps=None):
        density=_guard_density(image)
        labels,stats=_components(image,.5,density)
        body=np.flatnonzero((stats[:,4]>=25)&(stats[:,3]>=9));body=body[body!=0]
        top=float(np.median(stats[body,1])) if len(body) else image.shape[0]*.35
        ids=np.arange(len(stats))
        self.ids=ids[(ids>0)&(stats[:,4]<=48)&(stats[:,3]<=12)&
            (stats[:,1]<top+3)&(stats[:,1]+stats[:,3]<image.shape[0]*.65)]
        self.source=labels;self.density=density;self.marks=len(self.ids)
        _,light=_dark(image);a=image if light else 255-image
        self.normalization=None;self.tones=(float(np.percentile(a,85)),float(np.percentile(a,1)))
        self.body=np.setdiff1d(np.arange(1,len(stats)),self.ids)
        self._set(labels,density)
        if maps is not None:
            other=self.warped(maps);self.__dict__.update(other.__dict__)

    def _set(self,labels,density):
        self.refs=[]
        self.body_mask=cv2.erode(np.isin(labels,self.body).astype(np.uint8),np.ones((3,3),np.uint8))>0
        for k in self.ids:
            mask=labels==k
            if not mask.any():
                # Extremely narrow components may land between destination pixels.
                y,x=np.nonzero(self.source==k)
                distance=(self.maps[0]-x.mean())**2+(self.maps[1]-y.mean())**2
                mask.flat[int(np.argmin(distance))]=True
            yy,xx=np.nonzero(mask)
            x0=max(0,int(xx.min())-1);x1=min(labels.shape[1],int(xx.max())+2)
            y0=max(0,int(yy.min())-1);y1=min(labels.shape[0],int(yy.max())+2)
            level=.5
            self.refs.append((mask,(y0,y1,x0,x1),level))

    def warped(self,maps):
        result=object.__new__(MarkGuard);result.__dict__=dict(self.__dict__);result.maps=maps
        result.normalization=self.tones
        labels=cv2.remap(self.source.astype(np.float32),*maps,cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_REPLICATE).astype(np.int32)
        density=cv2.remap(self.density,*maps,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE)
        result._set(labels,density)
        return result

    def resample(self,image,maps,candidate):
        """Use nearest sampling only on tracked marks and their one-pixel gap."""
        if not self.marks:return candidate,0
        mask=np.isin(self.source,self.ids).astype(np.uint8)
        mask=cv2.remap(mask,*maps,cv2.INTER_NEAREST,borderMode=cv2.BORDER_CONSTANT)
        mask=cv2.dilate(mask,np.ones((3,3),np.uint8))>0
        nearest=cv2.remap(image,*maps,cv2.INTER_NEAREST,borderMode=cv2.BORDER_REPLICATE)
        out=candidate.copy();count=int(np.count_nonzero(out[mask]!=nearest[mask]));out[mask]=nearest[mask]
        return out,count

    def shifted(self,left,width):
        result=object.__new__(MarkGuard);result.__dict__=dict(self.__dict__)
        pad=((0,0),(left,width-self.source.shape[1]-left))
        result.source=np.pad(self.source,pad);result.density=np.pad(self.density,pad)
        result._set(result.source,result.density)
        return result

    def check(self,image,local_bg=False):
        if image.shape!=self.body_mask.shape:return False
        if not self.refs:return True
        norm=None if local_bg else self.normalization
        density=_guard_density(image,norm,local_bg=local_bg)
        if norm is None:
            union=np.isin(self.source,self.ids)
            expected=float(np.quantile(self.density[union],.75))
            actual=float(np.quantile(density[union],.75))
            if actual<.08*expected:self.reason='missing';return False
            # Optical blur changes body p01 but the protected mark ink still
            # has its original tone transfer. Estimate that transfer on marks.
            density=np.clip(density*(expected/max(.01,actual)),0,1)
        cache={};used=set()
        for mask,(y0,y1,x0,x1),level in self.refs:
            if level not in cache:
                labels,stats=_components(image,level,density)
                body_ids=set(map(int,np.unique(labels[self.body_mask])))-{0}
                cache[level]=(labels,stats,body_ids)
            labels,stats,body_ids=cache[level]
            region=labels[y0:y1,x0:x1];ids,counts=np.unique(region[region>0],return_counts=True)
            candidates=[int(k) for k in ids if k not in body_ids and k not in used]
            if not candidates:self.reason='missing-or-fused';return False
            k=max(candidates,key=lambda k:(int(np.count_nonzero(labels[mask]==k)),int(np.count_nonzero(region==k))))
            area=int(mask.sum());out_area=int(stats[k,4])
            if not max(1,math.floor(area*.15))<=out_area<=max(5,math.ceil(area*5)):
                self.reason='area';return False
            used.add(k)
        return True


def _u8(x):return np.clip(np.rint(x),0,255).astype(np.uint8)


def _operation(image,name,t,r,b,*,v3=False,donor=None):
    """t in [0,1]; deterministic substreams are redrawn identically on retry."""
    if t==0:return image
    a=image.astype(np.float32);d,light=_dark(image)
    c=a if light else 255-a
    v=b[name]*t;h,w=a.shape
    if not v3:
        if name=='stroke':
            kernel=cv2.getStructuringElement(cv2.MORPH_CROSS,(3,3))
            target=cv2.erode(c,kernel) if r.random()<.5 else cv2.dilate(c,kernel)
            c=c*(1-v)+target*v
        elif name=='uneven_ink':
            field=cv2.resize(r.uniform(1-v,1,(2,max(3,w//90))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
            bg=np.percentile(c,85);c=bg-(bg-c)*np.clip(field,1-v,1)
        elif name=='ink_spread':
            spread=cv2.erode(cv2.GaussianBlur(c,(0,0),.35),cv2.getStructuringElement(cv2.MORPH_CROSS,(3,3)));c=np.minimum(c,c*(1-v)+spread*v)
        elif name=='defects':
            mask=r.random(a.shape)<v
            mask_ink=(d>.5).astype(np.uint8)
            edge=cv2.morphologyEx(mask_ink,cv2.MORPH_GRADIENT,np.ones((3,3),np.uint8))>0
            c=np.where(mask&edge,c+r.choice([-1,1],a.shape)*max(80.,float(np.percentile(c,85)-np.percentile(c,5)))*t,c)
        elif name=='paper':
            texture=cv2.resize(r.normal(0,max(.15,v/10),(max(2,h//6),max(3,w//6))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
            c=c-(v+texture)*(1-d)
        elif name=='lighting':
            field=np.linspace(r.uniform(-v,0),r.uniform(0,v),w,dtype=np.float32)[None,:]
            c=c+field*(1-d)
        elif name=='showthrough':
            ghost=cv2.GaussianBlur(np.roll(np.fliplr(d),h//2,axis=0),(0,0),.65)
            c=c-v*255*ghost*(1-d)
        elif name=='specks':
            c=c-(r.random(a.shape)<v)*r.uniform(20,65)*(1-d)
        elif name=='neighbor':
            depth=min(4,max(1,round(1+24*v)))
            band=np.roll(d[h//2:h//2+depth],int(r.integers(0,w)),axis=1)
            desired=np.count_nonzero(d>.5)*v
            cols=max(1,min(w,round(desired/max(.1,float(np.count_nonzero(band>.5))/w))))
            start=int(r.integers(0,max(1,w-cols+1)))
            y=0 if r.random()<.5 else h-depth
            c[y:y+depth,start:start+cols]=np.minimum(c[y:y+depth,start:start+cols],255-225*band[:,start:start+cols])
        elif name=='blur':c=np.asarray(Image.fromarray(_u8(c)).filter(ImageFilter.GaussianBlur(v)),dtype=np.float32)
        elif name=='lowres':
            size=(max(2,round(w*(1-v))),max(2,round(h*(1-v))))
            c=np.asarray(Image.fromarray(_u8(c)).resize(size,Image.Resampling.BOX).resize((w,h),Image.Resampling.BILINEAR),dtype=np.float32)
        elif name=='jpeg':
            f=io.BytesIO();Image.fromarray(_u8(c)).save(f,format='JPEG',quality=max(40,round(100-v)),optimize=False)
            f.seek(0)
            with Image.open(f) as im:c=np.asarray(im,dtype=np.float32)
        elif name=='levels':
            bg=np.percentile(c,85);lo=np.percentile(c,5)
            c=(c-lo)*(1-v)+lo+v*20; c=np.round(c/(1+7*t))*(1+7*t)
        elif name=='threshold':
            cut=.5+r.uniform(-v,v);bg=np.percentile(c,85);ink=np.percentile(c,5)
            native=cv2.resize(d,(w*2,h*2),interpolation=cv2.INTER_CUBIC)
            bitonal=np.where(native>cut,ink,bg).astype(np.float32)
            c=cv2.GaussianBlur(cv2.resize(bitonal,(w,h),interpolation=cv2.INTER_AREA),(0,0),.6)
        elif name=='grid':
            return _grid(image,t,r,b)[0]
        elif name=='margin':
            return _margin(image,t,r,b,None)[0]
        elif name=='noise':c=c+r.normal(0,v,c.shape)
        elif name=='contrast':
            bg=np.percentile(c,85);c=bg+(c-bg)*(1+r.uniform(-v,v))
        else:raise ValueError('unknown operation '+name)
    else:
        bg=float(np.percentile(c,85));ink=float(np.percentile(c,5))
        span=max(20.,bg-ink)
        if name=='stroke':
            kernel=cv2.getStructuringElement(cv2.MORPH_CROSS,(3,3))
            target=cv2.erode(c,kernel) if r.random()<.5 else cv2.dilate(c,kernel)
            c=c*(1-v)+target*v
        elif name=='uneven_ink':
            field=cv2.resize(r.uniform(1-v,1,(2,max(3,w//60))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
            c=bg-(bg-c)*np.clip(field,1-v,1)
        elif name=='ink_spread':
            spread=cv2.erode(cv2.GaussianBlur(c,(0,0),.35),cv2.getStructuringElement(cv2.MORPH_CROSS,(3,3)));c=np.minimum(c,c*(1-v)+spread*v)
        elif name=='defects':
            mask=r.random(a.shape)<v
            mask_ink=(d>.5).astype(np.uint8)
            edge=cv2.morphologyEx(mask_ink,cv2.MORPH_GRADIENT,np.ones((3,3),np.uint8))>0
            c=np.where(mask&edge,c+r.choice([-1,1],a.shape)*max(80.,span)*t,c)
        elif name=='paper':
            # Smoothly scaled damp stain blotch/rim + fibrous paper texture + faint scanner roller band.
            amp=min(40.,v)
            tex=cv2.resize(r.normal(0,max(1e-4,amp*.32),(max(2,h//8),max(3,w//28))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
            cx=float(r.uniform(.15*w,.85*w));cy=float(r.uniform(8.,h-8.))
            rx=float(r.uniform(28.,max(35.,min(110.,.45*w))));ry=float(r.uniform(12.,28.))
            yy,xx=np.mgrid[:h,:w].astype(np.float32)
            rad=np.sqrt(((xx-cx)/rx)**2+((yy-cy)/ry)**2)
            rim=np.maximum(0.,1.-np.abs(rad-.85)*4.5)*.45
            blob=(np.maximum(0.,1.-rad)*.65+rim)*amp
            c=c-(tex+blob)*(1.-.55*d)
            if w>=96 and r.random()<.60:
                bx=int(r.integers(8,w-8));bw=int(r.integers(2,min(8,w-bx+1)))
                c[:,bx:bx+bw]-=float(r.uniform(5.,14.))*t*(1.-.5*d[:,bx:bx+bw])
        elif name=='lighting':
            # Smoothly scaled linear illumination gradient or binding-gutter vignette.
            if r.random()<.5:
                s0,s1=(r.uniform(-v,0),r.uniform(0,v)) if r.random()<.5 else (r.uniform(0,v),r.uniform(-v,0))
                field=np.linspace(s0,s1,w,dtype=np.float32)[None,:]
            else:
                edge_x=0. if r.random()<.5 else float(w)
                dist=np.minimum(1.,np.abs(np.arange(w,dtype=np.float32)-edge_x)/max(32.,.55*w))
                field=-v*(1.-dist)[None,:]
            c=c+field*(1.-.4*d)
        elif name=='showthrough':
            # Mirrored verso bleed-through from a distinct training donor line when available.
            if donor is not None and donor.shape[0]==h and donor.shape[1]>=32:
                dd=np.fliplr(_dark(donor)[0])
                src=np.tile(dd,(1,math.ceil(w/dd.shape[1])))[:,:w]
            else:
                src=np.fliplr(d)
            ghost=cv2.GaussianBlur(np.roll(src,int(r.integers(-12,13)),axis=0),(0,0),1.15)
            thick=cv2.resize(r.uniform(.45,1.,(3,max(3,w//40))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
            c=c-v*span*1.15*thick*ghost*((1.-d)**2)
        elif name=='specks':
            # Sub-mark radial specks strictly outside a 4px moat around all ink/accents.
            near_ink=cv2.dilate((d>.12).astype(np.uint8),np.ones((9,9),np.uint8))>0
            n_sp=int(round((w/48.)*2.2*t*(b['specks']/.001)))
            for _ in range(min(32,max(0,n_sp))):
                cx=float(r.uniform(0,w-1));cy=float(r.uniform(0,h-1))
                rad=float(r.uniform(.45,1.05));ri=int(math.ceil(rad))
                cyi=int(round(cy));cxi=int(round(cx))
                for dy in range(-ri,ri+1):
                    for dx in range(-ri,ri+1):
                        yy,xx=cyi+dy,cxi+dx
                        if 0<=yy<h and 0<=xx<w and dx*dx+dy*dy<=rad*rad and not near_ink[yy,xx]:
                            alpha=(1.-(dx*dx+dy*dy)/max(.25,rad*rad))*.8*t
                            c[yy,xx]-=float(r.uniform(22.,60.))*alpha
        elif name=='neighbor':
            # Matched-tone crop spill (1-4 rows at top or bottom; never darker than this strip's own ink).
            depth=min(4,max(1,round(1.5+18*v)))
            if donor is not None and donor.shape[0]==h and donor.shape[1]>=32:
                dd=_dark(donor)[0];rmass=dd.sum(axis=1)
                inky=np.flatnonzero(rmass>.15*max(1e-3,float(rmass.max())))
                r0=int(inky[-depth]) if len(inky)>=depth else h//2
                band=np.roll(dd[r0:r0+depth],int(r.integers(0,donor.shape[1])),axis=1)
                if band.shape[1]<w:band=np.tile(band,(1,math.ceil(w/band.shape[1])))[:,:w]
                else:band=band[:,:w]
            else:
                band=np.roll(d[h//2:h//2+depth],int(r.integers(16,max(17,w-16))),axis=1)
            cols=max(8,min(w,round(w*float(r.uniform(.35,.85))*min(1.,2.5*t))))
            start=int(r.integers(0,max(1,w-cols+1)))
            y=0 if r.random()<.5 else h-depth
            spill_ink=bg-span*float(r.uniform(.65,.90))*min(1.,1.5*t)*band[:,start:start+cols]
            c[y:y+depth,start:start+cols]=np.minimum(c[y:y+depth,start:start+cols],spill_ink)
        elif name=='blur':
            c=np.asarray(Image.fromarray(_u8(c)).filter(ImageFilter.GaussianBlur(v)),dtype=np.float32)
        elif name=='lowres':
            size=(max(2,round(w*(1-v))),max(2,round(h*(1-v))))
            c=np.asarray(Image.fromarray(_u8(c)).resize(size,Image.Resampling.BOX).resize((w,h),Image.Resampling.BILINEAR),dtype=np.float32)
        elif name=='jpeg':
            f=io.BytesIO();Image.fromarray(_u8(c)).save(f,format='JPEG',quality=max(40,round(100-v)),optimize=False)
            f.seek(0)
            with Image.open(f) as im:c=np.asarray(im,dtype=np.float32)
        elif name=='levels':
            c=(c-ink)*(1-.65*v)+ink+v*16; c=np.round(c/(1+6*t))*(1+6*t)
        elif name=='threshold':
            cut=.5+r.uniform(-v,v)
            native=cv2.resize(d,(w*2,h*2),interpolation=cv2.INTER_CUBIC)
            bitonal=np.where(native>cut,ink,bg).astype(np.float32)
            c=cv2.GaussianBlur(cv2.resize(bitonal,(w,h),interpolation=cv2.INTER_AREA),(0,0),.6)
        elif name=='grid':
            return _grid(image,t,r,b,v3=True)[0]
        elif name=='margin':
            return _margin(image,t,r,b,donor)[0]
        elif name=='noise':
            c=c+r.normal(0,v,c.shape)
        elif name=='contrast':
            c=bg+(c-bg)*(1+r.uniform(-v,v))
        else:raise ValueError('unknown operation '+name)
    if name in ('stroke','ink_spread','uneven_ink','defects','lowres','threshold'):
        marks=MarkGuard(image)
        if marks.marks:
            protected=cv2.dilate(np.isin(marks.source,marks.ids).astype(np.uint8),np.ones((3,3),np.uint8))>0
            original=a if light else 255-a
            c[protected]=original[protected]
    return _u8(c if light else 255-c)


def _grid(image,t,r,b,*,v3=False):
    h,w=image.shape;yy,xx=np.mgrid[:h,:w].astype(np.float32)
    v=b['grid']*t
    if not v3:
        field=cv2.resize(r.uniform(-v,v,(3,max(3,w//64))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
        sy=yy+field*np.sin(np.pi*yy/(h-1))*np.sin(np.pi*xx/(w-1))
        return cv2.remap(image,xx,sy,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE),(xx,sy)
    wavelen=float(r.uniform(160.,340.))
    phase=float(r.uniform(0.,2.*math.pi))
    wobble=(.65*v)*np.sin(xx/wavelen*(2.*math.pi)+phase)
    field=cv2.resize(r.uniform(-.55*v,.55*v,(3,max(3,w//64))).astype(np.float32),(w,h),interpolation=cv2.INTER_CUBIC)
    taper=np.sin(np.pi*yy/(h-1))
    sy=yy+(wobble+field*np.sin(np.pi*xx/max(1,w-1)))*taper
    return cv2.remap(image,xx,sy,cv2.INTER_LINEAR,borderMode=cv2.BORDER_REPLICATE),(xx,sy)


def _sharpness(image):
    d,_=_dark(image);mask=(d>.5).astype(np.uint8)
    boundary=cv2.morphologyEx(mask,cv2.MORPH_GRADIENT,np.ones((3,3),np.uint8))>0
    edge=cv2.magnitude(cv2.Sobel(d,cv2.CV_32F,1,0),cv2.Sobel(d,cv2.CV_32F,0,1))
    return float(edge[boundary].mean()) if boundary.any() else 0.


def _photo_stats(image):
    """The same image-only photometric proxies as the calibration receipt."""
    d,_=_dark(image);mask=(d>.5).astype(np.uint8)
    boundary=cv2.morphologyEx(mask,cv2.MORPH_GRADIENT,np.ones((3,3),np.uint8))>0
    edge=cv2.magnitude(cv2.Sobel(d,cv2.CV_32F,1,0),cv2.Sobel(d,cv2.CV_32F,0,1))
    valid=cv2.dilate((d>.08).astype(np.uint8),np.ones((7,7),np.uint8))==0
    a=image.astype(np.float32);resid=a-cv2.GaussianBlur(a,(0,0),1)
    p=np.percentile(a,[5,85,95])
    return dict(contrast_255=float(p[2]-p[0]),paper_255=float(p[1]),
        sharpness=float(edge[boundary].mean()) if boundary.any() else 0.,
        background_noise_255=float(resid[valid].std()) if valid.any() else 0.)


def _optical_base(image,target,r,amount):
    d,light=_dark(image);a=image.astype(np.float32) if light else 255-image.astype(np.float32)
    original=_photo_stats(_u8(a))
    goal={k:original[k]+amount*(target[k]-original[k]) for k in original}
    desired=goal['sharpness'];lo=-1.5;hi=1.5;best=None
    soft=cv2.GaussianBlur(a,(0,0),.65)
    marks=MarkGuard(image)
    protect=cv2.dilate(np.isin(marks.source,marks.ids).astype(np.uint8),np.ones((3,3),np.uint8))>0
    for _ in range(8):
        sigma=(lo+hi)/2
        q=cv2.GaussianBlur(a,(0,0),sigma) if sigma>.025 else a+(a-soft)*(-sigma) if sigma<0 else a
        q=np.clip(q,0,255);q[protect]=a[protect]
        value=_sharpness(_u8(q))
        loss=abs(value-desired)
        if best is None or loss<best[0]:best=(loss,q,sigma)
        if value>desired:lo=sigma
        else:hi=sigma
    q=best[1]
    texture=cv2.resize(r.normal(0,1,(3,max(3,a.shape[1]//70))).astype(np.float32),
                       (a.shape[1],a.shape[0]),interpolation=cv2.INTER_CUBIC)
    texture*=amount*max(.2,goal['background_noise_255']*1.5)
    texture[protect]=0
    q=q+texture*(1-_dark(_u8(q))[0])
    z=r.normal(0,1,a.shape).astype(np.float32);z[protect]=0
    sigma_noise=goal['background_noise_255']/ .87
    out=None
    for _ in range(3):
        value=q+z*sigma_noise
        for _ in range(2):
            p=np.percentile(value,[5,85,95])
            scale=goal['contrast_255']/max(1.,p[2]-p[0])
            value=np.clip((value-p[1])*scale+goal['paper_255'],0,255)
        out=_u8(value)
        actual=_photo_stats(out)['background_noise_255']
        if actual>.005:sigma_noise*=np.clip(goal['background_noise_255']/actual,.25,4.)
    return (out if light else 255-out),dict(target={k:float(target[k]) for k in original},
        optical_sigma=float(best[2]),actual=_photo_stats(out))


def label_extent(image):
    """Image-only main-baseline label extent proxy used for margin calibration."""
    d,_=_dark(image);n,_,s,_=cv2.connectedComponentsWithStats((d>.5).astype(np.uint8),8)
    ids=np.arange(1,n);body=ids[(s[1:,4]>=6)&(s[1:,3]>=5)&(s[1:,3]<=40)&(s[1:,2]>=2)]
    if not len(body):return dict(share=1.,x0=0,x1=image.shape[1],components=0)
    bottom=s[body,1]+s[body,3];keep=body[abs(bottom-np.median(bottom))<9]
    if len(keep):body=keep
    x0=int(s[body,0].min());x1=int((s[body,0]+s[body,2]).max())
    return dict(share=(x1-x0)/image.shape[1],x0=x0,x1=x1,components=len(body))


def _plan_paired_margin(image,t,r,b):
    w=image.shape[1];extent=label_extent(image)
    if not t or not b['margin']:
        return dict(left=0,right=0,extra=0,share=1.,planned_extra=0,extent=extent)
    shares=b.get('margin_shares',[.25,.5,.75,.95])
    share=float(shares[int(r.integers(0,len(shares)))])
    desired=max(0,(extent['x1']-extent['x0'])/max(.02,share)-w)
    planned_extra=max(0,round(desired*t*b['margin']))
    extra=min(2560-w,planned_extra)
    if extra<=0:
        return dict(left=0,right=0,extra=0,share=share,planned_extra=planned_extra,extent=extent)
    side=int(r.integers(0,3));split_u=float(r.random())
    left=extra if side==0 else 0 if side==1 else round(split_u*extra)
    return dict(left=left,right=extra-left,extra=extra,share=share,planned_extra=planned_extra,extent=extent)


def _margin(image,t,r,b,donor,*,preplanned=None):
    """Add only paper outside the original pixels; never rescale label ink."""
    h,w=image.shape;d,light=_dark(image);c=image.astype(np.float32) if light else 255-image.astype(np.float32)
    if preplanned is not None:
        share=preplanned['share'];planned_extra=preplanned['planned_extra'];extent=preplanned['extent']
        extra=preplanned['extra'];left=preplanned['left'];right=preplanned['right']
        if extra<=0:return image,dict(left=0,right=0,donor=False,rule=False,extent_share=share,planned_extra=planned_extra)
        if w+extra>2560:raise ValueError('pre-margin width exceeds reserved margin budget')
    else:
        if not t or not b['margin']:return image,dict(left=0,right=0,donor=False,rule=False,extent_share=1.,planned_extra=0)
        shares=b.get('margin_shares',[.25,.5,.75,.95])
        share=float(shares[int(r.integers(0,len(shares)))])
        extent=label_extent(image)
        desired=max(0,(extent['x1']-extent['x0'])/max(.02,share)-w)
        planned_extra=max(0,round(desired*t*b['margin']))
        extra=min(2560-w,planned_extra)
        if extra<=0:return image,dict(left=0,right=0,donor=False,rule=False,extent_share=share,planned_extra=planned_extra)
        side=int(r.integers(0,3));left=extra if side==0 else 0 if side==1 else int(r.integers(0,extra+1))
        right=extra-left
    bg=float(np.percentile(c,85));noise=_photo_stats(_u8(c))['background_noise_255']
    paper=np.full((h,w+extra),bg,np.float32)
    texture=cv2.resize(r.normal(0,max(.2,noise),(4,max(3,(w+extra)//30))).astype(np.float32),(w+extra,h),interpolation=cv2.INTER_CUBIC)
    paper+=texture+r.normal(0,max(.15,noise),paper.shape)
    ghost=False;rule=False
    if donor is not None and r.random()<.75:
        dd=_dark(donor)[0];dd=np.fliplr(dd)
        tiled=np.tile(dd,(1,math.ceil((w+extra)/dd.shape[1])))[:,:w+extra]
        tiled=np.roll(tiled,int(r.integers(-15,16)),axis=0)
        ghost_image=cv2.GaussianBlur(tiled,(0,0),.8)
        paper-=ghost_image*r.uniform(.025,.09)*max(40.,float(np.percentile(c,85)-np.percentile(c,5)))
        ghost=True
    if r.random()<.45:
        rule_extent=max(left,right);offset=min(rule_extent-1,int(r.integers(1,6)))
        x=offset if left>=right else w+extra-1-offset
        paper[:,max(0,x):max(0,x)+1]-=r.uniform(15,70)*t;rule=True
    paper[:,left:left+w]=c
    out=_u8(paper)
    return (out if light else 255-out),dict(left=left,right=right,donor=ghost,rule=rule,extent_share=share,planned_extra=planned_extra,input_extent_share=extent['share'],output_extent_share=(extent['x1']-extent['x0'])/(w+extra))


def _raster_skew(image):
    d,_=_dark(image);_,_,s,cent=cv2.connectedComponentsWithStats((d>.5).astype(np.uint8),8)
    ids=np.flatnonzero((s[:,4]>=25)&(s[:,3]>=9));ids=ids[ids!=0]
    if len(ids)>=5:
        x=cent[ids,0];y=s[ids,1]+s[ids,3];use=abs(y-np.median(y))<8
        if use.sum()>=5 and np.ptp(x[use])>20:
            co=np.polyfit((x[use]-image.shape[1]/2)/max(32,image.shape[1]/2),y[use],2)
            return float(np.degrees(np.arctan(co[1]/(image.shape[1]/2))))
    return 0.


def _skew(image,target,*,v3=False):
    h,w=image.shape
    if v3:
        max_deg=min(1.6,math.degrees(math.atan(3.2/max(32.,w/2.))))
        target=float(np.clip(target,-max_deg,max_deg))
    current=_raster_skew(image);delta=target-current
    yy,xx=np.mgrid[:h,:w].astype(np.float32);bg=float(np.percentile(image,85))
    best=None
    fy,fx=np.nonzero(_guard_density(image)>.5)
    for _ in range(3):
        slope=math.tan(math.radians(delta));scale=1.;offset=0.
        if len(fy):
            for scale in (1.,.95,.9,.85):
                projected=fy*scale+slope*(fx-w/2)
                if np.ptp(projected)<=(h-4 if v3 else h-3):break
            lower=(1.5 if v3 else 1.)-float(projected.min())
            upper=(h-2.5 if v3 else h-2.)-float(projected.max())
            offset=float(np.clip(0.,lower,upper)) if lower<=upper else (lower+upper)/2
        sy=(yy-offset-slope*(xx-w/2))/scale
        out=cv2.remap(image,xx,sy,cv2.INTER_LINEAR,borderMode=cv2.BORDER_CONSTANT,borderValue=bg)
        actual=_raster_skew(out);loss=abs(actual-target)
        if best is None or loss<best[0]:best=(loss,out,(xx,sy),dict(vertical_scale=scale,vertical_shift=offset))
        delta+=target-actual
    return best[1],best[2],best[3]


def _menu(profile,v3=False):
    if profile=='margin_only':return ('margin',)
    return REAL_V3 if v3 and profile=='real_light' else PROFILES[profile]


def _margin_prob(calibration):
    return float(calibration.get('margin_prob',DEFAULT_MARGIN_PROB)) if isinstance(calibration,dict) else DEFAULT_MARGIN_PROB


def _draw_operations(r,profile,margin,v3=False,p_margin=DEFAULT_MARGIN_PROB):
    if not v3 and profile!='margin_only':
        menu=PROFILES[profile]
        if margin is False:menu=tuple(n for n in menu if n!='margin')
        elif margin is True and 'margin' not in menu:menu=(*menu,'margin')
        return list(r.choice(menu,size=int(r.integers(1,4)),replace=False))
    # Draw margin decision on the exact first RNG tick across margin_only, real_light, and scan_look.
    u_margin=float(r.random())
    if profile=='margin_only':
        margin_enabled=(margin is not False)
        return ['margin'] if (margin_enabled and u_margin<p_margin) else []
    margin_enabled=(margin is True) or (margin is None and profile=='scan_look')
    use_margin=bool(margin_enabled and u_margin<p_margin)
    base_menu=tuple(n for n in _menu(profile,True) if n!='margin')
    k=int(r.integers(1,3 if use_margin else 4))
    chosen=list(r.choice(base_menu,size=k,replace=False))
    if use_margin:chosen.append('margin')
    return chosen


def planned_margin(seed,epoch,line_id,occurrence,profile,margin=None,calibration=None):
    """Cheap deterministic width/donor planning; identical to the draw substream."""
    if profile not in ALL_PROFILES:return False
    return 'margin' in _draw_operations(np.random.default_rng(draw_seed(seed,epoch,line_id,occurrence)),
                                        profile,margin,is_v3(calibration),_margin_prob(calibration))


def needs_donor(seed,epoch,line_id,occurrence,profile,margin=None,calibration=None):
    """True when the planned draw uses training-pool donor pixels."""
    if profile not in ALL_PROFILES:return False
    v3=is_v3(calibration)
    ops=_draw_operations(np.random.default_rng(draw_seed(seed,epoch,line_id,occurrence)),
                         profile,margin,v3,_margin_prob(calibration))
    if not v3 and profile!='margin_only':return 'margin' in ops
    return bool(set(ops)&{'margin','showthrough','neighbor'})


def augment_profile(image, *,seed,epoch,line_id,occurrence=0,strength=1.,bounds=None,
                    label_ids=None,profile='scan_look',calibration=None,operations=None,geometry=True,
                    photometric=True,margin=None,donor_image=None,_readability_retry=0,_initial_strength=None):
    if profile not in ALL_PROFILES:raise ValueError('unknown augmentation profile')
    if not math.isfinite(strength) or not 0<=strength<=2:raise ValueError('strength must be in [0,2]')
    if strength==0:return image,dict(enabled=False,fallback=False)
    if image.ndim!=2 or image.shape[0]!=48 or image.dtype!=np.uint8 or not 64<=image.shape[1]<=2560:
        raise ValueError('expected H48 uint8 strip, width 64..2560')
    if margin is not None and type(margin) is not bool:raise ValueError('margin must be boolean')
    if donor_image is not None and (donor_image.ndim!=2 or donor_image.shape[0]!=48 or donor_image.dtype!=np.uint8):
        raise ValueError('expected H48 uint8 margin donor')
    b=validate_calibration(calibration)
    v3=is_v3(b);p_margin=_margin_prob(b)
    init_strength=strength if _initial_strength is None else _initial_strength
    amount=min(1.,strength);r=np.random.default_rng(draw_seed(seed,epoch,line_id,occurrence))
    chosen=_draw_operations(r,profile,margin,v3,p_margin) if operations is None else list(operations)
    allowed=({'margin'} if profile=='margin_only' else (set(_menu(profile,v3))|{'margin'}))
    if len(set(chosen))!=len(chosen) or any(n not in allowed for n in chosen):raise ValueError('invalid profile operations')
    if v3:
        # Place neighbour spill and margin strictly after ALL label-body operations and after readability check.
        chosen.sort(key=lambda n:(n in ('neighbor','margin'),n=='margin',STAGE[n]))
    else:
        chosen.sort(key=lambda n:(STAGE[n],n=='margin'))
    meta=dict(enabled=True,fallback=False,profile=profile,operations=[],redraws={})
    paired_margin=v3 and ('margin' in chosen)
    max_label_width=2560
    if paired_margin:
        margin_amount=min(1.,init_strength)
        r_margin=np.random.default_rng(draw_seed(seed,epoch,f'{line_id}|margin',occurrence))
        margin_opseed=int(r_margin.integers(0,2**63))
        margin_requested=margin_amount if operations is not None else float(r_margin.uniform(.35,.95))*margin_amount
        margin_bounds=dict(b,margin_shares=[min(b.get('margin_shares',[.25]))]) if operations is not None else b
        margin_rng=np.random.default_rng(margin_opseed)
        margin_plan=_plan_paired_margin(image,margin_requested,margin_rng,margin_bounds)
        margin_paper_seed=int(margin_rng.integers(0,2**63))
        max_label_width=2560-margin_plan['extra']
        def apply_paired_margin(strip_img):
            m_out,details=_margin(strip_img,margin_requested,np.random.default_rng(margin_paper_seed),margin_bounds,
                                  donor_image,preplanned=margin_plan)
            meta['margin']=details
            meta['operations'].append(dict(name='margin',requested=margin_requested,effective=margin_requested,
                                           identity=bool(np.array_equal(m_out,strip_img))))
            return m_out
    if profile=='margin_only':
        geometry=False;photometric=False
    severity=None
    if v3 and profile!='margin_only':
        severity=3 if operations is not None else int(r.choice(4,p=np.asarray(b['severity_weights'],dtype=float)))
        meta['severity']=severity;meta['readability_retry']=_readability_retry
        if severity==0:
            chosen=[n for n in chosen if n=='margin']
            photometric=False
    samples=b.get('base_samples')
    target=dict(samples[int(r.integers(0,len(samples)))]) if samples else dict(
        contrast_255=149.,paper_255=236.,sharpness=2.58,background_noise_255=.75,
        skew_deg=float(r.normal(0,.4)),source='default',period='unknown',line_id='default',width=image.shape[1])
    style=b.get('ink_sources',{}).get(target['source'],{})
    envelope=dict(b['real_light']) if v3 and profile=='real_light' else {}
    op_bounds={**b,**style,**envelope}
    out=image;guard=MarkGuard(image)
    geometry_strength=(strength*severity/3 if (v3 and profile!='margin_only') else strength)
    if geometry and geometry_strength>0:
        base=bounds or Strengths()
        if envelope:
            base=replace(base,blur_px=0.,noise_255=0.,contrast=0.,
                         stretch=envelope['stretch'] if bounds is None else min(base.stretch,envelope['stretch']),
                         shear=envelope['shear'] if bounds is None else min(base.shear,envelope['shear']),
                         shift_px=envelope['shift_px'] if bounds is None else min(base.shift_px,envelope['shift_px']),
                         curve_px=envelope['curve_px'],rotation_deg=envelope['rotation_deg'],
                         rotation_end_px=envelope['rotation_end_px'])
        else:
            base=replace(base,blur_px=0.,noise_255=0.,contrast=0.,
                         curve_px=b['curve_px'] if profile=='scan_look' else min(base.curve_px,b['curve_px']),
                         rotation_deg=0. if profile=='scan_look' else min(base.rotation_deg,b['rotation_deg']),
                         rotation_end_px=0. if profile=='scan_look' else min(base.rotation_end_px,b['rotation_end_px']))
        last_geom_reason='mark topology'
        for retry in range(5):
            candidate,g=_legacy_augment(image,seed=seed,epoch=epoch,line_id=line_id,occurrence=occurrence,
                strength=geometry_strength/(2**retry),bounds=base,label_ids=label_ids,_return_map=True)
            if g['fallback'] or candidate.shape[1]>max_label_width:
                last_geom_reason=g.get('reason','margin width cap') if g['fallback'] else 'margin width cap'
                if not v3:return image,dict(meta,fallback=True,reason=last_geom_reason)
                meta['redraws']['geometry']=meta['redraws'].get('geometry',0)+1
                continue
            maps=g.pop('_map');candidate,preserved=guard.resample(image,maps,candidate)
            g['mark_resampling_pixels']=preserved
            test=guard.warped(maps)
            if test.check(candidate):out=candidate;break
            last_geom_reason='mark topology'
            meta['redraws']['geometry']=meta['redraws'].get('geometry',0)+1
        else:g={'fallback':True,'reason':last_geom_reason}
        meta['geometry']=g;guard=MarkGuard(out)
        if profile=='scan_look':
            before=out
            skew_scale=(amount*severity/3) if v3 else amount
            for retry in range(5):
                eff_deg=float(target['skew_deg'])*skew_scale/(2**retry)
                candidate,maps,padding=_skew(before,eff_deg,v3=v3)
                meta['skew_padding']=padding
                candidate,preserved=guard.resample(before,maps,candidate)
                meta['skew_mark_resampling_pixels']=preserved
                meta['skew_target_deg']=float(target['skew_deg']);meta['skew_effective_deg']=eff_deg
                test=guard.warped(maps)
                if test.check(candidate):out=candidate;break
                meta['redraws']['skew']=meta['redraws'].get('skew',0)+1
            guard=MarkGuard(out)
    base_done=False
    def photo(before,guard_ref):
        photo_scale=(amount*severity/3) if v3 else amount
        for retry in range(5):
            candidate,p=_optical_base(before,target,np.random.default_rng(base_seed),photo_scale/(2**retry))
            if guard_ref.check(candidate):return candidate,p
            meta['redraws']['photometric_base']=meta['redraws'].get('photometric_base',0)+1
        return before,dict(fallback=True,target=target)
    base_seed=int(r.integers(0,2**63))
    for name in [*chosen,None]:
        if profile=='scan_look' and photometric and not base_done and (name is None or STAGE[name]>0 or (v3 and name in ('neighbor','margin'))):
            out,p=photo(out,guard);meta['photometric_base']=dict(p,source=target['source'],period=target['period'],sample=target['line_id'])
            guard=MarkGuard(out);base_done=True
        if v3 and profile!='margin_only' and (name is None or name in ('neighbor','margin')) and 'readability' not in meta:
            # Readability is checked strictly on label pixels, after all label-body ops and before neighbour spill or margin paper.
            ok,meta['readability']=readable(image,out,b['readability'])
            if not ok:
                if _readability_retry<READABILITY_RETRIES:
                    return augment_profile(image,seed=seed,epoch=epoch,line_id=line_id,occurrence=occurrence,
                        strength=strength/2,bounds=bounds,label_ids=label_ids,profile=profile,calibration=b,
                        operations=operations,geometry=geometry,photometric=photometric,margin=margin,
                        donor_image=donor_image,_readability_retry=_readability_retry+1,_initial_strength=init_strength)
                if paired_margin:
                    meta['operations']=[]
                    m_out=apply_paired_margin(image)
                    meta['protected_components']=MarkGuard(m_out).marks
                    return m_out,dict(meta,fallback=False,label_fallback=True,reason='readability')
                return image,dict(meta,fallback=True,reason='readability')
        if name is None:continue
        if name=='margin' and paired_margin:
            out=apply_paired_margin(out);guard=MarkGuard(out)
            continue
        lo,hi=((.35,.95) if (name=='margin' and profile=='margin_only')
               else SEVERITY_BANDS[severity] if (v3 and profile!='margin_only')
               else (.2,1))
        opseed=int(r.integers(0,2**63));requested=float(r.uniform(lo,hi))*amount
        if operations is not None:requested=amount
        before=out
        if name=='margin':
            margin_bounds=dict(b,margin_shares=[min(b.get('margin_shares',[.25]))]) if operations is not None else b
            out,details=_margin(before,requested,np.random.default_rng(opseed),margin_bounds,donor_image)
            meta['margin']=details;guard=MarkGuard(out)
            meta['operations'].append(dict(name=name,requested=requested,effective=requested,identity=bool(np.array_equal(out,before))))
            continue
        for retry in range(5):
            effective=requested/(2**retry)
            factor=.35 if profile=='real_light' else 1.
            if name=='stroke' and profile=='real_light':factor=.3
            if v3:factor=1.
            test=guard;use_local_bg=bool(v3 and name in LOCAL_BG_OPS)
            if name=='grid':
                candidate,maps=_grid(before,effective*factor,np.random.default_rng(opseed),op_bounds,v3=v3)
                candidate,preserved=guard.resample(before,maps,candidate)
                test=guard.warped(maps)
            else:
                candidate=_operation(before,name,effective*factor,np.random.default_rng(opseed),op_bounds,v3=v3,donor=donor_image)
            if test.check(candidate,local_bg=use_local_bg):out=candidate;break
            meta['redraws'][name]=meta['redraws'].get(name,0)+1
        else:effective=0.;out=before
        guard=MarkGuard(out)
        meta['operations'].append(dict(name=name,requested=requested,effective=effective,
                                       identity=bool(np.array_equal(out,before))))
    meta['protected_components']=guard.marks
    return out,meta
