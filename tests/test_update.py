"""`git-graph update` and the update notice share one pyselfupdate config.

Run in-process, unlike test_cli.py, because the release lookup is replaced rather than reached.
"""

from pyselfupdate import Config
from typer.testing import CliRunner

from git_graph import main

runner = CliRunner()


def test_update_check_flag_reports_without_installing(monkeypatch):
    calls = []
    monkeypatch.setattr(main, 'run_update', lambda config, **kwargs: calls.append(kwargs))

    result = runner.invoke(main.app, ['update', '--check'])

    assert result.exit_code == 0
    assert calls == [{'check_only': True}]


def test_update_does_not_also_print_the_update_notice(monkeypatch):
    monkeypatch.setattr(main, 'run_update', lambda config, **kwargs: None)
    notices: list[Config] = []
    monkeypatch.setattr(main, 'notify', notices.append)

    runner.invoke(main.app, ['update'])
    runner.invoke(main.app, ['scenarios', 'list', '--json'])

    assert notices == [main.UPDATE_CONFIG]
