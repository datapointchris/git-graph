"""The CLI, driven as a real process.

Run out-of-process on purpose. The contract another program depends on is the exit code and
the stdout/stderr split, and neither is observable from a function call — a build narrating
onto stdout parses as valid Python and breaks every caller of `--json`.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import typer

from git_graph import process
from git_graph.history import SANDBOX_MARKER
from git_graph.history import SCRIPT_NAME
from git_graph.main import build_into
from git_graph.main import confirm_destroying
from git_graph.main import resolve
from git_graph.scenarios import SCENARIOS


def run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, '-m', 'git_graph', *args],
        capture_output=True,
        text=True,
        cwd=cwd,
    )


@pytest.mark.parametrize('group', [(), ('scenarios',)], ids=['root', 'scenarios'])
def test_a_bare_group_shows_help_rather_than_an_error(group):
    """A missing command exits 2 as well, so the stream is what tells help from an error."""
    result = run(*group)
    assert result.returncode == 2
    assert result.stdout
    assert result.stderr == ''


def test_version_is_one_line_naming_the_tool():
    result = run('--version')
    assert result.returncode == 0
    assert result.stdout.startswith('git-graph ')
    assert len(result.stdout.strip().splitlines()) == 1


def test_list_json_carries_every_scenario():
    result = run('scenarios', 'list', '--json')
    assert result.returncode == 0
    assert [record['name'] for record in json.loads(result.stdout)] == [scenario.name for scenario in SCENARIOS]


def test_show_is_the_dry_run_and_writes_nothing(tmp_path):
    result = run('scenarios', 'show', 'rebase-catch-up', '--json', cwd=tmp_path)
    assert result.returncode == 0
    assert json.loads(result.stdout)['commands']
    assert list(tmp_path.iterdir()) == []


def test_an_unknown_scenario_is_a_usage_error():
    result = run('scenarios', 'show', 'does-not-exist')
    assert result.returncode == 2
    assert result.stdout == ''


def test_an_unknown_scenario_names_the_known_ones():
    with pytest.raises(typer.BadParameter, match='rebase-catch-up'):
        resolve('does-not-exist')


def test_comparing_a_scenario_with_itself_is_a_usage_error(tmp_path):
    result = run('scenarios', 'compare', 'rebase-catch-up', 'rebase-catch-up', '--target', str(tmp_path / 'out'))
    assert result.returncode == 2
    assert not (tmp_path / 'out').exists()


def test_building_over_an_existing_sandbox_needs_force_when_not_a_terminal(tmp_path):
    target = tmp_path / 'sandbox'

    first = run('scenarios', 'build', 'squash-land', '--target', str(target))
    blocked = run('scenarios', 'build', 'squash-land', '--target', str(target))

    assert first.returncode == 0
    assert blocked.returncode == 2


def test_a_target_holding_other_work_is_a_usage_error(tmp_path):
    target = tmp_path / 'scratch'
    target.mkdir()
    (target / 'someone-elses-work.txt').touch()

    refused = run('scenarios', 'build', 'squash-land', '--target', str(target))

    assert refused.returncode == 2
    assert (target / 'someone-elses-work.txt').exists()
    assert not (target / SANDBOX_MARKER).exists()


def test_a_target_that_is_a_file_is_a_usage_error(tmp_path):
    """`build` meets the file when it checks the target, and `compare` when it creates a directory under it."""
    target = tmp_path / 'notes.txt'
    target.touch()

    built = run('scenarios', 'build', 'squash-land', '--target', str(target))
    compared = run('scenarios', 'compare', 'worktree-land', 'commit-to-main', '--target', str(target))

    assert (built.returncode, compared.returncode) == (2, 2)


def test_refusing_a_rebuild_names_the_flag_that_would_allow_it(tmp_path):
    """Asserted at the source: the same message read back off stderr is rich's rendering of it,
    which colors the flag into `-` plus `-force` on a runner and not on a workstation."""
    target = tmp_path / 'sandbox'
    target.mkdir()
    (target / SANDBOX_MARKER).touch()

    with pytest.raises(typer.BadParameter, match='--force'):
        confirm_destroying(target, force=False, no_input=False)


def test_an_empty_target_is_rebuilt_without_asking(tmp_path):
    target = tmp_path / 'sandbox'
    target.mkdir()

    confirm_destroying(target, force=False, no_input=False)


def test_force_rebuilds_an_existing_sandbox(tmp_path):
    target = tmp_path / 'sandbox'

    run('scenarios', 'build', 'squash-land', '--target', str(target))
    rebuilt = run('scenarios', 'build', 'squash-land', '--target', str(target), '--force')

    assert rebuilt.returncode == 0


def test_interactive_without_a_terminal_is_a_usage_error(tmp_path):
    target = tmp_path / 'sandbox'

    result = run('scenarios', 'build', 'squash-land', '--target', str(target), '--interactive')

    assert result.returncode == 2
    assert not target.exists()


def test_an_interrupted_build_exits_130_without_its_repository(tmp_path, monkeypatch):
    """Ctrl-C lands in whichever command is running. Here it is the first commit."""
    target = tmp_path / 'sandbox'
    run_command = process.run

    def interrupted_at_commit(command, **options):
        if isinstance(command, str) and 'git commit' in command:
            raise KeyboardInterrupt
        return run_command(command, **options)

    monkeypatch.setattr(process, 'run', interrupted_at_commit)

    with pytest.raises(typer.Exit) as ended:
        build_into(resolve('squash-land'), target)

    assert ended.value.exit_code == 130
    assert not (target / '.git').exists()


def test_a_build_keeps_its_narration_off_stdout(tmp_path):
    """The one a function-call test cannot see: git's own output inherits the process's stdout."""
    result = run(
        'scenarios',
        'compare',
        'rebase-catch-up',
        'merge-catch-up',
        '--target',
        str(tmp_path / 'out'),
        '--json',
    )

    assert result.returncode == 0
    assert set(json.loads(result.stdout)['scenarios']) == {'rebase-catch-up', 'merge-catch-up'}
    assert 'git init' in result.stderr


def test_comparing_two_scenarios_measures_both(tmp_path):
    result = run(
        'scenarios',
        'compare',
        'rebase-catch-up',
        'merge-catch-up',
        '--target',
        str(tmp_path / 'out'),
        '--json',
    )

    report = json.loads(result.stdout)
    counts = {name: entry['counts'] for name, entry in report['scenarios'].items()}
    assert counts['merge-catch-up']['merges'] > counts['rebase-catch-up']['merges']
    assert report['only_in']['merge-catch-up']
    assert report['only_in']['rebase-catch-up'] == []
    for entry in report['scenarios'].values():
        assert (Path(entry['sandbox']) / '.git').is_dir()


def test_compare_draws_both_graphs_and_what_only_one_holds(tmp_path):
    """The default output: both graphs, their widths, and the subjects only one side has."""
    result = run('scenarios', 'compare', 'rebase-catch-up', 'merge-catch-up', '--target', str(tmp_path / 'out'))

    assert result.returncode == 0, result.stderr


def test_compare_reports_the_level_at_which_two_scenarios_diverge(tmp_path):
    result = run('scenarios', 'compare', 'worktree-land', 'commit-to-main', '--target', str(tmp_path / 'out'), '--json')

    report = json.loads(result.stdout)
    assert report['verdict'] == 'identical'
    assert report['rehomed'] == []


def test_compare_names_the_commits_that_only_changed_identity(tmp_path):
    result = run('scenarios', 'compare', 'worktree-behind', 'committed-in-order', '--target', str(tmp_path / 'out'), '--json')

    report = json.loads(result.stdout)
    assert report['verdict'] == 'objects'
    assert {entry['subject'] for entry in report['rehomed']} == {'refresh the session token', 'someone else lands first'}


def test_a_build_leaves_the_rerunnable_script_behind(tmp_path):
    target = tmp_path / 'sandbox'

    run('scenarios', 'build', 'rebase-land', '--target', str(target))

    script = target / SCRIPT_NAME
    assert script.is_file()
    assert script.read_text().startswith('#!/usr/bin/env bash')
