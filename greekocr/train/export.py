"""Export a trusted trainer checkpoint without changing any tensor.

A release directory contains model.safetensors, config.json, codec.json and
MANIFEST.json. Safetensors metadata binds the exact config and codec bytes;
the manifest records all three file hashes and input custody. Supports both
legacy v2.1 (266 classes, compact) and T18+ production codec (v2.1+t0, 278 classes,
named/custom arch_spec, output_stride in {2, 4}).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import torch
from safetensors.torch import save_file, load_file

from .cer import load_codec
from .ckpt_io import sha256_file
from .model import (
    ARCH_CHOICES,
    DET_PAD_MARGIN,
    build_model,
    cfg_arch_and_spec,
    cfg_output_stride,
    normalize_arch_spec,
)

CODEC_SHA256 = 'eae613e8eb18fd144314f68ae3b6424fb48dd778a2134fef417b06ac2353c4b6'
T1_CODEC_SHA256 = 'dd45e816b0f4bcb1c04df7b0427d432da37ea30d5ad828286bd9017083790730'
APPROVED_CODECS = {
    CODEC_SHA256: dict(version='v2.1', n_classes=266),
    T1_CODEC_SHA256: dict(version='v2.1+t0', n_classes=278),
}
NORMALISATION = {'mean': 0.5, 'std': 0.5, 'padding': 'own-background-right-halo',
                 'pad_margin': DET_PAD_MARGIN}
DECODE = {'method': 'greedy_ctc', 'internal': 'NFD', 'output': 'NFC'}


def validate_config(config, codec_path):
    """Only approved release profiles; reject unsupported config rather than guessing."""
    codec_sha = sha256_file(str(codec_path))
    profile = APPROVED_CODECS.get(codec_sha)
    if profile is None:
        raise ValueError(f'unapproved release codec SHA: {codec_sha}')
    codec = load_codec(str(codec_path))
    if codec.n_classes != profile['n_classes'] or codec.version != profile['version']:
        raise ValueError('release codec SHA/version/class count mismatch')

    arch = config.get('arch')
    if arch not in ARCH_CHOICES or (arch != 'compact' and not arch.startswith('t18_')):
        raise ValueError(f'unsupported release arch: {arch!r}')
    if config.get('head') != 'nfd':
        raise ValueError('unsupported release config: head')
    if config.get('n_classes') != profile['n_classes']:
        raise ValueError('unsupported release config: n_classes')
    if config.get('input_height') != 48:
        raise ValueError('unsupported release config: input_height')
    if config.get('normalisation') != NORMALISATION:
        raise ValueError('unsupported release config: normalisation')
    if config.get('decode') != DECODE:
        raise ValueError('unsupported release config: decode')
    if config.get('codec_sha256') != codec_sha or config.get('codec_version') != profile['version']:
        raise ValueError('unsupported release config: codec binding')
    if type(config.get('width_mult')) not in (int, float) or config['width_mult'] not in (1, 1.5, 2):
        raise ValueError('unsupported release width_mult')
    output_stride = int(config.get('output_stride', 4))
    if output_stride not in (2, 4):
        raise ValueError(f'unsupported release output_stride: {output_stride}')
    if arch.startswith('t18_') or config.get('arch_spec') is not None:
        spec = normalize_arch_spec(arch, config.get('arch_spec'))
        if spec['output_stride'] != output_stride:
            raise ValueError('release output_stride differs from arch_spec')
    elif output_stride != 4:
        raise ValueError('compact release requires output_stride == 4')
    return codec


def load_state_strict(model, state):
    # torch's strict=True tolerates absent BatchNorm num_batches_tracked for
    # backwards compatibility. A sealed release requires exact keys/dtypes too.
    expected = model.state_dict()
    if set(state) != set(expected):
        raise RuntimeError('Missing key or unexpected key in release state_dict')
    if any(state[k].dtype != expected[k].dtype for k in expected):
        raise ValueError('release state dtype mismatch; implicit casting refused')
    model.load_state_dict(state, strict=True)


def export_checkpoint(checkpoint, run_config, codec_path, output, *, trusted_checkpoint=False):
    """Full resume .pt files require trusted=True pickle export in the training environment.

    Reads full-state checkpoints (final.pt / last.pt / legacy full .pt); refuses weights-only
    eval snapshots (T18-eval-weights-v1) so release exports always bind complete custody.
    """
    if not trusted_checkpoint:
        raise ValueError('export requires explicit trusted_checkpoint for own-custody trainer .pt')
    checkpoint, run_config, codec_path, output = map(Path, (checkpoint, run_config, codec_path, output))
    run = json.loads(run_config.read_text())
    parameters = run.get('parameters', run.get('args', run))
    width = parameters.get('width_mult', run.get('width_mult'))
    if width is None:
        raise ValueError('run config must declare width_mult')
    ck = torch.load(checkpoint, map_location='cpu', weights_only=False)
    if ck.get('schema') == 'T18-eval-weights-v1':
        raise ValueError('refusing to export weights-only eval checkpoint; supply full-state final.pt or last.pt')

    codec_sha = sha256_file(str(codec_path))
    codec = load_codec(str(codec_path))

    # Support both legacy top-level metadata checkpoints and retrain.py binding-based full states.
    if 'binding' in ck:
        # M2: Full-state binding checkpoints must carry non-null optimizer/scheduler/RNG dicts (+ aux_model for C3).
        bad_full = [k for k in ('opt', 'sched', 'rng') if not isinstance(ck.get(k), dict)]
        if bad_full:
            raise ValueError(f'checkpoint missing or invalid full-state custody dicts: {bad_full}')
        bcfg = ck['binding']['config']
        if ck['binding'].get('codec_sha256') != codec_sha:
            raise ValueError('checkpoint binding codec_sha256 mismatch')
        arch, raw_spec = cfg_arch_and_spec(bcfg)
        if float(bcfg.get('width_mult', 1.0)) != float(width):
            raise ValueError('checkpoint binding width_mult mismatch')
        output_stride = cfg_output_stride(bcfg)
        arch_spec = normalize_arch_spec(arch, raw_spec) if (arch.startswith('t18_') or raw_spec is not None) else None
        if arch_spec is not None and arch_spec.get('inter_ctc_base') and not isinstance(ck.get('aux_model'), dict):
            raise ValueError('C3 full-state checkpoint missing aux_model custody dict')
    else:
        arch = ck.get('arch', parameters.get('arch', 'compact'))
        raw_spec = ck.get('arch_spec', parameters.get('arch_spec'))
        arch_spec = normalize_arch_spec(arch, raw_spec) if (arch.startswith('t18_') or raw_spec is not None) else None
        output_stride = int(arch_spec['output_stride']) if arch_spec is not None else 4

    config = dict(
        arch=arch,
        width_mult=width,
        head='nfd',
        n_classes=codec.n_classes,
        input_height=48,
        output_stride=output_stride,
        normalisation=NORMALISATION,
        decode=DECODE,
        codec_version=codec.version,
        codec_sha256=codec_sha,
    )
    if arch_spec is not None:
        # Strip training-only aux flag from serve release spec so serve contract is explicit.
        serve_spec = dict(arch_spec, inter_ctc_base=False)
        config['arch_spec'] = serve_spec
    validate_config(config, codec_path)

    if 'binding' not in ck:
        for key in ('arch', 'width_mult', 'head', 'n_classes', 'codec_version', 'codec_sha256'):
            if ck.get(key) != config[key]:
                raise ValueError(f'checkpoint/config mismatch: {key}')
            if key in parameters and parameters[key] != config[key]:
                raise ValueError(f'run config mismatch: {key}')
    else:
        for key in ('arch', 'width_mult'):
            if key in parameters and parameters[key] != config[key]:
                raise ValueError(f'run config mismatch: {key}')
        if 'output_stride' in parameters and int(parameters['output_stride']) != output_stride:
            raise ValueError('run config mismatch: output_stride')
        if 'arch_spec' in parameters and parameters['arch_spec'] is not None:
            p_spec = normalize_arch_spec(arch, parameters['arch_spec'])
            if p_spec != arch_spec:
                raise ValueError('run config mismatch: arch_spec')

    sd = ck['model']
    if not all(t.dtype == torch.float32 for t in sd.values() if t.is_floating_point()):
        raise ValueError('release requires original fp32 weights; no casting is performed')
    model, _ = build_model(
        n_classes=codec.n_classes,
        arch=arch,
        width_mult=float(width),
        arch_spec=config.get('arch_spec'),
        verbose=False,
    )
    load_state_strict(model, sd)
    output.mkdir(parents=True, exist_ok=False)
    (output/'codec.json').write_bytes(codec_path.read_bytes())
    (output/'config.json').write_text(json.dumps(config, sort_keys=True, indent=2)+'\n')
    metadata = {key: str(config[key]) for key in ('arch', 'width_mult', 'head', 'n_classes',
                                                  'output_stride', 'codec_version', 'codec_sha256')}
    if 'arch_spec' in config:
        metadata['arch_spec'] = json.dumps(config['arch_spec'], sort_keys=True, separators=(',', ':'))
    metadata['config_sha256'] = sha256_file(str(output/'config.json'))
    tensors = {k: v.detach().cpu().contiguous().clone() for k, v in sd.items()}
    save_file(tensors, str(output/'model.safetensors'), metadata=metadata)
    readback = load_file(str(output/'model.safetensors'))
    if set(readback) != set(sd) or any(not torch.equal(readback[k], sd[k].cpu()) for k in sd):
        raise ValueError('export tensor readback differs from checkpoint')

    def receipt(p):
        return dict(bytes=p.stat().st_size, sha256=sha256_file(str(p)))

    manifest = dict(
        schema='greekocr-release-v1',
        files={name: receipt(output/name) for name in ('model.safetensors', 'config.json', 'codec.json')},
        inputs={str(p): receipt(p) for p in (checkpoint, run_config, codec_path)},
        tensor_readback='identical; no weight casting or transformation',
    )
    (output/'MANIFEST.json').write_text(json.dumps(manifest, sort_keys=True, indent=2)+'\n')
    return manifest


def load_release(directory):
    """Safe release load, strict tensor structure and exact config/codec binding."""
    from safetensors import safe_open
    directory = Path(directory)
    manifest = json.loads((directory/'MANIFEST.json').read_text())
    if manifest.get('schema') != 'greekocr-release-v1':
        raise ValueError('unsupported release manifest')
    for name in ('model.safetensors', 'config.json', 'codec.json'):
        p = directory/name
        if p.is_symlink():
            raise ValueError('release files must be regular files')
        actual = dict(bytes=p.stat().st_size, sha256=sha256_file(str(p)))
        if manifest['files'].get(name) != actual:
            raise ValueError(f'release SHA mismatch: {name}')
    config = json.loads((directory/'config.json').read_text())
    codec = validate_config(config, directory/'codec.json')
    with safe_open(str(directory/'model.safetensors'), framework='pt', device='cpu') as f:
        metadata = f.metadata() or {}
    for key in ('arch', 'width_mult', 'head', 'n_classes', 'codec_version', 'codec_sha256'):
        if metadata.get(key) != str(config[key]):
            raise ValueError(f'release metadata mismatch: {key}')
    if 'output_stride' in config and metadata.get('output_stride') not in (None, str(config['output_stride'])):
        raise ValueError('release metadata mismatch: output_stride')
    if 'arch_spec' in config:
        want_spec = json.dumps(config['arch_spec'], sort_keys=True, separators=(',', ':'))
        if metadata.get('arch_spec') != want_spec:
            raise ValueError('release metadata mismatch: arch_spec')
    if metadata.get('config_sha256') != sha256_file(str(directory/'config.json')):
        raise ValueError('release config SHA binding mismatch')
    sd = load_file(str(directory/'model.safetensors'))
    if any(t.is_floating_point() and t.dtype != torch.float32 for t in sd.values()):
        raise ValueError('release requires fp32 weights')
    model, _ = build_model(
        n_classes=codec.n_classes,
        arch=config['arch'],
        width_mult=float(config['width_mult']),
        arch_spec=config.get('arch_spec'),
        verbose=False,
    )
    load_state_strict(model, sd)
    return model.eval(), codec, config


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('checkpoint', 'run-config', 'codec', 'output'):
        parser.add_argument('--'+name, required=True)
    parser.add_argument('--trusted-checkpoint', action='store_true', help='Own-custody .pt; enables pickle only for export')
    args = parser.parse_args(argv)
    export_checkpoint(args.checkpoint, args.run_config, args.codec, args.output,
                      trusted_checkpoint=args.trusted_checkpoint)


if __name__ == '__main__':
    main()
