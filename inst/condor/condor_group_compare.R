#!/usr/bin/env Rscript
# Per-job comparison script for the tripletTools group-difference Condor
# workflow (condor_group_diff_workflow.py, same directory). Runs inside the
# container; reads one replicate's two already-fitted side embeddings and
# writes ONE result row with two complementary discrepancy statistics. The
# workflow submits one of these jobs per replicate (the true split plus
# every null permutation), only after every condor_group_fit.R job from the
# earlier fitting stage has completed.
#
# Usage:
#   Rscript condor_group_compare.R \
#     --embedding_a=embedding_repN_sideA.csv \
#     --embedding_b=embedding_repN_sideB.csv \
#     --output=compare_repN.csv \
#     --replicate_id=N --is_true=TRUE|FALSE --m=10
#
# Two statistics, computed on the same pair of embeddings but sensitive to
# different kinds of difference:
#
#   procrustes_correlation: 1 - get.rep.dist()'s distance -- the same
#     Procrustes correlation convention used throughout tripletTools (e.g.
#     the "Comparing Triplet Embeddings" vignette), computed via
#     get.rep.dist() itself rather than re-deriving the ss -> correlation
#     formula here. metric = "corr_dist" is passed explicitly since
#     get.rep.dist()'s default is the (unrelated, standard Procrustes)
#     sqrt(ss) distance, not this 1-minus-correlation convention. A single
#     aggregate number across every item -- can be diluted by a large item
#     set if only a small subset of items actually differ between groups.
#
#   bottom_m_mean_correlation: mean of the m lowest (most discrepant)
#     per-item correlations from find_discrepant_items(), which ranks items
#     by how much their own distance-to-everything-else profile differs
#     between the two embeddings, without any shared alignment/rotation
#     step (so it cannot be distorted by one bad item the way a Procrustes
#     fit's shared rotation can -- see that function's own docs). m is
#     fixed in advance (passed in, not chosen after looking at the data) so
#     this is a valid extreme-order-statistic test when compared across
#     replicates computed the same way.
#
# find_discrepant_items(embedding1, embedding2, k = m) already returns the m
# most-discrepant items sorted ascending by correlation, so no separate
# full-ranking-then-slice step is needed -- mean(result$correlation) is
# exactly the bottom-m mean.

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

required <- c("embedding_a", "embedding_b", "output", "replicate_id", "is_true", "m")
missing <- setdiff(required, names(opt))
if (length(missing)) {
  stop("Missing required arguments: ", paste0("--", missing, collapse = ", "), call. = FALSE)
}

suppressPackageStartupMessages(library(tripletTools))

read_embedding <- function(path) {
  df <- read.csv(path, stringsAsFactors = FALSE)
  m <- as.matrix(df[, grepl("^dim_", names(df)), drop = FALSE])
  rownames(m) <- df$item
  m
}

emb_a <- read_embedding(opt$embedding_a)
emb_b <- read_embedding(opt$embedding_b)

if (!setequal(rownames(emb_a), rownames(emb_b))) {
  stop("The two embeddings do not contain the same set of items.")
}
emb_b <- emb_b[rownames(emb_a), , drop = FALSE]

sdist <- get.rep.dist(list(a = emb_a, b = emb_b), metric = "corr_dist")
procrustes_correlation <- 1 - sdist[1, 2]

m <- as.integer(opt$m)
discrepant <- find_discrepant_items(emb_a, emb_b, k = m)
bottom_m_mean_correlation <- mean(discrepant$correlation)

result <- data.frame(
  replicate_id              = as.integer(opt$replicate_id),
  is_true                   = as.logical(opt$is_true),
  procrustes_correlation    = procrustes_correlation,
  bottom_m_mean_correlation = bottom_m_mean_correlation,
  m                         = m,
  stringsAsFactors = FALSE
)
write.csv(result, opt$output, row.names = FALSE)
