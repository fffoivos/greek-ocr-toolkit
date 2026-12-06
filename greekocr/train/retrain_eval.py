"""Shared during/end scorer. Strict NFD CER; S1 letter/AB semantics.

Inside-label = whole edit count minus rapidfuzz insert editops whose reference
position is 0 or len(reference), exactly S1 analysis_width/analyse.py:285-300.
It is not free substring alignment and does not discard substitutions/deletions.
"""
import json
from collections import Counter,defaultdict
from pathlib import Path
import unicodedata as ud
from rapidfuzz.distance import Levenshtein
import torch
from .longdata import DrawDataset,loader
from .eval_cer import evaluate as corpus_evaluate
from .longrun import atomic_json
from .train import rng_state,restore_rng


def line_metrics(ref,hyp):
    ops=Levenshtein.editops(ref,hyp)
    edge=sum(tag=='insert' and i in (0,len(ref)) for tag,i,j in ops)
    def streams(text):
        bases=[];marks=[]
        for c in ud.normalize('NFD',text or ''):
            if ud.category(c).startswith('L'):bases.append(c.casefold());marks.append('')
            elif ud.category(c).startswith('M') and marks:marks[-1]+=c
        return bases,marks
    a,am=streams(ref);b,bm=streams(hyp);aligned=accent=breathing=ab=0
    for tag,i,u,j,v in Levenshtein.opcodes(a,b):
        if tag!='equal':continue
        for k in range(i,u):
            aligned+=1
            av=sorted(c for c in am[k] if c in '\u0300\u0301\u0342')!=sorted(c for c in bm[j+k-i] if c in '\u0300\u0301\u0342')
            bv=sorted(c for c in am[k] if c in '\u0313\u0314')!=sorted(c for c in bm[j+k-i] if c in '\u0313\u0314')
            accent+=av;breathing+=bv;ab+=av or bv
    return dict(characters=len(ref),edits=len(ops),inside_edits=len(ops)-edge,edge_insertions=edge,
                letters=len(a),letter_edits=Levenshtein.distance(a,b),aligned_letters=aligned,
                accent_errors=accent,breathing_errors=breathing,ab_errors=ab,exact=int(ref==hyp),lines=1)


def inference_dtype(cfg):
    if cfg.get('inference_precision')!='bf16_cuda_fp32_cpu':raise ValueError('explicit inference precision required')
    return torch.bfloat16 if torch.device(cfg['device']).type=='cuda' else None


class UnicodeReference:
    def decode(self,ids):return ''.join(chr(int(c)) for c in ids)


PANELS=('harvest_dev','seal04_dev','validation','eleni_validation','digital_validation')


def validate_manifest(manifest,cfg):
    if cfg.get('evaluation_phase')=='old_eleni':
        if set(manifest['panels'])!={'harvest_dev','seal04_dev','eleni_validation'}:
            raise ValueError('old_eleni selection requires pooled dev + Eleni only')
        if manifest.get('pending_panels')!=['digital_validation']:
            raise ValueError('old_eleni manifest must disclose pending digital validation')


def eleni_scoring_sample(store,target=30000,seed=20261119):
    """Fixed proportional (year,sitting) sample; independent of model/run seed."""
    from .retrain_data import quotas,canonical
    groups=defaultdict(list)
    for i,row in enumerate(store.rows('eleni_validation')):
        if row.get('year') is None or not row.get('sitting'):raise ValueError('Eleni scoring needs year/sitting')
        groups[str(row['year']),str(row['sitting'])].append((i,row['line_id']))
    total=sum(map(len,groups.values()))
    if not total:raise ValueError('missing Eleni validation')
    target=min(target,total);q=quotas(target,{k:len(v)/total for k,v in groups.items()})
    return sorted(i for k,rows in groups.items() for i,_ in sorted(rows,key=lambda r:canonical([seed,r[1]]))[:q[k]])


def final_panels(store,cfg):
    if cfg.get('evaluation_phase')=='old_eleni':
        if any(not store.count(p) for p in PANELS[:-1]):raise ValueError('missing old/Eleni final panel')
        panels={p:None for p in PANELS[:-1]}
    else:panels={p:None for p in PANELS if store.count(p)}
    if cfg.get('scoring_policy')=='fixed-endpoint-v1' and not cfg.get('full_eleni_validation'):
        panels['eleni_validation']=eleni_scoring_sample(store,cfg.get('routine_eleni_lines',30000),cfg.get('scoring_seed',20261119))
    if cfg.get('needs_digital') and not store.count('digital_validation'):raise ValueError('missing digital final panel')
    return panels


def evaluate(model,store,panels,codec,cfg,out):
    """panels: {panel: [ordinals] or null for full}; never accepts test panels.

    Scores in bounded chunks through the maintained evaluator, preserving RNG.
    Writes every reference, prediction, source, script, identity and denominator.
    """
    from types import SimpleNamespace
    from .model import model_output_stride
    output_stride = model_output_stride(model)
    out=Path(out);out.parent.mkdir(parents=True,exist_ok=True)
    saved=rng_state();mode=model.training;agg=defaultdict(Counter)
    try:
        with out.open('w') as stream:
            for panel,indices in panels.items():
                if panel not in ('harvest_dev','seal04_dev','validation','eleni_validation','digital_validation'):raise ValueError('evaluation panel forbidden: '+panel)
                n=store.count(panel)
                if not n:raise ValueError('missing evaluation panel '+panel)
                if indices is None:indices=range(n)
                for start in range(0,len(indices),128):
                    rows=[dict(store.row(panel,i),_component=0,_pool_index=i) for i in indices[start:start+128]]
                    # Always hand the shared scorer literal reference codepoints;
                    # output decoding still uses the common training codec.
                    rows=[dict(r,label_ids=r.get('reference_codepoints') or [ord(c) for c in codec.decode(r['label_ids'])]) for r in rows]
                    ds=DrawDataset(rows,store,bounded=True)
                    batches,sampler=loader(ds,cfg['batch_size'],shuffle=False,pack=False,output_stride=output_stride)
                    cursor=iter(rows[i] for batch in sampler for i in batch)
                    def callback(ref,hyp,edits):
                        row=next(cursor)
                        if ref!=UnicodeReference().decode(row['label_ids']):raise ValueError('per-line identity/reference mismatch')
                        m=line_metrics(ref,hyp)
                        if edits!=m['edits']:raise ValueError('scorer distance disagreement')
                        from .retrain_scripts import script_group
                        try:group=script_group(row,panel)
                        except ValueError:group='unrecorded'
                        keys=[panel,panel+'/script_group/'+group,
                              panel+'/script_group_source/'+group+'/'+str(row.get('source_dataset','unrecorded')),panel+'/source/'+str(row.get('source_dataset','unrecorded')),
                              panel+'/script_source/'+str(row.get('script_class','unrecorded'))+'/'+str(row.get('source_dataset','unrecorded')),
                              panel+'/script/'+str(row.get('script_class','unrecorded'))]
                        if panel=='digital_validation':keys+=['digital_validation/route/'+row['route']]
                        if panel in ('harvest_dev','seal04_dev'):keys+=['pooled_dev']
                        if panel in ('harvest_dev','seal04_dev','validation') and row.get('script_class')=='greek_mono':keys+=['v05_single_accent',panel+'/single_accent']
                        for key in keys:agg[key].update(m)
                        stream.write(json.dumps(dict(panel=panel,line_id=row['line_id'],source=row.get('source_dataset'),
                            script_class=row.get('script_class'),script_detail=row.get('script_detail'),script_group=group,year=row.get('year'),sitting=row.get('sitting'),
                            document=row.get('document'),source_doc_id=row.get('source_doc_id'),book_id=row.get('book_id'),route=row.get('route'),
                            image_sha256=row.get('image_sha256'),raster_version=row.get('raster_version'),inference_precision='bf16' if inference_dtype(cfg) else 'fp32',reference=ref,prediction=hyp,**m),ensure_ascii=False)+'\n')
                    corpus_evaluate(model,batches,codec,torch.device(cfg['device']),line_callback=callback,reference_codec=UnicodeReference(),amp_dtype=inference_dtype(cfg))
        result={}
        for key,c in agg.items():
            result[key]=dict(c,cer=c['edits']/max(1,c['characters']),inside_cer=c['inside_edits']/max(1,c['characters']),
                letter_error=c['letter_edits']/max(1,c['letters']),mark_error=c['ab_errors']/max(1,c['aligned_letters']))
        total=sum(v['edits'] for k,v in agg.items() if '/' not in k and k in panels)
        chars=sum(v['characters'] for k,v in agg.items() if '/' not in k and k in panels)
        result['inference_precision']='bf16' if inference_dtype(cfg) else 'fp32'
        result['selection']={'edits':total,'characters':chars,'cer':total/max(1,chars)}
        atomic_json(out.with_suffix('.summary.json'),result);return result
    finally:model.train(mode);restore_rng(saved)


def fixed_subset(path, *, target=2000,seed=20261118,allow_missing_digital=False):
    """Proportional source / (year,sitting) / route, stable hash within strata."""
    from .retrain_data import IndexedStore,quotas,canonical
    store=IndexedStore(path);panels={}
    for names in (('harvest_dev','seal04_dev'),('eleni_validation',),('digital_validation',)):
        groups=defaultdict(list)
        for panel in names:
            for i,row in enumerate(store.rows(panel)):
                stratum=(str(row.get('year')),str(row.get('sitting'))) if panel=='eleni_validation' else (str(row['route']),) if panel=='digital_validation' else (str(row.get('source_dataset')),)
                groups[stratum].append((panel,i,row['line_id']))
        total=sum(map(len,groups.values()))
        if not total and names==('digital_validation',) and allow_missing_digital:continue
        if total<target:raise ValueError('evaluation panel too small for fixed subset')
        q=quotas(target,{k:len(v)/total for k,v in groups.items()})
        for k,rows in sorted(groups.items()):
            for panel,i,_ in sorted(rows,key=lambda r:canonical([seed,r[2]]))[:q[k]]:panels.setdefault(panel,[]).append(i)
    for values in panels.values():values.sort()
    store.close();return dict(seed=seed,panels=panels,lines=sum(map(len,panels.values())),pending_panels=['digital_validation'] if 'digital_validation' not in panels else [],
        selection_metric='micro_whole_line_cer',selection_parts=['pooled_dev','eleni_validation']+(['digital_validation'] if 'digital_validation' in panels else []))


def main():
    """Score a retained endpoint separately; default panels never include test."""
    import argparse
    from .retrain_data import IndexedStore
    from .retrain_identity import checked_store,file_sha
    from .cer import load_codec
    from . import train as legacy
    p=argparse.ArgumentParser();p.add_argument('--store',required=True);p.add_argument('--checkpoint',required=True)
    p.add_argument('--out',required=True);p.add_argument('--device',default='cpu');p.add_argument('--store-receipt')
    p.add_argument('--full-eleni-validation',action='store_true');a=p.parse_args()
    state=torch.load(a.checkpoint,map_location='cpu',weights_only=False);binding=state['binding']
    digest=checked_store(a.store,a.store_receipt)['store_sha256'] if a.store_receipt else file_sha(a.store)
    if digest!=binding['store_sha256']:raise ValueError('scoring store differs from checkpoint')
    codec_path=Path(a.checkpoint).parent/'codec.json'
    if file_sha(codec_path)!=binding['codec_sha256']:raise ValueError('scoring codec differs from checkpoint')
    codec=load_codec(str(codec_path));cfg=dict(binding['config'],device=a.device,full_eleni_validation=a.full_eleni_validation)
    legacy._runtime();legacy.deterministic_setup(cfg['seed'])
    from .model import build_from_config
    model=build_from_config(cfg,codec,training=False)
    model.load_state_dict(state['model']);model.to(a.device);store=IndexedStore(a.store)
    try:evaluate(model,store,final_panels(store,cfg),codec,cfg,a.out)
    finally:store.close()

if __name__=='__main__':main()
