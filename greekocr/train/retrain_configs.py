"""One disclosure table for the November retraining programme. No launch defaults."""
import argparse
import copy
import json
from pathlib import Path

DIGITAL = {'old_real':.25, 'eleni':.25, 'synthetic':.25, 'digital':.25}
ZERO = {'old_real':.5, 'synthetic':.5}
BASE = {'old_real': .25, 'eleni': .25, 'synthetic': .5}
# PLAN §5 lists families, not literal numbers. This is the frozen T0 numbering.
TABLE = [
 ('base-seed0','short',BASE,{}), ('base-seed1','short',BASE,{'seed':1}),
 ('base-seed2','short',BASE,{'seed':2}), ('base-lr-low','short',BASE,{'peak_lr':.001}),
 ('base-lr-high','short',BASE,{'peak_lr':.002}),
 ('released-fixed','short',{'old_real':.5,'synthetic':.5},{'synthetic_mode':'fixed'}),
 ('old-only','short',{'old_real':1.},{}),
 ('old-eleni','short',{'old_real':.5,'eleni':.5},{}),
 ('eleni-only','short',{'eleni':1.},{}),
 ('base-digital300k','short',{'old_real':.25,'eleni':.25,'synthetic':.25,'digital':.25},{}),
 ('digital-replaces-synthetic','short',{'old_real':.25,'eleni':.25,'digital':.5},{}),
 ('eleni300k','middle',BASE,{'eleni_subset':'300000'}),
 ('eleni-all','middle',BASE,{'eleni_subset':'all'}),
 ('digital1m','middle',{'old_real':.25,'eleni':.25,'synthetic':.25,'digital':.25},{'digital_subset':'1000000'}),
 ('digital-all','middle',{'old_real':.25,'eleni':.25,'synthetic':.25,'digital':.25},{'digital_subset':'all'}),
 ('real-light','short',DIGITAL,{'augmentation':'real'}),
 ('scan-look','short',DIGITAL,{'augmentation':'scan'}),
 ('both','short',DIGITAL,{'augmentation':'both'}),
 ('both-margin','short',DIGITAL,{'augmentation':'margin'}),
 ('best-augmentation-middle','middle',DIGITAL,{'decision_required':'augmentation'}),
 ('base-long','long',BASE,{}),
 ('best-augmentation-long','long',DIGITAL,{'decision_required':'augmentation'}),
 ('released-fixed-long','long',{'old_real':.5,'synthetic':.5},{'synthetic_mode':'fixed'}),
 ('steady-finish','middle',BASE,{'schedule':'steady_finish'}),
]
LENGTHS = {'short':5000*256,'middle':15000*256,'long':50000*256,'stability':500*256}


def config(name, length, shares, changes=None, *, calibration=None):
    c = dict(programme='retrain-t0', name=name, line_draws=LENGTHS[length], length=length,
             pools=copy.deepcopy(shares), seed=0, data_seed=20261118, peak_lr=.001557039425821051,
             reference_batch_size=256, batch_size=None, num_workers=None, beta1=.9276696010439821,
             beta2=.999, weight_decay=.025859000361282754, clip=5., schedule='warmup_cosine',
             warmup_line_draws=min(2000*256,LENGTHS[length]//10), floor_ratio=.001,
             finish_line_draws=6198*256, eleni_subset='1000000', digital_subset='300000',
             synthetic_mode='fresh', fresh_period_line_draws=1586454, augmentation='off', augmentation_mix={},
             augmentation_ranges=calibration or {}, cache_bytes=4<<20, prefetch_batches=2,
             durable_every=100, evaluation_fraction=.05, selection_metric='micro_whole_line_cer',
             eval_manifest='evaluation.json', subset_manifest='subsets.json', fresh_manifest='fresh-epochs.json',
             accepted_generator='ACCEPTED_GENERATOR.json',
             removal_receipt='parliament-replaced.json' if 'eleni' in shares else 'overlap.json',
             eleni_text_rule_flags=True, inference_precision='bf16_cuda_fp32_cpu', model='compact-x1', device='cuda')
    c.update(changes or {})
    aug = c['augmentation']
    if aug in ('real','both','margin'):
        for p in ('old_real','eleni'):
            c['augmentation_mix'][p]={'profile':'real_light','strength':.5,'margin':aug=='margin'}
    if aug in ('scan','both','margin'):
        for p in ('digital',):
            c['augmentation_mix'][p]={'profile':'scan_look','strength':1.,'margin':aug=='margin'}
    c['subset_ids']={p: f'{p}-{c[p+"_subset"]}.ids.txt.gz' for p in ('eleni','digital') if p in shares}
    c['removal_policy']=(changes or {}).get('removal_policy','parliament-replaced' if 'eleni' in shares else 'overlap')
    c['removal_receipt']=c['removal_policy']+'.json'
    return c


def all_configs(calibration=None):
    result=[config(f'{i:02d}-{name}',length,shares,changes,calibration=calibration)
            for i,(name,length,shares,changes) in enumerate(TABLE,1)]
    result.append(config('stability','stability',BASE,{'peak_lr':2*.001557039425821051},calibration=calibration))
    # Selection is intentionally deferred; these are templates, never silent choices.
    for i in range(1,3):
        result.append(config(f'middle-repeat-{i}','middle',BASE,
            {'decision_required':'mix','template':True},calibration=calibration))
    result.append(config('middle-quarter-wd','middle',BASE,
        {'weight_decay':.025859000361282754/4,'template':True},calibration=calibration))
    for name,length,shares,changes in [
        ('zero-eleni-short','short',ZERO,{'removal_policy':'parliament-replaced'}),
        ('base-middle','middle',BASE,{}),
        ('zero-eleni-middle','middle',ZERO,{'removal_policy':'parliament-replaced'}),
        ('digital300k-middle','middle',DIGITAL,{}),
        ('released-fixed-middle','middle',ZERO,{'synthetic_mode':'fixed'}),
        ('digital300k-long','long',DIGITAL,{})]:
        result.append(config(name,length,shares,changes,calibration=calibration))
    return result


def validate(c, launch=False):
    import math
    if c.get('programme')!='retrain-t0':raise ValueError('programme')
    if not c['pools'] or set(c['pools'])-{'old_real','eleni','synthetic','digital'}:raise ValueError('pools')
    if any(not math.isfinite(v) or v<=0 for v in c['pools'].values()) or not math.isclose(sum(c['pools'].values()),1):raise ValueError('shares')
    if c['line_draws']<=0 or c['schedule'] not in ('warmup_cosine','steady_finish'):raise ValueError('schedule/length')
    if not 0<c['peak_lr']<1 or not 0<c['floor_ratio']<=1:raise ValueError('rate')
    if c.get('inference_precision')!='bf16_cuda_fp32_cpu':raise ValueError('inference precision')
    if c['synthetic_mode'] not in ('fresh','fixed'):raise ValueError('synthetic mode')
    if 'width_window_batches' in c and (not isinstance(c['width_window_batches'],int) or c['width_window_batches']<1):raise ValueError('width window')
    if 'warmup_updates' in c and (not isinstance(c['warmup_updates'],int) or c['warmup_updates']<0):raise ValueError('warmup updates')
    if c.get('evaluation_phase','available') not in ('available','old_eleni'):raise ValueError('evaluation phase')
    if c['augmentation_mix'].get('synthetic'):raise ValueError('synthetic has accepted generator degradation only')
    if any(v['profile']=='scan_look' and p!='digital' for p,v in c['augmentation_mix'].items()):raise ValueError('scan_look is digital only')
    from .scan_augment import validate_source_profiles,validate_calibration
    validate_source_profiles(c['augmentation_mix'])
    if c.get('augmentation_ranges'):validate_calibration(c['augmentation_ranges'])
    if c.get('max_padded_pixels') is not None and (not isinstance(c['max_padded_pixels'],int) or c['max_padded_pixels']<48*(2560+128)):
        raise ValueError('max_padded_pixels must fit the widest padded line')
    if c.get('loader','background') not in ('background','torch'):raise ValueError('loader')
    if c.get('training_precision','bf16') not in ('bf16','fp32'):raise ValueError('training precision')
    if c.get('ctc_device','cpu') not in ('cpu','cuda'):raise ValueError('CTC device')
    if c.get('width_mult',1.) not in (1.,1.5,2.):raise ValueError('model width')
    if 'arch' in c or 'arch_spec' in c or 'output_stride' in c:
        from .model import ARCH_CHOICES, assert_wp_a_rf, cfg_output_stride, normalize_arch_spec
        from .export import T1_CODEC_SHA256
        arch = c.get('arch', 'compact')
        if arch not in ARCH_CHOICES:
            raise ValueError('unknown arch: ' + str(arch))
        # Always verify explicit output_stride agrees with arch / arch_spec (H5)
        cfg_output_stride(c)
        if arch.startswith('t18_') or c.get('arch_spec') is not None:
            spec = normalize_arch_spec(arch, c.get('arch_spec'))
            assert_wp_a_rf(spec)
            if arch == 't18_c3' and not spec.get('inter_ctc_base'):
                raise ValueError('named arch=t18_c3 cannot disable inter_ctc_base via arch_spec')
            if launch:
                if not c.get('require_store_codec') or c.get('expected_codec_sha256') != T1_CODEC_SHA256:
                    raise ValueError('T18 launch config must pin require_store_codec=True and T1 278-class codec SHA')
                if not c.get('eval_checkpoint_weights_only'):
                    raise ValueError('T18 launch config must enable eval_checkpoint_weights_only=True')
                if spec.get('inter_ctc_base') and (
                    c.get('ctc_device') != 'cuda'
                    or not c.get('allow_nondeterministic_ctc')
                    or str(c.get('device', 'cuda')) != 'cuda'
                ):
                    raise ValueError('T18 C3 (inter_ctc_base) launch config requires device=cuda and scoped CUDA CTC')
    if c.get('script_shares') is not None:
        from .retrain_scripts import validate_script_config
        validate_script_config(c)
        if launch and c.get('needs_digital') and not c.get('digital_ready'):raise ValueError('needs_digital: not admitted yet')
    if launch:
        if c.get('decision_required'):raise ValueError('unfilled decision: '+c['decision_required'])
        if not isinstance(c['batch_size'],int) or c['batch_size']<1 or not isinstance(c['num_workers'],int) or c['num_workers']<0:raise ValueError('set batch_size and num_workers at launch')
    return c


def generate(out, calibration=None):
    out=Path(out);out.mkdir(parents=True,exist_ok=True)
    configs=all_configs(calibration);names={c['name'] for c in configs}
    for f in out.glob('*.json'):
        if f.stem not in names and json.loads(f.read_text()).get('programme')=='retrain-t0':f.unlink()
    for c in configs:
        validate(c);(out/(c['name']+'.json')).write_text(json.dumps(c,indent=2,ensure_ascii=False)+'\n')


def main():
    p=argparse.ArgumentParser();p.add_argument('--out',required=True);p.add_argument('--calibration')
    a=p.parse_args();generate(a.out,json.loads(Path(a.calibration).read_text())['ranges'] if a.calibration else None)
if __name__=='__main__':main()
