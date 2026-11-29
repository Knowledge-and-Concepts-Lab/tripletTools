make_fixture <- function() {
  data.frame(
    worker_id = rep("p1", 12),
    sampleAlg = c(rep("random", 6), rep("check", 2), rep("validation", 4))
  )
}

test_that("check trials always get sampleSet = NA regardless of validation_mode", {
  for (mode in c("train", "test", "holdout")) {
    res <- assign_sample_sets(make_fixture(), test_prop = 0.2, seed = 1,
                               validation_mode = mode)
    expect_true(all(is.na(res$sampleSet[res$sampleAlg == "check"])))
  }
})

test_that("validation_mode = 'train' sends all validation trials to train", {
  res <- assign_sample_sets(make_fixture(), test_prop = 0.2, seed = 1,
                             validation_mode = "train")
  expect_true(all(res$sampleSet[res$sampleAlg == "validation"] == "train"))
})

test_that("validation_mode = 'test' sends all validation trials to test", {
  res <- assign_sample_sets(make_fixture(), test_prop = 0.2, seed = 1,
                             validation_mode = "test")
  expect_true(all(res$sampleSet[res$sampleAlg == "validation"] == "test"))
})

test_that("validation_mode = 'holdout' excludes validation trials (sampleSet = NA)", {
  res <- assign_sample_sets(make_fixture(), test_prop = 0.2, seed = 1,
                             validation_mode = "holdout")
  expect_true(all(is.na(res$sampleSet[res$sampleAlg == "validation"])))
})

test_that("validation_mode doesn't change the random-trial split", {
  d <- make_fixture()
  res_train   <- assign_sample_sets(d, test_prop = 0.2, seed = 1, validation_mode = "train")
  res_holdout <- assign_sample_sets(d, test_prop = 0.2, seed = 1, validation_mode = "holdout")

  random_idx <- d$sampleAlg == "random"
  expect_identical(res_train$sampleSet[random_idx], res_holdout$sampleSet[random_idx])
})

test_that("validation_mode defaults to 'train' and rejects invalid values", {
  res <- assign_sample_sets(make_fixture(), test_prop = 0.2, seed = 1)
  expect_true(all(res$sampleSet[res$sampleAlg == "validation"] == "train"))

  expect_error(
    assign_sample_sets(make_fixture(), validation_mode = "bogus"),
    "should be one of"
  )
})

test_that("test-set count per participant is exact, not just approximately test_prop", {
  # 20 "random" trials, test_prop = 0.3 -> exactly 6 test trials, every time,
  # not merely 6 in expectation (as an independent per-trial coin flip would give).
  d <- data.frame(worker_id = rep("p1", 20), sampleAlg = rep("random", 20))
  for (s in 1:10) {
    res <- assign_sample_sets(d, test_prop = 0.3, seed = s)
    expect_equal(sum(res$sampleSet == "test"), 6)
  }
})

test_that("participants with the same number of random trials get the same test count", {
  d <- data.frame(
    worker_id = c(rep("p1", 10), rep("p2", 10)),
    sampleAlg = rep("random", 20)
  )
  res <- assign_sample_sets(d, test_prop = 0.4, seed = 1)
  n1 <- sum(res$sampleSet[res$worker_id == "p1"] == "test")
  n2 <- sum(res$sampleSet[res$worker_id == "p2"] == "test")
  expect_equal(n1, 4)
  expect_equal(n2, 4)
})

test_that("test count rounds to the nearest integer and handles the extremes", {
  d <- data.frame(worker_id = rep("p1", 7), sampleAlg = rep("random", 7))
  # round(0.3 * 7) = round(2.1) = 2
  res <- assign_sample_sets(d, test_prop = 0.3, seed = 1)
  expect_equal(sum(res$sampleSet == "test"), 2)

  res0 <- assign_sample_sets(d, test_prop = 0, seed = 1)
  expect_equal(sum(res0$sampleSet == "test"), 0)

  res1 <- assign_sample_sets(d, test_prop = 1, seed = 1)
  expect_equal(sum(res1$sampleSet == "test"), 7)
})

test_that("a participant with zero random trials doesn't error", {
  d <- data.frame(worker_id = "p1", sampleAlg = "check")
  expect_no_error(assign_sample_sets(d, test_prop = 0.2, seed = 1))
})

test_that("list input gives the same per-row sampleSet as bind_rows() + the data-frame path", {
  trips <- list(
    z = data.frame(worker_id = "z", sampleAlg = rep("random", 10)),
    a = data.frame(worker_id = "a", sampleAlg = rep("random", 10))
  )
  res_list <- assign_sample_sets(trips, test_prop = 0.3, seed = 1)
  res_df   <- assign_sample_sets(dplyr::bind_rows(trips), test_prop = 0.3, seed = 1)

  expect_identical(dplyr::bind_rows(res_list)$sampleSet, res_df$sampleSet)
})

test_that("list input preserves the input list's order and names, not alphabetical by worker_id", {
  trips <- list(
    z_participant = data.frame(worker_id = "z", sampleAlg = rep("random", 5)),
    a_participant = data.frame(worker_id = "a", sampleAlg = rep("random", 5))
  )
  res <- assign_sample_sets(trips, test_prop = 0.2, seed = 1)

  expect_identical(names(res), c("z_participant", "a_participant"))
  expect_equal(length(res), 2)
})

test_that("list input works and stays unnamed on an unnamed triplet_list", {
  trips <- make_fake_triplet_list(n_participants = 3L, n_items = 5L, n_trials = 10L, seed = 1L)
  expect_null(names(trips))

  res <- assign_sample_sets(trips, test_prop = 0.2, seed = 1)

  expect_null(names(res))
  expect_equal(length(res), 3)
  expect_true(all(vapply(res, function(d) "sampleSet" %in% names(d), logical(1))))
})

test_that("list input returns each element with sampleSet added and no stray index column", {
  trips <- list(p1 = data.frame(worker_id = "p1", sampleAlg = rep("random", 8)))
  res <- assign_sample_sets(trips, test_prop = 0.25, seed = 1)

  expect_false(".assign_sample_sets_idx" %in% names(res[["p1"]]))
  expect_equal(sum(res[["p1"]]$sampleSet == "test"), 2)
})

test_that("list input errors clearly on malformed input", {
  expect_error(assign_sample_sets(list()), "empty")
  expect_error(assign_sample_sets(list(1:3)), "data frame")

  no_worker_id <- data.frame(sampleAlg = "random")
  expect_error(assign_sample_sets(list(no_worker_id)), "worker_id")

  no_sample_alg <- data.frame(worker_id = "p1")
  expect_error(assign_sample_sets(list(no_sample_alg)), "sampleAlg")
})

test_that("a pre-existing sampleSet column is overwritten with a message, not silently merged", {
  d <- data.frame(worker_id = rep("p1", 10), sampleAlg = rep("random", 10),
                   sampleSet = "bogus")
  expect_message(res <- assign_sample_sets(d, test_prop = 0.3, seed = 1),
                  "Prior sampleSet values re-assigned")
  expect_false(any(res$sampleSet == "bogus"))
  expect_setequal(res$sampleSet, c("train", "test"))
})

test_that("no message is printed when sampleSet doesn't already exist", {
  d <- data.frame(worker_id = rep("p1", 10), sampleAlg = rep("random", 10))
  expect_no_message(assign_sample_sets(d, test_prop = 0.3, seed = 1))
})

test_that("without extra_random_algs, a legacy non-'random' label is never eligible for test (the bug this argument fixes)", {
  # Documents the exact failure mode found on a real legacy dataset: trials
  # labeled under an old, since-discredited active-sampling algorithm
  # ("uncertainty") fall through to the final TRUE ~ "train" branch and are
  # always training data -- silently shrinking the effective test pool to
  # just the genuinely-"random" trials.
  d <- data.frame(worker_id = rep("p1", 20),
                   sampleAlg = c(rep("random", 10), rep("uncertainty", 10)))
  res <- assign_sample_sets(d, test_prop = 0.5, seed = 1)

  expect_true(all(res$sampleSet[res$sampleAlg == "uncertainty"] == "train"))
  expect_equal(sum(res$sampleSet == "test"), 5) # half of the 10 "random" trials only
})

test_that("extra_random_algs makes a legacy label eligible for test exactly like 'random'", {
  d <- data.frame(worker_id = rep("p1", 20),
                   sampleAlg = c(rep("random", 10), rep("uncertainty", 10)))
  res <- assign_sample_sets(d, test_prop = 0.5, seed = 1,
                              extra_random_algs = "uncertainty")

  # Pool size is now 20 (10 random + 10 uncertainty), so test_prop = 0.5
  # gives 10 test trials total, drawn from both labels.
  expect_equal(sum(res$sampleSet == "test"), 10)
  expect_true(any(res$sampleSet[res$sampleAlg == "uncertainty"] == "test"))
  expect_true(any(res$sampleSet[res$sampleAlg == "random"] == "test"))
})

test_that("extra_random_algs is additive -- 'random' trials are still split even when another label is named", {
  d <- data.frame(worker_id = rep("p1", 10), sampleAlg = rep("random", 10))
  res <- assign_sample_sets(d, test_prop = 0.3, seed = 1,
                              extra_random_algs = "uncertainty")
  expect_equal(sum(res$sampleSet == "test"), 3)
})

test_that("extra_random_algs works through the list-input path", {
  trips <- list(
    p1 = data.frame(worker_id = "p1",
                     sampleAlg = c(rep("random", 5), rep("uncertainty", 5)))
  )
  res <- assign_sample_sets(trips, test_prop = 0.4, seed = 1,
                              extra_random_algs = "uncertainty")
  expect_equal(sum(res$p1$sampleSet == "test"), 4)
})

test_that("the re-assignment message also fires through the list path", {
  trips <- list(
    p1 = data.frame(worker_id = "p1", sampleAlg = rep("random", 6),
                     sampleSet = "bogus"),
    p2 = data.frame(worker_id = "p2", sampleAlg = rep("random", 6))
  )
  expect_message(res <- assign_sample_sets(trips, test_prop = 0.3, seed = 1),
                  "Prior sampleSet values re-assigned")
  expect_false(any(res$p1$sampleSet == "bogus"))
})
