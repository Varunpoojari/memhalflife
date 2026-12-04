"""Lab orchestrator: run one scenario end to end and fill a real dataset.

For each replicate:

    reset VM -> warm-up -> trigger (attack, or no-op for control runs)
    -> image memory at every timepoint (T+0, T+5, ...) -> fetch images
    -> hash + custody log -> Volatility 3 analysis into <dataset>/<S>/<rep>/t<N>/

Everything scenario-specific (the trigger, the acquisition command) lives in a
TOML config (see lab/configs/), so the orchestrator stays generic. Drivers:

* ``aws-ssm``  — EC2 instance driven through SSM Run Command, images via S3
                  (needs ``pip install memhalflife[lab]`` for boto3)
* ``manual``   — prints each command, you run it however you like (any
                  hypervisor, UTM, bare metal) and type the result back

Timing rules: T is measured from the moment the trigger command returns
("attack complete"). If an acquisition overruns the next timepoint, the next
one starts immediately and its *actual* offset is logged in custody.jsonl.
Every acquisition's duration is appended to a latency CSV, so the lab also
measures a real cloud SLA profile as a by-product.
"""

from __future__ import annotations

import json
import re
import shutil
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .dataset import read_manifest, slot_dir, write_manifest
from .latency import append_sample
from .runner import analyse_image, append_custody, custody_record, utc_now
from .scenarios import load_all

_VAR = re.compile(r"\{\{(\w+)\}\}")
_SHA = re.compile(r"\b([0-9a-fA-F]{64})\b")


class LabError(RuntimeError):
    pass


def render(template: str, values: dict[str, str]) -> str:
    """Replace {{name}} placeholders (single braces are left alone for PowerShell/bash)."""

    def sub(m: re.Match) -> str:
        if m.group(1) not in values:
            raise LabError(f"unknown placeholder {{{{{m.group(1)}}}}} in command")
        return str(values[m.group(1)])

    return _VAR.sub(sub, template)


def last_sha256(text: str) -> str:
    found = _SHA.findall(text or "")
    return found[-1].lower() if found else ""


@dataclass
class LabConfig:
    scenario: str
    commands: dict[str, str]
    driver: dict
    reps: int = 10
    control_reps: int = 2
    timepoints: list[float] | None = None
    dataset: str = "runs"
    images: str = "images"
    image_ext: str = "raw"
    analyst: str = ""
    acq_tool: str = ""
    warmup_s: int = 300
    late_tolerance_s: int = 30
    command_timeout_s: int = 3600
    latency_csv: str = "profiles/latency_samples.csv"
    latency_profile: str = "lab_acquisition"
    analyse: bool = True
    keep_images: bool = True
    vol: str = "vol"
    yara: str = ""
    vars: dict[str, str] = field(default_factory=dict)

    @property
    def control_dataset(self) -> str:
        return f"{self.dataset}_control"


def load_config(path: str | Path) -> LabConfig:
    with Path(path).open("rb") as fh:
        raw = tomllib.load(fh)
    for key in ("scenario", "commands", "driver"):
        if key not in raw:
            raise LabError(f"{path}: missing required key '{key}'")
    for cmd in ("trigger", "control", "acquire", "fetch"):
        if cmd not in raw["commands"]:
            raise LabError(f"{path}: [commands] needs '{cmd}'")
    known = set(LabConfig.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise LabError(f"{path}: unknown keys {sorted(unknown)}")
    return LabConfig(**raw)


class Driver(Protocol):
    def reset(self) -> None: ...
    def run(self, command: str, timeout: int) -> str: ...
    def fetch(self, command: str, key: str, dest: Path) -> None: ...


# ---------------------------------------------------------------- drivers


class ManualDriver:
    """You run each step; the orchestrator keeps time and does the bookkeeping."""

    def __init__(self, ask: Callable[[str], str] = input, say: Callable[[str], None] = print):
        self.ask, self.say = ask, say

    def reset(self) -> None:
        self.ask("Revert the VM to the clean baseline snapshot and boot it. Press Enter when done... ")

    def run(self, command: str, timeout: int) -> str:
        self.say(f"\n--- run on the VM ---\n{command}\n---------------------")
        return self.ask("Press Enter when it has finished (paste any SHA-256 it printed first): ")

    def fetch(self, command: str, key: str, dest: Path) -> None:
        self.say(f"\n--- copy the image off the VM ---\n{command}")
        src = Path(self.ask(f"Path of the copied image for {key} on this machine: ").strip().strip("'\""))
        if not src.is_file():
            raise LabError(f"{src} is not a file")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), dest)


class AwsSsmDriver:
    """EC2 instance over SSM Run Command; images travel instance -> S3 -> this machine."""

    TERMINAL = frozenset({"Success", "Failed", "Cancelled", "TimedOut", "Cancelling", "Undeliverable", "Terminated"})

    def __init__(self, region: str, instance_id: str, bucket: str, shell: str = "powershell",
                 reset: str = "reboot", poll_s: float = 3.0, boot_timeout_s: int = 900):
        try:
            import boto3
            from botocore.exceptions import BotoCoreError, ClientError
        except ImportError as exc:  # pragma: no cover - depends on optional extra
            raise LabError("the aws-ssm driver needs boto3: pip install 'memhalflife[lab]'") from exc
        self._boto_errors = (BotoCoreError, ClientError)
        self.ssm = boto3.client("ssm", region_name=region)
        self.ec2 = boto3.client("ec2", region_name=region)
        self.s3 = boto3.client("s3", region_name=region)
        self.instance_id, self.bucket = instance_id, bucket
        self.document = "AWS-RunPowerShellScript" if shell == "powershell" else "AWS-RunShellScript"
        self.reset_mode, self.poll_s, self.boot_timeout_s = reset, poll_s, boot_timeout_s

    def run(self, command: str, timeout: int) -> str:
        resp = self.ssm.send_command(
            InstanceIds=[self.instance_id],
            DocumentName=self.document,
            Parameters={"commands": [command], "executionTimeout": [str(timeout)]},
        )
        cid = resp["Command"]["CommandId"]
        deadline = time.monotonic() + timeout + 120
        while time.monotonic() < deadline:
            time.sleep(self.poll_s)
            try:
                inv = self.ssm.get_command_invocation(CommandId=cid, InstanceId=self.instance_id)
            except self.ssm.exceptions.InvocationDoesNotExist:
                continue
            if inv["Status"] in self.TERMINAL:
                if inv["Status"] != "Success":
                    raise LabError(f"SSM command {cid} {inv['Status']}: {inv.get('StandardErrorContent', '')[-800:]}")
                return inv.get("StandardOutputContent", "")
        raise LabError(f"SSM command {cid} did not finish within {timeout}s")

    def reset(self) -> None:
        if self.reset_mode != "reboot":
            raise LabError(f"unsupported reset mode {self.reset_mode!r} (use 'reboot')")
        self.ec2.reboot_instances(InstanceIds=[self.instance_id])
        time.sleep(60)  # let the reboot actually start before polling the agent
        deadline = time.monotonic() + self.boot_timeout_s
        probe = "Write-Output mhl-ready" if self.document.endswith("PowerShellScript") else "echo mhl-ready"
        while time.monotonic() < deadline:
            try:
                if "mhl-ready" in self.run(probe, 60):
                    return
            except (LabError, *self._boto_errors):
                time.sleep(15)  # agent not back yet
        raise LabError("instance did not come back after reboot")

    def fetch(self, command: str, key: str, dest: Path) -> None:
        self.run(command, 3600)  # instance uploads the image to s3://bucket/key and deletes its copy
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.s3.download_file(self.bucket, key, str(dest))


def make_driver(cfg: LabConfig) -> Driver:
    d = dict(cfg.driver)
    kind = d.pop("kind", "")
    if kind == "manual":
        return ManualDriver()
    if kind == "aws-ssm":
        d.pop("prefix", None)
        return AwsSsmDriver(**d)
    raise LabError(f"unknown driver kind {kind!r} (use 'aws-ssm' or 'manual')")


# ---------------------------------------------------------------- orchestration


@dataclass
class Capture:
    t: float
    name: str
    key: str
    offset_min: float
    acquisition_min: float
    instance_sha256: str


def rep_ids(prefix: str, n: int, start: int = 1) -> list[str]:
    return [f"{prefix}{i:02d}" for i in range(start, n + 1)]


class Lab:
    def __init__(self, cfg: LabConfig, driver: Driver, scenarios_dir: str | Path,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] = print,
                 analyse: Callable[..., list] = analyse_image):
        scenarios = load_all(scenarios_dir)
        if cfg.scenario not in scenarios:
            raise LabError(f"unknown scenario {cfg.scenario}")
        self.cfg, self.driver, self.sc = cfg, driver, scenarios[cfg.scenario]
        self.timepoints = [float(t) for t in (cfg.timepoints or self.sc.timepoints)]
        self.clock, self.sleep, self.log, self._analyse = clock, sleep, log, analyse

    def _values(self, **extra) -> dict[str, str]:
        prefix = self.cfg.driver.get("prefix", "memhalflife")
        return {**self.cfg.vars, "bucket": self.cfg.driver.get("bucket", ""), "prefix": prefix,
                "region": self.cfg.driver.get("region", ""),
                "scenario": self.cfg.scenario, **extra}

    def plan(self) -> list[str]:
        """Human-readable schedule with rendered commands (used by --dry-run)."""
        name = f"{self.cfg.scenario}_r01_t{self.timepoints[0]:g}"
        key = f"{self._values()['prefix']}/{self.cfg.scenario}/{name}.{self.cfg.image_ext}"
        v = self._values(name=name, key=key, rep="r01", t=f"{self.timepoints[0]:g}")
        out = [
            (f"scenario {self.cfg.scenario} ({self.sc.name}), {self.cfg.reps} reps + "
             f"{self.cfg.control_reps} control reps, timepoints {self.timepoints} min"),
            (f"per rep: reset -> warm-up {self.cfg.warmup_s}s -> trigger -> images at "
             + ", ".join(f"T+{t:g}" for t in self.timepoints)),
        ]
        for cmd in ("setup", "check", "trigger", "control", "acquire", "fetch"):
            if cmd in self.cfg.commands:
                out.append(f"\n[{cmd}]\n{render(self.cfg.commands[cmd], v)}")
        return out

    def run(self, start_rep: int = 1, include_controls: bool = True, include_attacks: bool = True) -> None:
        jobs: list[tuple[str, bool]] = []
        if include_attacks:
            jobs += [(r, False) for r in rep_ids("r", self.cfg.reps, start_rep)]
        if include_controls:
            jobs += [(r, True) for r in rep_ids("c", self.cfg.control_reps)]
        for ds, control in ((self.cfg.dataset, False), (self.cfg.control_dataset, True)):
            if any(c == control for _, c in jobs):
                manifest = read_manifest(ds)
                manifest.update(synthetic=False, source="lab", control=control, updated_utc=utc_now())
                write_manifest(ds, **manifest)
        for i, (rep, control) in enumerate(jobs, 1):
            self.log(f"[{i}/{len(jobs)}] {self.cfg.scenario} {rep}{' (control)' if control else ''}")
            self.run_rep(rep, control)

    def run_rep(self, rep: str, control: bool) -> list[Capture]:
        cfg = self.cfg
        self.driver.reset()
        self.log(f"  warm-up {cfg.warmup_s}s")
        self.sleep(cfg.warmup_s)
        self.driver.run(render(cfg.commands["control" if control else "trigger"], self._values(rep=rep)),
                        cfg.command_timeout_s)
        t0 = self.clock()
        self.log(f"  {'control' if control else 'attack'} complete -> T+0")
        captures = []
        for t in self.timepoints:
            wait = t0 + t * 60 - self.clock()
            if wait > 0:
                self.sleep(wait)
            elif -wait > cfg.late_tolerance_s:
                self.log(f"  warning: T+{t:g} starting {-wait:.0f}s late (previous acquisition overran)")
            name = f"{cfg.scenario}_{rep}_t{t:g}"
            key = f"{self._values()['prefix']}/{cfg.scenario}/{name}.{cfg.image_ext}"
            a0 = self.clock()
            out = self.driver.run(render(cfg.commands["acquire"], self._values(rep=rep, t=f"{t:g}", name=name, key=key)),
                                  cfg.command_timeout_s)
            a1 = self.clock()
            cap = Capture(t, name, key, (a0 - t0) / 60, (a1 - a0) / 60, last_sha256(out))
            captures.append(cap)
            append_sample(cfg.latency_csv, cfg.latency_profile, cap.acquisition_min, "lab", name)
            self.log(f"  T+{t:g}: imaged at +{cap.offset_min:.1f} min in {cap.acquisition_min:.1f} min")
        for cap in captures:
            self._collect(rep, control, cap)
        return captures

    def _collect(self, rep: str, control: bool, cap: Capture) -> None:
        cfg = self.cfg
        dataset = cfg.control_dataset if control else cfg.dataset
        dest = Path(cfg.images) / cfg.scenario / f"{cap.name}.{cfg.image_ext}"
        self.driver.fetch(render(cfg.commands["fetch"], self._values(rep=rep, name=cap.name, key=cap.key)),
                          cap.key, dest)
        rec = custody_record(dest, scenario=cfg.scenario, rep=rep, t_min=cap.t, analyst=cfg.analyst,
                             acquisition_tool=cfg.acq_tool, control=control,
                             actual_offset_min=round(cap.offset_min, 3),
                             acquisition_min=round(cap.acquisition_min, 3),
                             instance_sha256=cap.instance_sha256)
        rec["hash_match"] = (rec["sha256"] == cap.instance_sha256) if cap.instance_sha256 else None
        append_custody(Path(dataset) / "custody.jsonl", rec)
        if rec["hash_match"] is False:
            self.log(f"  WARNING: {cap.name} hash changed in transfer; excluded from analysis")
            return
        if cfg.analyse:
            out = slot_dir(dataset, cfg.scenario, rep, cap.t)
            runs = self._analyse(dest, self.sc.platform, out, vol=cfg.vol, yara_file=cfg.yara or None)
            ok = sum(r.ok for r in runs)
            self.log(f"  {cap.name}: {ok}/{len(runs)} plugins ok")
            (out / "capture.json").write_text(json.dumps(rec, indent=2, sort_keys=True))
            if ok and not cfg.keep_images:
                dest.unlink()  # hash is in custody.jsonl; the original stays in S3
