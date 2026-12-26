# Contributing to MagpieX

Try the [demo](README.md#quick-start) and use the [sample quote](examples/sample-quote.pdf) or other fictional material in examples. For a bug report, include the deployment mode, OS, version and a minimal reproduction. Remove identifiers and credentials. Follow [SECURITY.md](SECURITY.md) for private reports.

## Local checks

From a clean checkout on Linux with Python 3.12 and Node.js, run the following commands.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt ruff==0.17.8
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
node --check gateway/static/ui.js
```

The tests use simulated services and disposable state. Install Docker Compose v2 to include the optional configuration checks. No real account or paired workspace is needed.

Keep changes focused. Add a regression test when fixing a bug. Do not route to a fallback account, select the latest cloud session implicitly or retry an external write of unknown status. Test that an unpaired install still works. For setup changes, update the English and Chinese instructions together.

See [validation](VALIDATION.md) for the independent Docker installation, browser checks, media prerequisites and optional endurance run.

## Licensing

Unless you explicitly state otherwise, contributions you intentionally submit for inclusion in MagpieX are licensed under the [Apache License, Version 2.0](LICENSE), as described in Section 5. Identify any third-party material and preserve its applicable notices.
