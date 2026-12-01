"""Does a change make correction slower? Two source trees, measured on one machine.

    python src/phonofix/bench/runner.py compare --base ../base --head . --output bench.json
    python src/phonofix/bench/runner.py measure calls

Each path is measured two ways, because neither is enough alone:

- **calls**: how many function calls one run makes, builtins included. Identical code gives an
  identical number, so a small limit is meaningful (default +10%). It cannot see a call that got
  slower inside C, such as a regular expression that backtracks.
- **seconds**: the fastest of several interleaved runs, in CPU time (wall time for a build, which
  waits on espeak-ng). On a busy machine the same code measures anything up to several times
  slower, so the limit is wide (default 2x), it only catches what the count cannot, and a path
  over it is measured for more rounds before it is called slower: noise goes away, a slowdown
  does not.

There are no absolute numbers to pass: "5000 ops/sec" is a statement about the runner. The base
is the code the change starts from.

Exit 0: not slower. 1: slower, with the paths named. 2: could not be measured, which is never a
pass — a tree that imports the wrong phonofix, a path that corrected nothing, a missing engine.

This file is run by path, with PYTHONPATH on the tree to measure, so one copy measures both trees
and the base does not need to have it.
"""

from __future__ import annotations

import argparse
import cProfile
import json
import os
import pstats
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterator

MAX_CALLS = 1.10
MAX_SECONDS = 2.0
ROUNDS = 5
CONFIRM = 4  # up to this many times the rounds, only while a path still looks slower
KINDS = ("calls", "seconds")

# Enough terms that work done once per term shows up next to work done once per text.
_CHARS = "山川日月木火土金水田石竹米羊魚鳥馬車門雨雪雲風星花草林森海河"
_FILLER = {f"{a}{b}{c}詞": [f"{c}{b}{a}語"] for a, b, c in zip(_CHARS, _CHARS[1:], _CHARS[2:])}
ZH = {"台北車站": ["北車", "台北車頭"], "牛奶": ["流奶"], "發揮": ["花揮"], "語音": ["語因"]}
EN = {"Python": ["Pyton"], "SDK": ["S D K"]}  # few: building one costs seconds of espeak-ng
JA = {"アスピリン": ["asupirin"], "胃カメラ": ["ikamera"], "頭痛": ["zutsuu"]}
ZH_TEXT = "我今天從北車出發，買了流奶，然後測試語因辨識，花揮得不錯。" * 3
EN_TEXT = "We use Pyton with the S D K today. Call it from the notebook, then ship it. " * 2
JA_TEXT = "asupirin を飲んで zutsuu が治り、ikamera の予約をした。" * 2


class Unmeasurable(Exception):
    """The number this would give does not describe what it says it describes."""


class _Phonemizer:
    """The smallest thing PhoneticMatcher accepts; the matching itself is what is measured."""

    language, name = "zh", "bench"

    def phonemize(self, text):
        return []

    def confusion(self, p):
        return set()

    def cost(self, a, b):
        return 0.0 if a == b else 1.0


def _matcher(terms):
    from phonofix.core.matcher import PhoneticMatcher

    return PhoneticMatcher(_Phonemizer(), terms, enable_tier5_fallback=False)


def _engine(name: str):
    import phonofix

    engine = getattr(phonofix, name)()
    return engine.create_corrector


def cases() -> dict[str, tuple[Callable, dict, str]]:
    """name -> (make a builder, terms, text). The builder takes the terms and returns a corrector."""
    return {
        "zh": (lambda: _engine("ChineseEngine"), {**ZH, **_FILLER}, ZH_TEXT),
        "en": (lambda: _engine("EnglishEngine"), EN, EN_TEXT),
        "ja": (lambda: _engine("JapaneseEngine"), JA, JA_TEXT),
        "matcher": (lambda: _matcher, {**ZH, **_FILLER}, ZH_TEXT),
    }


def _paths(name: str, corrector, text: str) -> Iterator[tuple[str, Callable[[], str]]]:
    if name == "matcher":
        yield "correct", lambda: corrector.correct(text)
    else:
        yield "exact", lambda: corrector.correct(text, mode="exact", silent=True)
        yield "fuzzy", lambda: corrector.correct(text, silent=True)


def _calls(fn: Callable) -> int:
    profile = cProfile.Profile()
    profile.enable()
    try:
        fn()
    finally:
        profile.disable()
    return pstats.Stats(profile).total_calls  # type: ignore[attr-defined]


def _seconds(fn: Callable, repeats: int = 7, span: float = 0.05) -> float:
    start = time.perf_counter()
    fn()
    loops = max(1, int(span / max(time.perf_counter() - start, 1e-7)))
    best = float("inf")
    for _ in range(repeats):
        start = time.process_time()
        for _ in range(loops):
            fn()
        best = min(best, (time.process_time() - start) / loops)
    return best


def measure(kind: str, only: list[str] | None = None) -> dict[str, float]:
    """Every path's number in this process, for the phonofix this process imports."""
    out: dict[str, float] = {}
    for name, (make, terms, text) in cases().items():
        if only and name not in only:
            continue
        build, built = make(), []
        if kind == "calls":
            out[f"{name}.build"] = _calls(lambda: built.append(build(terms)))
        else:
            start = time.perf_counter()
            built.append(build(terms))
            out[f"{name}.build"] = time.perf_counter() - start
        for path, run in _paths(name, built[0], text):
            expected = [c for c, aliases in terms.items() if any(a in text for a in aliases)]
            missing = [c for c in expected if c not in run()]
            if missing:  # a degraded engine returns the text as it was, very quickly
                raise Unmeasurable(f"{name}.{path} 沒有把 {'、'.join(missing)} 改出來")
            for _ in range(2):  # caches are part of normal use: measure with them warm
                run()
            out[f"{name}.{path}"] = _calls(run) if kind == "calls" else _seconds(run)
    return out


def run_tree(tree: Path, kind: str, only: list[str] | None = None) -> dict[str, float]:
    """`measure` in a fresh process importing phonofix from `tree`, and from nowhere else."""
    source = (Path(tree) / "src").resolve()
    command = [sys.executable, str(Path(__file__).resolve()), "measure", kind]
    if only:
        command += ["--only", ",".join(only)]
    env = {**os.environ, "PYTHONPATH": str(source), "PYTHONHASHSEED": "0"}
    done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env)
    if done.returncode:
        tail = "\n".join(done.stderr.strip().splitlines()[-4:])
        raise Unmeasurable(f"{tree} 量不出來（rc={done.returncode}）\n{tail}")
    data = json.loads(done.stdout.splitlines()[-1])
    if not Path(data["phonofix"]).resolve().is_relative_to(source):
        raise Unmeasurable(f"要量 {source}，實際載入的是 {data['phonofix']}")
    return data["numbers"]


def compare(
    base: Path,
    head: Path,
    rounds: int = ROUNDS,
    only: list[str] | None = None,
    max_seconds: float = MAX_SECONDS,
) -> dict[str, dict[str, dict[str, float]]]:
    """kind -> path -> {"base", "head"}. The trees take turns, so a busy spell hits both."""
    trees = {"base": base, "head": head}
    numbers: dict[str, dict[str, dict[str, float]]] = {
        "calls": {side: run_tree(tree, "calls", only) for side, tree in trees.items()},
        "seconds": {"base": {}, "head": {}},
    }
    seconds = numbers["seconds"]
    for i in range(rounds * CONFIRM):
        if i >= rounds and not _over(seconds, max_seconds):
            break
        for side in ("base", "head") if i % 2 == 0 else ("head", "base"):
            best = seconds[side]
            for path, value in run_tree(trees[side], "seconds", only).items():
                best[path] = min(value, best.get(path, value))
    out: dict[str, dict[str, dict[str, float]]] = {}
    for kind, sides in numbers.items():
        out[kind] = {
            path: {side: sides[side][path] for side in ("base", "head") if path in sides[side]}
            for path in {**sides["base"], **sides["head"]}
        }
    return out


def _over(sides: dict[str, dict[str, float]], limit: float) -> bool:
    base, head = sides["base"], sides["head"]
    return any(base.get(path, 0) > 0 and head[path] / base[path] > limit for path in head)


def verdict(
    result: dict, max_calls: float = MAX_CALLS, max_seconds: float = MAX_SECONDS
) -> tuple[list[str], list[str]]:
    """(slower, unmeasurable), each a line per path."""
    slower, broken = [], []
    limits = {"calls": max_calls, "seconds": max_seconds}
    for kind in KINDS:
        if not result.get(kind):
            broken.append(f"{kind}：一條都沒量到")
        for path, sides in result.get(kind, {}).items():
            if "head" not in sides:
                broken.append(f"{path}：base 有、head 沒有（{kind}）")
            elif "base" not in sides:
                continue  # new in this change: nothing to compare it with
            elif min(sides["base"], sides["head"]) <= 0:
                broken.append(f"{path}：{kind} 量到 {sides['base']} 與 {sides['head']}")
            elif sides["head"] / sides["base"] > limits[kind]:
                ratio = sides["head"] / sides["base"]
                slower.append(f"{path}：{kind} 變成 {ratio:.2f} 倍（上限 {limits[kind]:.2f}）")
    return slower, broken


def table(result: dict) -> str:
    """The comparison as Markdown, for the terminal and the job summary."""
    rows = ["| path | calls | Δ calls | ms | × time |", "|---|---:|---:|---:|---:|"]
    for path in result["calls"]:
        calls, seconds = result["calls"][path], result["seconds"].get(path, {})

        def both(sides: dict, text: str, scale: float = 1.0) -> str:
            shown = [f"{sides[s] * scale:{text}}" if s in sides else "—" for s in ("base", "head")]
            return " → ".join(shown)

        def ratio(sides: dict) -> float | None:
            return sides["head"] / sides["base"] if len(sides) == 2 and sides["base"] else None

        delta, times = ratio(calls), ratio(seconds)
        rows.append(
            f"| {path} | {both(calls, ',.0f')} | {'—' if delta is None else f'{delta - 1:+.1%}'} "
            f"| {both(seconds, '.3f', 1000)} | {'—' if times is None else f'{times:.2f}'} |"
        )
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Does a change make correction slower?")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("measure", help="this process's phonofix, as JSON")
    one.add_argument("kind", choices=KINDS)
    two = sub.add_parser("compare", help="head against base; exit 1 when slower")
    two.add_argument("--base", type=Path, required=True)
    two.add_argument("--head", type=Path, default=Path("."))
    two.add_argument("--output", type=Path)
    two.add_argument("--rounds", type=int, default=ROUNDS)
    two.add_argument("--max-calls", type=float, default=MAX_CALLS)
    two.add_argument("--max-seconds", type=float, default=MAX_SECONDS)
    for command in (one, two):
        command.add_argument("--only", type=lambda v: v.split(","), help=f"of {','.join(cases())}")
    args = parser.parse_args(argv)
    if unknown := set(args.only or ()) - set(cases()):
        parser.error(f"unknown: {', '.join(sorted(unknown))}")
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to a legacy code page
        stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

    try:
        if args.command == "measure":
            import phonofix

            numbers = measure(args.kind, args.only)
            print(json.dumps({"phonofix": phonofix.__file__, "numbers": numbers}))
            return 0
        if args.rounds < 1:
            parser.error("--rounds must be at least 1")
        result = compare(args.base, args.head, args.rounds, args.only, args.max_seconds)
    except Unmeasurable as exc:
        print(f"UNMEASURABLE: {exc}", file=sys.stderr)
        return 2
    slower, broken = verdict(result, args.max_calls, args.max_seconds)
    report = table(result)
    print(report)
    if args.output:
        args.output.write_text(json.dumps({**result, "slower": slower, "unmeasurable": broken}, indent=1))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("\n".join([report, "", *slower, *broken, ""]))
    for line in broken:
        print(f"UNMEASURABLE: {line}", file=sys.stderr)
    for line in slower:
        print(f"SLOWER: {line}", file=sys.stderr)
    return 2 if broken else 1 if slower else 0


if __name__ == "__main__":
    sys.exit(main())
