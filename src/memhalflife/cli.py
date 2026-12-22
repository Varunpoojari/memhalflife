"""memhalflife command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .dataset import collect_records, read_manifest, slot_dir
from .report import build_summaries, render_html, render_markdown, run_sla, write_csvs
from .runner import PLUGINS, analyse_image, append_custody, custody_record, sha256_file
from .scenarios import ScenarioError, load_all
from .sla import load_profiles
from .synthetic import generate


def _find_dir(explicit: str | None, name: str) -> Path:
    if explicit:
        return Path(explicit)
    for cand in (Path.cwd() / name, Path(__file__).resolve().parents[2] / name):
        if cand.is_dir():
            return cand
    raise SystemExit(f"could not find a '{name}/' directory; pass --{name}")


def _scenarios(args):
    try:
        return load_all(_find_dir(args.scenarios, "scenarios"))
    except ScenarioError as exc:
        raise SystemExit(f"scenario error: {exc}")


def cmd_scenarios(args) -> int:
    for sc in _scenarios(args).values():
        print(f"{sc.id:4} {sc.platform:8} {sc.technique:11} {sc.name}  [{len(sc.artefacts)} artefacts, t={list(sc.timepoints)}]")
    return 0


def cmd_hash(args) -> int:
    for img in args.images:
        print(f"{sha256_file(img)}  {img}")
    return 0


def cmd_synth(args) -> int:
    n = generate(args.out, _scenarios(args), reps=args.reps, seed=args.seed)
    print(f"wrote {n} synthetic image folders to {args.out} (dataset flagged synthetic)")
    return 0


def cmd_analyse(args) -> int:
    scenarios = _scenarios(args)
    if args.scenario not in scenarios:
        raise SystemExit(f"unknown scenario {args.scenario}; try `memhalflife scenarios`")
    out = slot_dir(args.dataset, args.scenario, args.rep, args.t)
    rec = custody_record(args.image, scenario=args.scenario, rep=str(args.rep), t_min=args.t,
                         analyst=args.analyst or "", acquisition_tool=args.acq_tool or "")
    append_custody(Path(args.dataset) / "custody.jsonl", rec)
    print(f"sha256 {rec['sha256']}  ({rec['size_bytes']} bytes) -> custody.jsonl")
    runs = analyse_image(args.image, scenarios[args.scenario].platform, out, vol=args.vol, yara_file=args.yara)
    ok = sum(r.ok for r in runs)
    for r in runs:
        print(f"  {'ok ' if r.ok else 'FAIL'} {r.plugin} ({r.seconds:.0f}s) {r.detail}")
    print(f"{ok}/{len(runs)} plugins succeeded -> {out}")
    return 0 if ok else 1


def _load(args):
    scenarios = _scenarios(args)
    records = collect_records(args.dataset, scenarios)
    if not records:
        raise SystemExit(f"no scored images found under {args.dataset}")
    return scenarios, records, bool(read_manifest(args.dataset).get("synthetic", False))


def cmd_report(args) -> int:
    scenarios, records, synthetic = _load(args)
    weighted = not args.unweighted
    summaries = build_summaries(records, scenarios, weighted=weighted, boots=args.boots)
    profiles = {}
    try:
        profiles = load_profiles(_find_dir(args.profiles, "profiles") / "latency.toml")
    except (SystemExit, FileNotFoundError):
        print("note: no latency profiles found; skipping SLA section", file=sys.stderr)
    sla = run_sla(summaries, profiles, args.threshold) if profiles else []
    out = Path(args.out)
    write_csvs(out, records, summaries)
    (out / "report.md").write_text(render_markdown(summaries, sla, profiles, synthetic, weighted))
    (out / "report.html").write_text(render_html(summaries, sla, profiles, synthetic, weighted))
    unjudged = sum(r["status"] == "NA" for r in records)
    print(f"{len(records)} artefact observations, {len(summaries)} scenarios -> {out}/")
    if unjudged:
        print(f"warning: {unjudged} observations could not be judged (missing plugin output)", file=sys.stderr)
    no_baseline = [s.scenario.id for s in summaries if not s.has_baseline]
    if no_baseline:
        print(f"warning: no usable T+0 image for {', '.join(no_baseline)}; half-life and expected "
              "recovery are not reported for them", file=sys.stderr)
    if synthetic:
        print("note: dataset is SYNTHETIC; report carries a banner")
    return 0


def cmd_latency_drill(args) -> int:
    from .latency import drill

    print(f"Timing drill for profile '{args.profile}' -> {args.csv}")
    minutes = drill(args.csv, args.profile, args.note or "")
    print(f"recorded {minutes:.2f} min")
    return 0


def cmd_latency_fit(args) -> int:
    from .latency import fit, read_samples

    samples = read_samples(args.csv, args.profile)
    if not samples:
        raise SystemExit(f"no samples in {args.csv}" + (f" for {args.profile}" if args.profile else ""))
    for pid, vals in samples.items():
        if len(vals) < 10:
            print(f"# warning: {pid} has only {len(vals)} samples; aim for 10+", file=sys.stderr)
        print(fit(pid, vals).toml())
    return 0


def _lab(args):
    from .lab import Lab, LabError, load_config, make_driver

    try:
        cfg = load_config(args.config)
        driver = None if getattr(args, "dry_run", False) else make_driver(cfg)
        return Lab(cfg, driver, _find_dir(args.scenarios, "scenarios")), cfg, LabError
    except LabError as exc:
        raise SystemExit(f"lab error: {exc}")


def cmd_lab_cmd(args) -> int:
    lab, cfg, LabError = _lab(args)
    if args.name not in cfg.commands:
        raise SystemExit(f"config has no [commands] {args.name}; available: {', '.join(cfg.commands)}")
    from .lab import render

    try:
        out = lab.driver.run(render(cfg.commands[args.name], lab._values()), args.timeout)
    except LabError as exc:
        raise SystemExit(f"{args.name} failed: {exc}")
    print(out.strip() or "(no output)")
    return 0


def cmd_lab_run(args) -> int:
    lab, cfg, LabError = _lab(args)
    if args.dry_run:
        print("\n".join(lab.plan()))
        return 0
    if args.reps:
        cfg.reps = args.reps
    try:
        lab.run(start_rep=args.start_rep, include_controls=not args.no_controls,
                include_attacks=not args.controls_only)
    except LabError as exc:
        raise SystemExit(f"lab error: {exc}")
    print(f"done -> {cfg.dataset}/ (controls: {cfg.control_dataset}/); next: memhalflife report --dataset {cfg.dataset}")
    return 0


def cmd_ai_recover(args) -> int:
    try:
        from .aimem.examine import check_log, influences
        from .aimem.model import Model, ModelError
        from .aimem.recover import Recoverer, RecoveryError, load_image
    except ImportError as exc:
        raise SystemExit(f"{exc}; install with: pip install 'memhalflife[ai]'")
    print(f"sha256 {sha256_file(args.image)}  {args.image}")
    try:
        model = Model.load(args.model)
        rec = Recoverer(load_image(args.image), model)
        shards = rec.carve()
        rec.locate_cache(model.tokenize_opening(args.opening.encode().decode("unicode_escape")), shards)
    except (ModelError, RecoveryError) as exc:
        raise SystemExit(f"recovery failed: {exc}")
    result = rec.recover()
    contested = [i for i, f in enumerate(result.findings) if f.contradicts]
    print(f"{len(shards)} self-identifying shards; cache at {rec.base:#x}, block stride {rec.stride} bytes")
    print(f"{len(result.ids)} tokens recovered; stopped: {result.stopped}")
    print(f"tokens with contradicting shards: {contested or 'none'}\n\n{result.text}\n")
    code = 0
    if args.log:
        found = check_log(rec, result, Path(args.log).read_text(encoding="utf-8"))
        if found.consistent:
            print("log: consistent with memory")
            if found.unverified:
                print(f"log: memory holds no evidence for or against its ending: {found.unverified[:80]!r}")
        else:
            code = 3
            print(f"log: CONTRADICTED at token {found.token}\n  log says    {found.log_says!r} ({found.log_support} shards)"
                  f"\n  memory says {found.memory_says!r} ({found.memory_support} shards)")
    if args.influence:
        try:
            rows = influences(model, result.ids)
        except ValueError as exc:
            raise SystemExit(f"influence: {exc}")
        print("influence on the reply (nats lost without the sentence):")
        for row in rows:
            print(f"  {row.support_lost:8.2f}  {row.sentence!r}\n            reply without it: {row.reply_without!r}")
    return code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="memhalflife", description=__doc__)
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--scenarios", help="directory of scenario .toml files (default ./scenarios)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scenarios", help="list scenarios").set_defaults(fn=cmd_scenarios)

    p = sub.add_parser("hash", help="SHA-256 memory images")
    p.add_argument("images", nargs="+")
    p.set_defaults(fn=cmd_hash)

    p = sub.add_parser("synth", help="generate a SYNTHETIC dataset to exercise the pipeline")
    p.add_argument("--out", required=True)
    p.add_argument("--reps", type=int, default=10)
    p.add_argument("--seed", type=int, default=1)
    p.set_defaults(fn=cmd_synth)

    p = sub.add_parser("analyse", help=f"hash + run Volatility 3 plugins on one image ({', '.join(PLUGINS)})")
    p.add_argument("--image", required=True)
    p.add_argument("--dataset", required=True)
    p.add_argument("--scenario", required=True)
    p.add_argument("--rep", required=True)
    p.add_argument("--t", type=float, required=True, help="minutes after attack completion")
    p.add_argument("--vol", default="vol", help="Volatility 3 command (default: vol)")
    p.add_argument("--yara", help="YARA rules file for the memory yarascan plugin")
    p.add_argument("--analyst")
    p.add_argument("--acq-tool", help="e.g. 'WinPmem 4.0', 'AVML 0.14'")
    p.set_defaults(fn=cmd_analyse)

    p = sub.add_parser("report", help="score dataset, estimate half-lives, write CSV/MD/HTML")
    p.add_argument("--dataset", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--profiles", help="directory containing latency.toml (default ./profiles)")
    p.add_argument("--threshold", type=float, default=0.8, help="retention target for SLA (default 0.8)")
    p.add_argument("--boots", type=int, default=2000)
    p.add_argument("--unweighted", action="store_true", help="use v1 Y/P/N average instead of weighted DCS v2")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("latency", help="record and fit measured acquisition latency")
    lsub = p.add_subparsers(dest="lcmd", required=True)
    q = lsub.add_parser("drill", help="stopwatch for a human acquisition runbook")
    q.add_argument("--csv", default="profiles/latency_samples.csv")
    q.add_argument("--profile", required=True, help="e.g. onprem_endpoint_agent")
    q.add_argument("--note")
    q.set_defaults(fn=cmd_latency_drill)
    q = lsub.add_parser("fit", help="median/p95 from samples -> [profile] TOML block (assumed = false)")
    q.add_argument("--csv", default="profiles/latency_samples.csv")
    q.add_argument("--profile", help="only this profile (default: all)")
    q.set_defaults(fn=cmd_latency_fit)

    p = sub.add_parser("lab", help="run a scenario in a lab VM end to end (see docs/LAB_SETUP.md)")
    lsub = p.add_subparsers(dest="lcmd", required=True)
    q = lsub.add_parser("cmd", help="run one named command from the config on the VM (e.g. setup, check)")
    q.add_argument("name", help="key under [commands], e.g. setup or check")
    q.add_argument("--config", required=True)
    q.add_argument("--timeout", type=int, default=900)
    q.set_defaults(fn=cmd_lab_cmd)
    q = lsub.add_parser("run", help="reset, trigger, image at every timepoint, analyse")
    q.add_argument("--config", required=True)
    q.add_argument("--reps", type=int, help="override reps in the config")
    q.add_argument("--start-rep", type=int, default=1, help="resume from this attack rep")
    q.add_argument("--no-controls", action="store_true", help="skip control (no-attack) reps")
    q.add_argument("--controls-only", action="store_true", help="run only the control reps")
    q.add_argument("--dry-run", action="store_true", help="print the schedule and rendered commands")
    q.set_defaults(fn=cmd_lab_run)

    p = sub.add_parser("ai-recover", help="recover an LLM chat from a process dump (see docs/AI_FORENSICS.md)")
    p.add_argument("--image", required=True, help="process dump: ELF core or raw contiguous memory")
    p.add_argument("--model", required=True, help="the exact GGUF file the process was running")
    p.add_argument("--opening", default="<|im_start|>system\\n", help="text the chat template always starts with")
    p.add_argument("--log", help="transcript to check against memory (exit code 3 if contradicted)")
    p.add_argument("--influence", action="store_true", help="rank user sentences by effect on the reply (ChatML only)")
    p.set_defaults(fn=cmd_ai_recover)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
