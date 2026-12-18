"""Paths shared by project profiles and the session browser."""
import os


def projects_root():
    """Return the absolute directory used for relative profile paths."""
    return os.path.abspath(os.path.expanduser(os.environ.get("PROJECTS_ROOT") or "~/Projects"))
