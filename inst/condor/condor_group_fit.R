#!/usr/bin/env Rscript
# Per-job fit script for the tripletTools group-difference Condor workflow
# (condor_group_diff_workflow.py, same directory). Runs inside the
# container; fits ONE group embedding for one side (a real group, or one
# side of a null-permutation pseudo-group) of one replicate, and writes the
# embedding to a CSV. The workflow submits one job per (replicate, side)
# pair -- the true split contributes 2 jobs, and each null permutation
# contributes 2 more.
#
# Usage (all arguments are --key=value, order doesn't matter):
#   Rscript condor_group_fit.R \
#     --triplet_data=side_data.csv \
#     --output=embedding.csv \
#     --d=5 --seed=1003 --final_seed=10001003 \
#     --fit_mode=alpha1|joint \
#     --max_epochs=50000 --tolerance=1e-4 --tol_window=10000 \
#     --device=cpu --geometry=euclidean --radius=1 --norm_penalty=0 \
#     --alpha_test_frac=0.5 --max_outer=15 --tol_log_alpha=0.05
#
# --triplet_data must already be filtered to just this side's participants
# -- condor_group_diff_workflow.py writes one such filtered CSV per
# (replicate, side) pair before submitting any jobs. This script does no
# participant filtering itself, only fitting.
#
# --d is fixed across every job in the workflow (chosen beforehand, e.g. via
# a local estimate_dimensionality() run on the pooled data) -- re-selecting
# it per replicate would be prohibitively slow and would entangle
# dimensionality selection with the group-difference test itself.
#
# --fit_mode controls which choice-model procedure this side's embedding is
# fit under:
#
#   alpha1 (default, original behavior): a single run_group_embedding_from_list()
#     call at the crowd-kernel default (alpha = 1). Matches a Condor run
#     from before joint alpha estimation existed in this package.
#
#   joint: the real production recipe condor_workflow.py's stages 3-5 (and
#     run_group_embedding_workflow()'s steps 2-4) use, run sequentially in
#     this one job rather than as three separate Condor stages -- there is
#     no restart grid at any step here (one restart per step), so there is
#     nothing to gain from spreading it across jobs the way the main
#     workflow's final/final_final stages do:
#       1. run_group_embedding_from_list() -- alpha = 1 CKL warm start.
#       2. estimate_group_alpha() -- coordinate-ascent alpha estimation,
#          warm-started from step 1, profiling alpha on an alpha_test
#          sub-pool of sampleSet == "test" (see that function's own
#          "Where alpha is profiled from" docs).
#       3. fold_alpha_test_to_train() -- alpha_test's only job is done once
#          alpha is fixed, so fold it back into training before the final fit.
#       4. fit_group_embedding_restarts_at_alpha(..., n_restarts = 1L) -- the
#          actual production fit at the now-fixed alpha, via --final_seed
#          (deliberately a *different* seed from --seed/warm start's, so the
#          final restart isn't just re-running the identical warm-start
#          initialization).
#     Besides the embedding file (--output), this mode also writes a small
#     companion "<output>_alpha.csv" (alpha, log_alpha, ci_lo, ci_hi,
#     n_test_fit, n_alpha_test) -- condor_group_diff_workflow.py reads this
#     directly (no extra Condor job) to compute each replicate's alpha
#     difference between sides. alpha1 mode writes the same-shaped file with
#     alpha = 1 fixed and NA CI/n fields, so the Python side can read one
#     consistent output shape regardless of --fit_mode. Deliberately does
#     NOT write the warm-start/coordinate-ascent history -- with up to
#     2*(1+n_permutations) of these jobs, that per-job diagnostic detail
#     isn't needed to compute the workflow's three summary statistics, and
#     skipping it keeps this stage's output volume down.
#
# --alpha_test_frac/--max_outer/--tol_log_alpha are required for every job
# (the package's established "always pass everything" convention -- see
# condor_fit.R) but only read when --fit_mode=joint. --final_seed is
# likewise always required, but only used in joint mode.

parse_args <- function(raw) {
  bad <- !grepl("^--[^=]+=", raw)
  if (any(bad)) {
    stop("Arguments must be --key=value; got: ", paste(raw[bad], collapse = ", "), call. = FALSE)
  }
  kv <- sub("^--", "", raw)
  keys <- sub("=.*$", "", kv)
  vals <- sub("^[^=]*=", "", kv)
  setNames(as.list(vals), keys)
}

opt <- parse_args(commandArgs(trailingOnly = TRUE))

required <- c("triplet_data", "output", "d", "seed", "final_seed", "fit_mode",
              "max_epochs", "tolerance", "tol_window", "device", "geometry",
              "radius", "norm_penalty", "alpha_test_frac", "max_outer", "tol_log_alpha")
missing <- setdiff(required, names(opt))
if (length(missing)) {
  stop("Missing required arguments: ", paste0("--", missing, collapse = ", "), call. = FALSE)
}
if (!opt$fit_mode %in% c("alpha1", "joint")) {
  stop("--fit_mode must be one of: alpha1, joint", call. = FALSE)
}

suppressPackageStartupMessages(library(tripletTools))

d            <- as.integer(opt$d)
seed         <- as.integer(opt$seed)
final_seed   <- as.integer(opt$final_seed)
max_epochs   <- as.integer(opt$max_epochs)
tolerance    <- as.numeric(opt$tolerance)
tol_window   <- as.integer(opt$tol_window)
device       <- if (opt$device %in% c("NULL", "NA", "")) NULL else opt$device
geometry     <- opt$geometry
radius       <- as.numeric(opt$radius)
norm_penalty <- as.numeric(opt$norm_penalty)

triplet_list <- get.combined(opt$triplet_data)

alpha_out_path <- sub("\\.csv$", "_alpha.csv", opt$output)

if (opt$fit_mode == "alpha1") {
  out <- run_group_embedding_from_list(
    triplet_list = triplet_list,
    d            = d,
    max_epochs   = max_epochs,
    tolerance    = tolerance,
    tol_window   = tol_window,
    seed         = seed,
    device       = device,
    geometry     = geometry,
    radius       = radius,
    norm_penalty = norm_penalty
  )

  embedding_out <- cbind(item = rownames(out$embedding), as.data.frame(out$embedding))
  write.csv(embedding_out, opt$output, row.names = FALSE)

  # Fixed alpha = 1, not estimated -- NA CI/n fields keep this file's shape
  # identical to the joint-mode version below, so condor_group_diff_workflow.py
  # can read it the same way regardless of --fit_mode.
  write.csv(data.frame(alpha = 1, log_alpha = 0,
                        ci_lo = NA_real_, ci_hi = NA_real_,
                        n_test_fit = NA_integer_, n_alpha_test = NA_integer_),
            alpha_out_path, row.names = FALSE)
  quit(status = 0)
}

# --- fit_mode == "joint" -----------------------------------------------------
# Steps 1-4 in the header comment above. Same _fit_offline()-bypass pattern
# estimate_group_alpha()/fit_group_embedding_restarts_at_alpha() already use
# internally -- nothing new here, just chained sequentially in one job.

warm <- run_group_embedding_from_list(
  triplet_list = triplet_list,
  d            = d,
  max_epochs   = max_epochs,
  tolerance    = tolerance,
  tol_window   = tol_window,
  seed         = seed,
  device       = device,
  geometry     = geometry,
  radius       = radius,
  norm_penalty = norm_penalty
)

joint <- estimate_group_alpha(
  triplet_list    = triplet_list,
  warm_start      = warm$embedding,
  max_epochs      = max_epochs,
  tolerance       = tolerance,
  tol_window      = tol_window,
  device          = device,
  norm_penalty    = norm_penalty,
  seed            = seed,
  alpha_test_frac = as.numeric(opt$alpha_test_frac),
  max_outer       = as.integer(opt$max_outer),
  tol_log_alpha   = as.numeric(opt$tol_log_alpha)
)
message(sprintf("[condor_group_fit joint] alpha=%.6g (log_alpha=%.4f), n_test_fit=%d, n_alpha_test=%d",
                 joint$alpha, joint$log_alpha, joint$n_test_fit, joint$n_alpha_test))

folded <- fold_alpha_test_to_train(triplet_list, joint$alpha_test_rows)

final <- fit_group_embedding_restarts_at_alpha(
  triplet_list = folded,
  d            = d,
  alpha        = joint$alpha,
  n_restarts   = 1L,
  seed         = final_seed,
  max_epochs   = max_epochs,
  tolerance    = tolerance,
  tol_window   = tol_window,
  device       = device,
  norm_penalty = norm_penalty,
  verbose      = FALSE
)
message(sprintf("[condor_group_fit joint] final-final: seed=%d, alpha=%.6g, test loss=%.6f",
                 final_seed, joint$alpha, final$loss))

embedding_out <- cbind(item = rownames(final$embedding), as.data.frame(final$embedding))
write.csv(embedding_out, opt$output, row.names = FALSE)

write.csv(data.frame(alpha = joint$alpha, log_alpha = joint$log_alpha,
                      ci_lo = joint$ci[1], ci_hi = joint$ci[2],
                      n_test_fit = joint$n_test_fit, n_alpha_test = joint$n_alpha_test),
          alpha_out_path, row.names = FALSE)
