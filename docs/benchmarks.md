# Benchmark results - 2026-12-10/11

[← README](../README.md)

Models measured on an Ollama server on the LAN, whose GPU holds the larger models
only in part (gemma3:12b: 4.1 of 9.5 GB), through `aetheris -p --json --auto-allow`.
Two benchmarks: this project's own tasks (`bench/run.py`) and the Python part of
Aider's polyglot benchmark (`bench/polyglot.py`). How to run both:
[Setup and models](setup.md#measuring-a-model).

**How far to trust these:** `bench/run.py` is this project's own tasks, graded by
this project, 3-5 runs each - good for telling one harness change from another,
not a ranking anyone else would quote. The polyglot numbers use a public task set
and Aider's protocol, but only the Python part and through this harness, so they
are comparable with each other and not with the Aider leaderboard.

**Every number before the re-run section was taken with a bug in `-p`:** after
every ten tool calls it asked "carry on?", and with input closed the answer was
no, so a run that needed more than ten calls stopped there (fixed in `5aff167`).
9 of the `bench/run.py` failures below are runs that ended at exactly ten
calls. See [Re-run after the fixes](#re-run-after-the-fixes) for what changed.

---

## Summary

| Model | Size | `bench/run.py` (11 tasks) | Polyglot pass_rate_2 | Median s/task |
|:---|:---|:---|:---|:---|
| Ornith-1.5-9B (Qwen3.5-based) | 9.2B | **31/33 (94%)** | 50% on 8 of 34 (stopped) | 43.4 |
| gemma4:e4b | 8.0B | 35/35 first seven, 19/20 hard four† | 2.9% (34 of 34, no turn budget)† | 4.9 |
| gemma3:12b | 12.2B | 23/33 (70%) | - | 42.3 |
| gemma4:e2b | 4.6B | 38/55 (69%)* | - | 5.6 |
| deepseek-r1:14b | 14.8B | 5/33 (15%), text tool protocol | - | 185.8 |

\* Before the `read_file` hint (`40e1d4a`), which moved `find_nested` from 0/5 to
5/5 on gemma4:e4b and from 2/5 to 5/5 on gemma4:e2b.

† From the [re-run after the fixes](#re-run-after-the-fixes) at `ccf758b`;
before them, 12/20 and 14.7%. The polyglot run had no turn budget, which
`bench/polyglot.py` now sets (20 a try); no full run with it is published yet.

---

## `bench/run.py` - per task

Passes out of runs. gemma4 models: 5 runs, seed 1, at `f869b3e` plus the new
tasks. The others: 3 runs, seed 1, at `40e1d4a` (deepseek-r1 at `3472e19`).

| Task | e4b | e2b | gemma3:12b | Ornith-9B | deepseek-r1:14b |
|:---|:---|:---|:---|:---|:---|
| one_call | 5/5 | 5/5 | 3/3 | 3/3 | 0/3 |
| use_result | 5/5 | 5/5 | 3/3 | 3/3 | 0/3 |
| exact_args | 5/5 | 5/5 | 3/3 | 3/3 | 0/3 |
| two_calls | 5/5 | 4/5 | 3/3 | 3/3 | 0/3 |
| no_call | 5/5 | 5/5 | 3/3 | 3/3 | 3/3 |
| create_file | 5/5 | 5/5 | 3/3 | 3/3 | 1/3 |
| fix_function | 5/5 | 4/5 | 0/3 (timeouts) | 3/3 | 0/3 |
| find_nested | 0/5 → **5/5** | 2/5 → **5/5** | 3/3 | 3/3 | 1/3 |
| search_big | 3/5 | 1/5 | 0/3 | 2/3 | 0/3 |
| rename_across | 4/5 | 0/5 | 1/3 | 2/3 | 0/3 |
| fix_from_test | 5/5 | 2/5 | 1/3 | 3/3 | 0/3 |

`find_nested` for the gemma4 models: before → after the `read_file` hint.

### gemma4:e4b against the October baseline

The first seven tasks, 5 runs, seed 1: `11-todos` (`bbda073`, 2026-10-15)
against `f869b3e`. Every task still passes; the cost went up.

| Task | Seconds | Tokens |
|:---|:---|:---|
| one_call | 3.72 → 3.68 | 15,365 → 19,370 |
| two_calls | 6.34 → 9.97 | 23,394 → 29,623 |
| fix_function | 21.49 → 38.13 | 30,819 → 51,298 |
| all (median) | 4.76 → 4.95 | 15,508 → 19,502 |

About 4,000 more prompt tokens on every request, and `fix_function` now runs the
code with `run_python` before answering.

---

## Aider polyglot, Python (34 exercises, 2 tries)

| Model | Exercises | pass_rate_1 | pass_rate_2 | Time | Tokens |
|:---|:---|:---|:---|:---|:---|
| gemma4:e4b | 34 | 0.0% | 14.7% (5) | 2.7 h | 9.98 M |
| Ornith-1.5-9B | 8 (stopped) | 12.5% (1) | 50.0% (4) | 3.4 h | - |
| gemma4:e4b, same 8 | 8 | 0.0% | 12.5% (1) | - | - |

- gemma4:e4b solved affine-cipher, pig-latin, proverb, tree-building and
  zebra-puzzle, all on the second try: the instructions alone never gave it
  the exact output the tests want; the failing tests' output did.
- Ornith was stopped after 8 exercises, at about 25 minutes each. Five of its
  eight hit the 900-second limit on a try, which Aider's own runner does not
  have, so its rate is if anything understated. It solved affine-cipher on the
  first try, and beer-song, bottle-song and dot-dsl on the second.
- About 290,000 tokens per exercise for gemma4:e4b: the model reads and
  edits in a loop for most of a try.

---

## Re-run after the fixes

gemma4:e4b again, same seed, at `ccf758b`: after `7904771` (broken arguments
Ollama refuses go back to the model), `5aff167` (no ten-call stop under `-p`)
and `9a9c87e` (no false linter alarm below the top folder).

| | Before | After |
|:---|:---|:---|
| `bench/run.py`, first seven | 35/35 | 35/35 |
| `bench/run.py`, hard four | 12/20 | **19/20** (one 300 s timeout) |
| `fix_function` median tokens | 51,298 | 37,175 |
| Polyglot pass_rate_1 / pass_rate_2 | 0.0% / 14.7% | **2.9% / 2.9%** |
| Polyglot tokens, all 34 | 9.98 M | **30.8 M** (median 716 k per exercise) |
| Polyglot time | 2.7 h | 5.4 h |

The benchmark tasks got better and polyglot got worse. Polyglot hides the tests,
so the model cannot check its own work, and with no ten-call stop it reads and
rewrites until it decides it is done - up to 2.6 M tokens on one exercise, and
once past the 65 k context. The stop that cut the benchmark tasks short was
also, by accident, what ended those loops. `bench/polyglot.py` now gives each
try `--max-turns 20` (`aa533c1`); `-p` itself keeps no budget, as in Claude
Code.

In one of those exercises the model pasted a single `21:373|` row from a
listing among lines it wrote fresh, and the anchor went into the file - a
SyntaxError. Fixed in `16f1551`, after this run.

---

## Findings

| Finding | Status |
|:---|:---|
| A guessed path that does not exist made gemma4:e4b answer "there is no such file" 5 times in 5 | Fixed in `40e1d4a`: `read_file` names same-name files in the project |
| The first seven tasks no longer separate anything - gemma4:e4b passes them every time | Four harder tasks added in `3d9bef8` |
| `search_in_file` shows the matching line but not the function it is in; e2b and gemma3 answered with the next function's name | Open |
| Malformed JSON in a tool call's arguments, which Ollama cannot repair, ends the run at once (polyglot dot-dsl, gemma4:e4b) | Fixed in `7904771`: the model is told the call could not be read |
| `-p` asked "carry on?" every ten tool calls and, with input closed, always stopped - even with `--auto-allow` | Fixed in `5aff167`; `--max-turns` is the ceiling |
| The lint-on-edit check was handed a project-relative path but ran in the file's folder, so every clean edit below the top folder was reported as a problem | Fixed in `9a9c87e` |
| One listed row pasted among fresh ones wrote its `N:hhh\|` anchor into the file | Fixed in `16f1551` |
| Without a turn budget, gemma4:e4b loops on polyglot exercises it cannot test (median 716 k tokens) | `bench/polyglot.py` now gives each try `--max-turns 20`; `-p` itself keeps no budget |
| deepseek-r1:14b's chat template on this server drops the `tools` list, so with native tools the model never sees them (2.4k-token prompt against ~19k) and invents results. With `NATIVE_TOOLS` off it still rarely calls a tool | Open: the harness could warn when a native prompt is far smaller than its tool schemas |
| Prompt tokens per request up about 25% since October (15.5k → 19.5k) | Open: not yet traced |
| Kimi cloud models on the server need Ollama credits | Not measured |

---

## Result files

The raw results, as `bench/run.py` and `bench/polyglot.py` wrote them, are in
[`results/`](results/) (copied there from the gitignored `bench/results/`):

| File | What |
|:---|:---|
| [`12-e4b-existing.json`](results/12-e4b-existing.json) | gemma4:e4b, the first seven tasks |
| [`12-e4b-hard.json`](results/12-e4b-hard.json) | gemma4:e4b, the four hard tasks, before the hint |
| [`12-e2b-all.json`](results/12-e2b-all.json) | gemma4:e2b, all eleven, before the hint |
| [`13-hint-e4b.json`](results/13-hint-e4b.json), [`13-hint-e2b.json`](results/13-hint-e2b.json) | `find_nested` with the hint |
| [`14-polyglot-e4b.json`](results/14-polyglot-e4b.json) | gemma4:e4b, polyglot Python |
| [`15-gemma3-12b.json`](results/15-gemma3-12b.json), [`15-ornith-9b.json`](results/15-ornith-9b.json) | the larger models, all eleven |
| [`15-deepseek-r1-14b-text.json`](results/15-deepseek-r1-14b-text.json) | deepseek-r1:14b with `NATIVE_TOOLS` off |
| [`16-polyglot-ornith-partial.log`](results/16-polyglot-ornith-partial.log) | Ornith polyglot, the 8 exercises before it was stopped |
| [`17-e4b-after-fixes.json`](results/17-e4b-after-fixes.json) | gemma4:e4b, all eleven, after the fixes |
| [`18-polyglot-e4b-uncapped.json`](results/18-polyglot-e4b-uncapped.json) | gemma4:e4b, polyglot Python, after the fixes |

`python bench/run.py --compare docs/results/<file>.json` holds a new run against
one of them.
