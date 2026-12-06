# Plan backlog (v0.1, 20 Nov 2026)

Work that may be needed but is not yet decided, each written as a plan so it can move into the execution plan
without redesign. Rules: [`docs/METHODOLOGY.md` §6](../METHODOLOGY.md#6-planning-the-execution-plan-and-the-backlog).
Statuses: idea · planned · waiting · ready · in execution · done · dropped. Tags: METHODOLOGY §6.3 (the same
format as the shared planning method in the `nn-tuning` skill). Six-point designs follow METHODOLOGY §3.
"Coordinator" plans and checks; "Sol" builds and runs cluster jobs; "Opus" analyses; the owner approves moves into the
execution plan.
What each item answers, and the results so far: [`QUESTIONS.md`](QUESTIONS.md) (question register; cite its Q-ids).

## Board

| ID | Title | Status | Tags | Trigger / depends on | Rough cost |
|---|---|---|---|---|---|
| BL-01 | Corpus-wide word-exposure test (Q1) | done (20 Nov) | kind:analysis · who:opus · scope:polytonic | — | analysis, hours |
| BL-02 | Word-frequency synthetic fix along the Eleni ladder | ready (owner decision; weak case) | kind:quality/same-medium · who:sol,opus · gate:owner-go,cp-sheet · trig:BL-01=distributional · cost:l · scope:polytonic,synthetic | BL-01 says the gap is mainly distributional | build 1 day; 5 shares × 2 arms × 3 seeds |
| BL-03 | Look fix for polytonic: old-print typefaces, one property per arm | ready (owner decision) | kind:quality/same-medium · who:sol,opus · gate:owner-go,cp-sheet · trig:BL-01=look · cost:l · scope:polytonic,synthetic | BL-01 says the gap is mainly look | build 1 day; arms × 3 seeds |
| BL-04 | T8 full length (targeted vs control synthetic at 100% Eleni) | dropped (owner 20 Nov: synthetic not part of this) | kind:quality/same-medium · scope:polytonic | — | — |
| BL-05 | Scan-look fix for born-digital modern Greek (T12) | done (20 Nov 15:20): closed ~2% of the gap | kind:quality/medium · who:sol,opus · cost:m · scope:modern,born-digital | — | 3 middle runs |
| BL-06 | Born-digital modern Greek in old Greek typefaces with the press character mix (F2) | ready (owner decision; lower priority now that addition, not replacement, is the question) | kind:quality/medium · who:sol · gate:owner-go · trig:BL-05=gap-left · cost:m · scope:modern | BL-05 left the gap | build + 3 middle runs |
| BL-07 | Scan look on the half-replacement arm (F3) | dropped (BL-05 closed ~2% of the gap) | kind:quality/medium · scope:modern | — | — |
| BL-08 | Synthetic vs born-digital, modern Greek, fixed script and size | planned | kind:quality/medium · who:sol,opus · gate:owner-go · cost:m · scope:modern,synthetic,born-digital | — | 6 middle runs |
| BL-09 | Larger scanned validation sets for mixed, Latin, Cyrillic | planned | kind:validation · who:sol · gate:owner-go · cost:l · scope:mixed,latin,cyrillic,scanned | prerequisite for BL-10, BL-11 | data work |
| BL-10 | Add, don't replace: extra lines on top of all scans (scarce scripts) | waiting | kind:amount/add · who:sol,opus · gate:owner-go · dep:BL-09 · cost:l · scope:mixed,latin,cyrillic | BL-09 | per script 2 arms × 3 seeds |
| BL-11 | How often can scarce scans repeat (raised scanned share) | waiting | kind:amount/repeat · who:sol,opus · gate:owner-go · dep:BL-09 · cost:l · scope:mixed,latin,cyrillic | BL-09 | per script 3 arms × 3 seeds |
| BL-12 | Data and compute together: scaling curve | planned | kind:scaling · who:sol,opus · gate:owner-go · dep:BL-02,BL-03,BL-13 · cost:xl | BL-02/03 outcome sets the polytonic mix | several full runs |
| BL-13 | Larger model at middle and full length (x1.5 vs x1) | brief written 23 Nov (`T17_merged_3node.md`: Track L 50k LR check 1.0/0.7/0.5× with `lr·wd` constant, scored at 15k & 50k; 200k trunks in Wave 2 on winning data+aug recipe; 3-node cap; gated by `CP-1` / `CP-R1` via `gpt-6.2-sol xhigh`) | kind:setting/size · who:sol · gate:cp-1,cp-r1 · cost:l | — | 12 short + 4 long |
| BL-14 | Scanned modern Greek with faithful labels: Parliament transcripts matched to scanned proceedings | idea | kind:data · who:sol · gate:owner-go · cost:xl · scope:modern,scanned | — | data work |
| BL-15 | Eleni wide crops: re-crop or drop full-column paragraph-end lines | planned | kind:repair · who:sol · cost:m · scope:polytonic,validation | — | data work + check |
| BL-16 | Repair the 77 synthetic lines with wrongly drawn marks | planned | kind:repair · who:sol · cost:s · scope:polytonic,synthetic | before any final long training | small |
| BL-17 | Raised and lowered digits (footnote marks) in the alphabet | idea | kind:data · who:coordinator · cost:m | after Q2 | design first |
| BL-18 | What augmentation is worth | idea | kind:setting/aug · who:coordinator · cost:l | — | design first |
| BL-19 | Warm-up + flat learning rate + decay vs cosine | done (21 Nov 06:31: equivalent at 15k and 50k on all main panels; flat + decay adopted) | kind:setting/lr · who:coordinator · cost:m | — | short runs |
| BL-20 | Addition vs replacement: Eleni polytonic and born-digital modern Greek, +25/+50/+100% of existing old lines | in execution (T15, 20 Nov 14:45) | kind:amount/add,quality · who:sol,opus · cost:l · scope:polytonic,modern | controls: trig:BL-19 | 18 arms + controls |
| BL-21 | Length study on the adopted mix: x1, augmentation off, two weight-decay arms (0.0259 / 0.0065) × 2 seeds, one flat run per seed to 200k with decay branches at 15k/35k/50k/75k/100k/150k/200k, vs released v0.10 | done 23 Nov 09:00 (T16): weight decay 0.0259 kept (tie); x1 at 200k beats v0.10 x1 and matches v0.10 x2 on old scans, better on born-digital and Eleni; old scans still improving slowly, born-digital/Eleni flat from ~100k (QUESTIONS Q-18, Q-24) | kind:setting/length · who:sol,opus · trig:BL-20 controls scored · cost:l | BL-20 corrected amounts | 4 runs |
| BL-22 | Addition (not replacement) of V1 born-digital lines for mixed, Latin and Cyrillic: +25/+50/+100% of each script's old scanned lines (V1 holds about 100%: 31.8k / 29.0k / 17.0k) | planned (owner 20 Nov: "we could add an arm where we test adding (not replacing) born digital datasets as well per script"; T15 was narrowed to Eleni + modern; Q2 tested replacement only) | kind:amount/add · who:sol,opus · gate:owner-go · dep:BL-19 (flat schedule) · cost:l · scope:mixed,latin,cyrillic | scanned detection limits 8–17% (BL-09 would lower them); extra compute ≤2% per arm | 9 arms × 3 seeds |

| BL-23 | Leak check: remaining Eleni training sittings vs the 4 Parliament validation documents (Q-38) | **done (`T17` Track 0, 23 Nov: `0` overlaps across `3,280,859` lines / `1,936` sittings)** | kind:data · who:sol · gate:cp-1 · cost:s | — | no GPU |
| BL-24 | All of Eleni (3.3M) + full born-digital modern (600k) vs capped sets at the same shares, at 200k (Q-37) | **done (`T17` Track F + Wave 2, 2 Dec: `EB` adopted in `x2_EB_G`)** | kind:data/length · who:sol,opus · trig:BL-21 + BL-23 · gate:cp-1 · cost:l | BL-21, BL-23 | 2 arms × 2 seeds |
| BL-25 | Augmentation: nested `G1 v3` arms (`M → R → G`, equal 35% margin rate) to 200k with 50k safety gate (Q-22) | **done (`T17` Track A + Wave 2, 2 Dec: `M` won at `x1`, `G` won at `x2`; `x1.5+G` running in `Q-42`)** | kind:setting · who:sol,opus · trig:BL-21 · gate:cp-1 · cost:l | BL-21 | 3 arms × 2 seeds |
| BL-26 | Dot-leader lines (table-of-contents leaders) in synthetic data | candidate (23 Nov; `397` canonical dot-leader lines carry `58.83%` of `x2_EB_G` digital edits; live probe 4 Dec confirmed real train sets have only `0.033%` leaders; pairs with `C1` & `BL-29`) | kind:data/synthetic · who:sol · gate:owner-go · cost:s | — | design first |
| BL-27 | `T18` Wave-2 deferred architecture arms: `A5` (`Aux-Attn` behind full `TrainWithAux`/shifted teacher forcing + causal & padding masks/flattened-CE/`dropout=0`/`λ=0` contract), `A4` (`[64,64,Full]` accuracy-only), `C5` (Anti-Aliased BlurPool stem) (`Q-53`) | planned (`briefs/T18_architecture_plan_v5.md`) | kind:aspect · who:sol · gate:cp-t18-0,owner-go · cost:m · scope:all | idle nodes during `T18` Round 2 | 3 arms × 2 seeds (`100k`) |
| BL-28 | `T18` follow-up refinements: grouped `3×3` convs (`groups=c//32`), `C1` stride-2 stem skip (`c0→c3` + phase emb), Astra `4,046`-param Stage-1→mark-logit residual | planned (`briefs/T18_architecture_plan_v5.md`) | kind:aspect · who:sol · trig:Q-46/47/48=benefit · cost:m | Round-1 outcomes | 1–3 arms |
| BL-29 | Differentiable CTC dot-counting auxiliary loss (`E[n_dot] = Σ p_t(1 − p_{t-1})`, `0` serve cost) | planned (`briefs/T18_architecture_plan_v5.md`) | kind:aspect · who:sol · dep:BL-26 · cost:s · scope:born-digital | BL-26 synthetic leaders | 1 arm × 2 seeds |
| BL-30 | Post-`T18` Playbook Dep #6–8 checks on winning architecture: regularization (`G` vs `R` vs `drop_path` + ink-invariance EMA consistency) and length `> 200k` (`300k–400k`, `WD ∝ √(1/T)`) | planned (`briefs/T18_architecture_plan_v5.md`) | kind:setting/length · who:sol · trig:T18-R2-locked · cost:l | `T18` Round 2 | 2–3 arms |
| BL-31 | **`T19` Cheap Per-Book Adaptation Tool (`Q-54`):** (a) zero-label per-book BN refresh (`< 30`-GPU-min pilot on `x2_EB_G` in `CP-T18-0`; full `~2` GPU-h study in `T19`); (b) rank-4 Q/V LoRA (`72 KiB` at `x1.5 [3,6,3]`, `96 KiB` at `x2 [3,6,3]`, `144 KiB` at `6`-blk Stage 3, `168 KiB` at `7`-blk Stage 3) fine-tuned on `8–128` user-corrected lines and merged at `0` serve cost | planned (owner 2 Dec; `briefs/T18_architecture_plan_v5.md`) | kind:tool/adapt · who:sol · gate:owner-go · dep:T18-R2-locked · cost:s | pilot in `CP-T18-0`; full tool after `T18` locks architecture (keep BN layers!) | pilot `< 30` min; full `~2` GPU-h + tool |
## Relations (schedule → addition vs replacement → length)

| From | Outcome | Then | Type |
|---|---|---|---|
| BL-19 schedule | flat + decay equivalent to cosine at 15k and 50k (main panels within their detection limits) | BL-20 compute controls = variant A (one flat trunk per seed on the baseline mix, decay branches at 10 points); BL-21 = flat trunks with decay branches at each length | if-then |
| BL-19 schedule | not equivalent, or unclear (a main panel outside its limit) | BL-20 controls = variant B (10 × 2 cosine runs); BL-21 = one cosine run per length | if-then |
| BL-20 arms | — | do not depend on BL-19 (cosine, like their comparison runs); queued now | — |
| BL-20, per source (Eleni polytonic; born-digital modern) | addition beats replacement at its best level (after compute normalisation) | BL-21 mix uses addition at that level | if-then |
| BL-20, per source | replacement beats addition | BL-21 mix uses that replacement level (Eleni: Q1 level; modern: none, since Q2 replacement lost) | if-then |
| BL-20, per source | tie (within the detection limit) | BL-21 uses addition (long training needs more lines) | if-then |
| BL-20 compute curve | any | BL-21's baseline expectation: a long run improves only if it beats the curve's extrapolation | informs |
| BL-21 mix and schedule fixed | — | BL-21 runs x1, augmentation off (as every experiment so far); compared with released v0.10; size or augmentation changes are the owner's call | needs |
| BL-21 | beats v0.10 | release candidate; BL-12 continues from it | if-then |

## Items

### BL-01 · Corpus-wide word-exposure test (Q1)
- **Question:** is the rise in old-scan polytonic errors as Eleni replaces the old scans mainly about word distribution
  (forms the old data has and Eleni lacks) or about the look of the print? It decides between BL-02 and BL-03.
- **Design:** analysis of existing runs `T3-A-poly-{baseline,quarter,half,threequarter,equal,all}-middle-s{0,1,2}`;
  exposure per word form per arm (CA1 method); error rise binned by exposure change within word-frequency band, with
  source and neighbouring ink as controls; marks, letters, punctuation and curly quotes separately. Label error stays
  unknown and confounded (METHODOLOGY §2.4).
- **Steps:** Opus analysis (started 20 Nov 12:55) → coordinator checks → report in `analysis/q1_exposure/`.
- **Status:** done 20 Nov. Result (`analysis/q1_exposure/REPORT.md`): word-exposure loss explains ~7% [5–9] of the
  0→100% rise and ~22% [12–31] of the (small) 0→75% rise; ~93% of the 100% rise happens where exposure held or rose;
  72% marks on otherwise correct words, 23% curly quotes, 5% letters. Consistent with look/typeface, not proven.
  Triggers: BL-03 ready; BL-02 ready but its best case (~150–230 of 2,944 errors at 100%) is below the 3-seed spread,
  so it is measurable only around 75% or combined with a look arm; BL-04 ready for decision.

### BL-02 · Word-frequency synthetic fix along the Eleni ladder
- **Question:** as Eleni replaces old polytonic scans, do synthetic lines that restore the word frequencies the old data
  had (frequent there, rare in Eleni) keep old-scan accuracy? If yes, Eleni's share, and the data we can train on, can rise.
- **Trigger:** BL-01 finds the gap mainly distributional. Ruled out if BL-01 finds errors rise as much where exposure holds.
- **Design:** at each Eleni share (25, 50, 75, 100%), targeted synthetic lines whose number grows with the share, built
  from text carrying the forms that lose exposure (old-scan training label texts and other polytonic text; never
  validation or test text), rendered in the same typefaces and simulated damage as the existing synthetic stream so only
  the words change. Control: the same number of untargeted synthetic lines. Which draws the new lines take (part of the
  freed old slot, extra polytonic draws, or the existing untargeted synthetic draws) is fixed with the owner before freezing.
  Scored on the old-scan polytonic validation (main) and Eleni validation, end points over 3 seeds; middle length first,
  full length for the 100% point (the damage appears after ~25,000 updates).
- **Steps:** text selection and counts (Opus/Sol) → linefactory recipe (Sol) → 40-line sheets (coordinator looks) →
  freeze, field diff, paired streams (Sol) → rehearsal → runs → analysis (Opus).
- **Checkpoints:** feature counts per million lines against old scans and Eleni; sheet review; field diff.
- **Status:** ready 20 Nov, weak case: BL-01 found frequency explains ~7% of the 100% rise and ~22% of the 75% rise;
  the expected gain at 100% is inside the seed spread. Owner decides whether to run it at 50–75% only, or fold the word
  list into BL-03's arms.

### BL-03 · Look fix for polytonic
- **Question:** does giving synthetic polytonic lines the look of the old prints, one property at a time, keep
  old-scan accuracy as Eleni's share rises?
- **Trigger:** BL-01 finds errors rise regardless of exposure.
- **Design:** separate arms for typefaces close to the old prints, scan damage matched to the old scans' measured
  distribution, and neighbouring ink at the old rate; each against an untargeted control at the same share.
- **Status:** ready 20 Nov (BL-01: ~93% of the 100% rise where exposure held or rose). Owner decision.

### BL-04 · T8 full length
- **Question:** at full length, does the T8 targeted synthetic set (words and typefaces changed together) stop the
  100%-Eleni model's old-scan marks from degrading?
- **Design and jobs:** queued 20 Nov 11:36 (training 13439, 13443; scoring 13441, 13445), held 12:55 because it is not
  the clean test of either explanation. Run, redesign or drop after BL-01.
- **Status:** waiting (held).

### BL-05 · Scan-look fix for born-digital modern Greek (T12)
- **Question:** with all old scanned modern-Greek lines replaced by born-digital ones, does a scan look matched to the
  old scans' distribution close the +45% gap on scanned modern Greek?
- **Status:** done 20 Nov 15:20. Scanned modern CER (3 seeds): scan look 0.790 / 0.820 / 0.791 (mean 0.800) vs
  `T7-modern-all` 0.805 vs baseline 0.554: closes ~2% of the +0.251 pp gap. Digital modern 0.890 vs 0.899 vs 0.885.
  Low-level scan degradation (blur, grey ink, stroke weight, breakage) does not explain the gap; typefaces and print
  conventions remain (BL-06). Results `$GOCR/t12/scanlook-v2.ezKBUM/endpoint-results/`.

### BL-06 · Born-digital modern Greek in old Greek typefaces (F2)
- **Question:** does rendering the born-digital text in the old printers' typefaces, with their character mix
  (capitals, digits, en dashes, apostrophe elision, separated tonos on capitals, ˝ quotes), close what BL-05 leaves?
- **Trigger:** BL-05 leaves a large part of the gap. **Status:** waiting.

### BL-07 · Scan look on the half arm (F3)
- **Trigger:** BL-05 closes much of the gap. **Status:** waiting.

### BL-08 · Synthetic vs born-digital, modern Greek
- **Question:** at a fixed script and size, does replacing synthetic modern-Greek lines by born-digital ones change
  accuracy on scanned and on digital pages? It decides whether born-digital data should take synthetic's place.
- **Design:** 50% and 100% of the synthetic modern-Greek draws replaced by born-digital lines; scanned and real-line
  streams unchanged; 3 seeds, middle; scored on scanned modern (detects ~4.5%) and digital modern (detects ~8%).
- **Status:** planned.

### BL-09 · Larger scanned validation sets for mixed, Latin, Cyrillic
- **Question:** none by itself; it makes BL-10 and BL-11 measurable. Today these sets have 327–873 lines from 11–60
  documents and detect only 8–17% changes; 1,500–3,000 lines over ≥150–200 documents each would detect ~5%.
- **Design:** draw from good scanned sources with trusted labels (METHODOLOGY §2.3), never from training documents.
- **Status:** planned.

### BL-10 · Add, don't replace (scarce scripts)
- **Question:** for mixed, Latin and Cyrillic, does adding born-digital or synthetic lines on top of all scanned lines
  raise accuracy on scans?
- **Depends on:** BL-09. **Status:** waiting.

### BL-11 · How often can scarce scans repeat
- **Question:** how far can the share of a scarce scanned source rise (its lines repeating more) before accuracy on
  scans stops improving?
- **Depends on:** BL-09. **Status:** waiting.

### BL-12 · Data and compute together
- **Question:** with the best mix found, how does accuracy grow when data and training length grow together?
- **Depends on:** the polytonic mix (BL-02/BL-03), BL-13. **Status:** planned.

### BL-13 · Larger model at middle and full length
- **Question:** the 1.5× model beat the standard size at short length (old scans 1.16% vs 1.21%, Eleni 0.54% vs 0.64%, one
  seed); does that hold at middle and full length?
- **Status:** planned.

### BL-14 · Scanned modern Greek with faithful labels
- **Idea:** match Parliament transcripts (ParlaMint) to the scanned 1975–2000 proceedings, as Eleni was built for
  polytonic. Check the overlap of years first. **Status:** idea.

### BL-15 · Eleni wide crops
- **Finding:** 1,791 Eleni validation lines (short paragraph-end lines with full-column crops) score ~64% errors because
  the model reads show-through ink. **Plan:** re-crop or drop them in validation; count such crops in Eleni training.
- **Status:** planned.

### BL-16 · Repair 77 synthetic lines with wrongly drawn marks
- 77 of 411,730 historical synthetic polytonic lines (29 fonts) contain a mark drawn wrongly. Re-render or exclude before
  final long training. **Status:** planned.

### BL-17 · Raised and lowered digits
- Footnote digits are transcribed as plain digits; lines with them were removed and kept aside (V1, B1). **Status:** idea.

### BL-18 · What augmentation is worth
- The owner's question (19 Nov): how to answer the value of augmentation, and which kinds of augmentation work.
  **Status:** idea.

### BL-19 · Warm-up + flat learning rate + decay
- The owner's suggestion (19 Nov 06:10): test whether warm-up, a flat rate and a decay match the cosine schedule; much more
  economical if equivalent. It was recorded only as an idea and not acted on until he raised it again (20 Nov ~14:10).
- **Design:** 25%-Eleni mix, x1, 3 seeds; one flat run each to 50,000 updates with decay branches (10–20% of their length)
  at 15,000 and 50,000 plus intermediate points; compared with the existing cosine runs `T3-A-poly-quarter-middle` (15k)
  and `T6-L-quarter-full` (50k), same seeds; scored on all panels. If equivalent, the intermediate branches give BL-20's
  compute curve and the length study (BL-21) uses this schedule.
- **Status:** in execution 20 Nov 14:09 (T14; brief `briefs/T14_schedule_flat_vs_cosine.md`). BL-20 waits for its result.

### BL-20 · Addition vs replacement (Eleni polytonic, born-digital modern Greek)
- **Origin:** owner, 20 Nov: "what we mainly need to consider if simple addition is better than replacement for eleni's
  polytonic and born digital modern greek; which it probably is"; three settings sized on what already exists; added lines
  determine the extra compute; compute-only controls at ~10 points with a Bayesian normalisation.
- **Question:** for Eleni polytonic and born-digital modern Greek, is adding new lines while keeping every old scanned line
  better than replacing old lines, at the same amount of new data?
- **Runs:** baseline `T3-A-poly-baseline-middle-s{0,1,2}` (0% Eleni). Addition arms `T15-poly-add{25,50,100}` (Eleni +25 /
  +50 / +100% of the ~507k old polytonic lines) and `T15-modern-add{25,50,100}` (V1 modern +25 / +50 / +100% of 160,490), 3
  seeds, cosine middle schedule. Replacement comparisons exist: Q1 quarter/half/equal, Q2 modern half/all.
- **One change:** extra lines of one source; every existing source keeps its draws and order; added lines drawn at the
  script's real-line rate; total draws grow by exactly the added draws.
- **Compute controls:** 10 points × 2 seeds on the baseline mix; variant A (flat trunk + decay branches) or B (cosine runs)
  per BL-19; Bayesian smooth curve per panel; data effect = actual − curve at the arm's compute.
- **Scored on:** final and T9 panels, scanned and digital separately, paired differences, placebo, detection limits.
- **Not controlled:** the added script's share rises with the level; more updates (normalised).
- **Status:** in execution 20 Nov 14:45 (T15 brief `briefs/T15_addition_vs_replacement.md`).

### BL-21 · Length study on the adopted mix
- **Question:** with the settings the finished experiments chose, how does accuracy change as training gets longer, and
  where does it stop improving? Reference: released v0.10 scored on the same panels.
- **Design:** one flat run per seed (2 seeds) to 200,000 updates; decay branches scored at 15k, 35k, 50k, 75k, 100k, 150k,
  200k. x1, augmentation off, batch 256, everything else as in all experiments so far.
- **Trigger:** BL-20 compute controls scored → coordinator applies the amount rule (RETRAIN PLAN.md §12 step 1) and submits
  (step 2) without a further question (owner, 21 Nov).
- **Not part of it:** model size and augmentation changes (owner's call).
