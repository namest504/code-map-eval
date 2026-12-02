#!/usr/bin/env python3
"""What the hook's messages named, and what the agents did with it.

  diagnose.py      reads results/runs/*.jsonl and results/hook-messages.jsonl

A "needed" file is another source file that the original fix changed. That is a stand-in for
what a task needs: some runs passed without touching all of them. Test files are never counted
as needed, because the agents were told not to change tests.
"""
import collections
import glob
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
POSITIONS = ("1", "2-3", "4-6", "7+")


def post_edit_lists(text):
    """One [(path, label), ...] per post-edit message in `text`, in the order each message shows its
    files. One edit call that touched several files can deliver several messages as one text."""
    lists, current, folder = [], None, ""
    for line in text.splitlines():
        if line.startswith("[code-map]"):
            current, folder = ([] if "may also need a look" in line else None), ""
            if current is not None:
                lists.append(current)
        elif line.startswith("+"):  # "+N more: ..." ends a message
            current = None
        elif current is None or not line.strip():
            continue
        elif line.endswith("/") and " " not in line:
            folder = line
        else:
            words = line.split()
            current.append(((folder if line.startswith(" ") else "") + words[0].split(":")[0], words[-1]))
    return lists


def share(part, whole):
    return f"{part}/{whole} ({part / whole:.0%})" if whole else "0/0"


def main():
    messages = {}
    with open(os.path.join(HERE, "results", "hook-messages.jsonl")) as f:
        for line in f:
            run = json.loads(line)
            messages[run["run"], run["commit"]] = [files for text in run["messages"]
                                                   for files in post_edit_lists(text)]
    by_model = collections.defaultdict(list)
    for path in sorted(glob.glob(os.path.join(HERE, "results", "runs", "*.jsonl"))):
        with open(path) as f:
            for line in f:
                row = json.loads(line)
                row["run"] = os.path.basename(path)[:-len(".jsonl")]
                by_model[row["model"]].append(row)

    for model, rows in by_model.items():
        if not any((r["run"], r["commit"]) in messages for r in rows):
            continue  # no messages were recorded for this model
        print(model)
        for arm in ("off", "on"):
            got = [r for r in rows if r["arm"] == arm]
            failed = [r for r in got if not r["resolved"]]
            untouched = sum(1 for r in failed if set(r["others"]) - set(r["others_hit"]))
            print(f"  hook {arm:<3} failed {share(len(failed), len(got))};"
                  f" of those, a needed file was left untouched in {share(untouched, len(failed))};"
                  f" needed files edited {share(sum(len(r['others_hit']) for r in got), sum(len(r['others']) for r in got))}")

        named = [0, 0]      # needed files a message named: how many, how many of them the agent edited
        unnamed = [0, 0]
        listed_total = 0
        by_position = {p: [0, 0, 0] for p in POSITIONS}   # listed, needed, needed and edited
        by_label = collections.defaultdict(lambda: [0, 0, 0])
        on = [r for r in rows if r["arm"] == "on"]
        for r in on:
            needed, edited = set(r["others"]), set(r["others_hit"])
            first = {}  # path -> (position in its message, label), from the first message naming it
            for files in messages.get((r["run"], r["commit"]), []):
                for position, (path, label) in enumerate(files, 1):
                    first.setdefault(path, (position, label))
            listed_total += len(first)
            for path in needed:
                tally = named if path in first else unnamed
                tally[0] += 1
                tally[1] += path in edited
            for path, (position, label) in first.items():
                bucket = "1" if position == 1 else "2-3" if position <= 3 else "4-6" if position <= 6 else "7+"
                for tally in (by_position[bucket], by_label[label]):
                    tally[0] += 1
                    tally[1] += path in needed
                    tally[2] += path in needed and path in edited
        print(f"  hook on: of {named[0] + unnamed[0]} needed files, a message named {share(named[0], named[0] + unnamed[0])}")
        print(f"    named:     the agent edited {share(named[1], named[0])}")
        print(f"    not named: the agent edited {share(unnamed[1], unnamed[0])}")
        print(f"  files listed per run: {listed_total / len(on):.1f}, needed among them {named[0] / len(on):.2f}"
              f" ({named[0] / listed_total:.1%} of what was listed)")
        for title, table, keys in (("position in the message", by_position, POSITIONS),
                                   ("label", by_label, sorted(by_label, key=lambda k: -by_label[k][0]))):
            print(f"  by {title}:")
            for key in keys:
                listed, needed, edited = table[key]
                print(f"    {key:<8} listed {listed:>5} ({listed / listed_total:>4.0%} of the list),"
                      f" needed {share(needed, listed)}, of those edited {share(edited, needed)}")


if __name__ == "__main__":
    main()
