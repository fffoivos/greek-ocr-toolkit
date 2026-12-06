"""Content-bound completion and verify-once store receipts (no torch import)."""
import hashlib
import json
import math
from pathlib import Path
import sqlite3


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()


def file_sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(8<<20),b''):h.update(block)
    return h.hexdigest()


def code_identity(root=None):
    root=Path(root) if root else Path(__file__).parents[1]
    return {str(p.relative_to(root)):file_sha(p) for folder in (root/'train',root/'ops/icarus')
            for p in sorted(folder.rglob('*.py')) if not p.name.startswith('._')}


def stat_identity(path):
    p=Path(path).resolve(strict=True);s=p.stat()
    return dict(path=str(p),bytes=s.st_size,mtime_ns=s.st_mtime_ns)


def cheap_probe(path):
    """Bounded byte samples plus SQLite schema/count/index probes, read-only.

    This detects common corruption/replacement cheaply; it is not a full digest.
    Changing unsampled bytes while deliberately restoring mtime needs a new full
    verification. Immutable inputs and explicit periodic verification remain policy.
    """
    p=Path(path);size=p.stat().st_size;h=hashlib.sha256();block=65536
    with p.open('rb') as stream:
        for offset in sorted({0,max(0,size//2-block//2),max(0,size-block)}):
            stream.seek(offset);h.update(str(offset).encode());h.update(stream.read(block))
    with sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True) as db:
        db.execute('PRAGMA cache_size=-1024');db.execute('PRAGMA mmap_size=0')
        schema=db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        # Membership count/min/max use its covering primary index; no PNG scan.
        members=db.execute('SELECT pool,count(*),min(ordinal),max(ordinal) FROM members GROUP BY pool ORDER BY pool').fetchall()
        first=db.execute('SELECT id,metadata FROM lines ORDER BY id LIMIT 1').fetchone()
        last=db.execute('SELECT id,metadata FROM lines ORDER BY id DESC LIMIT 1').fetchone()
    return dict(sample_sha256=h.hexdigest(),schema=digest(schema),members=members,
                edge_metadata=digest([first,last]))


def verify_store_once(path,receipt,expected_sha256=None):
    """Run in a processor job when creating an immutable snapshot receipt."""
    p=Path(path);before=stat_identity(p);actual=file_sha(p)
    if expected_sha256 is not None and actual!=expected_sha256:raise ValueError('store full digest mismatch')
    probe=cheap_probe(p)
    if before!=stat_identity(p):raise ValueError('store changed during verification')
    r=dict(schema='gocr-store-receipt-v1',**before,store_sha256=actual,probe=probe)
    # Convert SQL tuples to the JSON wire form used on readback.
    r=json.loads(json.dumps(r));r['receipt_id']=digest(r)
    from .longrun import atomic_json
    atomic_json(Path(receipt),r)
    return r


def checked_store(path,receipt):
    """No full-store hashing here. Receipt identity, stat, and bounded probe only."""
    r=json.loads(Path(receipt).read_text());body={k:v for k,v in r.items() if k!='receipt_id'}
    if r.get('schema')!='gocr-store-receipt-v1' or r.get('receipt_id')!=digest(body):raise ValueError('store receipt identity mismatch')
    if any(r.get(k)!=v for k,v in stat_identity(path).items()):raise ValueError('store path/size/mtime changed; full verification required')
    probe=json.loads(json.dumps(cheap_probe(path)))
    if r.get('probe')!=probe:raise ValueError('store consistency probe changed; full verification required')
    return r


RUNTIME_ENVIRONMENT = {
    'OMP_NUM_THREADS':'1', 'OPENBLAS_NUM_THREADS':'1', 'MKL_NUM_THREADS':'1',
    'VECLIB_MAXIMUM_THREADS':'1', 'CUBLAS_WORKSPACE_CONFIG':':4096:8',
    'HUGETLB_ELFMAP':'no', 'TOKENIZERS_PARALLELISM':'false',
    'PYTORCH_CUDA_ALLOC_CONF':'expandable_segments:True',
    'LD_LIBRARY_PATH':None, 'LD_PRELOAD':None, 'PYTORCH_ALLOC_CONF':None,
    'NVIDIA_TF32_OVERRIDE':None, 'TORCH_ALLOW_TF32_CUBLAS_OVERRIDE':None,
}


def ctc_scope(cfg):
    return 'ctc-only' if cfg.get('ctc_device')=='cuda' and cfg.get('allow_nondeterministic_ctc') else 'strict'


def block_a_runtime(cfg):
    # Effective settings observed in the original T4 rehearsal.
    return dict(cudnn_tf32=True,matmul_tf32=False,matmul_precision='highest',
                cublas_workspace=':4096:8',deterministic=True,deterministic_warn_only=False,
                cudnn_deterministic=True,cudnn_benchmark=False,threads=1,interop_threads=1,
                ctc_device=cfg.get('ctc_device','cpu'),ctc_scope=ctc_scope(cfg),
                environment=dict(RUNTIME_ENVIRONMENT))


def numerical_runtime(runtime):
    return {key:runtime[key] for key in block_a_runtime({})}


def check_numerical_runtime(cfg,runtime):
    expected=cfg['numerical_runtime']
    observed=numerical_runtime(runtime)
    differences={key:dict(expected=expected.get(key),observed=value)
                 for key,value in observed.items() if key not in expected or expected[key]!=value}
    if differences or set(expected)!=set(observed):
        raise ValueError('numerical runtime differs from frozen contract: '+json.dumps(differences,sort_keys=True))


def experiment_identity(binding):
    """The expected scientific/deployment identity, independent of physical host."""
    c=binding['config']
    keys=('config','store_sha256','evaluation_sha256','codec_sha256','code','inference_precision')
    result={k:binding[k] for k in keys}
    if 'numerical_runtime' in c:
        result['numerical_runtime']=(numerical_runtime(binding['runtime']) if 'runtime' in binding
                                     else c['numerical_runtime'])
    for name in (c['removal_receipt'],c['subset_manifest'],'inputs.json'):
        if name in binding:result[name]=binding[name]
    if c.get('script_shares') is not None:result[c['script_index']]=binding[c['script_index']]
    result['pool_draw_order']=list(c['pools'])
    result['expected_final_update']=None if c.get('max_padded_pixels') else math.ceil(c['line_draws']/c['batch_size'])
    if c.get('max_padded_pixels'):result['update_count_policy']='deterministic-padded-pixel-budget'
    result['evaluator_sha256']=binding['code']['train/retrain_eval.py']
    return result


def expected_identity(store,cfg,receipt,*,root=None):
    r=checked_store(store,receipt);folder=Path(store).parent
    binding=dict(config=cfg,store_sha256=r['store_sha256'],evaluation_sha256=file_sha(folder/cfg['eval_manifest']),
                 codec_sha256=file_sha(folder/'codec.json'),code=code_identity(root),
                 inference_precision='bf16' if cfg['device'].startswith('cuda') else 'fp32')
    for name in (cfg['removal_receipt'],cfg['subset_manifest'],'inputs.json'):binding[name]=file_sha(folder/name)
    if cfg.get('script_shares') is not None:
        from .retrain_scripts import validate_index_source
        validate_index_source(folder/cfg['script_index'],r['store_sha256'])
        binding[cfg['script_index']]=file_sha(folder/cfg['script_index'])
    return experiment_identity(binding)


COMPLETION_FILES=('binding.json','config.json','codec.json','last-per-line.jsonl','last-per-line.summary.json',
                  'best-per-line.jsonl','best-per-line.summary.json','last.pt','best.pt','final.pt')


def completion_files(cfg,*,best_step=None,last_step=None):
    if cfg.get('scoring_policy')=='fixed-endpoint-v1' and not cfg.get('score_best_full') and best_step!=last_step:
        return tuple(n for n in COMPLETION_FILES if not n.startswith('best-per-line'))
    return COMPLETION_FILES


def completion_record(out,binding,summary):
    out=Path(out);identity=experiment_identity(binding)
    if (identity['expected_final_update'] is not None and summary['step']!=identity['expected_final_update']) or summary['step']<=0 or summary['draws']!=binding['config']['line_draws']:
        raise ValueError('incomplete training cannot produce completion record')
    return dict(summary,schema='gocr-completion-v2',experiment_id=digest(identity),identity=identity,
                binding_sha256=digest(binding),artifacts={n:dict(bytes=(out/n).stat().st_size,sha256=file_sha(out/n)) for n in completion_files(binding['config'],best_step=(summary.get('best') or {}).get('step'),last_step=summary['step'])})


def valid_completion(out,expected,*,check_weights=False):
    """Reject missing/stale/unbound records. Small scoring artifacts are hashed.

    Full weight hashes are used for custody/restore checks; routine admission
    compares their sizes to avoid repeated model reads. All identities and the
    expected final update must still match exactly.
    """
    out=Path(out)
    try:
        r=json.loads((out/'complete.json').read_text());binding=json.loads((out/'binding.json').read_text())
        if r.get('schema')!='gocr-completion-v2':return False
        if r.get('identity')!=expected or r.get('experiment_id')!=digest(expected):return False
        if r.get('binding_sha256')!=digest(binding) or experiment_identity(binding)!=expected:return False
        if json.loads((out/'config.json').read_text())!=expected['config']:return False
        if file_sha(out/'codec.json')!=expected['codec_sha256']:return False
        if (expected['expected_final_update'] is not None and r.get('step')!=expected['expected_final_update']) or r.get('step',0)<=0 or r.get('draws')!=expected['config']['line_draws']:return False
        if set(r.get('artifacts',{}))!=set(completion_files(expected['config'],best_step=(r.get('best') or {}).get('step'),last_step=r['step'])):return False
        for n,a in r['artifacts'].items():
            p=out/n
            if p.stat().st_size!=a['bytes']:return False
            if (check_weights or p.suffix!='.pt') and file_sha(p)!=a['sha256']:return False
        return True
    except (OSError,ValueError,KeyError,TypeError):return False


def validate_resume(out,checkpoint,expected=None):
    """Read-only companion-file check, before submission or legacy continuation."""
    import torch
    out=Path(out);state=torch.load(checkpoint,map_location='cpu',weights_only=False)
    if state.get('schema')=='T18-eval-weights-v1':
        raise ValueError('refusing to resume from weights-only eval checkpoint (T18-eval-weights-v1)')
    if expected is not None and experiment_identity(state['binding'])!=expected:raise ValueError('resume checkpoint identity mismatch')
    curve=out/'curves.jsonl'
    if not curve.exists() or curve.stat().st_size<state['curve_bytes']:raise ValueError('resume curves missing or shorter than checkpoint boundary')
    if state.get('best') and not (out/'best.pt').exists():raise ValueError('resume best.pt companion missing')
    ledger=out/'draw-ledger.sqlite'
    if not ledger.exists():raise ValueError('resume draw ledger missing')
    with sqlite3.connect(ledger.resolve().as_uri()+'?mode=ro',uri=True) as db:
        for table,field in [('seen_lines','distinct_lines'),('seen_groups','distinct_groups')]:
            actual=dict(db.execute(f'SELECT pool,count(*) FROM {table} WHERE first_step<=? GROUP BY pool',(state['step'],)))
            expected_counts={p:c[field] for p,c in state['coverage'].items() if c[field]}
            if actual!=expected_counts:raise ValueError('resume draw ledger inconsistent with checkpoint: '+table)
    return dict(step=state['step'],curve_bytes=state['curve_bytes'],binding_sha256=digest(state['binding']))
