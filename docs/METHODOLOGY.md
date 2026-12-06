# How we design, analyse and plan training experiments (v0.1, 20 Nov 2026)

This document describes how the Greek OCR programme asks questions of its training data, how it reads the answers,
and how it keeps track of work that may or may not be needed. It applies to every training experiment from the
retraining programme of November 2026 onwards. The dated reports referred to below are in
[`docs/programme_20261118/RETRAIN/`](programme_20261118/RETRAIN/); the list of possible future work is in
[`docs/plans/BACKLOG.md`](plans/BACKLOG.md). What is known (questions, results, conclusions, assumed values, dependencies): [`docs/plans/QUESTIONS.md`](plans/QUESTIONS.md).

## 1. What the experiments are for

The programme has one goal: train the best general-purpose Greek line recogniser we can. "General-purpose" means it
reads polytonic Greek, modern (monotonic) Greek, mixed Greek–Latin text, Latin and Cyrillic, on old scans and on
modern documents.

The programme found Eleni: millions of polytonic lines from scanned Parliament proceedings, with labels far more
faithful to the print than any earlier source. The aim is to have sources of the same quality and size for the other
scripts, and validation sets that are large and well sourced. The experiments decide how to combine these sources,
how to set the training choices (model size, learning rate, augmentation), and how long to train. Anything that does
not serve that aim can be changed or dropped.

Two kinds of question follow. **Quality questions** ask whether one source teaches the model better than another, and
in what respects. **Scaling questions** ask whether adding more data, or training longer, keeps paying off. Most of
the experiments run so far answer quality questions (Section 4.6).

## 2. Working assumptions

These are taken as given when experiments are designed. Each is revised when evidence contradicts it.

### 2.1 The model learns within scripts

What the model learns about one script transfers little to another. A source comparison therefore counts only if
each script keeps its share of the training mix. If swapping one source for another also changes how much polytonic,
modern Greek, mixed, Latin or Cyrillic the model sees, the result mixes two effects and answers neither question.

### 2.2 Medium matters, and there is an order

The *medium* of a line is how the image came about:

- **scanned:** a photograph or scan of printed paper, such as old books, the Government Gazette, or Eleni;
- **born-digital:** rendered from a digital document, such as a PDF or a web page;
- **synthetic:** rendered by our own generator (linefactory) from text, with simulated scan damage.

When the target is real scanned print, the working order is **synthetic ≤ born-digital < scanned**: a scanned line
teaches more than a born-digital one, which teaches at least as much as a synthetic one. What the evidence shows so
far:

| Comparison | Status | Evidence |
|---|---|---|
| born-digital < scanned, scored on scans | **established** for modern Greek, mixed, Latin and Cyrillic at full replacement | Q2 (T7): +45%, +39%, +23%, +20% errors |
| born-digital vs scanned, scored on digital pages | **the order does not hold**: no difference, or born-digital better | Q2 on the digital validation set; an older run (W1a) |
| synthetic ≤ born-digital | established only on digital validation pages, in older runs; equal on scans in the one fair comparison | O5, E1, W1a |
| synthetic < scanned | **indirect evidence only**; no run ever swapped synthetic for scanned at a fixed size | W1a, E3, Q2 |

The general pattern is that **each medium helps most on validation pages of the same medium**. Experiments that
compare sources must therefore hold the medium fixed, or make medium the one thing that changes, and must report
scores on scanned and on digital validation separately.

### 2.3 Validation is trusted for its source and its size

A validation set is trustworthy because its source is good and because it is large. Having language models read or
re-check its lines does not make it trustworthy, because two models of the same kind make the same mistakes. The
working references are:

- Eleni validation for polytonic;
- exact-label lines from the best born-digital documents for modern Greek, and the same route for the other scripts.

### 2.4 The correctness of old labels cannot be judged at scale

Some labels in the old scanned validation sets are wrong. When a model reads a line correctly and the label is
wrong, the line is scored as an error. Only the owner can judge whether a label is right, and not at the scale of a
validation set. Language-model judging is not reliable for this.

Every error analysis therefore treats "model right, label wrong" as unknown and mixed in with real errors. No
analysis estimates how many labels are wrong, or rules label error in or out as an explanation.

## 3. Stating an experiment

Every experiment is written down before it runs, and every result repeats the same statement at the top. Separate **Tier-A Scientific Inquiries (`SQ-nn`)** (genuine ignorance + competing hypotheses) from **Tier-B Engineering/Tuning Decisions (`TD-nn`)** (knob calibration, baseline builds, or integrity checks), never fuse the adopt/reject decision into the scientific question, and **never use mechanical word-filters or synonym-laundering** to disguise a single run as science:

1. **Tier & Plain-English Ignorance (`SQ-nn` or `TD-nn`):** For a Scientific Inquiry, state in plain English what we are genuinely ignorant about and **2+ competing hypotheses** driving our curiosity (never `"Does doing X change Y?"`, whether literal or disguised in jargon). For a Tuning/Baseline Decision, state the practical parameter choice plainly as `TD-nn` without fabricating a hypothesis.
2. **Ranked Candidate Probes & Confound Disclosure (required for every `SQ-nn`):** List **at least 2 genuinely different candidate probes** that could test those hypotheses — including **zero-GPU error forensics on existing runs** alongside **single-variable training runs** — ranked by priority with reasons why #1 comes before #2/#3, the **mechanistic diagnostic readout** each needs (beyond aggregate CER), what stays confounded (nuisance HPs, cross-run mismatches, bundled changes), and what a **null/negative** result does and does *not* rule out. Every new/rewritten `SQ-nn` is audited semantically by an independent LLM reviewer (`independent-review/SKILL.md` §3).
3. **The runs & the one thing that changes:** Names, seeds, length, and the single manipulated variable.
4. **Everything held fixed**, with evidence: a field-by-field configuration difference, plus a check that every unchanged data stream draws the same lines in the same order.
5. **What it is scored on**: primary and diagnostic validation sets (by script, medium, and error category) plus each set's detection limit.
6. **What is not controlled & fixed nuisance-HP caveats**: everything that changes along with the intended change, plus any interacting hyperparameters held fixed.
7. **Separate Engineering Decision Rule**: the pre-registered quantitative rule governing what ships or what backlog branch triggers next.

An experiment that answers neither a justified scientific inquiry nor a stated engineering decision is not run.

### 3.1 Conventions that keep results comparable

- **Fixed budget (default).** Replacement comparisons see the same number of training lines (draws) at the same batch size and schedule, holding script shares fixed unless shares are the question. Explicitly justified **length studies** (`T16`) and **compute-adjusted addition studies** (`T15`, paired with a compute-only baseline curve `Q-17`) depart from fixed draws intentionally and disclose the step-count change.
- **Paired streams.** Runs that differ in one source draw every other source identically, so differences come from
  the change.
- **Seeds (`3` for short ladders; `2` for `200k` long runs, `+s2` confirmation in `T18`).** Short data ladders run 3 paired seeds; long `200k` runs use 2 paired seeds (`TD-14` / `S-17`, with a 3rd paired confirmation seed on `T18` nominees). A result is reported as the mean, the between-seed range, and a paired document-clustered difference against the same-seed comparison run — noting explicitly that bootstrapping over documents does **not** measure new-seed variation.
- **Judge end points, not single checkpoints.** Some arms swing from checkpoint to checkpoint: 100% Eleni moved by up
  to 0.5 points on old scans between checkpoints, and once by 4.6. Such arms are compared at their end points over
  three seeds, together with the spread over their last few checkpoints.
- **Know what a validation set can detect.** Every report states the smallest difference that set could detect. With
  three seeds today:

  | Validation set | Smallest detectable change |
  |---|---|
  | Scanned polytonic | about 1% |
  | Scanned modern Greek | about 4.5% |
  | Scanned mixed, Latin, Cyrillic | 8–17% |
  | Digital set | 10–13% (more lines do not help; seed spread sets the limit) |

  A difference below that limit is reported as unresolved, not as "no effect". A scanned set needs roughly
  1,500–3,000 lines spread over at least 150–200 documents to detect a 5% change.
- **Placebo arms.** Where one run changes script A, the runs that changed only scripts B, C and D show how much
  script A moves when nothing about it changed. A real effect has to stand out from that.
- **A rehearsal first.** A short run goes through the whole chain before the production runs are queued.

## 4. Experimental questions and how to answer them

### 4.1 Is source A better than source B? (quality, same medium)

This is the central question for each new source. Use it when A and B are of the same script and the same medium,
for example Eleni and the old polytonic scans.

**The design.** Hold the script's share and the total number of lines fixed. Replace B by A in steps (0%, 25%, 50%,
75% and 100% of that script's real lines), with every other source drawn identically. Train each step for three
seeds.

**Scoring.** Score every step on validation sets of both kinds: A's own (here Eleni validation) and B's own (here
the old-scan validation).

**Reading the result.** How the two validation scores move along the ladder gives three answers at once:

- whether A is better overall;
- where B still teaches something A lacks: the score on B's own set gets worse;
- how much of B can go before that happens: the share at which B's score starts to fall.

**What the design does not control.** Two sources of the same medium still differ in other respects: label
fidelity, variety of print (typefaces, publishers, eras), crop cleanliness and language. The ladder measures their
combined effect. Section 5 is how the respects are separated.

**Example, Q1 (Eleni replacing old polytonic scans).**

| Eleni share | Old scans | Eleni validation |
|---|---|---|
| 0% | 1.00% | 4.26% |
| 25% | 1.04% | 0.48% |
| 50% | 1.08% | 0.43% |
| 75% | 1.16% | 0.38% |
| 100% | 1.63% | 0.36% |

Eleni is far better on its own kind of page, and almost as good on old scans up to 75%. Beyond that the old scans
still teach something Eleni does not. Q1 held medium fixed by accident (both sources are scanned), not by design.
It mixed label fidelity with print variety and crop cleanliness.

### 4.2 Do two sources differ in one respect? (aspects within a source)

To isolate one respect, vary it within a single source, keeping everything else the same.

**Example, T6 V.** The same number of Eleni lines, drawn from 135 parliamentary sittings instead of 298. Narrowing
the sittings did not cost accuracy on old scans. It cost a small, consistent amount on Eleni validation, mostly in
the 1940s, where the narrow version had half the sittings. So variety of sittings is not what Eleni lacks for old
books.

### 4.3 Does a different medium substitute? (quality, medium changes)

When A and B differ in medium (scanned old lines against born-digital lines, for example), a replacement ladder
answers whether the new medium can stand in for the old. Its result is mostly an answer about medium, not about the
two sources.

**Example, Q2.** Replacing scanned modern-Greek lines with born-digital ones made scanned modern Greek 8% worse at
half replacement and 45% worse at full replacement. It brought no gain on digital pages. The same held for the other
three scripts. Scanned data is therefore not replaced by born-digital data.

To find out *why* a medium differs, change one property of the medium at a time. The example is T12: the same
born-digital lines, given a scan look (blur, grey ink, broken strokes) matched to the real scans' distribution.

### 4.4 Does more data help? (scaling)

Replacement answers quality questions. Growing the datasets needs different questions, chosen by how much data a
script has.

- **Amount at fixed compute.** Increase the number of distinct lines while the number of draws stays the same. In
  Q1's uncapped arm, 3.28M distinct Eleni lines instead of 507k barely helped at the same compute (old scans 1.60%
  against 1.64%). At this length, more lines of the same kind are not the bottleneck.
- **Add, don't replace (scarce scripts).** Where scanned data is scarce (mixed 31,797 lines, Latin 26,398, Cyrillic
  15,925), keep every scanned line and add other lines on top. Then check whether accuracy on scans rises, stays
  flat or falls.
- **How often can scarce scans repeat?** Raise the share of a scarce scanned source, so its lines repeat more, and
  find where that stops helping. Under 100% Eleni, old-scan accuracy began to fall after each Eleni line had been
  seen about four times. Mixed data kept improving.
- **Data and compute together.** The real scaling curve: more data with proportionally longer training, and
  possibly a larger model. Model size and learning rate interact with length, so each point on the curve has to
  settle them as well.
- **More scanned data with faithful labels.** For example, Parliament transcripts matched to the scanned
  proceedings, the way Eleni was built. This is data work, not an experiment. The scaling questions above say how
  much it is worth.

Scaling questions for a script can only be answered once that script has a validation set large enough to detect
the expected change (Section 3.1).

### 4.5 Training choices (length, model size, learning rate, augmentation)

These change no data, but they interact with the data. Length is the clearest case:

| Eleni share | Old scans, middle → full length | Eleni validation, middle → full length |
|---|---|---|
| 25% | 1.05% → 0.98% | 0.40% → 0.31% |
| 100% | 1.64% → 2.23% | 0.29% → 0.23% |

Training longer improved the 25% mix on both validation sets. It made 100% Eleni worse on old scans. A training
choice is therefore tested on the data mix it will be used with, and its result is not carried over to a different
mix without checking.

### 4.6 What the experiments so far answered

| Kind of question | Experiment | What changes | Medium | Status | Answer |
|---|---|---|---|---|---|
| Quality, same medium | Q1 Eleni ladder | old polytonic scans → Eleni | scanned → scanned | done | Eleni far better on its own kind; old scans still needed beyond about 75% |
| | T6 V | 298 → 135 sittings | scanned | done | variety of sittings is not the gap |
| | T8 synthetic fix (middle length) | untargeted → targeted synthetic, words and typefaces together | synthetic | 2 of 3 seeds | no clear effect; not the clean test (Section 5.4) |
| Quality, medium changes | Q2, four scripts | scanned → born-digital | scanned → digital | done | born-digital < scanned on scans; no gain on digital pages |
| | T12 scan-look fix | clean → scan-look rendering | digital | done (`BL-05`) | closed ~`2%` of the gap (`0.800%` vs `0.805%` plain digital vs `0.554%` baseline; undetectable) |
| Amount at fixed compute | Q1 uncapped arm | 507k → 3.28M distinct Eleni lines | scanned | done | barely helped |
| Training choices | T6 L | 15k → 50k updates | — | done | helps the 25% mix, hurts 100% Eleni on old scans |
| | T6 R | model width, learning rate | — | done | 1.5× helps at short length; normal learning rate |

## 5. Analysing the respects in which sources differ

When a replacement ladder shows that one source still teaches something another lacks, the next step is to find out
what that is. The analysis has three stages.

### 5.1 Find the types of error

Look at the errors the models make on the validation set of the source being phased out, step by step along the
ladder.

**By eye.** The owner looks at sheets of lines (the image, the label, the predictions of several arms) and names the
types of error he sees. On the Q1 sheet he saw three:

1. crops that carry parts of neighbouring lines, which Eleni's cleaner crops had not prepared the model for;
2. accents in places the model seemed not to have learned;
3. lines whose labels are wrong, where the model may be right.

**Automatically, when the owner is not available.** Standard categories are computed from each line's edit
operations. The operations are rebuilt with the trainer's own method and checked against its stored edit counts
before they are used. The categories:

- polytonic marks: breathing dropped, accent dropped, circumflex or grave read as acute, iota subscript dropped,
  breathing and accent swapped;
- letters: substituted, missing, extra;
- letters of another script, such as a Greek letter read for a Latin one;
- quotes and other punctuation;
- spaces;
- characters added past the end of the line.

Properties of the crops come from verified filters, for example the share of neighbouring-line ink.

Category 3, label error, cannot be measured this way or by language models (Section 2.4). It stays an unknown
inside every category.

### 5.2 Decide which errors carry the difference

An error type carries the difference when it accounts for a large part of the errors added along the ladder,
consistently over seeds, and at more than the validation set can detect. Report for each type:

- its share of the added errors;
- how it splits by source (book or publisher);
- whether it grows inside the line or at its edges.

A measured property of the crops (category 1) is tested by comparing the added errors across crops with little and
with much neighbouring ink.

In Q1:
- most of the added errors on old scans were polytonic marks, about 63%;
- curly quotes, which Eleni does not contain, were about 18%;
- crops with neighbouring ink added only a small extra penalty.

### 5.3 If the errors look like word distribution, test it across the whole corpus

There are two broad reasons a new source can fail on the old source's pages, and they can interact:

- the **look** of the print (typefaces, scan quality, crops);
- the **distribution of words** (forms frequent in the old data and rare in the new).

The marks and quotes in 5.2 could come from either. The corpus-wide test separates them in three steps:

1. **Find the difference in word distributions.** For every word form, compute how often the model sees it per
   million training lines at each step of the ladder.
2. **Find which part of that difference matters for the old validation set.** Rank forms by how often they occur
   there and by how much exposure they lose.
3. **Test whether errors concentrate where exposure is lost.** Across all words, compare the rise in errors for words
   whose exposure collapses with words whose exposure holds or rises. Hold word frequency, source and
   neighbouring-ink level fixed.

**Reading the result:**
- If errors rise mainly where exposure is lost, the gap is distributional.
- If they rise just as much where exposure holds, the gap is more likely the look of the print.

Q1's partial version of this test pointed both ways. Forms whose exposure collapsed rose sharply: γιὰ from 0% to
12.8% errors, στὸ from 5.0% to 22.8%. But forms whose exposure rose also got worse: τὸ from 1.2% to 5.5%, and
capital letters with a smooth breathing from 3.5% to 19.5%. The systematic version is the next step.

### 5.4 What follows from the answer

- **Distributional.** Generate synthetic lines that put back the lost word frequencies. Their number grows as the
  new source's share grows along the ladder. They use the same typefaces and simulated damage as the existing
  synthetic data, so only the words change. A control arm adds the same number of untargeted synthetic lines. The
  fix works if accuracy on the old source's validation holds as the old lines are phased out. If it works, the new
  source's share can rise, and with it the amount of data we can train on.
- **Look.** Change the look, one property at a time: typefaces close to the old prints, scan damage matched to the
  measured distribution of the old scans, neighbouring ink at the old rate. Each property is tested as its own arm.

The first targeted synthetic test (T8) changed words and typefaces together, at one point of the ladder, with a fixed
number of synthetic lines. It is therefore not the clean test of either explanation.

## 6. Planning: the execution plan and the backlog

Experiments raise new questions faster than they answer them. A question that is discussed but not written down as
a plan does not get done, even when it should. So there are two places where work is written down.

**The execution plan** holds the work that will run, in order, with its checkpoints. For the November 2026 programme
it is `PLAN.md` in `docs/programme_20261118/RETRAIN/`.

**The backlog** ([`docs/plans/BACKLOG.md`](plans/BACKLOG.md)) holds work that may be needed but is not decided. Each
item is written as a full plan, so it can move into the execution plan without being redesigned.

### 6.1 What a backlog item contains

- **Identifier and title.**
- **The question**, in a complete sentence, and the decision it feeds.
- **Trigger:** the result or condition that would make it needed, or that would rule it out.
- **Depends on:** other items, results or data that must exist first.
- **Design:** the six points of Section 3.
- **Steps**, in order, each with who does it.
- **Checkpoints:** what is looked at, by whom, before each costly step.
- **Cost:** compute, people and time, roughly.
- **Status** (below), with the date of the last change and its reason.

### 6.2 Status

| Status | Meaning |
|---|---|
| idea | named, not yet planned |
| planned | written as a full plan; not decided |
| waiting | planned; waiting for its trigger or a dependency |
| ready | its trigger has occurred and dependencies are met; proposed for the execution plan |
| in execution | moved into the execution plan |
| done | finished; result linked |
| dropped | ruled out; reason recorded |

### 6.3 Task tags

Tasks in both documents carry tags in square brackets, so it is clear at a glance what a task is, who does it and what
must happen before it starts:

| Tag | Values | Meaning |
|---|---|---|
| `kind:` | `quality/same-medium`, `quality/medium`, `aspect`, `amount/fixed-compute`, `amount/add`, `amount/repeat`, `scaling`, `setting/length`, `setting/size`, `setting/lr`, `setting/aug`, `analysis`, `data`, `validation`, `infra`, `repair` | the kind of question or work (Section 4) |
| `who:` | `owner`, `coordinator`, `sol`, `opus`, `astra` | who does it |
| `gate:` | `owner-go`, `cp-N`, `spend`, `delete`, `push` | what must happen first |
| `dep:` | item identifiers | what it depends on |
| `trig:` | the triggering result | the condition that makes it needed |
| `cost:` | `s` hours, `m` a day, `l` days, `xl` a week or more | rough size |
| `scope:` | script, medium or dataset | what it touches |

### 6.4 How items move

- Anyone in the programme may add an item as an idea. The coordinator writes it up as a plan.
- When a result arrives, the coordinator checks every waiting item it triggers or rules out, and updates their
  status.
- An item moves into the execution plan when the owner approves it, or when the owner approved that exact trigger in
  advance.
- A dropped item stays in the backlog with its reason, so the same question is not raised again without new
  evidence.

### 6.5 Relations between plans

Plans depend on each other's outcomes. Each relation is written down before the upstream result arrives, with every
possible outcome and its consequence:

- **needs:** one plan cannot start until another delivers something.
- **if-then:** one plan's outcome selects another's design, or whether it runs at all.
- **informs:** a result changes another plan's ranges, but not its structure.
- **replaces:** if one plan succeeds, another is dropped.

The current relations are in the backlog's relations table.

## 7. Terms

- **Arm:** one condition of an experiment, run for several seeds.
- **Draw:** one training line shown to the model. A line can be drawn more than once.
- **Exposure:** how often a word form appears per million training draws.
- **Ladder:** a series of arms replacing one source by another in steps.
- **Medium:** scanned, born-digital or synthetic (Section 2.2).
- **Middle and full length:** 15,000 and 50,000 training updates of 256 lines each.
- **Paired difference:** the same validation line scored by two models of the same seed, compared line by line.
- **Script:** polytonic Greek, modern Greek, mixed Greek–Latin, Latin, Cyrillic or other.
- **Error rate (CER):** characters that would have to change, divided by characters in the label.
