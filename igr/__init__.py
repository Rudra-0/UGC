"""Instagram reel-format research: proof of concept."""
import os as _os


def _load_env_file():
    """Read KEY=value lines from the project's .env (if any) into the environment.

    Variables already set in the shell win. Used for TREG_TOKEN: a treg key there is used
    for every run instead of the treg CLI's own login.
    """
    path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), ".env")
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().removeprefix("export ").strip(), v.strip().strip('"').strip("'")
        if k and v and not _os.environ.get(k):
            _os.environ[k] = v


_load_env_file()
