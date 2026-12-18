# Contributing

Use macOS and Python 3.10 or newer. From the repository root, install the package and the development linter in a virtual environment.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e . ruff
find src tests -name '*.py' -type f -exec .venv/bin/python -I -m py_compile {} +
.venv/bin/python -I -m unittest discover -s tests -v
.venv/bin/ruff check .
```

The test suite uses synthetic fixtures and mocks for Telegram, Claude Code, project commands, and tunnels. Keep tests independent of tokens, installed command-line tools, and existing local state. Put new sample configuration in `projects.example.json` and leave local configuration, state, and logs out of commits.

Describe the behavior change and how you verified it in your pull request. For a vulnerability, follow the private reporting instructions in [SECURITY.md](SECURITY.md).
