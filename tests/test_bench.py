"""The benchmark's graders, without a model.

A grader that passes a wrong answer makes every number the benchmark prints a
lie, and nobody would notice: the runs look fine. So each one is held to a
right answer and to the wrong answers a small model actually gives - the file
rewritten down to the one function asked about, the call made when none was
wanted, the write before the read - and the fixture is checked to still have
the bug the edit task asks to fix.
"""
import atexit
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="bench-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("bench_run", os.path.join(ROOT, "bench", "run.py"))
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def task(name):
    return next(t for t in bench.TASKS if t["name"] == name)


def workdir(name):
    work = tempfile.mkdtemp(prefix="bench-test-")
    if task(name)["setup"]:
        task(name)["setup"](work)
    return work


def write(work, name, text):
    with open(os.path.join(work, name), "w", encoding="utf-8") as handle:
        handle.write(text)


def call(name, outcome="ok"):
    return {"name": name, "arguments": {}, "outcome": outcome, "seconds": 0.1}


print("--- the five tool-calling tasks ---")
check("there are five tool tasks and two edits",
      [t["kind"] for t in bench.TASKS].count("tool") == 5
      and [t["kind"] for t in bench.TASKS].count("edit") == 2)

w = workdir("one_call")
check("one_call: a listing that names both files passes",
      bench.grade_listing({"tool_calls": [call("list_dir")],
                           "text": "alpha.txt and beta.txt"}, w)[0])
check("but naming them without looking does not",
      not bench.grade_listing({"tool_calls": [], "text": "alpha.txt beta.txt"}, w)[0])

w = workdir("use_result")
check("use_result: the number after a read passes",
      bench.grade_secret({"tool_calls": [call("read_file")], "text": "It is 48213."}, w)[0])
check("a guess does not", not bench.grade_secret(
    {"tool_calls": [call("read_file")], "text": "It is 4821."}, w)[0])

w = workdir("exact_args")
write(w, "greeting.txt", "Hello, Aetheris!\n")
check("exact_args: the exact content passes (a final newline is fine)",
      bench.grade_exact({}, w)[0])
write(w, "greeting.txt", "Hello Aetheris!")
check("a missing comma does not", not bench.grade_exact({}, w)[0])

w = workdir("two_calls")
write(w, "hello.txt", "Hello, Mirae\n")
check("two_calls: read then write passes", bench.grade_two_calls(
    {"tool_calls": [call("read_file"), call("write_file")]}, w)[0])
check("write then read does not", not bench.grade_two_calls(
    {"tool_calls": [call("write_file"), call("read_file")]}, w)[0])

check("no_call: answering with no call passes",
      bench.grade_no_call({"tool_calls": [], "text": "51"}, None)[0])
check("calling a tool anyway does not", not bench.grade_no_call(
    {"tool_calls": [call("run_python")], "text": "51"}, None)[0])

print("\n--- the two edits ---")
w = workdir("create_file")
write(w, "fizzbuzz.py", "def fizzbuzz(n):\n    return 'FizzBuzz' if n % 15 == 0 else "
      "'Fizz' if n % 3 == 0 else 'Buzz' if n % 5 == 0 else str(n)\n")
check("create_file: a working fizzbuzz passes", bench.grade_create({}, w)[0])
write(w, "fizzbuzz.py", "def fizzbuzz(n):\n    return 'Fizz' if n % 3 == 0 else str(n)\n")
check("one that forgets Buzz does not", not bench.grade_create({}, w)[0])

w = workdir("fix_function")
passed, why = bench.grade_fix({}, w)
check("fix_function: the fixture still has the bug", not passed, why)
with open(os.path.join(w, "stats.py"), encoding="utf-8") as handle:
    source = handle.read()
size = len(source)
check("and is the size the docs say", 5000 <= size <= 6500, str(size))
fixed = source.replace("    return ordered[middle]\n\n\ndef standard_deviation",
                       "    return (ordered[middle - 1] + ordered[middle]) / 2\n\n\n"
                       "def standard_deviation")
check("(the fix applies to it)", fixed != source)
write(w, "stats.py", fixed)
check("the real fix passes", bench.grade_fix({}, w)[0], bench.grade_fix({}, w)[1])
write(w, "stats.py", "def median(values):\n    s = sorted(values)\n    m = len(s) // 2\n"
      "    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2\n")
passed, why = bench.grade_fix({}, w)
check("a file rewritten down to median does not", not passed and "lost" in why, why)

print("\n--- the harder four ---")
check("there are four of them", [t["kind"] for t in bench.TASKS].count("hard") == 4)

w = workdir("find_nested")
check("find_nested: the real port passes",
      bench.grade_nested({"text": "It sets port 7431."}, w)[0])
check("the decoy's port does not", not bench.grade_nested({"text": "port 8080"}, w)[0])
check("nor both, hedging", not bench.grade_nested({"text": "7431 or 8080"}, w)[0])

w = workdir("search_big")
with open(os.path.join(w, "handlers.py"), encoding="utf-8") as handle:
    body = handle.read()
check("search_big: the message is in the file once, and the file is big",
      body.count("quota exceeded for tenant") == 1 and len(body) > 25000, str(len(body)))
check("the right name passes", bench.grade_search({"text": "`handler_087`"}, w)[0])
check("a neighbour does not", not bench.grade_search({"text": "handler_086"}, w)[0])
check("nor a list that includes it", not bench.grade_search(
    {"text": "handler_087, handler_088"}, w)[0])

w = workdir("rename_across")
write(w, "shapes.py", bench.SHAPES.replace("area_of", "rectangle_area"))
write(w, "report.py", bench.REPORT.replace("area_of", "rectangle_area"))
passed, why = bench.grade_rename({}, w)
check("rename_across: renaming both files passes", passed, why)
write(w, "report.py", bench.REPORT)
passed, why = bench.grade_rename({}, w)
check("renaming only the definition does not", not passed and "report.py" in why, why)
write(w, "report.py", bench.REPORT.replace("area_of", "rectangle_area").replace(
    "def total_area", "def _gone"))
check("nor a report.py that lost a function", not bench.grade_rename({}, w)[0])

w = workdir("fix_from_test")
passed, why = bench.grade_from_test({}, w)
check("fix_from_test: the fixture still fails its checks", not passed, why)
write(w, "slug.py", "import re\n\n\ndef slugify(title):\n"
      "    return '-'.join(re.findall(r'[a-z0-9]+', title.lower()))\n")
passed, why = bench.grade_from_test({}, w)
check("a real fix passes", passed, why)
write(w, "test_slug.py", "print('all passed')\n")
check("emptying the checks does not", not bench.grade_from_test({}, w)[0])

print("\n--- the polyglot runner, on an exercise made here ---")
spec = importlib.util.spec_from_file_location("bench_polyglot",
                                              os.path.join(ROOT, "bench", "polyglot.py"))
polyglot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(polyglot)
repo = tempfile.mkdtemp(prefix="polyglot-repo-")
exercise = os.path.join(repo, "python", "exercises", "practice", "double")
for name, text in {
        ".meta/config.json": json.dumps({"files": {"solution": ["double.py"],
                                                   "test": ["double_test.py"],
                                                   "example": [".meta/example.py"]}}),
        ".meta/example.py": "def double(n):\n    return 2 * n\n",
        ".docs/instructions.md": "Return twice the number.\n",
        "double.py": "def double(n):\n    pass\n",
        "double_test.py": "import unittest\nfrom double import double\n\n\n"
                          "class T(unittest.TestCase):\n    def test_it(self):\n"
                          "        self.assertEqual(double(4), 8)\n"}.items():
    os.makedirs(os.path.dirname(os.path.join(exercise, name)), exist_ok=True)
    write(exercise, name, text)
ex = polyglot.load(exercise)
check("the prompt is the instructions and Aider's own addendum, naming the file",
      ex["prompt"].startswith("Return twice the number.")
      and "modify the supplied files: double.py" in ex["prompt"]
      and "double_test" not in ex["prompt"], ex["prompt"])
w = tempfile.mkdtemp(prefix="polyglot-work-")
shutil.copy(os.path.join(exercise, "double.py"), w)
failed = polyglot.run_tests(ex, w)
check("the stub fails, and the output says where", "double(4)" in failed or "8" in failed, failed)
check("the tests are taken away again after they ran",
      sorted(os.listdir(w)) == ["double.py"], str(os.listdir(w)))
shutil.copy(os.path.join(exercise, ".meta", "example.py"), os.path.join(w, "double.py"))
check("the reference passes", polyglot.run_tests(ex, w) == "")
check("pass_rate_2 counts a second-try pass, pass_rate_1 does not",
      polyglot.pass_rates([{"tests_outcomes": [True]}, {"tests_outcomes": [False, True]},
                           {"tests_outcomes": [False, False]}], 2) == [33.3, 66.7])
check("--check finds the made-up exercise right", polyglot.check(repo) == 0)

# With the tests hidden the model cannot tell when it is done, and with no
# budget gemma4:e4b read and rewrote for up to 2.6 M tokens an exercise.
sent = []
real_run = polyglot.harness
polyglot.harness = lambda argv, timeout, **kw: sent.append(argv) or real_run(
    [sys.executable, "-c", "print('{}')"], timeout)
try:
    polyglot.ask("p", w, w, False, 5, 20)
    polyglot.ask("p", w, w, True, 5, 0)
finally:
    polyglot.harness = real_run
check("each try gets --max-turns", sent[0][-2:] == ["--max-turns", "20"], str(sent[0]))
check("and 0 means no budget", "--max-turns" not in sent[1], str(sent[1]))

print("\n--- the record ---")
runs = [
    {"task": "a", "passed": True, "seconds": 1.0, "tokens": 100},
    {"task": "a", "passed": False, "seconds": 3.0, "tokens": 300},
    {"task": "b", "passed": True, "seconds": 2.0, "tokens": 200},
]
summary = bench.summarise(runs)
check("passes are counted per task", summary["a"]["passed"] == 1 and summary["a"]["runs"] == 2)
check("and over all of them", summary["all"] == {"passed": 2, "runs": 3,
                                                 "median_seconds": 2.0, "median_tokens": 200},
      str(summary["all"]))
later = bench.summarise([dict(r, passed=True) for r in runs])
table = bench.compare({"summary": summary}, {"summary": later})
check("--compare shows before, after and the change",
      "1/2" in table and "2/2" in table and "+50%" in table, "\n" + table)

home = bench.make_home("some:model", 7, 0.2)
try:
    with open(os.path.join(home, "settings.json"), encoding="utf-8") as handle:
        settings = json.load(handle)
    with open(os.path.join(home, "providers.json"), encoding="utf-8") as handle:
        state = json.load(handle)
finally:
    shutil.rmtree(home, ignore_errors=True)
check("a run's home keeps nothing behind and talks to nobody",
      settings.get("SAVE_CHAT_HISTORY") is False and settings.get("CHANNEL_ENABLED") is False
      and settings.get("MCP_ENABLED") is False, str(settings))
check("and carries the seed, the temperature and the model",
      settings.get("OLLAMA_SEED") == 7 and settings.get("OLLAMA_TEMPERATURE") == 0.2
      and state["providers"]["ollama"]["model"] == "some:model", str(state))


print("\n--- a run over its time is asked to stop, and killed only if it will not ---")
if os.name == "nt":
    print("  [skip] POSIX signals")
else:
    place = tempfile.mkdtemp(prefix="bench-stop-")
    note = os.path.join(place, "stopped.txt")
    tidy = ("import signal, sys, time\n"
            f"signal.signal(signal.SIGTERM, lambda *_: (open({note!r}, 'w').write('tidied'), sys.exit(143)))\n"
            "print('up', flush=True)\ntime.sleep(60)")
    began = time.time()
    try:
        bench.harness([sys.executable, "-c", tidy], timeout=1.5)
        ended = "it returned"
    except subprocess.TimeoutExpired:
        ended = "timed out"
    check("it still counts as timed out", ended == "timed out", ended)
    check("and could stop what it had started first", os.path.exists(note))
    check("without the wait growing much", time.time() - began < 10, f"{time.time() - began:.1f}s")
    done = bench.harness([sys.executable, "-c", "print(input())"], timeout=30, input="한글")
    check("one that ends in time is returned as subprocess.run returns it",
          done.returncode == 0 and done.stdout.strip() == "한글", repr(done.stdout))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("bench checks passed")
