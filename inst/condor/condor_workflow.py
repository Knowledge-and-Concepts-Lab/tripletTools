#!/usr/bin/env python3
"""tripletTools Condor workflow driver (Python orchestrator).

Runs, on an HTCondor cluster, in order:
  1. Dimensionality search: one Condor job per (dimension, restart) pair.
  2. Learning curve at the selected best_d: one job per (fraction, restart).
  3. Final embedding (warm start for stage 4): a single job, fit on the
     full dataset at best_d under the crowd-kernel default (alpha = 1).
  4. Alpha estimation: a single job runs estimate_group_alpha()'s whole
     coordinate-ascent loop, warm-started from stage 3, and folds the
     alpha-profiling sub-pool back into training once alpha is fixed.
  5. Final-final embedding, the actual production embedding: one job per
     restart (as in stage 3) at the now-fixed (best_d, alpha), on the
     folded data from stage 4.
  6. Summary report: ONE job that runs summarize_group_embedding_run() on
     whichever of the above stages' own output files exist in output_dir,
     writing summary.md + a sibling summary_files/ of PNGs back to it.
Stages 4-5 are skipped if the config sets refit_alpha: false (e.g. for
geometry: sphere, which estimate_group_alpha() does not support). Stage 2
is skipped if the config sets run_learning_curve: false -- e.g. when the
dataset/dimensionality has already been characterized and only a
production embedding is needed, since the learning curve is diagnostic
only and nothing downstream (stages 3-5) depends on it. Stage 6 is
skipped if the config sets generate_summary: false; it runs regardless of
whether stages 2/4-5 themselves ran, since summarize_group_embedding_run()
already handles a run where those were skipped.

Every job runs condor_fit.R (in this same directory) inside the
tripletTools container image via HTCondor's container universe -- no R
installation is needed on the submit node, only Python and this script.

Usage:
    python3 condor_workflow.py <triplet_data.csv> <params.yml> [--fresh]

<triplet_data.csv> must be a combined CSV in the format get.combined()
reads (one row per triplet judgment, with a worker_id column). See
inst/extdata/icon_all_triplets.csv for an example.

<params.yml> follows params_template.yml in this same directory.

Resuming a run: this script is itself an ordinary process on the submit
node, not a Condor job -- if it dies (e.g. an SSH session dropping without
the process having been detached via nohup/tmux/screen/disown) while
blocked waiting on a stage, the Condor jobs it already submitted keep
running regardless (they're tracked by condor's own schedd, not by this
script), but nothing is left to notice they finished and move on to the
next stage. Simply rerunning the exact same command resumes rather than
restarting: submit_jobs_with_retry() checks each job's expected output
before submitting anything, so already-finished jobs (from this run or an
earlier, interrupted invocation) are left alone and only genuinely
missing ones are (re)submitted -- a stage with everything already present
submits nothing at all. A small run_inputs.txt (written in output_dir the
first time) records an md5 of <triplet_data.csv>/<params.yml> and is
checked on every resume, refusing to continue if they don't match
whatever output_dir was actually fit from, to avoid silently mixing stage
output from two different runs. Pass --fresh to deliberately wipe
output_dir and start over from scratch instead.

random_state derivation matches estimate_dimensionality()/
estimate_learning_curve() exactly, so results are directly comparable to
(and, given the same seed, numerically identical to) a local, non-Condor
run of those functions:
    dimensionality: random_state = seed + (restart - 1) * 1000 + d
    learning_curve: random_state = seed + (restart - 1) * 1000 + i
        where i is the 1-based index of the fraction in the sorted,
        deduplicated fraction grid (not the fraction's value).
    final_fit:      random_state = seed + (restart - 1) * 1000
        (no d/fraction term -- there is only one d at this stage).
        One Condor job per restart, submitted together like stages 1-2 and
        run on whichever execute nodes Condor assigns, so n_restarts > 1
        restarts run with real wall-clock parallelism rather than back to
        back in a single job; the restart with the lowest test loss is
        kept as best_embedding.csv/best_embedding_history.csv.

Each job also independently derives split_seed = seed + (restart - 1) * 1000
(computed inside condor_fit.R, not passed as its own CLI argument) to draw
that restart's own internal_test resample via sample_internal_test() --
restart-dependent but not d/fraction-dependent, matching
estimate_dimensionality()/estimate_learning_curve() exactly. See
condor_fit.R's header comment for why this exists.
"""
import argparse
import csv
import hashlib
import math
import re
import shutil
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
CONDOR_FIT_R = SCRIPT_DIR / "condor_fit.R"

NUMERIC_FIELDS = {"d", "restart", "loss", "accuracy", "epoch", "norm_ratio",
                  "fraction", "n_train", "n_fit", "n_internal_test",
                  "alpha", "log_alpha", "ci_lo", "ci_hi", "n_test_fit", "n_alpha_test"}


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def parse_dims(spec):
    """Accept a YAML list (dims: [1, 2, 3]) or an R-style range string
    (dims: "1:8"), matching condor_helpers.R's parse_dims() convention."""
    if isinstance(spec, str):
        m = re.match(r"^\s*(-?\d+)\s*:\s*(-?\d+)\s*$", spec)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            return list(range(a, b + 1)) if a <= b else list(range(a, b - 1, -1))
        return [int(spec.strip())]
    return [int(x) for x in spec]


def compute_fractions(by):
    """Reproduce estimate_learning_curve()'s exact fraction grid."""
    n_steps = math.ceil(round(1 / by, 8))
    fractions = [round((i + 1) * by, 8) for i in range(n_steps)]
    fractions = [1.0 if f > 1 else f for f in fractions]
    seen, out = set(), []
    for f in fractions:
        if f not in seen:
            seen.add(f)
            out.append(f)
    return out


def get_config(stage_cfg, field, config, default=None):
    """Stage override > config['defaults'] > default, matching
    condor_helpers.R's get_config()."""
    if stage_cfg.get(field) is not None:
        return stage_cfg[field]
    defaults = config.get("defaults") or {}
    if defaults.get(field) is not None:
        return defaults[field]
    return default


def resources_config(stage_cfg, config):
    return stage_cfg.get("resources") or (config.get("defaults") or {}).get("resources") or {}


def condor_arg(value):
    """Render a Python value as a --key=value token; None becomes the
    literal string condor_fit.R treats as "not applicable"."""
    if value is None:
        return "NA"
    return str(value)


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_resume_inputs(work_dir, triplet_data_path, params_path, fresh):
    """Guards the resume behavior submit_jobs_with_retry() now provides
    (rerunning this script against an output_dir that already has some
    stage output picks up where it left off instead of resubmitting
    everything) against silently resuming against DIFFERENT inputs than
    whatever already-present output was actually fit from -- e.g. pointing
    a second, unrelated dataset at the same output_dir by mistake. Same
    rationale as condor_joint_manifold_workflow.py's own worker_ids.txt/
    item_order.txt resume guard, just keyed on a whole-file md5 instead of
    a derived ordering, since this workflow's "identity" is the raw input
    files themselves rather than a derived worker/item order.

    `fresh=True` (the --fresh CLI flag) bypasses the check and (re)writes
    run_inputs.txt to match the current inputs -- used after work_dir has
    already been wiped by the caller for a deliberate from-scratch restart.
    """
    inputs_path = work_dir / "run_inputs.txt"
    current_triplet_md5 = file_md5(triplet_data_path)
    current_params_md5 = file_md5(params_path)

    if fresh or not inputs_path.exists():
        inputs_path.write_text(
            f"triplet_data: {triplet_data_path}\n"
            f"triplet_data_md5: {current_triplet_md5}\n"
            f"params: {params_path}\n"
            f"params_md5: {current_params_md5}\n"
        )
        return

    prior = {}
    for line in inputs_path.read_text().splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            prior[k.strip()] = v.strip()

    if prior.get("triplet_data_md5") != current_triplet_md5 or \
       prior.get("params_md5") != current_params_md5:
        sys.exit(
            f"{work_dir} already contains output fit from a DIFFERENT "
            "triplet_data and/or params file than the ones just passed in "
            "-- refusing to resume, since that would silently mix stage "
            "output fit on one dataset/config with a different one.\n"
            f"Recorded inputs: {inputs_path}\n"
            "Point to a fresh output_dir for this new run, or pass --fresh "
            "if you really do want to restart THIS output_dir from scratch "
            "(deletes its existing content and resubmits every stage)."
        )

    print(f"[condor_workflow] Resuming from existing output in {work_dir}/ "
          "(inputs match run_inputs.txt).")


# ---------------------------------------------------------------------------
# Submit-file generation and job execution
# ---------------------------------------------------------------------------

def write_submit_file(path, *, container_image, arguments, transfer_input_files,
                       log, output, error, resources, initialdir,
                       queue_statement="queue\n", transfer_output_files=None):
    """queue_statement is the literal trailing text of the submit file --
    either a plain "queue\\n" for a single job, or a multi-line
    "queue var1,var2,... from (\\n  ...\\n)\\n" block for many jobs sharing
    one submit description (see run_dimensionality_stage/
    run_learning_curve_stage).

    initialdir must be the (absolute) stage directory: it's where HTCondor
    transfers back any new output files a job creates (e.g. result_$(Process).csv
    written via a bare relative --output=... argument) -- without it, that
    default transfer targets whatever directory condor_submit happened to be
    run from, not the stage directory read_result_row() looks in afterwards.

    transfer_output_files: HTCondor's default output transfer ("send back
    whatever's new in the sandbox") reliably picks up new plain files but
    does not reliably recurse into a newly-created SUBDIRECTORY unless it's
    named explicitly here (confirmed on a real deployment of the sibling
    joint-manifold workflow). Every stage here writes only flat files
    except Stage 6 (report), whose summary_files/ needs this set."""
    transfer_output_line = (
        f"transfer_output_files   = {transfer_output_files}\n" if transfer_output_files else ""
    )
    content = f"""universe        = container
container_image = {container_image}

# Rscript lives inside the container image, not on the submit node -- without
# this, condor_submit stats `executable` locally before submission and fails
# with "Can't access executable file" even though the path is only ever
# resolved inside the container at runtime.
executable          = /usr/local/bin/Rscript
transfer_executable = False
arguments  = {arguments}

initialdir = {initialdir}

transfer_input_files    = {transfer_input_files}
should_transfer_files   = YES
when_to_transfer_output = ON_EXIT
{transfer_output_line}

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
    print(f"[condor_workflow] Submitting {label} ({submit_path.name})...")
    result = subprocess.run(["condor_submit", str(submit_path)],
                             capture_output=True, text=True)
    print(result.stdout.strip())
    if result.returncode != 0:
        sys.exit(f"condor_submit failed for {label}:\n{result.stderr}")

    cluster_match = re.search(r"submitted to cluster (\d+)", result.stdout)
    cluster_id = cluster_match.group(1) if cluster_match else None

    print(f"[condor_workflow] Waiting for {label} to finish "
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
            print(f"[condor_workflow] {label}: job {job_id} is held "
                  f"(auto-release {release_counts[proc_id]}/{HELD_JOB_MAX_RELEASES}) "
                  f"-- {reason}")
            subprocess.run(["condor_release", job_id])


def read_result_row(path):
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if len(rows) != 1:
        raise ValueError(f"{path} does not contain exactly one result row")
    row = rows[0]
    for key in NUMERIC_FIELDS & row.keys():
        row[key] = float(row[key])
        if key in ("d", "restart", "epoch", "n_train", "n_fit", "n_internal_test",
                   "n_test_fit", "n_alpha_test"):
            row[key] = int(row[key])
    return row


def queue_from_block(varnames, rows):
    """Build a `queue var1,var2,... from (...)` statement -- one job per
    row, with $(var1) etc. substituted per-job in the submit file."""
    lines = [f"queue {','.join(varnames)} from ("]
    lines += [f"  {','.join(str(v) for v in row)}" for row in rows]
    lines.append(")\n")
    return "\n".join(lines)


def submit_jobs_with_retry(stage_dir, jobs, output_path_fn, build_and_submit, label,
                            batch_size=None, max_retries=5):
    """Submit `jobs`, verify every job's expected output file actually came
    back, and resubmit just the ones that didn't -- up to `max_retries`
    additional attempts -- before failing with a clear error naming exactly
    which ones never produced valid output.

    This exists because a real deployment of the sibling group-difference
    workflow hit HTCondor jobs that reported clean "Normal termination
    (return value 0)" yet whose output file came back empty or missing on
    the submit node -- consistent with many jobs finishing (and each trying
    to transfer output back) within the same narrow time window overloading
    something in the transfer path, not a bug in the per-job R script (an R
    error there would show up in a non-empty .err file and a nonzero return
    value, neither of which was observed). See
    vignette("condor_workflows_vignette") for the full writeup.

    `output_path_fn(job)` returns the expected output Path for a given job
    (this stage names results by Process index within a jobs list rather
    than a per-job filename column, unlike the other two workflows, hence a
    function instead of a fixed column index). `build_and_submit(jobs_subset)`
    must write a submit file for exactly those jobs and block until they
    finish (i.e. an ordinary write_submit_file() + submit_and_wait() call).

    `batch_size`, if set, splits `jobs` into sequential chunks submitted (and
    retried) one at a time instead of all at once -- capping how many jobs
    can possibly finish in the same narrow window in the first place, which
    directly reduces how often this failure mode is triggered rather than
    just cleaning up after it. Default `None` preserves the original
    single-submission behavior.

    This is also this workflow's resume mechanism: jobs whose expected
    output already exists (non-empty) are filtered out *before* the first
    submission attempt, not just between retries -- so if a prior
    invocation of condor_workflow.py already submitted some or all of a
    stage's jobs and the orchestrator process itself then died (e.g. an
    SSH disconnect killing a foreground/disowned-but-not-fully-detached
    process -- the Condor jobs themselves keep running regardless, since
    they're tracked by condor's own schedd, not by this script), rerunning
    the same command resubmits only whatever's still genuinely missing. If
    every job in a batch already has valid output, nothing is submitted to
    Condor at all for that batch.
    """
    batches = [jobs] if not batch_size else [
        jobs[i:i + batch_size] for i in range(0, len(jobs), batch_size)
    ]

    for batch_num, batch in enumerate(batches, start=1):
        batch_note = f" (batch {batch_num}/{len(batches)})" if batch_size else ""
        remaining = [j for j in batch
                     if not output_path_fn(j).exists() or output_path_fn(j).stat().st_size == 0]
        if not remaining:
            print(f"[condor_workflow] {label}{batch_note}: all {len(batch)} output(s) "
                  "already present -- resuming past this batch without submitting anything.")
            continue
        if len(remaining) < len(batch):
            print(f"[condor_workflow] {label}{batch_note}: {len(batch) - len(remaining)} of "
                  f"{len(batch)} output(s) already present (resuming) -- submitting the "
                  f"remaining {len(remaining)}.")
        for attempt in range(1, max_retries + 2):
            build_and_submit(remaining)
            missing = [j for j in remaining
                       if not output_path_fn(j).exists() or output_path_fn(j).stat().st_size == 0]
            if not missing:
                break
            print(f"[condor_workflow] {label}{batch_note}: {len(missing)} of "
                  f"{len(remaining)} output(s) missing/empty after attempt "
                  f"{attempt} -- retrying")
            remaining = missing
        else:
            sys.exit(
                f"{label}: {len(remaining)} output(s) still missing/empty after "
                f"{max_retries} retries. Check their .err files in {stage_dir}/ for what "
                "actually happened -- a clean, non-empty .out with an empty .err points "
                "to the file-transfer issue described above rather than a script error."
            )


def pick_best_restart(results):
    """Index of the lowest-loss row in `results` (one row per final-fit
    restart, as read_result_row() returns them) -- factored out as a pure
    function so the selection rule run_final_stage() uses to pick which
    restart's embedding/history to promote to best_embedding.csv is
    directly unit-testable without mocking condor_submit/condor_wait."""
    return min(range(len(results)), key=lambda i: results[i]["loss"])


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
# Aggregation (ports of summarize_dimensionality()/summarize_learning_curve())
# ---------------------------------------------------------------------------

def summarize_dimensionality(results, n_restarts, best_d_norm_penalty):
    dims = sorted({r["d"] for r in results})
    summary = []
    for d in dims:
        sub = [r for r in results if r["d"] == d]
        losses      = [r["loss"] for r in sub]
        accs        = [r["accuracy"] for r in sub]
        norm_ratios = [r["norm_ratio"] for r in sub]
        summary.append({
            "d": d,
            "mean_loss": statistics.fmean(losses),
            "min_loss": min(losses),
            "sd_loss": statistics.stdev(losses) if len(losses) > 1 else "",
            "mean_accuracy": statistics.fmean(accs),
            "sd_accuracy": statistics.stdev(accs) if len(accs) > 1 else "",
            "mean_norm_ratio": statistics.fmean(norm_ratios),
            "max_norm_ratio": max(norm_ratios),
        })

    for row in summary:
        row["penalized_loss"] = row["mean_loss"] + \
            best_d_norm_penalty * (row["max_norm_ratio"] - 1)

    best_idx = min(range(len(summary)), key=lambda i: summary[i]["penalized_loss"])
    best_sd  = summary[best_idx]["sd_loss"] or 0.0
    best_se  = best_sd / math.sqrt(n_restarts)
    threshold = summary[best_idx]["penalized_loss"] + best_se
    eligible  = [row["d"] for row in summary if row["penalized_loss"] <= threshold]
    best_d    = min(eligible)
    for row in summary:
        row["best_d"] = (row["d"] == best_d)

    return summary, best_d


def summarize_learning_curve(results):
    fractions = sorted({r["fraction"] for r in results})
    summary = []
    for frac in fractions:
        sub = [r for r in results if r["fraction"] == frac]
        losses      = [r["loss"] for r in sub]
        accs        = [r["accuracy"] for r in sub]
        norm_ratios = [r["norm_ratio"] for r in sub]
        summary.append({
            "fraction": frac,
            "n_train": sub[0]["n_train"],
            "mean_loss": statistics.fmean(losses),
            "sd_loss": statistics.stdev(losses) if len(losses) > 1 else "",
            "mean_accuracy": statistics.fmean(accs),
            "sd_accuracy": statistics.stdev(accs) if len(accs) > 1 else "",
            "mean_norm_ratio": statistics.fmean(norm_ratios),
            "max_norm_ratio": max(norm_ratios),
        })
    return summary


# ---------------------------------------------------------------------------
# Stages
# ---------------------------------------------------------------------------

def run_dimensionality_stage(work_dir, data_path, config, seed, geometry, radius,
                              norm_penalty, container_image, batch_size=None):
    dim_cfg = config.get("dimensionality") or {}
    dims = parse_dims(dim_cfg.get("dims", "1:8"))
    n_restarts = int(get_config(dim_cfg, "n_restarts", config, 10))
    best_d_norm_penalty = dim_cfg.get("best_d_norm_penalty")
    if best_d_norm_penalty is None:
        best_d_norm_penalty = norm_penalty

    # job_index (last field) names each job's output file (result_<job_index>.csv)
    # independently of Condor's own $(Process) number for that particular
    # submission -- required so that a retry submitting only a SUBSET of jobs
    # (see submit_jobs_with_retry()) doesn't reassign low Process numbers to
    # different jobs and overwrite already-good results with the same name.
    combos = [(d, restart) for d in dims for restart in range(1, n_restarts + 1)]
    jobs = [(d, restart, seed + (restart - 1) * 1000 + d, i)
            for i, (d, restart) in enumerate(combos)]

    stage_dir = work_dir / "stage1_dimensionality"
    stage_dir.mkdir(parents=True, exist_ok=True)

    fixed_args = (
        f"condor_fit.R --stage=dimensionality --triplet_data={data_path.name} "
        f"--output=result_$(job_index).csv --fraction=NA "
        f"--base_seed={seed} "
        f"--internal_test_frac={get_config(dim_cfg, 'internal_test_frac', config, 0.1)} "
        f"--max_epochs={get_config(dim_cfg, 'max_epochs', config, 50000)} "
        f"--tolerance={get_config(dim_cfg, 'tolerance', config, 1e-4)} "
        f"--tol_window={get_config(dim_cfg, 'tol_window', config, 10000)} "
        f"--device={get_config(dim_cfg, 'device', config, 'cpu')} "
        f"--geometry={geometry} --radius={radius} --norm_penalty={norm_penalty} "
        f"--warm_start=NA --alpha_test_frac=0.5 --max_outer=15 --tol_log_alpha=0.05 --alpha=NA "
        f"--d=$(d) --restart=$(restart) --random_state=$(random_state)"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "dim.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_FIT_R}, {data_path}",
            log=str(stage_dir / "dim.log"),
            output=str(stage_dir / "dim_$(Process).out"),
            error=str(stage_dir / "dim_$(Process).err"),
            resources=resources_config(dim_cfg, config),
            initialdir=str(stage_dir),
            queue_statement=queue_from_block(
                ["d", "restart", "random_state", "job_index"], jobs_subset
            ),
        )
        submit_and_wait(submit_path, stage_dir / "dim.log", "Stage 1 (dimensionality)")

    submit_jobs_with_retry(
        stage_dir, jobs, output_path_fn=lambda j: stage_dir / f"result_{j[3]}.csv",
        build_and_submit=build_and_submit, label="Stage 1 (dimensionality)",
        batch_size=batch_size,
    )

    results = [read_result_row(stage_dir / f"result_{i}.csv") for i in range(len(jobs))]
    summary, best_d = summarize_dimensionality(results, n_restarts, best_d_norm_penalty)

    write_csv(work_dir / "dimensionality_results.csv", results)
    write_csv(work_dir / "dimensionality_summary.csv", summary)
    print(f"[condor_workflow] Selected best_d = {best_d}")
    return best_d


def run_learning_curve_stage(work_dir, data_path, config, seed, best_d, norm_penalty,
                              container_image, batch_size=None):
    lc_cfg = config.get("learning_curve") or {}
    by = get_config(lc_cfg, "by", config, 0.1)
    n_restarts = int(get_config(lc_cfg, "n_restarts", config, 10))
    fractions = compute_fractions(by)

    # random_state matches estimate_learning_curve()'s own formula, keyed by
    # the fraction's 1-based index `i` in the grid (not restart-dependent on
    # its own). job_index is a separate, purely positional identity used
    # only to name each job's output file -- see run_dimensionality_stage()
    # for why this must be independent of Condor's own $(Process) number.
    jobs = []
    job_index = 0
    for i, frac in enumerate(fractions, start=1):
        for restart in range(1, n_restarts + 1):
            random_state = seed + (restart - 1) * 1000 + i
            jobs.append((frac, restart, random_state, job_index))
            job_index += 1

    stage_dir = work_dir / "stage2_learning_curve"
    stage_dir.mkdir(parents=True, exist_ok=True)

    fixed_args = (
        f"condor_fit.R --stage=learning_curve --triplet_data={data_path.name} "
        f"--output=result_$(job_index).csv --d={best_d} "
        f"--base_seed={seed} "
        f"--internal_test_frac={get_config(lc_cfg, 'internal_test_frac', config, 0.1)} "
        f"--max_epochs={get_config(lc_cfg, 'max_epochs', config, 50000)} "
        f"--tolerance={get_config(lc_cfg, 'tolerance', config, 1e-4)} "
        f"--tol_window={get_config(lc_cfg, 'tol_window', config, 10000)} "
        f"--device={get_config(lc_cfg, 'device', config, 'cpu')} "
        f"--geometry=euclidean --radius=1 --norm_penalty={norm_penalty} "
        f"--warm_start=NA --alpha_test_frac=0.5 --max_outer=15 --tol_log_alpha=0.05 --alpha=NA "
        f"--fraction=$(fraction) --restart=$(restart) --random_state=$(random_state)"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "lc.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_FIT_R}, {data_path}",
            log=str(stage_dir / "lc.log"),
            output=str(stage_dir / "lc_$(Process).out"),
            error=str(stage_dir / "lc_$(Process).err"),
            resources=resources_config(lc_cfg, config),
            initialdir=str(stage_dir),
            queue_statement=queue_from_block(
                ["fraction", "restart", "random_state", "job_index"], jobs_subset
            ),
        )
        submit_and_wait(submit_path, stage_dir / "lc.log", "Stage 2 (learning curve)")

    submit_jobs_with_retry(
        stage_dir, jobs, output_path_fn=lambda j: stage_dir / f"result_{j[3]}.csv",
        build_and_submit=build_and_submit, label="Stage 2 (learning curve)",
        batch_size=batch_size,
    )

    results = [read_result_row(stage_dir / f"result_{i}.csv") for i in range(len(jobs))]
    summary = summarize_learning_curve(results)

    write_csv(work_dir / "learning_curve_results.csv", results)
    write_csv(work_dir / "learning_curve_summary.csv", summary)


def run_final_stage(work_dir, data_path, config, seed, best_d, geometry, radius,
                     norm_penalty, container_image, batch_size=None):
    ff_cfg = config.get("final_fit") or {}
    stage_dir = work_dir / "stage3_final"
    stage_dir.mkdir(parents=True, exist_ok=True)

    # n_restarts (default 1, preserving prior single-fit behavior): one
    # Condor job per restart, submitted together as a `queue ... from (...)`
    # block -- exactly like stages 1-2 -- rather than looping over restarts
    # inside a single job, so Condor can actually run them on separate
    # execute nodes. That parallelism is the point here: a final-fit restart
    # on a large dataset can be slow, and distributing n_restarts of them is
    # how this stage gets real wall-clock speedup rather than paying for all
    # of them back to back. job_index names each job's own output files
    # independently of Condor's own $(Process) number, same rationale as
    # stage 1 (see submit_jobs_with_retry()): a retry resubmitting only a
    # subset of jobs must not let Condor reassign low Process numbers to
    # different jobs and overwrite already-good results under the same name.
    n_restarts = int(get_config(ff_cfg, "n_restarts", config, 1))
    jobs = [(restart, seed + (restart - 1) * 1000, restart - 1)
            for restart in range(1, n_restarts + 1)]

    fixed_args = (
        f"condor_fit.R --stage=final --triplet_data={data_path.name} "
        f"--output=embedding_$(job_index).csv --d={best_d} --fraction=NA "
        f"--base_seed={seed} "
        # internal_test_frac is required by condor_fit.R's arg parser for
        # every stage but is not used by stage=final (which relies on
        # run_group_embedding_from_list()'s own train/test handling).
        f"--internal_test_frac={get_config(ff_cfg, 'internal_test_frac', config, 0.1)} "
        f"--max_epochs={get_config(ff_cfg, 'max_epochs', config, 50000)} "
        f"--tolerance={get_config(ff_cfg, 'tolerance', config, 1e-4)} "
        f"--tol_window={get_config(ff_cfg, 'tol_window', config, 10000)} "
        f"--device={get_config(ff_cfg, 'device', config, 'cpu')} "
        f"--geometry={geometry} --radius={radius} --norm_penalty={norm_penalty} "
        f"--warm_start=NA --alpha_test_frac=0.5 --max_outer=15 --tol_log_alpha=0.05 --alpha=NA "
        f"--restart=$(restart) --random_state=$(random_state)"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "final.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_FIT_R}, {data_path}",
            log=str(stage_dir / "final.log"),
            output=str(stage_dir / "final_$(Process).out"),
            error=str(stage_dir / "final_$(Process).err"),
            resources=resources_config(ff_cfg, config),
            initialdir=str(stage_dir),
            queue_statement=queue_from_block(
                ["restart", "random_state", "job_index"], jobs_subset
            ),
        )
        submit_and_wait(submit_path, stage_dir / "final.log", "Stage 3 (final embedding)")

    submit_jobs_with_retry(
        stage_dir, jobs, output_path_fn=lambda j: stage_dir / f"embedding_{j[2]}_result.csv",
        build_and_submit=build_and_submit, label="Stage 3 (final embedding)",
        batch_size=batch_size,
    )

    results = [read_result_row(stage_dir / f"embedding_{i}_result.csv") for i in range(len(jobs))]
    best_idx = pick_best_restart(results)

    write_csv(work_dir / "best_embedding_restarts.csv", results)
    (work_dir / "best_embedding.csv").write_text(
        (stage_dir / f"embedding_{best_idx}.csv").read_text())
    (work_dir / "best_embedding_history.csv").write_text(
        (stage_dir / f"embedding_{best_idx}_history.csv").read_text())


def run_alpha_stage(work_dir, data_path, config, seed, best_d, norm_penalty,
                     container_image, batch_size=None):
    """Stage 4: ONE Condor job runs the entire estimate_group_alpha()
    coordinate-ascent loop, warm-started from stage 3's best_embedding.csv.
    Unlike stages 1-3, there is nothing to parallelize within this stage --
    one embedding, one alpha -- see estimate_group_alpha()'s own docstring
    for why. Returns (alpha, folded_data_path) for run_final_final_stage()."""
    alpha_cfg = config.get("alpha_stage") or {}
    stage_dir = work_dir / "stage4_alpha"
    stage_dir.mkdir(parents=True, exist_ok=True)

    warm_start_path = work_dir / "best_embedding.csv"

    fixed_args = (
        f"condor_fit.R --stage=alpha --triplet_data={data_path.name} "
        f"--output=alpha_embedding.csv --d={best_d} --fraction=NA "
        f"--restart=1 --base_seed={seed} --random_state={seed} "
        f"--internal_test_frac=0.1 "
        f"--max_epochs={get_config(alpha_cfg, 'max_epochs', config, 50000)} "
        f"--tolerance={get_config(alpha_cfg, 'tolerance', config, 1e-4)} "
        f"--tol_window={get_config(alpha_cfg, 'tol_window', config, 10000)} "
        f"--device={get_config(alpha_cfg, 'device', config, 'cpu')} "
        f"--geometry=euclidean --radius=1 --norm_penalty={norm_penalty} "
        f"--warm_start={warm_start_path.name} "
        f"--alpha_test_frac={get_config(alpha_cfg, 'alpha_test_frac', config, 0.5)} "
        f"--max_outer={get_config(alpha_cfg, 'max_outer', config, 15)} "
        f"--tol_log_alpha={get_config(alpha_cfg, 'tol_log_alpha', config, 0.05)} "
        f"--alpha=NA"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "alpha.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_FIT_R}, {data_path}, {warm_start_path}",
            log=str(stage_dir / "alpha.log"),
            output=str(stage_dir / "alpha.out"),
            error=str(stage_dir / "alpha.err"),
            resources=resources_config(alpha_cfg, config),
            initialdir=str(stage_dir),
        )
        submit_and_wait(submit_path, stage_dir / "alpha.log", "Stage 4 (alpha estimation)")

    submit_jobs_with_retry(
        stage_dir, [0], output_path_fn=lambda j: stage_dir / "alpha_embedding.csv",
        build_and_submit=build_and_submit, label="Stage 4 (alpha estimation)",
        batch_size=batch_size,
    )

    result = read_result_row(stage_dir / "alpha_embedding_result.csv")
    alpha = result["alpha"]

    write_csv(work_dir / "alpha_result.csv", [result])
    (work_dir / "alpha_embedding.csv").write_text((stage_dir / "alpha_embedding.csv").read_text())
    (work_dir / "alpha_history.csv").write_text((stage_dir / "alpha_embedding_history.csv").read_text())
    folded_path = work_dir / "triplet_data_folded.csv"
    folded_path.write_text((stage_dir / "triplet_data_folded.csv").read_text())

    print(f"[condor_workflow] Stage 4: estimated alpha = {alpha:.6g}")
    return alpha, folded_path


def run_final_final_stage(work_dir, data_path_folded, config, seed, best_d, alpha,
                           norm_penalty, container_image, batch_size=None):
    """Stage 5: the actual production embedding -- like run_final_stage(),
    one Condor job per restart (real wall-clock parallelism for the same
    reason as stage 3), but fit at the now-fixed `alpha` on the folded
    triplet data (alpha_test already moved back into "train"), bypassing
    the CKL-only wrapper the same way stage 4 does."""
    ff_cfg = config.get("final_final_fit") or {}
    stage_dir = work_dir / "stage5_final_final"
    stage_dir.mkdir(parents=True, exist_ok=True)

    n_restarts = int(get_config(ff_cfg, "n_restarts", config, 5))
    jobs = [(restart, seed + (restart - 1) * 1000, restart - 1)
            for restart in range(1, n_restarts + 1)]

    fixed_args = (
        f"condor_fit.R --stage=final_final --triplet_data={data_path_folded.name} "
        f"--output=embedding_$(job_index).csv --d={best_d} --fraction=NA "
        f"--base_seed={seed} --internal_test_frac=0.1 "
        f"--max_epochs={get_config(ff_cfg, 'max_epochs', config, 50000)} "
        f"--tolerance={get_config(ff_cfg, 'tolerance', config, 1e-4)} "
        f"--tol_window={get_config(ff_cfg, 'tol_window', config, 10000)} "
        f"--device={get_config(ff_cfg, 'device', config, 'cpu')} "
        f"--geometry=euclidean --radius=1 --norm_penalty={norm_penalty} "
        f"--warm_start=NA --alpha_test_frac=0.5 --max_outer=1 --tol_log_alpha=0.05 "
        f"--alpha={alpha} "
        f"--restart=$(restart) --random_state=$(random_state)"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "final_final.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=f"{CONDOR_FIT_R}, {data_path_folded}",
            log=str(stage_dir / "final_final.log"),
            output=str(stage_dir / "final_final_$(Process).out"),
            error=str(stage_dir / "final_final_$(Process).err"),
            resources=resources_config(ff_cfg, config),
            initialdir=str(stage_dir),
            queue_statement=queue_from_block(
                ["restart", "random_state", "job_index"], jobs_subset
            ),
        )
        submit_and_wait(submit_path, stage_dir / "final_final.log", "Stage 5 (final-final embedding)")

    submit_jobs_with_retry(
        stage_dir, jobs, output_path_fn=lambda j: stage_dir / f"embedding_{j[2]}_result.csv",
        build_and_submit=build_and_submit, label="Stage 5 (final-final embedding)",
        batch_size=batch_size,
    )

    results = [read_result_row(stage_dir / f"embedding_{i}_result.csv") for i in range(len(jobs))]
    best_idx = pick_best_restart(results)

    write_csv(work_dir / "best_final_embedding_restarts.csv", results)
    (work_dir / "best_final_embedding.csv").write_text(
        (stage_dir / f"embedding_{best_idx}.csv").read_text())
    (work_dir / "best_final_embedding_history.csv").write_text(
        (stage_dir / f"embedding_{best_idx}_history.csv").read_text())


# Every file summarize_group_embedding_run() (R, package-internal
# read_group_embedding_run()) reads from an output directory -- kept as one
# list here rather than re-derived, so Stage 6 only ever transfers in files
# that function actually uses. Not every one exists for a given run (stages
# 2/4-5 are themselves optional); filtered to existing files before
# submission, below.
REPORT_INPUT_FILES = [
    "run_manifest.txt",
    "dimensionality_results.csv", "dimensionality_summary.csv",
    "learning_curve_results.csv", "learning_curve_summary.csv",
    "best_embedding.csv", "best_embedding_history.csv", "best_embedding_restarts.csv",
    "alpha_result.csv", "alpha_history.csv", "alpha_embedding.csv",
    "best_final_embedding.csv", "best_final_embedding_history.csv", "best_final_embedding_restarts.csv",
]


def run_report_stage(work_dir, config, seed, container_image, batch_size=None):
    """Stage 6 (optional -- config: generate_summary, default true): ONE
    Condor job that runs summarize_group_embedding_run() (R, package
    tripletTools) against whichever of stages 1-5's own output files exist
    directly in work_dir, producing summary.md + a sibling summary_files/
    of PNGs. Runs inside the container, not locally after this script
    finishes -- R is not assumed to be installed on the submit node (the
    same reason condor_joint_manifold_update.R moved off the submit node in
    an earlier workflow), and work_dir itself may not even be reachable
    from wherever a submit-node cron or wrapper eventually invokes this
    script. Every argument this job's condor_fit.R call needs besides
    --output is an unused placeholder (same convention as --warm_start=NA
    for stages that don't use it) -- this stage reads nothing but the
    already-computed files transferred in below."""
    report_cfg = config.get("report") or {}
    stage_dir = work_dir / "stage6_report"
    stage_dir.mkdir(parents=True, exist_ok=True)

    inputs = [work_dir / f for f in REPORT_INPUT_FILES if (work_dir / f).exists()]
    if not inputs:
        print("[condor_workflow] Stage 6 (summary report): no stage output files found "
              f"in {work_dir} -- skipping.")
        return

    fixed_args = (
        "condor_fit.R --stage=report --triplet_data=NA --output=summary.md "
        "--d=NA --fraction=NA --restart=1 "
        f"--base_seed={seed} --random_state={seed} --internal_test_frac=0.1 "
        "--max_epochs=1 --tolerance=1e-4 --tol_window=10000 --device=cpu "
        "--geometry=euclidean --radius=1 --norm_penalty=0 "
        "--warm_start=NA --alpha_test_frac=0.5 --max_outer=1 --tol_log_alpha=0.05 --alpha=NA"
    )

    def build_and_submit(jobs_subset):
        submit_path = stage_dir / "report.sub"
        write_submit_file(
            submit_path,
            container_image=container_image,
            arguments=fixed_args,
            transfer_input_files=", ".join([str(CONDOR_FIT_R)] + [str(p) for p in inputs]),
            log=str(stage_dir / "report.log"),
            output=str(stage_dir / "report.out"),
            error=str(stage_dir / "report.err"),
            resources=resources_config(report_cfg, config),
            initialdir=str(stage_dir),
            transfer_output_files="summary.md, summary_files",
        )
        submit_and_wait(submit_path, stage_dir / "report.log", "Stage 6 (summary report)")

    submit_jobs_with_retry(
        stage_dir, [0], output_path_fn=lambda j: stage_dir / "summary.md",
        build_and_submit=build_and_submit, label="Stage 6 (summary report)",
        batch_size=batch_size,
    )

    (work_dir / "summary.md").write_text((stage_dir / "summary.md").read_text())
    report_files_dst = work_dir / "summary_files"
    if report_files_dst.exists():
        shutil.rmtree(report_files_dst)
    shutil.copytree(stage_dir / "summary_files", report_files_dst)

    print(f"[condor_workflow] Stage 6: wrote {work_dir / 'summary.md'}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("triplet_data", type=Path,
                         help="Combined CSV in the format get.combined() reads")
    parser.add_argument("params", type=Path, help="YAML config file")
    parser.add_argument(
        "--fresh", action="store_true",
        help="Delete any existing output_dir content and start over from "
             "scratch, instead of resuming from whatever stage output is "
             "already there (the default).",
    )
    args = parser.parse_args()

    if not args.triplet_data.exists():
        sys.exit(f"triplet_data file not found: {args.triplet_data}")
    if not args.params.exists():
        sys.exit(f"params file not found: {args.params}")

    with open(args.params) as f:
        config = yaml.safe_load(f) or {}

    # Resolve to absolute paths up front: once a stage sets initialdir (see
    # write_submit_file()), HTCondor resolves every other relative path in
    # that submit file (log/output/error/transfer_input_files) against
    # initialdir rather than the directory condor_workflow.py was run from,
    # so anything that must still mean "relative to here" has to be made
    # absolute before it reaches write_submit_file().
    work_dir = Path(config.get("output_dir", "condor_output")).resolve()
    if args.fresh and work_dir.exists():
        print(f"[condor_workflow] --fresh: removing existing {work_dir}/ and starting over.")
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    args.triplet_data = args.triplet_data.resolve()
    args.params = args.params.resolve()
    check_resume_inputs(work_dir, args.triplet_data, args.params, args.fresh)

    seed         = int(config.get("seed", 1))
    geometry     = config.get("geometry", "euclidean")
    radius       = config.get("radius", 1)
    norm_penalty = config.get("norm_penalty", 0)
    refit_alpha  = config.get("refit_alpha", True)
    run_learning_curve = config.get("run_learning_curve", True)
    generate_summary   = config.get("generate_summary", True)

    # estimate_group_alpha() (stage 4) does not currently support spherical
    # geometry, matching run_group_embedding_workflow()'s own same check --
    # refuse up front rather than failing deep inside a Condor job after
    # stages 1-3 have already run.
    if geometry == "sphere" and refit_alpha:
        sys.exit(
            "Stage 4 (alpha estimation) does not currently support "
            "geometry = \"sphere\". Set refit_alpha: false in the config to "
            "use spherical geometry for stages 1-3 alone."
        )

    condor_cfg = config.get("condor") or {}
    container_image = condor_cfg.get(
        "container_image",
        "docker://ghcr.io/knowledge-and-concepts-lab/triplettools:latest",
    )
    batch_size = condor_cfg.get("batch_size")

    print(f"[condor_workflow] geometry={geometry} norm_penalty={norm_penalty} "
          f"container_image={container_image}")

    best_d = run_dimensionality_stage(
        work_dir, args.triplet_data, config, seed, geometry, radius,
        norm_penalty, container_image, batch_size=batch_size,
    )
    if run_learning_curve:
        run_learning_curve_stage(
            work_dir, args.triplet_data, config, seed, best_d, norm_penalty,
            container_image, batch_size=batch_size,
        )
    else:
        print("[condor_workflow] Stage 2 (learning curve): skipped "
              "(run_learning_curve: false)")
    run_final_stage(
        work_dir, args.triplet_data, config, seed, best_d, geometry, radius,
        norm_penalty, container_image, batch_size=batch_size,
    )

    alpha = None
    if refit_alpha:
        alpha, folded_path = run_alpha_stage(
            work_dir, args.triplet_data, config, seed, best_d, norm_penalty,
            container_image, batch_size=batch_size,
        )
        run_final_final_stage(
            work_dir, folded_path, config, seed, best_d, alpha,
            norm_penalty, container_image, batch_size=batch_size,
        )

    manifest = [
        f"Run finished:   {__import__('datetime').datetime.utcnow().isoformat()}Z",
        f"triplet_data:   {args.triplet_data.resolve()}",
        f"config:         {args.params.resolve()}",
        f"geometry:       {geometry}",
        f"norm_penalty:   {norm_penalty}",
        f"learning_curve: {'ran' if run_learning_curve else 'skipped (run_learning_curve: false)'}",
        f"best_d:         {best_d}",
        f"alpha:          {alpha if alpha is not None else 'N/A (refit_alpha: false)'}",
        f"container_image:{container_image}",
    ]
    # Written before Stage 6 (not just at the very end): the report reads
    # run_manifest.txt from work_dir along with every other stage's own
    # output files.
    (work_dir / "run_manifest.txt").write_text("\n".join(manifest) + "\n")

    if generate_summary:
        run_report_stage(work_dir, config, seed, container_image, batch_size=batch_size)
    else:
        print("[condor_workflow] Stage 6 (summary report): skipped (generate_summary: false)")

    print(f"[condor_workflow] Done. Outputs written to {work_dir}/")


if __name__ == "__main__":
    main()
