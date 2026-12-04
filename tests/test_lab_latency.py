import hashlib
import json
from pathlib import Path

import pytest

from memhalflife import cli
from memhalflife.lab import Lab, LabConfig, LabError, last_sha256, load_config, render
from memhalflife.latency import append_sample, drill, fit, percentile, read_samples
from memhalflife.runner import PluginRun

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ helpers


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += max(0.0, s)


class FakeDriver:
    """Acquire 'images' whose bytes are their name; optionally corrupt one in transfer."""

    def __init__(self, clock, acquire_s=60.0, corrupt=None):
        self.clock, self.acquire_s, self.corrupt = clock, acquire_s, corrupt or set()
        self.calls = []

    def reset(self):
        self.calls.append(("reset",))

    def run(self, command, timeout):
        self.calls.append(("run", command))
        if command.startswith("ACQ "):
            self.clock.now += self.acquire_s
            return "noise\n" + hashlib.sha256(command[4:].encode()).hexdigest().upper()
        return "ok"

    def fetch(self, command, key, dest):
        name = command.split()[1]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((name + ("X" if name in self.corrupt else "")).encode())


def fake_analyse(calls):
    def analyse(image, os_name, out_dir, vol="vol", yara_file=None):
        calls.append((Path(image).name, os_name, out_dir))
        out_dir.mkdir(parents=True, exist_ok=True)
        return [PluginRun("windows.pslist.PsList", True, 1.0)]

    return analyse


def make_cfg(tmp_path, **kw):
    base = {
        "scenario": "S01",
        "reps": 2,
        "control_reps": 1,
        "dataset": str(tmp_path / "runs"),
        "images": str(tmp_path / "images"),
        "warmup_s": 10,
        "latency_csv": str(tmp_path / "lat.csv"),
        "latency_profile": "lab_test",
        "driver": {"kind": "fake", "bucket": "b", "prefix": "p"},
        "commands": {"trigger": "TRIGGER {{payload}}", "control": "CONTROL", "acquire": "ACQ {{name}}",
                     "fetch": "FETCH {{name}} {{key}}"},
        "vars": {"payload": "http://lab/stage.ps1"},
    }
    base.update(kw)
    return LabConfig(**base)


# ------------------------------------------------------------------ render / config


def test_render_keeps_single_braces_and_rejects_unknown():
    assert render("if ($x) { a }; {{n}}", {"n": "v"}) == "if ($x) { a }; v"
    with pytest.raises(LabError):
        render("{{missing}}", {})


def test_last_sha256_picks_final_hash():
    a, b = "a" * 64, "B" * 64
    assert last_sha256(f"x {a}\n{b}\n") == b.lower()
    assert last_sha256("no hash here") == ""


@pytest.mark.parametrize("name", ["s01_aws.toml", "s01_manual.toml"])
def test_shipped_configs_load_and_render(name):
    cfg = load_config(ROOT / "lab" / "configs" / name)
    assert cfg.scenario == "S01"
    lab = Lab(cfg, None, ROOT / "scenarios")
    plan = "\n".join(lab.plan())
    assert "{{" not in plan
    assert "DownloadString" in plan


def test_config_missing_command_is_an_error(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('scenario="S01"\n[driver]\nkind="manual"\n[commands]\ntrigger="x"\n')
    with pytest.raises(LabError, match="control"):
        load_config(p)


# ------------------------------------------------------------------ orchestration


def test_lab_run_fills_dataset_custody_and_latency(tmp_path):
    clock = Clock()
    driver = FakeDriver(clock)
    analysed = []
    cfg = make_cfg(tmp_path)
    lab = Lab(cfg, driver, ROOT / "scenarios", clock=clock, sleep=clock.sleep, log=lambda m: None,
              analyse=fake_analyse(analysed))
    lab.run()

    # 2 attack reps + 1 control rep, 4 timepoints each
    assert len(analysed) == 12
    assert (tmp_path / "runs" / "S01" / "r02" / "t60" / "capture.json").is_file()
    assert (tmp_path / "runs_control" / "S01" / "c01" / "t0").is_dir()
    assert json.loads((tmp_path / "runs" / "dataset.json").read_text())["synthetic"] is False

    custody = [json.loads(line) for line in (tmp_path / "runs" / "custody.jsonl").read_text().splitlines()]
    assert len(custody) == 8 and all(r["hash_match"] for r in custody)
    t5 = next(r for r in custody if r["rep"] == "r01" and r["t_min"] == 5)
    assert t5["actual_offset_min"] == pytest.approx(5.0)

    lat = read_samples(tmp_path / "lat.csv")
    assert lat["lab_test"] == [pytest.approx(1.0)] * 12

    triggers = [c[1] for c in driver.calls if c[0] == "run" and c[1].startswith("TRIGGER")]
    assert triggers == ["TRIGGER http://lab/stage.ps1"] * 2


def test_overrunning_acquisition_is_logged_as_late(tmp_path):
    clock = Clock()
    logs = []
    cfg = make_cfg(tmp_path, reps=1, control_reps=0, timepoints=[0, 5])
    lab = Lab(cfg, FakeDriver(clock, acquire_s=8 * 60), ROOT / "scenarios", clock=clock, sleep=clock.sleep,
              log=logs.append, analyse=fake_analyse([]))
    lab.run()
    assert any("late" in m for m in logs)
    custody = [json.loads(x) for x in (tmp_path / "runs" / "custody.jsonl").read_text().splitlines()]
    assert custody[1]["actual_offset_min"] == pytest.approx(8.0)


def test_hash_mismatch_is_excluded_from_analysis(tmp_path):
    clock = Clock()
    analysed = []
    cfg = make_cfg(tmp_path, reps=1, control_reps=0, timepoints=[0, 5])
    driver = FakeDriver(clock, corrupt={"S01_r01_t5"})
    Lab(cfg, driver, ROOT / "scenarios", clock=clock, sleep=clock.sleep, log=lambda m: None,
        analyse=fake_analyse(analysed)).run()
    assert [a[0] for a in analysed] == ["S01_r01_t0.raw"]
    custody = [json.loads(x) for x in (tmp_path / "runs" / "custody.jsonl").read_text().splitlines()]
    assert [r["hash_match"] for r in custody] == [True, False]


def test_keep_images_false_deletes_local_copy(tmp_path):
    clock = Clock()
    cfg = make_cfg(tmp_path, reps=1, control_reps=0, timepoints=[0], keep_images=False)
    Lab(cfg, FakeDriver(clock), ROOT / "scenarios", clock=clock, sleep=clock.sleep, log=lambda m: None,
        analyse=fake_analyse([])).run()
    assert not (tmp_path / "images" / "S01" / "S01_r01_t0.raw").exists()


# ------------------------------------------------------------------ latency


def test_percentile_matches_linear_definition():
    assert percentile([1, 2, 3, 4], 0.5) == 2.5
    assert percentile(list(range(1, 21)), 0.95) == pytest.approx(19.05)


def test_fit_and_toml(tmp_path):
    csv_path = tmp_path / "s.csv"
    for m in [2, 3, 3, 4, 5, 6, 8, 9, 12, 20]:
        append_sample(csv_path, "p1", m, "drill")
    f = fit("p1", read_samples(csv_path)["p1"])
    assert f.n == 10 and f.median_min == 5.5
    block = f.toml()
    assert "[profile.p1]" in block and "assumed = false" in block


def test_drill_records_elapsed_minutes(tmp_path):
    ticks = iter([0.0, 450.0])
    minutes = drill(tmp_path / "d.csv", "runbook", ask=lambda prompt: "", clock=lambda: next(ticks))
    assert minutes == 7.5
    assert read_samples(tmp_path / "d.csv")["runbook"] == [7.5]


def test_cli_latency_fit_and_lab_dry_run(tmp_path, capsys):
    csv_path = tmp_path / "s.csv"
    for m in range(1, 11):
        append_sample(csv_path, "cloud", m, "lab")
    assert cli.main(["latency", "fit", "--csv", str(csv_path)]) == 0
    assert "[profile.cloud]" in capsys.readouterr().out

    cfg = ROOT / "lab" / "configs" / "s01_aws.toml"
    assert cli.main(["--scenarios", str(ROOT / "scenarios"), "lab", "run", "--config", str(cfg), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "10 reps + 2 control reps" in out and "Write-S3Object" in out
