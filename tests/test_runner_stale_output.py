import sys

from memhalflife.runner import run_plugin


def _fake_vol(tmp_path, body):
    script = tmp_path / "vol.py"
    script.write_text(body)
    return f"{sys.executable} {script}"


def test_failed_rerun_does_not_leave_earlier_results(tmp_path):
    out = tmp_path / "t0"
    plugin = "windows.pslist.PsList"
    ok = _fake_vol(tmp_path, "print('[{\"PID\": 4}]')")
    assert run_plugin(ok, "first.raw", plugin, out).ok

    bad = _fake_vol(tmp_path, "import sys; sys.exit('unsatisfied requirement')")
    assert not run_plugin(bad, "second.raw", plugin, out).ok
    assert not (out / f"{plugin}.json").exists()
    assert (out / f"{plugin}.error.txt").exists()


def test_successful_rerun_clears_earlier_error(tmp_path):
    out = tmp_path / "t0"
    plugin = "windows.pslist.PsList"
    bad = _fake_vol(tmp_path, "import sys; sys.exit(1)")
    assert not run_plugin(bad, "image.raw", plugin, out).ok

    ok = _fake_vol(tmp_path, "print('[]')")
    assert run_plugin(ok, "image.raw", plugin, out).ok
    assert not (out / f"{plugin}.error.txt").exists()
