#' Negative log-likelihood of triplet data under an embedding + choice model
#'
#' Companion to \code{\link{model.strength}}'s \code{alpha} argument: where
#' that function reports the choice model's predicted-winner probability
#' (a per-triplet "how easy should this be" score, independent of what was
#' actually answered), this function scores the triplets' \emph{actual}
#' \code{Answer} values against the same TSTE/Student-t choice model (the
#' same \eqn{\alpha} fit by \code{\link{estimate_group_alpha}}/
#' \code{\link{fit_group_embedding_restarts_at_alpha}}, where \eqn{\alpha =
#' 1} is exactly crowd-kernel \eqn{\mu = 1}) -- i.e. how well a fixed
#' embedding and a fixed \eqn{\alpha} jointly explain a held-out set of real
#' triplet responses, as a single likelihood-based number rather than
#' \code{\link{get.hoacc}}'s proportion-correct accuracy.
#'
#' For each triplet, the choice-model probability of the item the
#' participant actually chose (\code{Answer}) is computed from the
#' embedding's (or distance matrix's) \code{Center}-to-\code{Left}/
#' \code{Center}-to-\code{Right} distances, exactly as
#' \code{\link{model.strength}}'s \code{alpha} path does -- except indexed by
#' the true winner rather than the predicted one, so an embedding that gets a
#' triplet "wrong" (predicts the other option closer) still contributes a
#' well-defined, appropriately large, negative-log-likelihood penalty rather
#' than being scored as simply incorrect. The total negative log-likelihood
#' is the sum of \code{-log(p)} across triplets (or the per-triplet vector,
#' with \code{per_trial = TRUE}); lower is better, \code{0} is a perfect fit.
#'
#' No scale parameter is fit here -- the embedding's own distances are used
#' as-is, on the assumption they are already at the scale they were fit at
#' (the same assumption \code{\link{model.strength}}'s \code{alpha} path
#' makes). This is deliberately simpler than
#' \code{estimate_group_alpha()}'s/\code{summarize_joint_estimation()}'s own
#' internal profiled-likelihood machinery, which additionally profiles a
#' log-scale nuisance parameter -- appropriate there because it's comparing
#' an embedding against \emph{different} participants' trials or refitting
#' it; here the embedding and the triplets being scored are assumed to
#' already correspond.
#'
#' @param model An embedding or distance matrix, same convention as
#'   \code{\link{model.strength}}/\code{\link{test.model}}: row names must
#'   match the item codes used in \code{vdat}.
#' @param vdat Data frame of triplet data. Must contain \code{Center},
#'   \code{Left}, \code{Right}, and \code{Answer} columns (\code{Answer}
#'   must equal either \code{Left} or \code{Right} for every row --
#'   unlike \code{\link{model.strength}}, which never looks at \code{Answer}
#'   at all, this function needs it to know which option was actually
#'   chosen).
#' @param isemb Logical; if \code{TRUE} (default), \code{model} is treated as
#'   embedding coordinates and \code{\link[stats]{dist}} is used to compute
#'   distances. If \code{FALSE}, \code{model} is treated as an
#'   already-computed (symmetric) distance matrix.
#' @param alpha Choice-model \eqn{\alpha}. Default \code{1} (crowd-kernel
#'   \eqn{\mu = 1}).
#' @param per_trial Logical; if \code{TRUE}, return the vector of per-triplet
#'   negative log-likelihoods (same length/order as \code{vdat}'s rows)
#'   instead of their sum. Default \code{FALSE}.
#'
#' @return If \code{per_trial = FALSE} (default): a single number, the total
#'   negative log-likelihood (sum of \code{-log(p)} across triplets) of
#'   \code{vdat}'s \code{Answer}s under \code{model} and \code{alpha}. If
#'   \code{per_trial = TRUE}: a numeric vector of per-triplet negative
#'   log-likelihoods.
#'
#' @seealso \code{\link{model.strength}} for the predicted-winner probability
#'   this reuses, and \code{\link{get.hoacc}} for proportion-correct accuracy
#'   on the same kind of held-out triplet data.
#'
#' @export
#'
#' @examples
#' emb <- icon_emb_ind[[1]] # Embedding for participant 1
#' trips <- icon_triplets[[1]] # Triplets for participant 1
#'
#' # Get held-out (test) trials only
#' vdat <- subset(trips, trips$sampleSet == "test")
#'
#' # Total negative log-likelihood at the default crowd-kernel alpha = 1
#' model.nll(emb, vdat)
#'
#' # Per-triplet breakdown, at a different alpha
#' model.nll(emb, vdat, alpha = 5, per_trial = TRUE)
model.nll <- function(model, vdat, isemb = TRUE, alpha = 1, per_trial = FALSE) {

  if (isemb) {
    dmat <- as.matrix(stats::dist(model))
  } else {
    dmat <- as.matrix(model)
    if (dim(dmat)[1] != dim(dmat)[2]) {
      stop("Model is flagged as distance matrix but is not symmetric")
    }
  }

  if (is.null(vdat$Answer)) {
    stop("vdat must have an Answer column (the true chosen item) to compute likelihood.")
  }

  items <- row.names(dmat)
  center <- match(vdat$Center, items)
  left   <- match(vdat$Left,   items)
  right  <- match(vdat$Right,  items)

  if (anyNA(c(center, left, right))) {
    stop("Some items in vdat (Center/Left/Right) are not found in model's row names.")
  }

  winner_is_left <- vdat$Answer == vdat$Left
  winner_is_right <- vdat$Answer == vdat$Right
  if (!all(winner_is_left | winner_is_right)) {
    stop("vdat$Answer must equal either Left or Right for every triplet.")
  }

  d_left  <- dmat[cbind(center, left)]
  d_right <- dmat[cbind(center, right)]

  d_win  <- ifelse(winner_is_left, d_left,  d_right)
  d_lose <- ifelse(winner_is_left, d_right, d_left)

  # tste_closer_prob(d1_sq, d2_sq, alpha) returns the raw t1/(t1+t2)
  # probability that the first argument's option is judged closer -- here,
  # passing d_win first (the actually-chosen option) gives exactly the
  # probability of the observed response, unlike model.strength()'s own
  # max(p1, 1-p1) call-site wrapping, which deliberately discards which
  # option was predicted in favor of just "the predicted winner's" probability.
  p_win <- tste_closer_prob(d_win^2, d_lose^2, alpha)
  nll <- -log(p_win)

  if (per_trial) nll else sum(nll)
}
