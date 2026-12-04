# Deploying the group-difference test on CHTC

This describes how to run `condor_group_diff_workflow.py` — the Condor-scale
companion to the local R function `group_difference_test()` — from a CHTC
(or other HTCondor) submit node / access point. See
`?group_difference_test` (or its roxygen docs in
`R/group_difference_test.R`) for the full statistical rationale; this file
only covers deployment mechanics.

No R installation is needed on the submit node. Every actual computation
(embedding fits, Procrustes comparisons) runs inside the `tripletTools`
container image on Condor execute nodes.

## Prerequisites (submit node only)

- Python 3
- PyYAML: `pip install --user pyyaml`
- HTCondor client tools (`condor_submit`, `condor_wait`, `condor_q`) —
  already present on any CHTC access point

## Step 1: Get the workflow scripts

```bash
git clone https://github.com/Knowledge-and-Concepts-Lab/tripletTools.git
# or, if you already have a clone: cd tripletTools && git pull
```

Copy **three** files into your working directory — not just one R script.
This workflow needs two R scripts (`condor_group_fit.R` and
`condor_group_compare.R`), and their names are easy to confuse with the
*other* Condor workflow in this same directory (`condor_workflow.py` /
`condor_fit.R`, for dimensionality search + a single production embedding —
a different thing from the group-difference test):

```bash
cp tripletTools/inst/condor/condor_group_diff_workflow.py .
cp tripletTools/inst/condor/condor_group_fit.R .
cp tripletTools/inst/condor/condor_group_compare.R .
cp tripletTools/inst/condor/group_diff_params_template.yml ./my_params.yml
```

**The two R scripts must live in the same directory as
`condor_group_diff_workflow.py`.** The workflow locates them relative to its
own file path, not relative to whatever directory you happen to run it
from — if they're missing from that directory, job submission will fail
immediately (the submit file's `transfer_input_files` will reference a
nonexistent path).

You do **not** need to clone/copy the whole `tripletTools` repo into your
working directory — just these three files (plus the two CSVs from Step 2).

## Step 2: Prepare your two input files

**This is the part most likely to trip you up: the workflow takes raw
triplet judgment data, not precomputed embeddings.** It fits every
embedding itself, twice per replicate (once per group/pseudo-group side) —
that's the whole point of the permutation test. You provide:

1. **A combined triplet-judgment CSV** — one row per triplet trial, with (at
   minimum) columns `worker_id`, `Center`, `Left`, `Right`, `Answer`,
   `sampleSet` (the format `get.combined()` reads). See
   `inst/extdata/icon_all_triplets.csv` in the repo for a real example of
   this format. This is your raw data exactly as collected — the same file
   you'd hand to `run_embeddings_from_list()`/`get.combined()` locally.

2. **A group-labels CSV** — exactly two columns, `worker_id` and `group`:

   ```csv
   worker_id,group
   p001,patient
   p002,patient
   p003,patient
   ...
   p050,control
   ```

   Must cover *exactly* the same worker IDs as the triplet CSV (the workflow
   checks this and exits with a clear error listing any mismatches), with
   exactly two distinct `group` values, each with at least 3 participants.

Upload both files into the same working directory as the three scripts from
Step 1 (`scp`, or however you already move data onto the access point).

## Step 3: Choose `d` beforehand

Embedding dimensionality (`d`) is fixed across the true split *and every
null permutation* — it is never re-selected per replicate, since doing so
would be prohibitively slow (hundreds of permutations × a full
dimensionality search each) and would entangle dimensionality selection
with the group-difference test itself. Choose it once, beforehand, e.g. by
running `estimate_dimensionality()` locally on the pooled (both-groups)
data, or by reusing `d` from a smaller local `group_difference_test()` pilot
run on a subsample.

## Step 4: Edit the config

Open `my_params.yml` and set at minimum:

- `d` — **required**; the workflow refuses to run without it (see Step 3)
- `n_permutations` — default 999; each one costs 2 embedding fits, so total
  Condor jobs = `3 * (1 + n_permutations)` (2 fit jobs + 1 compare job per
  replicate, including the true split)
- `seed` — controls both the random participant partitions and each
  embedding's own fitting seed
- `fit_mode` — `alpha1` (default) or `joint`. `alpha1` fits each side at a
  single crowd-kernel (alpha = 1) embedding, the original behavior. `joint`
  instead runs the full production recipe per side per replicate (alpha = 1
  warm start → `estimate_group_alpha()` coordinate ascent → fold the
  alpha-profiling sub-pool back into training → one production restart at
  the now-fixed alpha) — use this when the real groups being compared were
  themselves fit this way, since a plain alpha = 1 null doesn't capture the
  extra fitting variability the joint procedure introduces, or their
  alphas are expected to differ. Substantially more expensive per job (see
  `group_diff_params_template.yml`'s own comment for real timing) but the
  same job *count*. See `condor_group_fit.R`'s header comment for the exact
  step-by-step breakdown.
- `m` — default 10; how many most-discrepant items
  `find_discrepant_items()` scores for the `bottom_m_mean_correlation`
  statistic (see "Statistics" below). Fix this before looking at the real
  data's own discrepant-item ranking.
- `alpha_test_frac` / `max_outer` / `tol_log_alpha` — only used when
  `fit_mode: joint`; passed straight through to `estimate_group_alpha()`.
- `condor.container_image` — defaults to `:latest`. If you've just pushed a
  change to the package and want to be certain you're running that exact
  build rather than risk a stale per-execute-node image cache, pin to the
  commit-SHA tag instead (`:sha-<full 40-char commit SHA>`) — both tags are
  published by every build.
- `condor.resources` / the embedding-fit settings (`max_epochs`, `device`,
  etc.) — see the comments in `group_diff_params_template.yml` for what
  each one does and its default.

## Step 5: Deploy

```bash
python3 condor_group_diff_workflow.py triplet_data.csv group_labels.csv my_params.yml
```

This submits Stage 1 (one Condor job per (replicate, side) pair — all of
them together, so HTCondor negotiates however many can run concurrently)
and blocks on `condor_wait` until every one finishes; then submits and waits
on Stage 2 (one comparison job per replicate); then aggregates the results
locally. Since it only *orchestrates* — the actual fitting/comparison work
all happens as Condor jobs, not in this process — it's safe to run directly
on the access point inside a persistent session (`screen`/`tmux`/`nohup`)
rather than as a Condor job itself.

## Statistics

Three complementary statistics are computed for every replicate and
compared against the same null distribution (the `1 + n_permutations`
replicates from Stage 1/2):

- **`procrustes_correlation`** — a single aggregate Procrustes correlation
  across every item (`1 - get.rep.dist()`'s distance). Tested low-tail: the
  true split's correlation unusually *low* relative to random partitions
  is evidence the groups differ. Can be diluted on a large item set if
  only a small subset of items actually differ.
- **`bottom_m_mean_correlation`** — mean correlation of the `m`
  most-discrepant items (`find_discrepant_items()`, no shared
  alignment/rotation step, so one bad item can't distort every other
  item's score the way it can for a Procrustes fit). Also tested low-tail.
  A complementary, localized-difference statistic — useful when a real
  difference is concentrated in a handful of items rather than spread
  across the whole representation.
- **`alpha_diff`** (`alpha_a - alpha_b`) — the two sides' selected
  choice-model alphas. Only meaningful with `fit_mode: joint` (`alpha1`
  fixes alpha = 1 on both sides, so this is identically 0 for every
  replicate). Tested **high**-tail on `abs(alpha_diff)` — the opposite
  direction from the other two statistics: a genuine difference in
  choice-model shape should make the true split's `|alpha_diff|` unusually
  *large* relative to random partitions, not small.

## Outputs

Written to `output_dir` (default `condor_group_diff_output/`, set in
`my_params.yml`):

| File | Contents |
|---|---|
| `stage1_fit/embedding_repN_side{A,B}.csv` | Every fitted embedding (true split = replicate 0) |
| `stage1_fit/embedding_repN_side{A,B}_alpha.csv` | Each side's selected alpha (fixed at 1 when `fit_mode: alpha1`) |
| `stage2_compare/compare_N.csv` | Each replicate's `procrustes_correlation`/`bottom_m_mean_correlation` |
| `null_distribution.csv` | All `1 + n_permutations` replicates' statistics (including `alpha_a`/`alpha_b`/`alpha_diff`), with an `is_true` flag |
| `summary.csv` | Observed values, null-distribution means, and p-values for all three statistics |
| `run_manifest.txt` | Group sizes, `d`, `fit_mode`, `m`, `n_permutations`, the final results, container image, for provenance |

## Troubleshooting

A **held** job (not failed, not running) is handled automatically now —
the driver polls rather than blocking on a single `condor_wait`, and
auto-releases anything it finds held via `condor_q -held` (up to 3 times
per job before giving up). This covers the common case of a transient
bad execute node (e.g. a broken Docker/CVMFS mount on just that one
machine) — `condor_release` fixes it because the matchmaker reassigns
the job elsewhere. You'll see `job ... is held (auto-release N/3) --
<reason>` printed when this happens; no manual action needed unless it
exhausts all 3 releases.

If the driver does exit (either "held again after 3 automatic releases"
or "did not produce expected output"), check the printed `.log` path and
the corresponding `.out`/`.err` files in the stage directory. The hold
reason or `.err` content printed in the exit message usually tells you
whether it's a real recurring problem (common causes: a typo'd container
image tag, or `request_disk` too small for the pulled image — see
`request_disk` in the config) or just needs releasing once more by hand
(`condor_q -hold`, `condor_release <job-id>`).
