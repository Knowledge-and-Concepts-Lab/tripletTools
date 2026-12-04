# Negative log-likelihood of triplet data under an embedding + choice model

Companion to
[`model.strength`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/model.strength.md)'s
`alpha` argument: where that function reports the choice model's
predicted-winner probability (a per-triplet "how easy should this be"
score, independent of what was actually answered), this function scores
the triplets' *actual* `Answer` values against the same TSTE/Student-t
choice model (the same \\\alpha\\ fit by
[`estimate_group_alpha`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/estimate_group_alpha.md)/
[`fit_group_embedding_restarts_at_alpha`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/fit_group_embedding_restarts_at_alpha.md),
where \\\alpha = 1\\ is exactly crowd-kernel \\\mu = 1\\) – i.e. how
well a fixed embedding and a fixed \\\alpha\\ jointly explain a held-out
set of real triplet responses, as a single likelihood-based number
rather than
[`get.hoacc`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/get.hoacc.md)'s
proportion-correct accuracy.

## Usage

``` r
model.nll(model, vdat, isemb = TRUE, alpha = 1, per_trial = FALSE)
```

## Arguments

- model:

  An embedding or distance matrix, same convention as
  [`model.strength`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/model.strength.md)/[`test.model`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/test.model.md):
  row names must match the item codes used in `vdat`.

- vdat:

  Data frame of triplet data. Must contain `Center`, `Left`, `Right`,
  and `Answer` columns (`Answer` must equal either `Left` or `Right` for
  every row – unlike
  [`model.strength`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/model.strength.md),
  which never looks at `Answer` at all, this function needs it to know
  which option was actually chosen).

- isemb:

  Logical; if `TRUE` (default), `model` is treated as embedding
  coordinates and [`dist`](https://rdrr.io/r/stats/dist.html) is used to
  compute distances. If `FALSE`, `model` is treated as an
  already-computed (symmetric) distance matrix.

- alpha:

  Choice-model \\\alpha\\. Default `1` (crowd-kernel \\\mu = 1\\).

- per_trial:

  Logical; if `TRUE`, return the vector of per-triplet negative
  log-likelihoods (same length/order as `vdat`'s rows) instead of their
  sum. Default `FALSE`.

## Value

If `per_trial = FALSE` (default): a single number, the total negative
log-likelihood (sum of `-log(p)` across triplets) of `vdat`'s `Answer`s
under `model` and `alpha`. If `per_trial = TRUE`: a numeric vector of
per-triplet negative log-likelihoods.

## Details

For each triplet, the choice-model probability of the item the
participant actually chose (`Answer`) is computed from the embedding's
(or distance matrix's) `Center`-to-`Left`/ `Center`-to-`Right`
distances, exactly as
[`model.strength`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/model.strength.md)'s
`alpha` path does – except indexed by the true winner rather than the
predicted one, so an embedding that gets a triplet "wrong" (predicts the
other option closer) still contributes a well-defined, appropriately
large, negative-log-likelihood penalty rather than being scored as
simply incorrect. The total negative log-likelihood is the sum of
`-log(p)` across triplets (or the per-triplet vector, with
`per_trial = TRUE`); lower is better, `0` is a perfect fit.

No scale parameter is fit here – the embedding's own distances are used
as-is, on the assumption they are already at the scale they were fit at
(the same assumption
[`model.strength`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/model.strength.md)'s
`alpha` path makes). This is deliberately simpler than
[`estimate_group_alpha()`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/estimate_group_alpha.md)'s/[`summarize_joint_estimation()`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/summarize_joint_estimation.md)'s
own internal profiled-likelihood machinery, which additionally profiles
a log-scale nuisance parameter – appropriate there because it's
comparing an embedding against *different* participants' trials or
refitting it; here the embedding and the triplets being scored are
assumed to already correspond.

## See also

[`model.strength`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/model.strength.md)
for the predicted-winner probability this reuses, and
[`get.hoacc`](https://knowledge-and-concepts-lab.github.io/tripletTools/reference/get.hoacc.md)
for proportion-correct accuracy on the same kind of held-out triplet
data.

## Examples

``` r
emb <- icon_emb_ind[[1]] # Embedding for participant 1
trips <- icon_triplets[[1]] # Triplets for participant 1

# Get held-out (test) trials only
vdat <- subset(trips, trips$sampleSet == "test")

# Total negative log-likelihood at the default crowd-kernel alpha = 1
model.nll(emb, vdat)
#> [1] 7.244457

# Per-triplet breakdown, at a different alpha
model.nll(emb, vdat, alpha = 5, per_trial = TRUE)
#>  [1] 0.71569300 0.09425534 0.07018440 0.09781071 0.65044220 0.73534177
#>  [7] 0.05468923 0.79538833 0.98527777 0.56823540 0.66212807 0.10069624
#> [13] 0.06911201 0.70861115 0.68163232 0.13948284
```
