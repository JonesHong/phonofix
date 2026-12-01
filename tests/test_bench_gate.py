"""The performance gate, tested by what it must stop: copies of this package made slower on purpose.

The gate this replaces ran in CI for months without measuring anything. Its module had no entry
point, so the command exited 0 in 0.1 s and wrote no file, and its tests only timed fakes.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from phonofix.bench import runner

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "src/phonofix/bench/runner.py"
SLOWER_CORRECT = """

_real_correct = PipelineCorrectorBase.correct


def _slow_correct(self, *args, **kwargs):
    {payload}
    return _real_correct(self, *args, **kwargs)


PipelineCorrectorBase.correct = _slow_correct
"""


@pytest.fixture
def tree(tmp_path):
    """A copy of the package; `payload` runs before every correction."""

    def make(name: str, payload: str = "") -> Path:
        root = tmp_path / name
        skip = shutil.ignore_patterns("__pycache__")
        shutil.copytree(ROOT / "src/phonofix", root / "src/phonofix", ignore=skip)
        if payload:
            pipeline = root / "src/phonofix/core/pipeline_corrector.py"
            text = pipeline.read_text(encoding="utf-8")
            pipeline.write_text(text + SLOWER_CORRECT.format(payload=payload), encoding="utf-8")
        return root

    return make


def gate(base: Path, head: Path, *more: str) -> subprocess.CompletedProcess:
    command = [sys.executable, str(RUNNER), "compare", "--base", str(base), "--head", str(head)]
    command += ["--only", "zh", "--rounds", "1", *more]
    return subprocess.run(command, capture_output=True, text=True, encoding="utf-8")


# ── what it must stop, through the same command CI runs ──────────────────


def test_the_same_code_passes_and_the_file_is_written(tree, tmp_path):
    out = tmp_path / "bench.json"
    done = gate(tree("base"), tree("head"), "--max-seconds", "50", "--output", str(out))
    assert done.returncode == 0, done.stderr
    calls = json.loads(out.read_text(encoding="utf-8"))["calls"]
    assert set(calls) == {"zh.build", "zh.exact", "zh.fuzzy"}
    assert all(sides["base"] == sides["head"] > 100 for sides in calls.values()), calls
    assert "zh.exact" in done.stdout


def test_more_work_per_call_is_stopped_by_the_count(tree):
    slow = tree("head", "for _ in range(500): len('x')")
    done = gate(tree("base"), slow, "--max-seconds", "50")
    assert done.returncode == 1, done.stdout + done.stderr
    assert "SLOWER: zh.exact：calls" in done.stderr
    assert "zh.build" not in done.stderr


def test_slow_work_that_makes_no_call_is_stopped_by_the_clock(tree):
    # A backtracking regex or a bigger C loop looks like this: the same calls, more time.
    slow = tree("head", "n = 0\n    while n < 400_000: n += 1")
    done = gate(tree("base"), slow)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "SLOWER: zh.exact：seconds" in done.stderr
    assert "：calls" not in done.stderr


def test_a_faster_head_passes(tree):
    done = gate(tree("base", "for _ in range(500): len('x')"), tree("head"), "--max-seconds", "50")
    assert done.returncode == 0, done.stderr


def test_an_engine_that_corrects_nothing_is_not_a_fast_one(tree):
    broken = tree("head", "return args[0]")
    done = gate(tree("base"), broken)
    assert done.returncode == 2, done.stdout + done.stderr
    assert "UNMEASURABLE" in done.stderr and "台北車站" in done.stderr


def test_a_tree_that_does_not_import_is_not_a_pass(tree):
    broken = tree("head")
    (broken / "src/phonofix/__init__.py").write_text("raise RuntimeError('boom')\n")
    done = gate(tree("base"), broken)
    assert done.returncode == 2
    assert "boom" in done.stderr


def test_a_tree_without_the_package_does_not_measure_the_installed_one(tree, tmp_path):
    (tmp_path / "empty/src").mkdir(parents=True)
    done = gate(tmp_path / "empty", tree("head"))
    assert done.returncode == 2
    assert "UNMEASURABLE" in done.stderr


def test_running_it_with_no_command_is_an_error():
    done = subprocess.run([sys.executable, str(RUNNER)], capture_output=True, text=True)
    assert done.returncode == 2
    assert "usage" in done.stderr


# ── the verdict ──────────────────────────────────────────────────────────

EVEN = {"p": {"base": 1.0, "head": 1.0}}


def numbers(calls: dict, seconds: dict | None = None) -> dict:
    return {"calls": calls, "seconds": EVEN if seconds is None else seconds}


@pytest.mark.parametrize(
    ("head", "slower"), [(100, False), (110, False), (111, True), (90, False)]
)
def test_the_limit_on_calls_is_ten_percent(head, slower):
    got, broken = runner.verdict(numbers({"p": {"base": 100, "head": head}}))
    assert (bool(got), broken) == (slower, [])


@pytest.mark.parametrize(
    ("head", "slower"), [(1.0, False), (2.0, False), (2.1, True), (0.1, False)]
)
def test_the_limit_on_time_is_twice(head, slower):
    got, broken = runner.verdict(numbers(EVEN, {"p": {"base": 1.0, "head": head}}))
    assert (bool(got), broken) == (slower, [])


def test_a_path_the_change_adds_has_nothing_to_be_slower_than():
    assert runner.verdict(numbers({**EVEN, "new": {"head": 9}})) == ([], [])


@pytest.mark.parametrize(
    "result",
    [
        numbers({**EVEN, "gone": {"base": 9}}),
        numbers({"p": {"base": 0, "head": 1}}),
        numbers({"p": {"base": 1, "head": 0}}),
        numbers({}),
        numbers(EVEN, {}),
        {},
    ],
)
def test_what_could_not_be_measured_is_never_a_pass(result):
    _, broken = runner.verdict(result)
    assert broken


def test_every_slower_path_is_named():
    got, _ = runner.verdict(numbers({k: {"base": 1, "head": 2} for k in ("a", "b")}))
    assert [line.split("：")[0] for line in got] == ["a", "b"]


# ── a busy machine ───────────────────────────────────────────────────────


def fake_runs(monkeypatch, head_seconds):
    """run_tree without processes: base is always 1 s, head takes its times in order."""
    times, runs = iter(head_seconds), []

    def run_tree(tree, kind, only=None):
        if kind == "calls":
            return {"p": 10}
        runs.append(tree)
        return {"p": 1.0 if tree == "base" else next(times)}

    monkeypatch.setattr(runner, "run_tree", run_tree)
    return runs


def test_a_spike_is_measured_again_before_it_is_called_slower(monkeypatch):
    runs = fake_runs(monkeypatch, [5.0, 5.0, 1.1])
    result = runner.compare("base", "head", rounds=2)
    assert result["seconds"]["p"] == {"base": 1.0, "head": 1.1}
    assert runner.verdict(result) == ([], []) and len(runs) == 6


def test_a_slowdown_stays_one_and_the_measuring_ends(monkeypatch):
    runs = fake_runs(monkeypatch, [5.0] * 100)
    result = runner.compare("base", "head", rounds=2)
    assert runner.verdict(result)[0] and len(runs) == 2 * 2 * runner.CONFIRM


def test_the_trees_take_turns_going_first(monkeypatch):
    runs = fake_runs(monkeypatch, [1.0] * 9)
    runner.compare("base", "head", rounds=3)
    assert runs == ["base", "head", "head", "base", "base", "head"]


def test_a_path_only_one_side_has_is_kept_for_the_verdict(monkeypatch):
    def run_tree(tree, kind, only=None):
        return {"p": 1, "old" if tree == "base" else "new": 1}

    monkeypatch.setattr(runner, "run_tree", run_tree)
    slower, broken = runner.verdict(runner.compare("base", "head", rounds=1))
    assert slower == [] and len(broken) == 2 and all(line.startswith("old") for line in broken)


# ── what is measured ─────────────────────────────────────────────────────


def test_every_case_has_aliases_in_its_text_so_an_unchanged_text_shows():
    for name, (_, terms, text) in runner.cases().items():
        hits = [c for c, aliases in terms.items() if any(a in text for a in aliases)]
        assert hits and not any(c in text for c in hits), name


def test_the_filler_terms_are_many_and_do_not_touch_the_text():
    assert len(runner._FILLER) >= 25
    for canonical, aliases in runner._FILLER.items():
        assert not any(word in runner.ZH_TEXT for word in (canonical, *aliases))


def test_identical_work_counts_the_same_twice():
    def work():
        return sorted(str(n) for n in range(50))

    assert runner._calls(work) == runner._calls(work) > 50


def test_calls_a_function_makes_to_itself_are_counted():
    def down(n):
        return n and down(n - 1)

    assert runner._calls(lambda: down(60)) - runner._calls(lambda: down(10)) == 50


# ── CI ───────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def workflow() -> dict:
    yaml = pytest.importorskip("yaml")
    return yaml.safe_load((ROOT / ".github/workflows/perf.yml").read_text(encoding="utf-8"))


def test_ci_runs_a_command_the_runner_understands(workflow, monkeypatch, tmp_path):
    runs = [step.get("run", "") for step in workflow["jobs"]["perf"]["steps"]]
    [command] = [run for run in runs if "bench/runner.py" in run]
    words = shlex.split(command)
    script = next(word for word in words if word.endswith("runner.py"))
    assert (ROOT / script).resolve() == RUNNER
    assert not {"|", "||", ";", "&&"} & set(words), "its exit code must be the step's"
    seen = {}
    monkeypatch.setattr(runner, "compare", lambda *args: seen.update(args=args) or numbers({}))
    monkeypatch.chdir(tmp_path)  # it may write its report here
    assert runner.main(words[words.index(script) + 1 :]) == 2, "nothing measured is not a pass"
    base, head, rounds, only, _ = seen["args"]
    assert base != head and only is None and rounds >= 3


def test_ci_has_no_schedule_to_be_switched_off_by(workflow):
    # GitHub disables a workflow with a schedule after 60 quiet days, its pull_request trigger too.
    triggers = workflow[True]  # YAML reads the key `on` as true
    assert "schedule" not in triggers
    assert {"pull_request", "push"} <= set(triggers)


def test_ci_fails_when_there_is_no_report(workflow):
    steps = workflow["jobs"]["perf"]["steps"]
    [upload] = [step for step in steps if "upload-artifact" in step.get("uses", "")]
    assert upload["with"]["if-no-files-found"] == "error"
    assert not any(step.get("continue-on-error") for step in steps)


def test_the_job_summary_gets_the_table(tree, tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    gate(tree("base"), tree("head"), "--max-seconds", "50")
    assert "| zh.fuzzy |" in summary.read_text(encoding="utf-8")
