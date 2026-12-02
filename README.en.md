# code-map-eval

한국어: [README.md](README.md)

I built a hook for coding agents. Each time the agent edits a file, the hook tells it which other files it may need to look at. Then I measured it with real agents. The success rate did not go up, and the runs used 2 to 6% more tokens. This repository has the hook, the measuring tool, and the results.

## What the hook does

`hooks/code-map.py` runs right after the agent edits a file. It lists other files the edit may affect, in 600 characters or less. It finds them in three ways. It searches the whole repository for rare names on the changed lines. It looks in the git history for files that changed together with this one before. It looks for files with a similar name and for test files.

A message to the agent looks like this.

```
[code-map] xmlutils.py edited; may also need a look (best guess first):
django/core/serializers/
 xml_serializer.py:15 uses
django/utils/
 feedgenerator.py:304 uses
django/contrib/admin/
 utils.py:94 uses
...
+36 more: python3 ~/.claude/hooks/code-map.py impact
```

## How I measured

The measuring tool is `ab.py`.

1. I picked tasks from real fix commits. I only used commits where changing the largest source file alone does not make the commit's tests pass.
2. The agent gets the commit title and the diff of that one file. It has to finish the rest of the change.
3. When the agent is done, I add the commit's tests and run them. The agent cannot see these tests. A run counts as a success when every test that passes with the original commit passes.
4. Each task runs once with the hook on and once with it off. I did this twice.

There are 42 tasks: 18 from Django, 8 from Werkzeug, 8 from pytest, and 8 from SymPy.

In the Sonnet and Luna runs, the agent's working folder holds only the history before the task commit. The agent and the grading both run inside `sandbox-exec`, so they cannot read the task file or the full repositories in this folder. The agent can run the existing tests with `./runtests`. Every change an agent made is saved in `results/patches/`. Grading applies that file to a fresh working folder.

## Results

These are the numbers of successful runs. One run is one attempt at one task.

| Model | Tasks | Hook off | Hook on | Tokens per run (on vs off) |
|---|---|---:|---:|---:|
| Opus | 18 Django tasks | 15/36 | 15/36 | +1.6% |
| Sonnet | 42 tasks | 39/84 | 37/84 | +5.9% |
| Luna | 42 tasks | 23/84 | 22/84 | +2.6% |

Sonnet and Luna by repository:

| Repository | Sonnet off | Sonnet on | Luna off | Luna on |
|---|---:|---:|---:|---:|
| Django | 15/36 | 14/36 | 6/36 | 4/36 |
| pytest | 7/16 | 8/16 | 6/16 | 6/16 |
| SymPy | 6/16 | 5/16 | 2/16 | 2/16 |
| Werkzeug | 11/16 | 10/16 | 9/16 | 10/16 |

Most tasks came out the same with the hook on and off. With the hook on, Opus succeeded more often on 2 tasks and less often on 3. For Sonnet it was 1 and 3, and for Luna 1 and 2. With only two repetitions, differences this small can happen by chance. I did not run a statistical test.

I ran Opus in Claude Code with `--model opus`. I ran Sonnet and Luna in omp as `cliproxy/claude-sonnet-5-5` and `cliproxy/gpt-6-luna`. The Opus experiment came first, so its setup is different. It used only the Django tasks, and the agent could not run tests. Each model ran in a different setup, so this table can only compare hook on and hook off within the same model.

## Why it did not help

I counted the Sonnet and Luna runs again with `diagnose.py`. A "needed file" here is another source file that the original commit changed.

In 80 to 84% of the failed runs, the agent left at least one needed file untouched. So agents do miss files.

The hook messages named 72% of the needed files for Sonnet and 74% for Luna. But one run listed 35 to 38 files on average, and only 1.5 of them (4%) were needed. The first line of a message was a needed file 13 to 14% of the time.

When a message named a needed file, the agent edited it 64% of the time for Sonnet and 47% for Luna. With the hook off, the agents edited 61% and 48% of the needed files. That is almost the same. Giving the agent a file name and a line number was not enough to make it edit that file.

Each file in a message comes with a one-word reason. This is the split by reason.

| Reason | Share of the messages | Needed files among them |
|---|---:|---:|
| `stale`: still uses a name the edit removed | 4% | 17 to 19% |
| `uses`, `defines`: uses or defines the edited function | 22% | 9 to 10% |
| `key`, `word`: has a string or name from the changed lines | 13 to 18% | 4 to 5% |
| `history`: changed together with this file before | 43 to 47% | 1 to 2% |
| `name`, `test`: similar file name, or a test file | 13 to 14% | 0% |

The 0% in the last row is partly from how I counted. I told the agents not to change tests, so I never counted a test file as needed.

While I was building the hook, I scored it by whether the list in the message included the right files. That score went up every time I changed the tool. I ran the experiment with real agents last, and there the hook made no difference.

## Limits

- All four repositories are Python, and there are 42 tasks. There is one kind of task: finishing a change that spans several files.
- I counted the files changed by the original commit as "needed". Some runs passed without editing all of them, so this is not an exact measure.
- The Opus experiment ran without isolation. The working folder was linked to the full repository, and I kept no run logs. So I cannot check whether the agent could see the answer, or whether the hook message arrived in each run. My own Claude Code settings were also on. I graded these runs later from the saved changes.
- Sonnet and Luna ran through my omp settings and my proxy. I turned off extensions and rule files. The other settings stayed as they were.
- Several runs went at the same time and shared one temp folder. One pair of runs used a temp file with the same name. The logs show they did not use it at the same time.
- I told the agents not to change tests, but 3 Sonnet runs and 1 Luna run did. Without the pairs that include those runs, Sonnet is 37/82 against 35/82 and Luna is 22/83 against 22/83.
- Sonnet called the test Python directly 40 times instead of using `./runtests`. The test run count in `ab.py report` does not include these.
- After I moved grading into a sandbox, one Django task went from 297 passing tests with the original commit to 272. I did not check why.
- I dropped one security fix task when I set up the Sonnet and Luna experiment. In the Opus experiment this task failed all four times. I left it out of the Opus numbers above too.
- During the experiment the hook script was in `~/.claude/hooks/`. In this repository the path on the last line of a message is longer, so about one fewer file may fit in 600 characters.
- The full logs of what the agents sent and received are not here, and I did not keep them. They were large and had my own settings mixed in. I pulled out only the hook messages and put them in `results/hook-messages.jsonl`.

## Run it yourself

You can compute the result tables and the diagnosis again from what is in this repository.

```sh
python3 ab.py report results/runs/*.jsonl
python3 diagnose.py
```

To grade again or to run agents, you need macOS, because the isolation uses `sandbox-exec`. `setup.sh` clones the four projects and builds three Python environments for the tests.

```sh
./setup.sh
python3 ab.py check cases.json
python3 ab.py rescore cases.json results/runs/sonnet-r1.jsonl again.jsonl
python3 ab.py run cases.json mine.jsonl --model omp:PROVIDER/MODEL
```

`check` tells you whether grading on your machine gives the same result as `cases.json`. `rescore` grades the saved changes again, and `run` starts new agent runs.

I used Python 3.14 from Homebrew. Grading is blocked from reading the home folder, so I expect the tests will not run if your Python is installed under your home folder. I did not test that case.

Each task gets its own repository that holds only the history before its commit. Running all 42 uses about 6 GB of disk.

I changed the Claude Code path to use the isolation after the Opus experiment. I have not run it from start to end since then.

## What is in here

- `ab.py`: picks tasks, runs agents, grades, and reports
- `diagnose.py`: compares the files in the hook messages with the files the agent edited
- `hooks/`: the hook script and the omp extension
- `cases.json`: the 42 tasks
- `results/runs/`: one result per run, in one file per model and repetition
- `results/patches/`: the 408 changes the agents made
- `results/hook-messages.jsonl`: the hook messages the agents got in the Sonnet and Luna runs
- `setup.sh`, `requirements/`: the run environment

## License

The code in this repository is under the MIT license. `cases.json` and `results/patches/` hold parts of the code of Django, Werkzeug, pytest, and SymPy. Those parts stay under each project's own license. The license texts are in `third_party_licenses/`.
