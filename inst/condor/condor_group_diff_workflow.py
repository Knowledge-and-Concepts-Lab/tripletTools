#!/usr/bin/env python3
"""tripletTools group-difference Condor workflow driver (Python orchestrator).

Tests whether two participant groups' embeddings differ reliably: fits a
separate group embedding for each true group and measures how much they
disagree, then compares that to a null distribution built by repeatedly
re-partitioning the pooled participants at random -- preserving the true
groups' sizes -- and measuring the same statistics between the resulting
pseudo-groups. If the true groups disagree reliably *more* than same-sized
random partitions do, that's evidence the groups differ in how they
represent the items, beyond ordinary between-participant variability.

This is the large-scale companion to the local R function
group_difference_test() (same statistical procedure for the Procrustes
statistic: same size-matched null partitioning, same one-sided p-value) --
see that function's documentation for the full rationale. The two are
independent implementations of the same procedure, not guaranteed to
reproduce identical numbers given "the same" seed (participant partitioning
uses Python's random module here, R's sample() there) -- only the same
logic.

Runs, on an HTCondor cluster, in two stages:
  1. Fit: one job per (replicate, side) pair -- the true split contributes
     2 jobs (real group 1, real group 2), and each of n_permutations null
     replicates contributes 2 more (pseudo-side A, pseudo-side B). All
     submitted together as a single queue block. Each job writes both its
     fitted embedding and (fit_mode: "joint" only) the choice-model alpha
     selected for that side.
  2. Compare: one job per replicate (1 + n_permutations jobs), each reading
     that replicate's two just-fitted embeddings and computing two
     complementary discrepancy statistics (see "Statistics" below). Only
     submitted after every fit job has completed.

Every job runs condor_group_fit.R / condor_group_compare.R (in this same
directory) inside the tripletTools container image via HTCondor's
container universe -- no R installation is needed on the submit node, only
Python and this script.

Statistics (one null distribution built jointly for all three, from the
same replicates):
  - procrustes_correlation: a single aggregate Procrustes correlation
    across every item. Can be diluted on a large item set if only a small
    subset of items actually differ between groups -- tested low-tail
    (true groups disagree *more* than random partitions).
  - bottom_m_mean_correlation: mean correlation of the `m` most-discrepant
    items (find_discrepant_items(), fixed `m`, no shared alignment step) --
    a complementary, localized-difference statistic, also tested low-tail.
  - alpha_diff: the two sides' selected choice-model alphas can differ even
    when the embeddings' geometry agrees well. Only meaningful when
    fit_mode: "joint" (alpha1 mode fixes alpha = 1 for every side, so
    alpha_diff is identically 0 everywhere and this statistic is
    uninformative) -- tested HIGH-tail on |alpha_diff|, the opposite
    direction from the other two: a genuine difference in choice-model
    shape should make the true split's |alpha_diff| unusually *large*
    relative to the null, not small.

Usage:
    python3 condor_group_diff_workflow.py <triplet_data.csv> <group_labels.csv> <params.yml>

<triplet_data.csv> must be a combined CSV in the format get.combined()
reads (one row per triplet judgment, with a worker_id column). See
inst/extdata/icon_all_triplets.csv for an example.

<group_labels.csv> must have columns worker_id, group, covering exactly the
worker IDs present in <triplet_data.csv>, with exactly two distinct group
values.

<params.yml> follows group_diff_params_template.yml in this same directory.
"""
import argparse
import csv
import random
import re
import statistics
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit(
        "PyYAML is required to read the config file. Install with:\n"
        "  pip install --user pyyaml"
    )

SCRIPT_DIR = Path(__file__).resolve().parent
CONDOR_GROUP_FIT_R = SCRIPT_DIR / "condor_group_fit.R"
CONDOR_GROUP_COMPARE_R = SCRIPT_DIR / "condor_group_compare.R"


# ---------------------------------------------------------------------------
# Config / IO helpers
# ---------------------------------------------------------------------------

def get_config(config, field, default=None):
    value = config.get(field)
    return value if value is not None else default


# Columns run_group_embedding_from_list() (via condor_group_fit.R) actually
# reads. A real combined triplet export commonly carries several more (head,
# winner, loser, rt, sampleAlg, ...) that are never read downstream, and
# every one of them gets written out again into every one of potentially
# thousands of (replicate, side) output files -- trimming to just these
# columns once, up front, meaningfully cuts the I/O volume of the whole fit
# stage. sampleSet is soft-required: run_group_embedding_from_list() falls
# back to a random 70/30 split if it's absent or unusable, so its absence is
# only worth a warning, not a hard error, the way a missing Center/Left/
# Right/Answer would be (the embedding literally cannot be fit without those).
HARD_REQUIRED_COLUMNS = ["Center", "Left", "Right", "Answer"]
SOFT_REQUIRED_COLUMNS = ["sampleSet"]


def read_triplet_rows(path):
    with open(path, newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames
        rows = list(reader)
    if "worker_id" not in (fieldnames or []):
        sys.exit(f"{path} has no 'worker_id' column -- not a valid combined triplet CSV.")

    missing_hard = [c for c in HARD_REQUIRED_COLUMNS if c not in fieldnames]
    if missing_hard:
        sys.exit(f"{path} is missing required column(s): {', '.join(missing_hard)}")

    missing_soft = [c for c in SOFT_REQUIRED_COLUMNS if c not in fieldnames]
    if missing_soft:
        print(f"[condor_group_diff] Note: {path} has no {', '.join(missing_soft)} "
              "column -- run_group_embedding_from_list() will fall back to a "
              "random 70/30 train/test split for every fit.")

    keep_fields = ["worker_id"] + [c for c in HARD_REQUIRED_COLUMNS + SOFT_REQUIRED_COLUMNS
                                    if c in fieldnames]
    trimmed_rows = [{c: row[c] for c in keep_fields} for row in rows]
    return keep_fields, trimmed_rows


def read_group_labels(path):
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    missing = {"worker_id", "group"} - set(rows[0].keys() if rows else [])
    if missing:
        sys.exit(f"{path} is missing required column(s): {', '.join(sorted(missing))}")
    return {row["worker_id"]: row["group"] for row in rows}


def group_rows_by_worker(rows):
    """Group rows once, up front, so writing each (replicate, side) CSV only
    touches that side's own rows instead of re-scanning the full dataset.
    With n_permutations in the hundreds, re-scanning per output file (the
    original implementation) is O(n_replicates * total_rows) -- easily tens
    to hundreds of millions of row-checks on a real dataset, enough to look
    like the driver has hung before it ever reaches condor_submit."""
    grouped = {}
    for row in rows:
        grouped.setdefault(row["worker_id"], []).append(row)
    return grouped


def write_filtered_csv(path, fieldnames, rows_by_worker, worker_ids):
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for w in worker_ids:
            for row in rows_by_worker.get(w, []):
                writer.writerow(row)


def write_csv(path, rows):
    if not rows:
        path.write_text("")
        return
    fieldnames = list(rows[0].keys())
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------------------
# Replicate assignment (pure logic, unit-tested)
# ---------------------------------------------------------------------------

def build_replicates(worker_ids, true_groups, n1, n2, n_permutations, seed):
    """Build the list of replicates to fit: replicate 0 is the true split;
    replicates 1..n_permutations are random same-sized (n1, n2) partitions of
    the pooled worker_ids. Returns a list of dicts with keys
    replicate_id, is_true, side_a (list of worker_ids), side_b (list of
    worker_ids).

    Null replicates are drawn at the *same sizes* as the true groups, not a
    blanket 50/50 split -- embedding quality depends on how much data went
    into it, so comparing an unequal true split against evenly-sized random
    halves would confound sample size with genuine group differences.
    """
    group_levels = sorted(set(true_groups.values()))
    replicates = [{
        "replicate_id": 0,
        "is_true": True,
        "side_a": [w for w in worker_ids if true_groups[w] == group_levels[0]],
        "side_b": [w for w in worker_ids if true_groups[w] == group_levels[1]],
    }]

    for i in range(1, n_permutations + 1):
        rng = random.Random(seed + i)
        shuffled = list(worker_ids)
        rng.shuffle(shuffled)
        replicates.append({
            "replicate_id": i,
            "is_true": False,
            "side_a": shuffled[:n1],
            "side_b": shuffled[n1:n1 + n2],
        })

    return replicates


def permutation_p_value(observed, null_values):
    """One-sided permutation p-value: small when `observed` sits in the
    extreme *low* tail of the null distribution -- the direction that
    indicates the true groups disagree reliably more than random partitions
    of the same sizes do (used for procrustes_correlation and
    bottom_m_mean_correlation: lower means less alike)."""
    n = len(null_values)
    n_as_extreme = sum(1 for x in null_values if x <= observed)
    return (1 + n_as_extreme) / (1 + n)


def permutation_p_value_high(observed, null_values):
    """One-sided permutation p-value, opposite tail from
    permutation_p_value(): small when `observed` sits in the extreme *high*
    tail of the null distribution. Used for |alpha_diff| -- a genuine
    choice-model-shape difference should make the true split's alpha
    difference unusually *large* relative to same-sized random partitions,
    not small, the reverse direction from the two embedding-geometry
    statistics above."""
    n = len(null_values)
    n_as_extreme = sum(1 for x in null_values if x >= observed)
    return (1 + n_as_extreme) / (1 + n)


# ---------------------------------------------------------------------------
# Submit-file generation and job execution (generic Condor helpers --
# duplicated from condor_workflow.py by design: these two orchestrator
# scripts are meant to be self-contained, not to share a library module)
# ---------------------------------------------------------------------------

def write_submit_file(path, *, container_image, arguments, transfer_input_files,
                       log, output, error, resources, initialdir,
                       queue_statement="queue\n"):
    content = f"""universe        = container
container_image = {container_image}

executable          = /usr/local/bin/Rscript
transfer_executable = False
arguments  = {arguments}

initialdir = {initialdir}

transfer_input_files    = {transfer_input_files}
should_transfer_files   = YES
when_to_transfer_output = ON_EXIT

request_cpus   = {resources.get("request_cpus", 1)}
request_memory = {resources.get("request_memory", "4GB")}
request_disk   = {resources.get("request_disk", "8GB")}

log    = {log}
output = {output}
error  = {error}

{queue_statement}"""
    path.write_text(content)


HELD_JOB_MAX_RELEASES = 3
HELD_JOB_POLL_SECONDS = 120


def held_jobs_in_cluster(cluster_id):
    """{ProcId: HoldReason} for every currently-held job in cluster_id. A
    held job on a shared pool like CHTC is very often a transient
    execute-node problem (e.g. a broken Docker/CVMFS mount on one bad
    machine) -- condor_release reassigns it through the matchmaker to a
    different slot, it is not pinned to the machine that held it."""
    result = subprocess.run(
        ["condor_q", cluster_id, "-held", "-af", "ProcId", "HoldReason"],
        capture_output=True, text=True,
    )
    held = {}
    for line in result.stdout.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) == 2:
            held[parts[0]] = parts[1]
    return held


def submit_and_wait(submit_path, log_path, label):
    print(f"[condor_group_diff] Submitting {label} ({submit_path.name})...")
    result = subprocess.run(["condor_submit", str(submit_path)],
                             capture_output=True, text=True)
    print(result.stdout.strip())
    if result.returncode != 0:
        sys.exit(f"condor_submit failed for {label}:\n{result.stderr}")

    cluster_match = re.search(r"submitted to cluster (\d+)", result.stdout)
    cluster_id = cluster_match.group(1) if cluster_match else None

    print(f"[condor_group_diff] Waiting for {label} to finish "
          f"(condor_wait {log_path})...")
    release_counts = {}
    while True:
        wait = subprocess.run(
            ["condor_wait", "-wait", str(HELD_JOB_POLL_SECONDS), str(log_path)]
        )
        if wait.returncode == 0:
            return
        if cluster_id is None:
            sys.exit(
                f"condor_wait exited with status {wait.returncode} for {label} "
                "and the submitted cluster id couldn't be parsed from "
                "condor_submit's output, so held jobs can't be auto-released. "
                f"Check {log_path} and the corresponding .out/.err files for "
                "held or failed jobs (condor_q -hold, condor_q -better-analyze)."
            )
        held = held_jobs_in_cluster(cluster_id)
        if not held:
            continue  # still running, or a one-off condor_wait hiccup -- keep polling
        for proc_id, reason in held.items():
            job_id = f"{cluster_id}.{proc_id}"
            release_counts[proc_id] = release_counts.get(proc_id, 0) + 1
            if release_counts[proc_id] > HELD_JOB_MAX_RELEASES:
                sys.exit(
                    f"{label}: job {job_id} held again after "
                    f"{HELD_JOB_MAX_RELEASES} automatic releases. Hold reason: "
                    f"{reason}\nGiving up -- fix the underlying cause and "
                    f"release manually (condor_release {job_id})."
                )
            print(f"[condor_group_diff] {label}: job {job_id} is held "
                  f"(auto-release {release_counts[proc_id]}/{HELD_JOB_MAX_RELEASES}) "
                  f"-- {reason}")
            subprocess.run(["condor_release", job_id])


def queue_from_block(varnames, rows):
    lines = [f"queue {','.join(varnames)} from ("]
    lines += [f"  {','.join(str(v) for v in row)}" for row in rows]
    lines.append(")\n")
    return "\n".join(lines)


def submit_jobs_with_retry(stage_dir, jobs, output_col, build_and_submit, label,
                            batch_size=None, max_retries=5, extra_outputs=None):
    """Submit `jobs`, verify every job's expected output file(s) actually
    came back, and resubmit just the ones that didn't -- up to `max_retries`
    additional attempts -- before failing with a clear error naming exactly
    which ones never produced valid output.

    This exists because a real deployment (627 participants, 100
    permutations) hit HTCondor jobs that reported clean "Normal termination
    (return value 0)" yet whose output file came back empty or missing on
    the submit node -- consistent with many jobs finishing (and each trying
    to transfer output back) within the same narrow time window overloading
    something in the transfer path, not a bug in the per-job R script (an R
    error there would show up in a non-empty .err file and a nonzero return
    value, neither of which was observed). See
    vignette("condor_workflows_vignette") for the full writeup.

    `jobs` is a list of tuples as built by the calling stage; `output_col`
    is the index within each tuple of the bare output filename (resolved
    relative to `stage_dir`). `build_and_submit(jobs_subset)` must write a
    submit file for exactly those jobs and block until they finish (i.e. an
    ordinary write_submit_file() + submit_and_wait() call).

    `extra_outputs(job)`, if given, returns a list of additional Path
    objects (besides the main `output_col` file) that must also exist and
    be non-empty for the job to count as successful -- e.g. fit_mode:
    "joint"'s companion "<embedding>_alpha.csv" file, which carries each
    side's selected alpha and would otherwise be exposed to the exact same
    file-transfer-overload failure mode as the embedding file itself without
    ever being checked for it (ported from condor_recovery_sweep_workflow.py's
    identical fix for its own companion history-file output).

    `batch_size`, if set, splits `jobs` into sequential chunks submitted (and
    retried) one at a time instead of all at once -- capping how many jobs
    can possibly finish in the same narrow window in the first place, which
    directly reduces how often this failure mode is triggered rather than
    just cleaning up after it. Default `None` preserves the original
    single-submission behavior.
    """
    def output_paths(job):
        paths = [stage_dir / job[output_col]]
        if extra_outputs is not None:
            paths.extend(extra_outputs(job))
        return paths

    def is_bad(path):
        return not path.exists() or path.stat().st_size == 0

    batches = [jobs] if not batch_size else [
        jobs[i:i + batch_size] for i in range(0, len(jobs), batch_size)
    ]

    for batch_num, batch in enumerate(batches, start=1):
        remaining = batch
        for attempt in range(1, max_retries + 2):
            build_and_submit(remaining)
            missing = [j for j in remaining if any(is_bad(p) for p in output_paths(j))]
            if not missing:
                break
            batch_note = f" (batch {batch_num}/{len(batches)})" if batch_size else ""
            print(f"[condor_group_diff] {label}{batch_note}: {len(missing)} of "
                  f"{len(remaining)} output(s) missing/empty after attempt "
                  f"{attempt} -- retrying ({[j[output_col] for j in missing]})")
            remaining = missing
        else:
            sys.exit(
                f"{label}: {len(remaining)} output(s) still missing/empty after "
                f"{max_retries} retries: {[j[output_col] for j in remaining]}. "
                f"Check their .err files in {stage_dir}/ for what actually happened -- "
                "a clean, non-empty .out with an empty .err points to the file-transfer "
                "issue described above rather than a script error."
            )


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

def run_fit_stage(work_dir, replicates, fieldnames, rows, config, resources,
                   container_image, batch_size=None):
    stage_dir = work_dir / "stage1_fit"
    data_dir = stage_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    rows_by_worker = group_rows_by_worker(rows)

    d               = config["d"]
    max_epochs      = get_config(config, "max_epochs", 50000)
    tolerance       = get_config(config, "tolerance", 1e-4)
    tol_window      = get_config(config, "tol_window", 10000)
    device          = get_config(config, "device", "cpu")
    geometry        = get_config(config, "geometry", "euclidean")
    radius          = get_config(config, "radius", 1)
    norm_penalty    = get_config(config, "norm_penalty", 0)
    seed            = int(config.get("seed", 1))
    fit_mode        = get_config(config, "fit_mode", "alpha1")
    alpha_test_frac = get_config(config, "alpha_test_frac", 0.5)
    max_outer       = get_config(config, "max_outer", 15)
    tol_log_alpha   = get_config(config, "tol_log_alpha", 0.05)

    # jobs: (side_data_name, embedding_name, fit_seed, final_seed, alpha_name)
    jobs = []
    for rep in replicates:
        for side_label, worker_ids in (("A", rep["side_a"]), ("B", rep["side_b"])):
            side_data_name = f"rep{rep['replicate_id']}_side{side_label}.csv"
            write_filtered_csv(data_dir / side_data_name, fieldnames, rows_by_worker, worker_ids)
            embedding_name = f"embedding_rep{rep['replicate_id']}_side{side_label}.csv"
            alpha_name = f"embedding_rep{rep['replicate_id']}_side{side_label}_alpha.csv"
            # Distinct, deterministic fit seed per (replicate, side); the
            # true split (replicate 0) uses seeds seed*2, seed*2+1 so it
            # never collides with a null replicate's seeds. final_seed is
            # offset far enough above the largest plausible fit_seed that
            # it can never collide with one -- used only by fit_mode:
            # "joint"'s production (final-final) restart, deliberately
            # distinct from fit_seed (the warm-start/alpha-estimation seed)
            # so that last restart isn't just re-running the warm start's
            # own initialization.
            side_index = 0 if side_label == "A" else 1
            fit_seed = seed + rep["replicate_id"] * 2 + side_index
            final_seed = fit_seed + 10_000_000
            jobs.append((side_data_name, embedding_name, fit_seed, final_seed, alpha_name))

    fixed_args = (
        f"condor_group_fit.R --triplet_data=$(side_data) --output=$(embedding_out) "
        f"--d={d} --seed=$(fit_seed) --final_seed=$(final_seed) --fit_mode={fit_mode} "
        f"--max_epochs={max_epochs} --tolerance={tolerance} --tol_window={tol_window} "
        f"--device={device} --geometry={geometry} --radius={radius} "
        f"--norm_penalty={norm_penalty} --alpha_test_frac={alpha_test_frac} "
        f"--max_outer={max_outer} --tol_log_alpha={tol_log_alpha}"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "fit.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_GROUP_FIT_R}, data/$(side_data)",
            log=str(stage_dir / "fit.log"),
            output=str(stage_dir / "fit_$(Process).out"),
            error=str(stage_dir / "fit_$(Process).err"),
            resources=resources,
            initialdir=str(stage_dir),
            queue_statement=queue_from_block(
                ["side_data", "embedding_out", "fit_seed", "final_seed"],
                [(j[0], j[1], j[2], j[3]) for j in jobs_subset],
            ),
        )
        submit_and_wait(submit_path, stage_dir / "fit.log", "Stage 1 (embedding fits)")

    submit_jobs_with_retry(stage_dir, jobs, output_col=1,
                            build_and_submit=build_and_submit,
                            label="Stage 1 (embedding fits)",
                            batch_size=batch_size,
                            extra_outputs=lambda j: [stage_dir / j[4]])
    return stage_dir, jobs


def read_fit_alphas(stage_dir, jobs):
    """Read each (replicate, side) job's companion "<embedding>_alpha.csv"
    file (written by every condor_group_fit.R job, regardless of fit_mode --
    see that script's header comment) into {(replicate_id, side): alpha}.
    Pure local file reads -- no extra Condor job needed, since each side's
    alpha is already sitting on disk from Stage 1."""
    alphas = {}
    for side_data_name, embedding_name, _fit_seed, _final_seed, alpha_name in jobs:
        # side_data_name is "repN_sideX.csv" -- parse out (N, X) rather than
        # re-deriving them from embedding_name/alpha_name's own naming, so
        # this stays correct even if those naming conventions ever change.
        match = re.match(r"rep(\d+)_side([AB])\.csv$", side_data_name)
        replicate_id, side = int(match.group(1)), match.group(2)
        with open(stage_dir / alpha_name, newline="") as f:
            row = next(csv.DictReader(f))
        alphas[(replicate_id, side)] = float(row["alpha"])
    return alphas


def run_compare_stage(work_dir, stage1_dir, replicates, m, resources, container_image,
                       batch_size=None):
    stage_dir = work_dir / "stage2_compare"
    stage_dir.mkdir(parents=True, exist_ok=True)

    # Two variables per embedding: *_src is where write_submit_file finds the
    # file to transfer (relative to this stage's initialdir, i.e. reaching
    # back into stage1_fit/); *_name is the bare filename the file lands
    # under inside the job's sandbox after transfer (HTCondor strips any
    # directory component from transfer_input_files -- confirmed by
    # condor_workflow.py's identical pattern: an absolute data_path is
    # transferred, then referenced in arguments via just data_path.name).
    # Using the *_src value in `arguments` would be wrong -- that path only
    # makes sense on the submit node, not inside the job's sandbox.
    jobs = []
    for rep in replicates:
        emb_a_name = f"embedding_rep{rep['replicate_id']}_sideA.csv"
        emb_b_name = f"embedding_rep{rep['replicate_id']}_sideB.csv"
        output = f"compare_{rep['replicate_id']}.csv"
        jobs.append((
            f"../stage1_fit/{emb_a_name}", f"../stage1_fit/{emb_b_name}",
            emb_a_name, emb_b_name, output,
            rep["replicate_id"], "TRUE" if rep["is_true"] else "FALSE",
        ))

    fixed_args = (
        "condor_group_compare.R --embedding_a=$(embedding_a_name) "
        "--embedding_b=$(embedding_b_name) --output=$(output) "
        f"--replicate_id=$(replicate_id) --is_true=$(is_true) --m={m}"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "compare.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_GROUP_COMPARE_R}, $(embedding_a_src), $(embedding_b_src)",
            log=str(stage_dir / "compare.log"),
            output=str(stage_dir / "compare_$(Process).out"),
            error=str(stage_dir / "compare_$(Process).err"),
            resources=resources,
            initialdir=str(stage_dir),
            queue_statement=queue_from_block(
                ["embedding_a_src", "embedding_b_src", "embedding_a_name",
                 "embedding_b_name", "output", "replicate_id", "is_true"], jobs_subset
            ),
        )
        submit_and_wait(submit_path, stage_dir / "compare.log", "Stage 2 (comparisons)")

    submit_jobs_with_retry(stage_dir, jobs, output_col=4,
                            build_and_submit=build_and_submit,
                            label="Stage 2 (comparisons)",
                            batch_size=batch_size)

    results = []
    for rep in replicates:
        path = stage_dir / f"compare_{rep['replicate_id']}.csv"
        with open(path, newline="") as f:
            row = next(csv.DictReader(f))
        results.append({
            "replicate_id": int(row["replicate_id"]),
            "is_true": row["is_true"] in ("TRUE", "True", "true"),
            "procrustes_correlation": float(row["procrustes_correlation"]),
            "bottom_m_mean_correlation": float(row["bottom_m_mean_correlation"]),
        })
    return results


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("triplet_data", type=Path,
                         help="Combined CSV in the format get.combined() reads")
    parser.add_argument("group_labels", type=Path,
                         help="CSV with worker_id, group columns for the true split")
    parser.add_argument("params", type=Path, help="YAML config file")
    args = parser.parse_args()

    for p in (args.triplet_data, args.group_labels, args.params):
        if not p.exists():
            sys.exit(f"file not found: {p}")

    with open(args.params) as f:
        config = yaml.safe_load(f) or {}

    if "d" not in config:
        sys.exit("params.yml must set 'd' -- choose it beforehand (e.g. via a local "
                  "estimate_dimensionality() run on the pooled data); it is not "
                  "re-selected per replicate.")
    config["d"] = int(config["d"])
    if config["d"] < 1:
        sys.exit("params.yml's 'd' must be at least 1.")

    fit_mode = get_config(config, "fit_mode", "alpha1")
    if fit_mode not in ("alpha1", "joint"):
        sys.exit(f"params.yml's 'fit_mode' must be 'alpha1' or 'joint'; got {fit_mode!r}")

    m = int(get_config(config, "m", 10))
    if m < 1:
        sys.exit("params.yml's 'm' must be at least 1.")

    work_dir = Path(config.get("output_dir", "condor_group_diff_output")).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    args.triplet_data = args.triplet_data.resolve()
    args.group_labels = args.group_labels.resolve()

    fieldnames, rows = read_triplet_rows(args.triplet_data)
    true_groups = read_group_labels(args.group_labels)

    triplet_worker_ids = {row["worker_id"] for row in rows}
    if set(true_groups.keys()) != triplet_worker_ids:
        sys.exit(
            "group_labels and triplet_data must cover exactly the same worker IDs.\n"
            f"In triplet_data but not group_labels: {sorted(triplet_worker_ids - set(true_groups.keys()))}\n"
            f"In group_labels but not triplet_data: {sorted(set(true_groups.keys()) - triplet_worker_ids)}"
        )

    group_levels = sorted(set(true_groups.values()))
    if len(group_levels) != 2:
        sys.exit(f"group_labels must have exactly two distinct group values; found {group_levels}")

    worker_ids = sorted(true_groups.keys())
    n1 = sum(1 for w in worker_ids if true_groups[w] == group_levels[0])
    n2 = len(worker_ids) - n1
    if n1 < 3 or n2 < 3:
        sys.exit(f"Each group must contain at least 3 participants (got {n1}, {n2}).")

    n_permutations = int(config.get("n_permutations", 999))
    seed = int(config.get("seed", 1))

    condor_cfg = config.get("condor") or {}
    container_image = condor_cfg.get(
        "container_image",
        "docker://ghcr.io/knowledge-and-concepts-lab/triplettools:latest",
    )
    resources = condor_cfg.get("resources") or {}
    batch_size = condor_cfg.get("batch_size")

    print(f"[condor_group_diff] {len(worker_ids)} participants: "
          f"{group_levels[0]}={n1}, {group_levels[1]}={n2}; "
          f"n_permutations={n_permutations}, d={config['d']}, fit_mode={fit_mode}, m={m}")

    replicates = build_replicates(worker_ids, true_groups, n1, n2, n_permutations, seed)

    stage1_dir, fit_jobs = run_fit_stage(work_dir, replicates, fieldnames, rows,
                                         config, resources, container_image, batch_size=batch_size)
    alphas = read_fit_alphas(stage1_dir, fit_jobs)
    compare_results = run_compare_stage(work_dir, stage1_dir, replicates, m, resources,
                                         container_image, batch_size=batch_size)

    results = []
    for row in compare_results:
        rep_id = row["replicate_id"]
        alpha_a = alphas[(rep_id, "A")]
        alpha_b = alphas[(rep_id, "B")]
        results.append({
            **row,
            "alpha_a": alpha_a,
            "alpha_b": alpha_b,
            "alpha_diff": alpha_a - alpha_b,
        })

    observed_corr = next(r["procrustes_correlation"] for r in results if r["is_true"])
    null_corr = [r["procrustes_correlation"] for r in results if not r["is_true"]]
    p_corr = permutation_p_value(observed_corr, null_corr)

    observed_bottom_m = next(r["bottom_m_mean_correlation"] for r in results if r["is_true"])
    null_bottom_m = [r["bottom_m_mean_correlation"] for r in results if not r["is_true"]]
    p_bottom_m = permutation_p_value(observed_bottom_m, null_bottom_m)

    observed_abs_alpha_diff = abs(next(r["alpha_diff"] for r in results if r["is_true"]))
    null_abs_alpha_diff = [abs(r["alpha_diff"]) for r in results if not r["is_true"]]
    p_alpha_diff = permutation_p_value_high(observed_abs_alpha_diff, null_abs_alpha_diff)

    write_csv(work_dir / "null_distribution.csv", results)

    summary = [{
        "fit_mode": fit_mode,
        "m": m,
        "observed_procrustes_correlation": observed_corr,
        "observed_bottom_m_mean_correlation": observed_bottom_m,
        "observed_alpha_a": next(r["alpha_a"] for r in results if r["is_true"]),
        "observed_alpha_b": next(r["alpha_b"] for r in results if r["is_true"]),
        "observed_abs_alpha_diff": observed_abs_alpha_diff,
        "n_permutations": len(null_corr),
        "mean_null_procrustes_correlation": statistics.fmean(null_corr),
        "mean_null_bottom_m_mean_correlation": statistics.fmean(null_bottom_m),
        "mean_null_abs_alpha_diff": statistics.fmean(null_abs_alpha_diff),
        "p_value_procrustes_correlation": p_corr,
        "p_value_bottom_m_mean_correlation": p_bottom_m,
        "p_value_alpha_diff": p_alpha_diff,
    }]
    write_csv(work_dir / "summary.csv", summary)

    manifest = [
        f"Run finished:         {__import__('datetime').datetime.utcnow().isoformat()}Z",
        f"triplet_data:         {args.triplet_data}",
        f"group_labels:         {args.group_labels}",
        f"config:               {args.params.resolve()}",
        f"group sizes:          {group_levels[0]}={n1}, {group_levels[1]}={n2}",
        f"d:                    {config['d']}",
        f"fit_mode:             {fit_mode}",
        f"m:                    {m}",
        f"n_permutations:       {n_permutations}",
        f"observed_procrustes_correlation:     {observed_corr}",
        f"p_value (procrustes):                {p_corr}",
        f"observed_bottom_m_mean_correlation:   {observed_bottom_m}",
        f"p_value (bottom_m):                   {p_bottom_m}",
        f"observed_abs_alpha_diff:              {observed_abs_alpha_diff}",
        f"p_value (alpha_diff):                 {p_alpha_diff}",
        f"container_image:      {container_image}",
    ]
    if fit_mode == "alpha1":
        manifest.append(
            "NOTE: fit_mode is 'alpha1' -- alpha is fixed to 1 for every side, so "
            "alpha_diff is identically 0 for every replicate and its p-value above "
            "is not meaningful. Set fit_mode: joint to make this statistic informative."
        )
    (work_dir / "run_manifest.txt").write_text("\n".join(manifest) + "\n")

    print(f"[condor_group_diff] procrustes_correlation={observed_corr:.4f} (p={p_corr:.4f})  "
          f"bottom_{m}_mean_correlation={observed_bottom_m:.4f} (p={p_bottom_m:.4f})  "
          f"abs_alpha_diff={observed_abs_alpha_diff:.4f} (p={p_alpha_diff:.4f})")
    print(f"[condor_group_diff] Done. Outputs written to {work_dir}/")


if __name__ == "__main__":
    main()
