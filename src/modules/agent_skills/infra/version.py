import config


def running_dvt_version() -> str:
    """The version of the running DVT instance, read from `pyproject.toml`."""
    return config.APP.VERSION
