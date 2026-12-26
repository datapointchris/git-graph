# Claude Code - git-graph Development Context

**This file contains ONLY git-graph-specific rules and patterns.**

## What this repo is for

Build synthetic git histories under different branching strategies, so the resulting graph can be
**looked at** instead of argued about. It exists to answer questions like "what does rebasing to
catch up and merging to land actually produce, six features in?" — questions no amount of reading
the git docs settles, because the answer is a shape.

It is a throwaway-repo generator, not a git wrapper. Nothing here is meant to run against a repo
that holds work.

## Everything Destroys a Repo (⚠️ CRITICAL)

Every path ends in `rm -rf .git`. A target directory must carry a `.git-graph-sandbox` marker
before anything runs, and each of these checks for it:

- `prepare_sandbox()` — creates the directory and marker, and refuses `$HOME`, this repo, any
  directory containing this repo, and any non-empty directory with no marker.
- `run_destructive()` — gates the KeyboardInterrupt cleanup, which bypasses `self.commands` and so
  would otherwise bypass every other guard.
- The preamble of the generated `git-commands.sh` — **the one that matters.** That file holds the
  command as a plain line and runs wherever it is invoked from, so run from this checkout it
  would delete this repo's own `.git`.

Never add a destructive path that does not check `in_sandbox()`, and never weaken
`prepare_sandbox` to "only refuse if it's a git repo" — a scratch directory full of unrelated
files is not safe to `rm -rf` inside either.

## Architecture: generate, then execute

`GitHistory` accumulates shell commands into `self.commands` and executes nothing until
`execute_commands()`. That split is the whole design, and it is what gives the CLI its three modes:
`show` prints the commands without running them, `build --interactive` pauses after each git
commit, merge, rebase, cherry-pick or revert line, and every build writes the run to a re-runnable `git-commands.sh`. Anything new — a rebase
verb, a catch-up step — should add commands to that list rather than shelling out directly, or it
silently loses all three modes.

## Determinism is load-bearing, not a nicety

`history.py`'s module docstring says how every commit is made reproducible, and why `compare`
needs it to say two scenarios produced the *same objects* rather than merely the same shape.

Ways to break it silently. `tests/test_history.py` pins reading the wall clock and naming a
branch in a commit message. No test names randomness or set iteration, so check for those by
hand:

- **Reading the wall clock or the caller's identity.** `authored()` and `committed()` pin git's
  `GIT_AUTHOR_*` and `GIT_COMMITTER_*` name, email and date. Any command that creates a commit
  without going through one of them takes the current time and whatever identity the caller
  exports, and its hash stops being reproducible.
- **Naming a branch in a commit message.** A commit made on a branch and fast-forwarded onto the
  trunk *is* the same commit. Put the branch in the message and it stops being one, which is
  exactly the fact `worktree-land` vs `commit-to-main` exists to demonstrate.
- **Randomness.** No faker, `random` or `uuid4` in anything that feeds a command.
- **Iterating a set.** Merge flags are sorted before rendering, for the same reason.

`committed()` pins only the committer, because a replay keeps its author. That is what makes
a rebased commit's new hash attributable to its new parent rather than to the clock.

## Scenarios are a name and a timeline, and options live on the event

The `Event` union in `src/git_graph/events.py` lists every event, and each carries its own
options. An option on the *scenario* applies to every branch in it, so a history where one branch
rebases and another merges could not be written down at all.
Add capability by adding an event, never by adding a field to `Scenario`.

`Open(feature, base=...)` is the whole of stacked pull requests and nested branches — a branch off
a branch is the general case with the default filled in, not a special case.

The timeline is **data, not a callable**, because a scenario has to be listable and readable
without being run.

Two rules the shipped scenarios protect, both easy to break by adding a "reasonable" one:

- **Vary one thing at a time** in any pair meant to be compared, and set `compare_with` so the
  listing points at the partner. A scenario varying two things answers neither question.
- **Every `CatchUp` needs real trunk movement before it.** A catch-up with nothing to absorb is a
  no-op git reports as "already up to date", and a timeline full of those compares two strategies
  on a history where neither acts.

`catch_up()` deliberately writes no annotating commit. Whether a catch-up leaves a commit behind is
the thing being measured, and a marker the tool wrote would appear in both shapes.

## Conflict stops are measured, never predicted

The walker decides *whether* resolution steps are needed — it knows which files both sides wrote.
It does not decide how many: resolving a rebase in the branch's favor conflicts once and then
applies cleanly, while resolving it the other way conflicts on every commit. The rounds emitted
are an upper bound, and `probe_stop()` — written inverted, so it *fails* while git is still
waiting — is the measurement.

`Command` therefore carries two separate flags. `tolerate_failure` means the run carries on;
`conflict_point` means failing here is the number being reported. Collapsing them counts every
harmless failure as a conflict.

`Resolution` keeps git's spelling, `ours` and `theirs`, whose sides swap between a rebase and a
merge. Its docstring says which is which. `conflict-keep-trunk` exists to show the swap.

## Two models of merging live here, on purpose

`MergeFlags` + the `Merge` event model **git's local verbs**. `LandStyle` + the `Land` event model
**GitHub's three buttons plus a fast-forward push**, which are not the same thing — and the graph that
matters is the one in the repo.

## Where things live

`history.py` is the engine and the only place that emits a command, and `events.py` holds the event
algebra and the walker. `render.py` deliberately wraps git's own `--graph` rather than laying out a
DAG — the drawing you are shown is the one you will see in your own terminal.

No flag on a `scenarios` command decides whether it writes, which is why no `--dry-run` sits beside
`show` and `build`. Stdout carries data only, so a build narrates to **stderr**, git's own stdout
included, because `compare --json` has to parse.

`process.py` is the boundary: every subprocess in the package goes through it, including
`fingerprint.py`'s reads of a built repo. There are no sanctioned exceptions in the package. ruff's banned-api in `pyproject.toml` holds it,
and names each exempt file in `per-file-ignores`.
The tests read git through the same door: `fingerprint.git_output` for a built sandbox, and
`process.run` in `tests/conftest.py`. The one exception is running the CLI under test as a child
process (`python -m git_graph`), which `tests/test_cli.py` and `tests/test_command_tree.py` do so
that stdout is seen as a caller sees it.

## Tasks

`task setup` makes a fresh checkout runnable, and `task test` runs the suite. `task lint` runs the
read-only checks, `typecheck` included, and `task format` rewrites files. `task --list` shows them.
