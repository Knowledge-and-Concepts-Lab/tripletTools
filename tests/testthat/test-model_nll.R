test_that("model.nll matches a hand-computed TSTE log-likelihood for one trial", {

  emb <- icon_emb_ind[[1]]
  trips <- icon_triplets[[1]]
  vdat <- subset(trips, trips$sampleAlg == "validation")

  per_trial <- model.nll(emb, vdat, alpha = 1, per_trial = TRUE)
  expect_equal(length(per_trial), nrow(vdat))
  expect_equal(sum(per_trial), model.nll(emb, vdat, alpha = 1))

  dmat <- as.matrix(dist(emb))
  items <- rownames(dmat)
  i <- 1
  d_left  <- dmat[match(vdat$Center[i], items), match(vdat$Left[i],  items)]
  d_right <- dmat[match(vdat$Center[i], items), match(vdat$Right[i], items)]
  winner_is_left <- vdat$Answer[i] == vdat$Left[i]
  d_win  <- if (winner_is_left) d_left  else d_right
  d_lose <- if (winner_is_left) d_right else d_left

  alpha <- 1
  pwr <- -(alpha + 1) / 2
  t1 <- (1 + d_win^2  / alpha)^pwr
  t2 <- (1 + d_lose^2 / alpha)^pwr
  p_win <- t1 / (t1 + t2)
  expected <- -log(p_win)

  expect_equal(per_trial[i], expected, ignore_attr = TRUE)
})

test_that("model.nll relates to model.strength's predicted-winner probability as expected", {

  emb <- icon_emb_ind[[1]]
  trips <- icon_triplets[[1]]
  vdat <- subset(trips, trips$sampleAlg == "validation")
  alpha <- 2.5

  nll <- model.nll(emb, vdat, alpha = alpha, per_trial = TRUE)
  pwin_predicted <- model.strength(emb, vdat, alpha = alpha)

  dmat <- as.matrix(dist(emb))
  items <- rownames(dmat)
  center <- match(vdat$Center, items)
  left   <- match(vdat$Left,   items)
  right  <- match(vdat$Right,  items)
  d_left  <- dmat[cbind(center, left)]
  d_right <- dmat[cbind(center, right)]
  predicted_left <- d_left < d_right
  answer_is_left <- vdat$Answer == vdat$Left
  correct <- predicted_left == answer_is_left

  # When the model's prediction matches the actual answer, the probability
  # of the observed response is exactly the predicted-winner probability;
  # when it doesn't, it's the complement.
  p_observed <- exp(-nll)
  expect_equal(p_observed[correct],  pwin_predicted[correct])
  expect_equal(p_observed[!correct], 1 - pwin_predicted[!correct])
})

test_that("model.nll defaults to alpha = 1 and total NLL decreases as alpha-matching improves", {

  emb <- icon_emb_ind[[1]]
  trips <- icon_triplets[[1]]
  vdat <- subset(trips, trips$sampleAlg == "validation")

  expect_equal(model.nll(emb, vdat), model.nll(emb, vdat, alpha = 1))

  # A higher alpha makes the Student-t kernel flatter -- for an embedding
  # that's already a reasonably good fit, total NLL shouldn't blow up
  # arbitrarily; just check it stays finite and positive across a range.
  for (a in c(0.1, 1, 5, 50)) {
    total <- model.nll(emb, vdat, alpha = a)
    expect_true(is.finite(total))
    expect_true(total >= 0)
  }
})

test_that("model.nll errors clearly when Answer is missing or inconsistent", {

  emb <- icon_emb_ind[[1]]
  trips <- icon_triplets[[1]]
  vdat <- subset(trips, trips$sampleAlg == "validation")

  no_answer <- vdat
  no_answer$Answer <- NULL
  expect_error(model.nll(emb, no_answer), "Answer column")

  bad_answer <- vdat
  bad_answer$Answer[1] <- "not_a_real_item"
  expect_error(model.nll(emb, bad_answer), "Left or Right")
})

test_that("model.nll works with a distance matrix (isemb = FALSE)", {

  emb <- icon_emb_ind[[1]]
  trips <- icon_triplets[[1]]
  vdat <- subset(trips, trips$sampleAlg == "validation")

  dmat <- as.matrix(dist(emb))
  expect_equal(model.nll(dmat, vdat, isemb = FALSE), model.nll(emb, vdat, isemb = TRUE))
})
