from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version

# The distribution name, which is not the package directory: this package is
# `git_graph` and the distribution is `git-graph`. Installed metadata is keyed by it.
DISTRIBUTION = 'git-graph'


def tool_version() -> str:
    """This build's version, or 'unknown' from a source checkout.

    Read from the installed distribution, whose version the release tag sets
    through uv-dynamic-versioning. A constant here would be bumped by nothing.

    A checkout that was never installed has no metadata and says so rather than
    inventing a number.
    """
    try:
        return installed_version(DISTRIBUTION)
    except PackageNotFoundError:
        return 'unknown'


__version__ = tool_version()
