"""The command line: read what a scenario would do, build it, then look at what it left behind."""

import contextlib
import importlib.metadata
import json
import sys
from pathlib import Path
from typing import Annotated

import typer
from pyselfupdate import Config
from pyselfupdate import notify
from pyselfupdate.typercmd import run_update
from rich.console import Console
from rich.text import Text

from git_graph import DISTRIBUTION
from git_graph import __version__
from git_graph import render
from git_graph.fingerprint import VERDICTS
from git_graph.fingerprint import Fingerprint
from git_graph.fingerprint import comparison
from git_graph.fingerprint import graph
from git_graph.fingerprint import measure
from git_graph.history import CommandFailed
from git_graph.history import GitHistory
from git_graph.history import SandboxRefused
from git_graph.history import TargetUnusable
from git_graph.history import is_sandbox
from git_graph.history import messages
from git_graph.history import refuse_unsafe_target
from git_graph.scenarios import SCENARIOS
from git_graph.scenarios import Scenario
from git_graph.scenarios import find

ROOT_HELP = (
    'Build synthetic git histories from named scenarios, so the graph each one produces can be '
    'looked at instead of argued about. A scenario is a sequence of git operations — open a branch, '
    'commit, catch up, land, cherry-pick, force-push — run against a throwaway repo.'
    '\n\n'
    'Start with `scenarios list`, which groups every scenario by what it teaches. Read one with '
    '`scenarios show`, then `scenarios build` it to see the graph it leaves behind. When the '
    'question is between two strategies, skip the single build and run `scenarios compare` on the '
    'pair the listing names. It reports where they part company, going deeper only as long as it '
    'has to: how much is there, then the shape of the graph, then the content, then the commit '
    'hashes. Two histories that agree all the way down are the same repository.'
    '\n\n'
    '`show` and `build` read the same timeline. `show` runs nothing, and `--commands` adds every '
    'command a build would run. `build` destroys and rebuilds its `--target` directory, and only '
    'one carrying a `.git-graph-sandbox` marker.'
    '\n\n'
    'Examples:\n\n'
    '```text\n'
    'git-graph scenarios list                                  pick a scenario\n'
    'git-graph scenarios show worktree-land --commands         what a build runs\n'
    'git-graph scenarios build worktree-land                   draw its graph\n'
    'git-graph scenarios compare worktree-land commit-to-main  where two differ\n'
    '```'
    '\n\n'
    'Run any partial command with no arguments or `--help` to see what comes next.'
)

DEFAULT_TARGET = Path('target')

# One config for `update` and the notice, so the notice never names a release `update` would not install.
UPDATE_CONFIG = Config(tool='git-graph', owner='datapointchris')

# Markdown joins the lines of a paragraph, so prose reflows to the terminal's width and each
# examples block sits in a fence to keep its lines. A fence wraps a long line to its left edge, so
# a purpose that does not fit beside its command in 80 columns goes on a line above it.
app = typer.Typer(name='git-graph', no_args_is_help=True, help=ROOT_HELP, rich_markup_mode='markdown')
scenarios_app = typer.Typer(
    name='scenarios',
    no_args_is_help=True,
    rich_markup_mode='markdown',
    help=(
        'Named scenarios, the histories they build, and what separates two of them.'
        '\n\n'
        'Examples:\n\n'
        '```text\n'
        'git-graph scenarios list                                  pick a scenario\n'
        'git-graph scenarios build worktree-land                   draw its graph\n'
        'git-graph scenarios compare worktree-land commit-to-main  where two differ\n'
        '```'
    ),
)
app.add_typer(scenarios_app, name='scenarios')

console = Console(highlight=False)


# Declared on each command that can prompt, and on no command that never asks anything.
NoInput = Annotated[bool, typer.Option('--no-input', help='Never prompt; fail naming the flag that would have answered.')]


def prompting_allowed(no_input: bool) -> bool:
    return not no_input and sys.stdin.isatty()


def print_json(data: object) -> None:
    """Emit JSON to stdout, bypassing Rich markup — the machine-facing half of every read."""
    print(json.dumps(data))


def installed_commit() -> str:
    """The commit this build came from, when uv installed it from a git ref."""
    with contextlib.suppress(importlib.metadata.PackageNotFoundError, OSError, json.JSONDecodeError):
        direct_url = importlib.metadata.distribution(DISTRIBUTION).read_text('direct_url.json')
        if direct_url:
            return json.loads(direct_url).get('vcs_info', {}).get('commit_id') or ''
    return ''


def show_version(asked: bool) -> None:
    if not asked:
        return
    commit = installed_commit()
    console.print(f'git-graph {__version__}{f" @ {commit[:8]}" if commit else ""}')
    raise typer.Exit()


def resolve(name: str) -> Scenario:
    """Look up a scenario, turning an unknown name into a usage error that lists the known ones."""
    try:
        return find(name)
    except ValueError as error:
        raise typer.BadParameter(str(error)) from error


def scenario_record(scenario: Scenario) -> dict:
    return {
        'name': scenario.name,
        'group': scenario.group,
        'teaches': scenario.teaches,
        'compare_with': scenario.compare_with,
        'timeline': [event.label for event in scenario.timeline],
    }


def unusable_target(error: TargetUnusable) -> typer.BadParameter:
    """The usage error for a target the filesystem refuses, whether checking it or creating it failed."""
    return typer.BadParameter(f'{error}; pass --target an empty or new directory that you can write to')


def confirm_destroying(target: Path, force: bool, no_input: bool) -> None:
    """Refuse a target that is not a sandbox, and gate a rebuild of one that already holds a build.

    A target with no marker holds no build. Absent or empty, it has nothing to lose and needs no
    confirmation. Holding anything else, it is refused before any question, because no answer
    would make it safe to delete inside.
    """
    try:
        refuse_unsafe_target(target)
    except SandboxRefused as error:
        raise typer.BadParameter(f'{error}; pass --target an empty or new directory') from error
    except TargetUnusable as error:
        raise unusable_target(error) from error
    if force or not is_sandbox(target):
        return
    if not prompting_allowed(no_input):
        raise typer.BadParameter(f'{target} already holds a build; pass --force to rebuild it')
    if not typer.confirm(f'Destroy and rebuild {target}?', err=True):
        messages.print('Nothing built.')
        raise typer.Exit(1)


def build_into(scenario: Scenario, target: Path, interactive: bool = False) -> tuple[Path, Fingerprint, GitHistory]:
    """Generate the scenario, run it in the sandbox, and measure what it left behind.

    A refusal here is the cleanup after an interrupt finding no sandbox marker, so it ends the
    run rather than asking for a different flag. A command that fails where the run does not
    tolerate failure ends it too, leaving the sandbox as far as it got. A graph drawn from that
    sandbox would not be the history the scenario describes. A target that cannot be created is a
    usage error, because nothing has run and another `--target` would work. An interrupt ends the
    run with 130 once the half-built repository is removed, so `compare` never starts its second
    build.
    """
    try:
        with GitHistory(target_dir=target, interactive=interactive) as history:
            scenario.generate(history)
            history.write_commands_to_file()
            history.execute_commands()
            sandbox = history.target_dir
    except TargetUnusable as error:
        raise unusable_target(error) from error
    except (SandboxRefused, CommandFailed) as error:
        messages.print(f'git-graph: {error}')
        raise typer.Exit(1) from error
    except KeyboardInterrupt as error:
        # The leading newline ends the line the interrupt left open, such as the stepping prompt.
        messages.print(f'\ngit-graph: canceled; removed the partial repository in {target}')
        raise typer.Exit(130) from error
    return sandbox, measure(sandbox), history


@app.callback()
def root(
    ctx: typer.Context,
    version: Annotated[
        bool | None,
        typer.Option('--version', callback=show_version, is_eager=True, help='Show the installed version and exit.'),
    ] = None,
) -> None:
    # `update` is already installing the release the notice would name.
    if ctx.invoked_subcommand != 'update':
        notify(UPDATE_CONFIG)


@app.command(rich_help_panel='Manage')
def update(
    check_only: Annotated[bool, typer.Option('--check', help='Report whether an update is available without installing it.')] = False,
) -> None:
    """Update git-graph to the newest release published on GitHub.

    The release installs from the source git-graph came from: the package index
    uv recorded at install, or the git repository at the release's tag.

    Examples:

    ```text
    git-graph update            install the newest release
    git-graph update --check    only say whether one is available
    ```
    """
    run_update(UPDATE_CONFIG, check_only=check_only)


@scenarios_app.command('list', rich_help_panel='Reading')
def list_scenarios(
    as_json: Annotated[bool, typer.Option('--json', help='Output as JSON to stdout.')] = False,
) -> None:
    """List every scenario, grouped by what looking at it teaches.

    Examples:

    ```text
    git-graph scenarios list           pick a scenario to read or build
    git-graph scenarios list --json    every scenario with its timeline
    ```
    """
    if as_json:
        print_json([scenario_record(scenario) for scenario in SCENARIOS])
        return
    console.print(render.scenario_table())


@scenarios_app.command('show', rich_help_panel='Reading')
def show(
    name: Annotated[str, typer.Argument(help='Scenario name, as printed by `git-graph scenarios list`.')],
    commands: Annotated[bool, typer.Option('--commands', help='Also print every command a build would run.')] = False,
    as_json: Annotated[bool, typer.Option('--json', help='Output as JSON to stdout.')] = False,
) -> None:
    """Show a scenario's timeline, and optionally every command it would run. Runs nothing.

    Examples:

    ```text
    # its timeline
    git-graph scenarios show worktree-land

    # every command a build runs
    git-graph scenarios show worktree-land --commands
    ```
    """
    scenario = resolve(name)
    if as_json:
        print_json(scenario_record(scenario) | {'commands': scenario.commands()})
        return
    console.print(f'[bold]{scenario.name}[/bold] — {scenario.teaches}')
    if scenario.compare_with:
        console.print(f'read beside: git-graph scenarios compare {scenario.name} {scenario.compare_with}')
    console.print()
    console.print(render.timeline_table(scenario))
    if commands:
        console.print()
        for command in scenario.commands():
            console.print(f'  {command}')


@scenarios_app.command('build', rich_help_panel='Building')
def build(
    name: Annotated[str, typer.Argument(help='Scenario name, as printed by `git-graph scenarios list`.')],
    target: Annotated[Path, typer.Option('--target', help='Directory to destroy and rebuild.')] = DEFAULT_TARGET,
    interactive: Annotated[
        bool, typer.Option('--interactive', help='Step through, pausing after each git commit, merge, rebase, cherry-pick or revert.')
    ] = False,
    force: Annotated[bool, typer.Option('--force', help='Rebuild a directory that already holds a build, without asking.')] = False,
    no_input: NoInput = False,
    as_json: Annotated[bool, typer.Option('--json', help='Output as JSON to stdout.')] = False,
) -> None:
    """Build a scenario into a sandbox and show the graph it produced.

    Examples:

    ```text
    # draw its graph in ./target
    git-graph scenarios build worktree-land

    # pause after each git line that writes history
    git-graph scenarios build worktree-land --interactive

    # rebuild without asking
    git-graph scenarios build worktree-land --force
    ```
    """
    scenario = resolve(name)
    if interactive and not prompting_allowed(no_input):
        raise typer.BadParameter('--interactive needs a terminal; drop it to run the whole scenario through')
    confirm_destroying(target, force, no_input)
    sandbox, fingerprint, history = build_into(scenario, target, interactive=interactive)

    if as_json:
        print_json(fingerprint.as_dict() | {'stops': history.stops, 'sandbox': str(sandbox)})
        return
    # The teaching line goes above the panel rather than in its title, because a title is cut to
    # one line and this text wraps to the terminal.
    console.print(f'[bold]{scenario.name}[/bold] — {scenario.teaches}')
    console.print(render.graph_panel(graph(sandbox), scenario.name))
    console.print()
    console.print(render.counts_table({scenario.name: fingerprint}))
    console.print()
    console.print(render.run_report(history.step_summary()))
    console.print()
    console.print(f'git -C {sandbox} log --graph --oneline --all')


@scenarios_app.command('compare', rich_help_panel='Building')
def compare(
    first: Annotated[str, typer.Argument(help='Scenario name, as printed by `git-graph scenarios list`.')],
    second: Annotated[str, typer.Argument(help='The scenario to build beside it.')],
    target: Annotated[Path, typer.Option('--target', help='Directory to hold both builds, one per scenario.')] = DEFAULT_TARGET,
    force: Annotated[bool, typer.Option('--force', help='Rebuild directories that already hold a build, without asking.')] = False,
    no_input: NoInput = False,
    as_json: Annotated[bool, typer.Option('--json', help='Output as JSON to stdout.')] = False,
) -> None:
    """Build two scenarios side by side and report the first level at which they differ.

    Examples:

    ```text
    # where two differ
    git-graph scenarios compare worktree-land commit-to-main

    # the verdict as data
    git-graph scenarios compare worktree-land commit-to-main --json
    ```
    """
    if first == second:
        raise typer.BadParameter('compare two different scenarios; building one twice answers nothing')
    scenarios = [resolve(first), resolve(second)]
    for scenario in scenarios:
        confirm_destroying(target / scenario.name, force, no_input)

    built = {scenario.name: build_into(scenario, target / scenario.name) for scenario in scenarios}
    sandboxes = {name: sandbox for name, (sandbox, _, _) in built.items()}
    prints = {name: fingerprint for name, (_, fingerprint, _) in built.items()}
    stops = {name: history.stops for name, (_, _, history) in built.items()}
    level = prints[first].level(prints[second])
    compared = comparison(sandboxes[first], sandboxes[second], level)

    if as_json:
        print_json(
            {
                'verdict': level.value,
                'says': VERDICTS[level].says,
                'scenarios': {name: prints[name].as_dict() | {'stops': stops[name], 'sandbox': str(sandboxes[name])} for name in prints},
                'rehomed': [{'subject': subject, first: ours, second: theirs} for subject, ours, theirs in compared.rehomed],
                'only_in': {first: compared.only_in_first, second: compared.only_in_second},
            }
        )
        return

    drawings = {name: graph(sandboxes[name]) for name in prints}
    panels = [render.graph_panel(drawings[name], name) for name in prints]
    console.print(render.side_by_side(console, panels, [render.widest(drawings[name]) for name in prints]))
    console.print()
    console.print(render.verdict_panel(level, first, second))
    console.print()
    console.print(render.counts_table(prints))
    if any(stops.values()):
        console.print()
        console.print(Text('stops: ' + ', '.join(f'{name} {count}' for name, count in stops.items())))
        console.print(Text('A stop is a conflict git handed back. The finished graph does not record any of them.'))
    console.print()
    console.print(render.difference_report(compared, first, second))
    console.print()
    for name in prints:
        console.print(f'git -C {sandboxes[name]} log --graph --oneline --all')


def cli() -> None:
    app()
