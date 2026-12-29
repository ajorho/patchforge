# Contributing

Thanks for looking. This is a single-maintainer project, so the most useful contributions are
bug reports with evidence and small, focused pull requests.

## Before you open an issue

Run the diagnostics and attach the output (scrub hostnames, IPs and tokens):

```bash
bash scripts/doctor.sh
python3 scripts/selftest.py "$(hostname)"      # on the PatchForge server
docker compose logs --tail=200 api             # Compose deployments
```

Symptom → cause → fix lives in [docs/troubleshooting.md](docs/troubleshooting.md); it is worth a
look first because most of the failures have a documented diagnosis.

## Development setup

```bash
python3 -m venv server/.venv
server/.venv/bin/pip install -r server/requirements.txt

# run the API with reload on port 8099
PF_ENV=dev PF_DATABASE_URL=sqlite:///./dev.db bash scripts/dev-run.sh

# tests
cd server && .venv/bin/python -m pytest tests -q
```

The console is a single HTML file (`ui/index.html`) with no build step. After editing it, check
the JavaScript parses:

```bash
perl -0777 -e 'my $h=<>; while($h=~/<script\b[^>]*>(.*?)<\/script>/gs){ print $1 }' ui/index.html > /tmp/ui.js
node --check /tmp/ui.js
```

## What a good pull request looks like

- **One concern per PR.** A behaviour change plus a refactor plus a rename is three reviews.
- **Tests for anything that can silently do the wrong thing.** Plan generation, version
  comparison, approval rules and the cron evaluation all have tests; follow their shape.
- **Honest failures.** Prefer raising an error over returning a plausible-looking success — the
  project has been bitten by fake-success handlers more than once (`proxy-cache` returning green
  with nothing published, a rollback button that only toasted).
- **Docs in the same PR** when behaviour or configuration changes. `docs/` is the contract.

## Style

- Python: standard library typing, 4 spaces, no framework cleverness, comments explain *why*.
- SQL: let SQLAlchemy build it; no string interpolation of values.
- Shell: `set -euo pipefail`, quote everything, print what you are about to do.
- JavaScript: no dependencies, no build step; the console must work on an air-gapped LAN.

## Security-relevant changes

Anything touching authentication, the agent key, the audit chain or command execution: describe
the threat you are addressing in the PR body. Report vulnerabilities privately instead — see
[SECURITY.md](SECURITY.md).

## Commit messages

Conventional commits, imperative mood:

```
fix(scheduler): pass the previous tick as the cron search base
feat(agent): refresh package metadata on a schedule
docs: describe the cache cutover and its traps
```

## License

Contributions are accepted under Apache-2.0, the license of the project.
