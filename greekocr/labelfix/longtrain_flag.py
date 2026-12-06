"""B1 named label flags. Spans are half-open Python offsets in the NFD label.

Existing correction rules remain unchanged. This adapter records suspicions, never
repairs labels. Empirical removal selection lives in the supplied policy JSON.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import unicodedata as ud

from . import constraints as grammar
from .text import (ACCENTS, BREATHINGS, DIALYTIKA, clusters, nfd, tokenize,
                   has_greek, has_latin_or_digit, is_all_caps, spacing_breathing,
                   word_boundaries, ELISION)
from .candidates import align_chars
from greekocr.harvest.lookalikes import HOMOGLYPHS
LOOKALIKE_LATIN = {c for group in HOMOGLYPHS for c in group if "LATIN" in ud.name(c, "")}

POLY = frozenset('\u0313\u0314\u0300\u0342\u0345')
ABOVE = ACCENTS | BREATHINGS | DIALYTIKA
TEXT_RULES = (
    'C1:missing_initial_breathing', 'C1:several_breathings',
    'C1:breathing_not_initial', 'C1:breathing_after_consonant_start',
    'C1:smooth_breathing_on_rho', 'C2:two_breathings',
    'C2:two_accents_one_letter', 'C2:breathing_with_dialytika',
    'C2:mark_on_consonant', 'C3:two_accents', 'C4:grave_not_final',
    'C4:circumflex_before_penult', 'C4:circumflex_on_short_vowel',
    'C5:dialytika_not_on_iota_upsilon', 'C6:subscript_not_under_alpha_eta_omega',
    'rho_missing_rough', 'mono_word_in_poly', 'poly_word_in_mono',
    'final_sigma_inside', 'medial_sigma_at_end', 'mixed_lookalikes')
SIGNAL_RULES = ('ink_claim_no_ink', 'ink_unclaimed', 'models_2_marks', 'models_3_marks')
RULES = TEXT_RULES + SIGNAL_RULES


def flag(rule, start, end, **evidence):
    return dict(rule=rule, start=start, end=end, **evidence)


def text_flags(label, *, mode='labelfix'):
    """Named spans; opt into W1 explicitly, with line boundary abstention."""
    text = nfd(label)
    tokens = tokenize(text, mode=mode)
    boundaries = (word_boundaries(text, tokens) if mode == 'labelfix-w1'
                  else [(True, True)] * len(tokens))
    poly_words = [t for t in tokens if any(m in POLY for m in t.core)]
    poly = bool(poly_words)
    out = []
    # Regime contrast is a heuristic: absent breathings cannot prove monotonicity.
    def spacing_initial(t):
        cs = clusters(t.text)
        return any(spacing_breathing(cs, i) for i in range(len(cs)))
    initial_unmarked = [t for t, (known_start, _) in zip(tokens, boundaries)
                        if known_start and t.core and grammar.is_vowel(t.core[0])
                        and not spacing_initial(t)
                        and not is_all_caps(t.core) and not any(m in BREATHINGS for m in t.core)]
    for k, tok in enumerate(tokens):
        known_start, known_end = boundaries[k]
        core = tok.core
        if not core:
            continue
        cs = clusters(core)
        greek = has_greek(core)
        letters = [c for c in cs if c.base.isalpha()]
        if not greek:
            continue
        start, end = tok.core_start, tok.core_end
        latin = [c for c in letters if 'LATIN' in ud.name(c.base, '')]
        if latin:
            if any(c.base in LOOKALIKE_LATIN for c in latin):
                out.append(flag('mixed_lookalikes', start, end))
            continue
        sigma_shortening = (('\u2019', "'", '-') if mode == 'labelfix'
                            else tuple(ELISION))
        for i, c in enumerate(letters):
            if c.base == 'ς' and i < len(letters)-1:
                out.append(flag('final_sigma_inside', start+c.start, start+c.end))
            if known_end and c.base == 'σ' and i == len(letters)-1 and not tok.trail.startswith(sigma_shortening):
                out.append(flag('medial_sigma_at_end', start+c.start, start+c.end))
        next_core = tokens[k+1].core if k+1 < len(tokens) else None
        if not has_latin_or_digit(core):
            for rule in grammar.violations(core, next_core, hard_only=True,
                                           mode=mode, word_start=known_start,
                                           word_end=known_end):
                if rule == 'C1:missing_initial_breathing' and (not poly or spacing_initial(tok)):
                    continue
                out.append(flag(rule, start, end))
        if poly and letters and known_start:
            first = letters[0]
            # Existing constraints exempt all capitals; a lone Ο among polytonic
            # neighbours remains a missing-breathing candidate, not a hard error.
            if len(letters) == 1 and not spacing_initial(tok) and grammar.is_vowel(first.base) and not any(m in BREATHINGS for m in first.marks):
                out.append(flag('C1:missing_initial_breathing', start, end))
            if first.base.lower() == 'ρ' and not is_all_caps(core) and '\u0314' not in first.marks:
                out.append(flag('rho_missing_rough', start, end))
            if tok in initial_unmarked and any(m in ACCENTS for m in core):
                out.append(flag('mono_word_in_poly', start, end))
        if len(poly_words) == 1 and len(initial_unmarked) >= 3 and tok == poly_words[0]:
            out.append(flag('poly_word_in_mono', start, end))
    return list({(f['rule'], f['start'], f['end']): f for f in out}.values())


def matched_clusters(label, reading):
    """Only identical base characters inherit positions; no nearest-neighbour fill."""
    a, b = clusters(nfd(label)), clusters(nfd(reading))
    for i, j in align_chars(''.join(c.base for c in a), ''.join(c.base for c in b)):
        if i is not None and j is not None and a[i].base == b[j].base:
            yield a[i], b[j]


def disagreement_flags(label, predictions):
    votes = defaultdict(Counter)
    for model, text in predictions.items():
        for a, b in matched_clusters(label, text):
            if grammar.is_vowel(a.base) or a.base.lower() == 'ρ':
                if a.marks != b.marks:
                    votes[(a.start, a.end)][b.marks] += 1
    out = []
    for (start, end), counter in votes.items():
        marks, count = counter.most_common(1)[0]
        if count >= 2:
            out.append(flag('models_2_marks', start, end, votes=count, alternative=marks))
        if count >= 3:
            out.append(flag('models_3_marks', start, end, votes=count, alternative=marks))
    return out


def ink_flags(label, image, alignment):
    from .ink import analyse, mark_evidence
    ink = analyse(image)
    out, checked, skipped = [], 0, 0
    for a, b in matched_clusters(label, alignment.prediction):
        if not grammar.is_vowel(a.base):
            continue
        # Upper-case marks lie to the left; this simple above-vowel test abstains.
        if a.base.isupper():
            skipped += 1
            continue
        x0, x1 = alignment.window(b.start, b.start+1)
        ev = mark_evidence(ink, x0-.5*ink.xh, x1+.5*ink.xh,
                           core_x0=x0, core_x1=x1, base_letter=a.base)
        if ev.n_letters_in_span != 1 or ev.body_source != 'letter' or ev.clipped_top:
            skipped += 1
            continue
        checked += 1
        claim = bool(set(a.marks) & ABOVE)
        observed = bool(ev.above)
        if claim != observed:
            out.append(flag('ink_claim_no_ink' if claim else 'ink_unclaimed', a.start, a.end,
                            window=list(ev.window), body=list(ev.body),
                            meanline=ev.meanline, xh=ev.xh,
                            blobs=[c.to_record() for c in ev.above]))
    return out, dict(checked_vowels=checked, skipped_vowels=skipped)


class ReleasedAligner:
    """Released loader/collator/forward, with the existing CTC frame decoder."""
    def __init__(self, release, device='cpu', threads=4):
        import torch
        from greekocr.train.export import load_release
        from greekocr.train.model import model_output_stride
        torch.set_num_threads(threads)
        self.torch = torch
        self.model, self.codec, self.config = load_release(release)
        self.output_stride = int(model_output_stride(self.model))
        self.device = device
        self.model.eval().to(device)

    def align_batch(self, images):
        import numpy as np
        from greekocr.train.data import collate_strips
        from greekocr.train.model import masked_forward
        from .ctc_align import Alignment, frames_to_spans, make_strip
        stride = int(self.output_stride)
        strips, scales = zip(*(make_strip(im) for im in images))
        samples = [dict(image=s, width=s.shape[1], label=np.array([], dtype=np.int64),
                        script_class='inference') for s in strips]
        batch = collate_strips(samples, output_stride=stride)
        with self.torch.inference_mode():
            lp = masked_forward(self.model, batch['images'].to(self.device), batch['input_lengths'])
        lp_cpu = lp.float().cpu()
        paths = lp_cpu.argmax(-1).numpy()
        probs = lp_cpu.exp().max(-1).values.numpy()
        out = []
        for i, (s, scale) in enumerate(zip(strips, scales)):
            n = int(batch['input_lengths'][i])
            spans = frames_to_spans(paths[i, :n], self.codec.atom_by_id.__getitem__, scale, stride=stride)
            out.append(Alignment(''.join(c.char for c in spans), spans, n, scale, s.shape[1],
                                 float(probs[i, :n].mean()), probs[i, :n].tolist(), output_stride=stride))
        return out


def combine(flags):
    rules = {f['rule'] for f in flags}
    text = any(r in TEXT_RULES for r in rules)
    ink = any(r.startswith('ink_') for r in rules)
    model = 'models_2_marks' in rules
    return dict(text=text, ink=ink, model=model, text_or_ink=text or ink,
                text_and_ink=text and ink, text_and_model=text and model,
                ink_and_model=ink and model, all_three=text and ink and model,
                any_signal=text or ink or model)


def selected(flags, policy):
    """OR of rule clauses; each AND clause must overlap on a label span."""
    for clause in policy['clauses']:
        candidates = [[f for f in flags if f['rule'] == rule] for rule in clause]
        if not all(candidates):
            continue
        import itertools
        if any(max(f['start'] for f in items) < min(f['end'] for f in items)
               for items in itertools.product(*candidates)):
            return True
    return False
