"""Aider's polyglot benchmark, Python part, run through this harness.

    git clone --depth 1 https://github.com/Aider-AI/polyglot-benchmark
    python bench/polyglot.py --repo polyglot-benchmark --model gemma4:e4b

`bench/run.py` is this project's own tasks, graded by this project: useful for
telling one harness change from another, worth nothing to anyone else. This
runs a public set instead - the 34 Python exercises of Aider's polyglot
benchmark (from Exercism), with Aider's own protocol, so the number means the
same thing every time it is quoted:

- the model is given the exercise's instructions and the names of the files to
  change, with Aider's wording; never the tests;
- the tests are run; if they fail, their output goes back into the same
  conversation (`aetheris -c`) with Aider's "the tests are correct" message,
  for one more try;
- pass_rate_1 and pass_rate_2 are the share solved on the first try and by the
  second.

Three differences, all for this harness being an agent that can look around
and keep going: only the files to change are copied into the working directory
- Aider copies the whole exercise, which here would put the reference solution
in `.meta/example.py` one `list_dir` away - the tests are put there only while
they run, and each try gets `--max-turns` (20) model requests, since a model that
cannot see the tests cannot tell when it is done. They are run with `unittest` rather than `pytest`, which the
exercises do not need. The result is comparable from model to model and from
commit to commit here; it is not the Aider leaderboard's number, which is over
all six languages and through Aider.

`--check` grades every exercise's reference solution and its stub, without a
model: each reference must pass and each stub must fail, or the grader is wrong.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run import ROOT, RESULTS, _git_head, make_home   # noqa: E402

# Aider's benchmark/prompts.py, word for word
INSTRUCTIONS_ADDENDUM = """
####

Use the above instructions to modify the supplied files: {file_list}
Don't change the names of existing functions or classes, as they may be referenced from other code like unit tests, etc.
Only use standard libraries, don't suggest installing any packages.
"""  # noqa: E501
TEST_FAILURES = """
####

See the testing errors above.
The tests are correct, don't try and change them.
Fix the code in {file_list} to resolve the errors.
"""

TEST_TIMEOUT = 180      # Aider's


def exercises(repo: str) -> list:
    practice = os.path.join(repo, "python", "exercises", "practice")
    if not os.path.isdir(practice):
        raise SystemExit(f"{practice} does not exist - is --repo a polyglot-benchmark clone?")
    return sorted(os.path.join(practice, name) for name in os.listdir(practice)
                  if os.path.isfile(os.path.join(practice, name, ".meta", "config.json")))


def load(exercise: str) -> dict:
    with open(os.path.join(exercise, ".meta", "config.json"), encoding="utf-8") as handle:
        files = json.load(handle).get("files", {})
    instructions = ""
    for part in ("introduction.md", "instructions.md", "instructions.append.md"):
        path = os.path.join(exercise, ".docs", part)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                instructions += handle.read()
    solution = [f for f in files.get("solution", []) if not f.startswith((".meta", ".docs"))]
    return {"name": os.path.basename(exercise), "dir": exercise, "solution": solution,
            "tests": files.get("test", []), "example": files.get("example", []),
            "prompt": instructions + INSTRUCTIONS_ADDENDUM.format(
                file_list=" ".join(os.path.basename(f) for f in solution))}


def run_tests(ex: dict, work: str) -> str:
    """The tests' output if they fail, "" if they pass. Put in, run, taken out again."""
    for name in ex["tests"]:
        shutil.copy(os.path.join(ex["dir"], name), os.path.join(work, name))
    try:
        done = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-s", ".",
                               "-p", "*_test.py"], cwd=work, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=TEST_TIMEOUT)
        output = "" if done.returncode == 0 else (done.stdout + done.stderr).replace(work, ex["name"])
        output = re.sub(r"\bin \d+\.\d+s\b", "", output)      # Aider's cleanup: no timings
    except subprocess.TimeoutExpired:
        output = "Tests timed out!"
    finally:
        for name in ex["tests"]:
            try:
                os.remove(os.path.join(work, name))
            except OSError:
                pass
        shutil.rmtree(os.path.join(work, "__pycache__"), ignore_errors=True)
    return output


def ask(prompt: str, work: str, home: str, carry_on: bool, timeout: int,
        max_turns: int = 0) -> dict:
    # The prompt goes in on stdin: a failing test run's output can pass the
    # 128 KB limit on one command-line argument.
    argv = [sys.executable, "-m", "aetheris"] + (["-c"] if carry_on else []) + [
        "-p", "--json", "--auto-allow"] + (["--max-turns", str(max_turns)] if max_turns else [])
    environment = dict(os.environ, AETHERIS_HOME=home, AETHERIS_ACCEPT_TERMS="1",
                       PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8")
    try:
        done = subprocess.run(argv, cwd=work, env=environment, input=prompt,
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": f"timed out after {timeout}s"}
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    try:
        return json.loads(lines[-1]) if lines else {"error": done.stderr.strip()[-300:]}
    except ValueError:
        return {"error": "stdout was not JSON"}


def run_exercise(ex: dict, args) -> dict:
    work = tempfile.mkdtemp(prefix=f"polyglot-{ex['name']}-")
    home = make_home(args.model, args.seed, args.temperature)
    with open(os.path.join(home, "settings.json"), encoding="utf-8") as handle:
        settings = json.load(handle)
    settings["SAVE_CHAT_HISTORY"] = True          # the second try carries the first one on
    with open(os.path.join(home, "settings.json"), "w", encoding="utf-8") as handle:
        json.dump(settings, handle)
    for name in ex["solution"]:
        os.makedirs(os.path.dirname(os.path.join(work, name)) or work, exist_ok=True)
        shutil.copy(os.path.join(ex["dir"], name), os.path.join(work, name))
    file_list = " ".join(os.path.basename(f) for f in ex["solution"])
    started, prompt = time.time(), ex["prompt"]
    outcomes, tokens, errors = [], 0, []
    for attempt in range(args.tries):
        report = ask(prompt, work, home, attempt > 0, args.timeout, args.max_turns)
        tokens += (report.get("tokens") or {}).get("total", 0)
        if report.get("error"):
            errors.append(report["error"])
        failed = run_tests(ex, work)
        outcomes.append(not failed)
        if not failed:
            break
        prompt = failed + TEST_FAILURES.format(file_list=file_list)
    record = {"exercise": ex["name"], "tests_outcomes": outcomes,
              "seconds": round(time.time() - started, 1), "tokens": tokens,
              "errors": errors, "last_failure": "" if outcomes[-1] else failed[-400:]}
    if args.keep:
        # The home too: its session is the only record of what the model did.
        record["workdir"], record["home"] = work, home
    else:
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
    return record


def pass_rates(records: list, tries: int) -> list:
    """Aider's pass_rate_i: the share solved by try i, a run that stopped early counting on."""
    if not records:
        return [0.0] * tries
    return [round(100 * sum(any(r["tests_outcomes"][:i + 1]) for r in records) / len(records), 1)
            for i in range(tries)]


def check(repo: str) -> int:
    """Every reference solution passes and every stub fails - or the grader is wrong."""
    wrong = []
    for path in exercises(repo):
        ex = load(path)
        for label, source, should_pass in (("reference", ex["example"], True),
                                           ("stub", ex["solution"], False)):
            work = tempfile.mkdtemp(prefix="polyglot-check-")
            for name, target in zip(source, ex["solution"]):
                shutil.copy(os.path.join(ex["dir"], name), os.path.join(work, os.path.basename(target)))
            passed = not run_tests(ex, work)
            shutil.rmtree(work, ignore_errors=True)
            if passed != should_pass:
                wrong.append(f"{ex['name']}: the {label} {'fails' if should_pass else 'passes'}")
    for line in wrong:
        print(line)
    print(f"{len(exercises(repo))} exercises, {len(wrong)} wrong")
    return 1 if wrong else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Aider's polyglot benchmark, Python part.")
    parser.add_argument("--repo", required=True, help="a clone of Aider-AI/polyglot-benchmark")
    parser.add_argument("--model", default="gemma4:e4b")
    parser.add_argument("--tries", type=int, default=2, help="Aider's default: 2")
    parser.add_argument("--exercises", default="", help="comma-separated names; all by default")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--temperature", type=float, default=None)
    parser.add_argument("--timeout", type=int, default=900, help="seconds per try (900)")
    # Not Aider's: an agent that cannot see the tests cannot tell when it is
    # done, and with no budget gemma4:e4b spent up to 2.6 M tokens an exercise.
    parser.add_argument("--max-turns", type=int, default=20,
                        help="model requests per try (20); 0 for no budget")
    parser.add_argument("--label", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--keep", action="store_true",
                        help="keep each exercise's working directory and session")
    parser.add_argument("--check", action="store_true",
                        help="grade the reference solutions and stubs, no model")
    args = parser.parse_args(argv)
    if args.check:
        return check(args.repo)

    chosen = [load(p) for p in exercises(args.repo)
              if not args.exercises or os.path.basename(p) in args.exercises.split(",")]
    records = []
    for index, ex in enumerate(chosen, 1):
        record = run_exercise(ex, args)
        records.append(record)
        marks = "".join("p" if ok else "f" for ok in record["tests_outcomes"])
        print(f"[{index:>2}/{len(chosen)}] {marks:<3} {ex['name']:<26} {record['seconds']:>6.1f}s "
              f"{record['tokens']:>7} tok" + (f"  ({record['errors'][0][:80]})"
                                              if record["errors"] else ""), flush=True)
    rates = pass_rates(records, args.tries)
    result = {"meta": {"benchmark": "aider-polyglot-python", "model": args.model,
                       "tries": args.tries, "max_turns": args.max_turns, "seed": args.seed, "commit": _git_head(),
                       "date": time.strftime("%Y-%m-%d %H:%M:%S"), "label": args.label},
              "summary": {f"pass_rate_{i + 1}": rate for i, rate in enumerate(rates)}
              | {"exercises": len(records),
                 "seconds": round(sum(r["seconds"] for r in records), 1),
                 "tokens": sum(r["tokens"] for r in records)},
              "runs": records}
    out = args.out or os.path.join(RESULTS, f"{time.strftime('%Y%m%d-%H%M%S')}-polyglot-"
                                   f"{args.model.replace(':', '_').replace('/', '_')}.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    print("\n" + "  ".join(f"pass_rate_{i + 1}: {rate}%" for i, rate in enumerate(rates))
          + f"  ({len(records)} exercises)\nsaved {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
