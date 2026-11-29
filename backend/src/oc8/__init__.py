"""oc8 control plane."""

import importlib.metadata


def _package_version() -> str:
    """The installed package's version (`backend/pyproject.toml`, carried into
    the image by `uv pip install .`): the one value `/health`, the outbound
    User-Agent and `platform_info` report. A source tree run without
    installing it says so instead of a stale literal."""
    try:
        return importlib.metadata.version("oc8")
    except importlib.metadata.PackageNotFoundError:
        return "0+unknown"


__version__ = _package_version()
