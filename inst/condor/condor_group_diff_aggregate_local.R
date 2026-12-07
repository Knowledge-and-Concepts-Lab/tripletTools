#!/usr/bin/env Rscript
# Local, Condor-free aggregation of condor_group_diff_workflow.py's Stage 1
# (fit) output -- for when one or a few replicates' fit jobs are taking far
# longer than the rest (fit_mode: "joint" can land a specific replicate's
# coordinate-ascent loop in a genuinely slow-converging regime -- see the
# recovery-sweep history in CLAUDE.md for the same pattern elsewhere in this
# package) and you don't want the whole analysis blocked on them.
#
# This reimplements condor_group_compare.R's per-replicate statistics and
# condor_group_diff_workflow.py's main()-level aggregation/p-value logic
# purely in R, reading directly from whatever embedding_repN_side{A,B}.csv
# (+ their _alpha.csv companions) files already exist in a downloaded copy
# of the real run's stage1_fit/ directory. Any replicate missing one or both
# sides (e.g. a still-running straggler) is skipped and reported, not
# silently dropped -- the resulting null distribution is based on fewer than
# the originally configured n_permutations, which is reflected in the
# written summary/manifest. Re-run (or re-aggregate once stragglers finish)
# for the definitive result.
#
# From an interactive R session (e.g. RStudio), source this file -- the
# block at the bottom that parses command-line arguments only runs when the
# file is executed non-interactively (via Rscript), so sourcing it just
# defines aggregate_group_diff_stage1() for you to call directly:
#
#   source("condor_group_diff_aggregate_local.R")
#   res <- aggregate_group_diff_stage1(stage1_dir = "stage1_fit", m = 10,
#                                       output_dir = ".")
#   res$summary
#
# From the command line instead:
#   Rscript condor_group_diff_aggregate_local.R \
#     --stage1_dir=stage1_fit --output_dir=. --m=10
#
# stage1_dir: directory containing embedding_repN_side{A,B}.csv and
#   embedding_repN_side{A,B}_alpha.csv (condor_group_fit.R's own output
#   naming) -- e.g. a local copy of the real output_dir's stage1_fit/
#   subdirectory, downloaded via scp/rsync from the submit node.
# output_dir: where to write null_distribution.csv/summary.csv/
#   run_manifest.txt. NULL (the function default) skips writing any files
#   and just returns the result; the CLI defaults it to "." instead.
# m: must match whatever `m` was set in the real run's params.yml -- fixed
#   in advance, not re-chosen now (see condor_group_compare.R's own docs for
#   why this matters for bottom_m_mean_correlation's validity as a
#   permutation test).

suppressPackageStartupMessages(library(tripletTools))

aggregate_group_diff_stage1 <- function(stage1_dir, m, output_dir = NULL) {
  m <- as.integer(m)

  read_embedding <- function(path) {
    df <- read.csv(path, stringsAsFactors = FALSE)
    mat <- as.matrix(df[, grepl("^dim_", names(df)), drop = FALSE])
    rownames(mat) <- df$item
    mat
  }

  # Same one-sided permutation p-value formulas as
  # condor_group_diff_workflow.py's permutation_p_value()/
  # permutation_p_value_high() -- low-tail for procrustes_correlation/
  # bottom_m_mean_correlation (true groups disagree *more* than random
  # partitions), high-tail for |alpha_diff| (a genuine choice-model-shape
  # difference should make the true split's alpha difference unusually
  # *large*, not small).
  permutation_p_value <- function(observed, null_values) {
    n <- length(null_values)
    n_as_extreme <- sum(null_values <= observed)
    (1 + n_as_extreme) / (1 + n)
  }

  permutation_p_value_high <- function(observed, null_values) {
    n <- length(null_values)
    n_as_extreme <- sum(null_values >= observed)
    (1 + n_as_extreme) / (1 + n)
  }

  emb_files <- list.files(stage1_dir, pattern = "^embedding_rep[0-9]+_side[AB]\\.csv$")
  if (!length(emb_files)) {
    stop("No embedding_repN_side{A,B}.csv files found in ", stage1_dir)
  }
  ids <- sort(unique(as.integer(sub("^embedding_rep([0-9]+)_side[AB]\\.csv$", "\\1", emb_files))))

  results <- list()
  skipped <- integer(0)

  for (id in ids) {
    path_a <- file.path(stage1_dir, sprintf("embedding_rep%d_sideA.csv", id))
    path_b <- file.path(stage1_dir, sprintf("embedding_rep%d_sideB.csv", id))
    alpha_path_a <- file.path(stage1_dir, sprintf("embedding_rep%d_sideA_alpha.csv", id))
    alpha_path_b <- file.path(stage1_dir, sprintf("embedding_rep%d_sideB_alpha.csv", id))

    paths <- c(path_a, path_b, alpha_path_a, alpha_path_b)
    ok <- all(file.exists(paths)) && all(file.size(paths) > 0)
    if (!ok) {
      skipped <- c(skipped, id)
      next
    }

    emb_a <- read_embedding(path_a)
    emb_b <- read_embedding(path_b)
    if (!setequal(rownames(emb_a), rownames(emb_b))) {
      stop("Replicate ", id, ": the two embeddings do not contain the same set of items.")
    }
    emb_b <- emb_b[rownames(emb_a), , drop = FALSE]

    sdist <- get.rep.dist(list(a = emb_a, b = emb_b), metric = "corr_dist")
    procrustes_correlation <- 1 - sdist[1, 2]

    discrepant <- find_discrepant_items(emb_a, emb_b, k = m)
    bottom_m_mean_correlation <- mean(discrepant$correlation)

    alpha_a <- read.csv(alpha_path_a, stringsAsFactors = FALSE)$alpha[1]
    alpha_b <- read.csv(alpha_path_b, stringsAsFactors = FALSE)$alpha[1]

    results[[length(results) + 1]] <- data.frame(
      replicate_id = id,
      is_true = (id == 0),
      procrustes_correlation = procrustes_correlation,
      bottom_m_mean_correlation = bottom_m_mean_correlation,
      alpha_a = alpha_a,
      alpha_b = alpha_b,
      alpha_diff = alpha_a - alpha_b,
      stringsAsFactors = FALSE
    )
  }

  if (length(skipped)) {
    message("Skipped ", length(skipped), " incomplete replicate(s): ",
            paste(skipped, collapse = ", "))
  }

  null_distribution <- do.call(rbind, results)
  if (is.null(null_distribution) || !any(null_distribution$is_true)) {
    stop("The true split (replicate 0) is not complete in ", stage1_dir,
         " -- cannot compute p-values without it.")
  }
  if (sum(!null_distribution$is_true) < 1) {
    stop("No complete null-permutation replicates found -- nothing to compare the true split against.")
  }

  true_row <- null_distribution[null_distribution$is_true, ]
  null_rows <- null_distribution[!null_distribution$is_true, ]

  observed_corr <- true_row$procrustes_correlation
  null_corr <- null_rows$procrustes_correlation
  p_corr <- permutation_p_value(observed_corr, null_corr)

  observed_bottom_m <- true_row$bottom_m_mean_correlation
  null_bottom_m <- null_rows$bottom_m_mean_correlation
  p_bottom_m <- permutation_p_value(observed_bottom_m, null_bottom_m)

  observed_abs_alpha_diff <- abs(true_row$alpha_diff)
  null_abs_alpha_diff <- abs(null_rows$alpha_diff)
  p_alpha_diff <- permutation_p_value_high(observed_abs_alpha_diff, null_abs_alpha_diff)

  summary_df <- data.frame(
    m = m,
    n_permutations_used = nrow(null_rows),
    n_skipped = length(skipped),
    observed_procrustes_correlation = observed_corr,
    observed_bottom_m_mean_correlation = observed_bottom_m,
    observed_alpha_a = true_row$alpha_a,
    observed_alpha_b = true_row$alpha_b,
    observed_abs_alpha_diff = observed_abs_alpha_diff,
    mean_null_procrustes_correlation = mean(null_corr),
    mean_null_bottom_m_mean_correlation = mean(null_bottom_m),
    mean_null_abs_alpha_diff = mean(null_abs_alpha_diff),
    p_value_procrustes_correlation = p_corr,
    p_value_bottom_m_mean_correlation = p_bottom_m,
    p_value_alpha_diff = p_alpha_diff,
    stringsAsFactors = FALSE
  )

  message(sprintf(
    "procrustes_correlation=%.4f (p=%.4f)  bottom_%d_mean_correlation=%.4f (p=%.4f)  abs_alpha_diff=%.4f (p=%.4f)",
    observed_corr, p_corr, m, observed_bottom_m, p_bottom_m, observed_abs_alpha_diff, p_alpha_diff
  ))
  message(sprintf("Used %d of %d discovered replicate(s) (%d skipped as incomplete).",
                   nrow(null_distribution), length(ids), length(skipped)))

  if (!is.null(output_dir)) {
    dir.create(output_dir, showWarnings = FALSE, recursive = TRUE)
    write.csv(null_distribution, file.path(output_dir, "null_distribution.csv"), row.names = FALSE)
    write.csv(summary_df, file.path(output_dir, "summary.csv"), row.names = FALSE)

    is_complete <- length(skipped) == 0
    manifest <- c(
      sprintf("Run finished:   %s (LOCAL aggregation, not condor_group_diff_workflow.py)",
              format(Sys.time(), tz = "UTC")),
      sprintf("stage1_dir:                        %s", normalizePath(stage1_dir)),
      sprintf("m:                                 %d", m),
      sprintf("n_permutations_used:               %d", nrow(null_rows)),
      sprintf("skipped replicate(s) (incomplete): %s",
              if (length(skipped)) paste(skipped, collapse = ", ") else "none"),
      sprintf("observed_procrustes_correlation:    %.6f", observed_corr),
      sprintf("p_value (procrustes):               %.6f", p_corr),
      sprintf("observed_bottom_m_mean_correlation: %.6f", observed_bottom_m),
      sprintf("p_value (bottom_m):                 %.6f", p_bottom_m),
      sprintf("observed_abs_alpha_diff:            %.6f", observed_abs_alpha_diff),
      sprintf("p_value (alpha_diff):               %.6f", p_alpha_diff),
      "",
      if (is_complete) {
        c("NOTE: every discovered replicate was complete -- this reflects the full",
          "set of Stage 1 output in stage1_dir, equivalent to condor_group_diff_workflow.py's",
          "own Stage 2 + aggregation, just run locally instead of via Condor (e.g. because",
          "the orchestrator process itself was no longer running to launch Stage 2).")
      } else {
        c("NOTE: this is a PARTIAL recovery run computed locally, outside Condor,",
          "from whichever Stage 1 replicates had already finished -- p-values are",
          "based on n_permutations_used null replicates, not whatever n_permutations",
          "was originally configured. Re-run with more replicates included (or the",
          "full condor_group_diff_workflow.py run) for the definitive result.")
      }
    )
    writeLines(manifest, file.path(output_dir, "run_manifest.txt"))
  }

  list(null_distribution = null_distribution, summary = summary_df, skipped = skipped)
}

# --- CLI entry point: only runs when this file is Rscript'd, not sourced --
if (!interactive()) {
  is_cli_invocation <- length(commandArgs(trailingOnly = TRUE)) > 0
  if (is_cli_invocation) {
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

    required <- c("stage1_dir", "m")
    missing <- setdiff(required, names(opt))
    if (length(missing)) {
      stop("Missing required arguments: ", paste0("--", missing, collapse = ", "), call. = FALSE)
    }

    invisible(aggregate_group_diff_stage1(
      stage1_dir = opt$stage1_dir,
      m = opt$m,
      output_dir = if (!is.null(opt$output_dir)) opt$output_dir else "."
    ))
  }
}
