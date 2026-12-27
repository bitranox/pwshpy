# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| latest  | Yes       |

## Reporting a Vulnerability

If you discover a security vulnerability in this project, please report it
responsibly:

1. **Do not** open a public GitHub issue for security vulnerabilities.
2. Report it privately on GitHub: [Report a vulnerability](https://github.com/bitranox/pwshpy/security/advisories/new).
   Or email the maintainer at the address given under `[project]` `authors` in
   [`pyproject.toml`](pyproject.toml).
3. Include a description of the vulnerability, steps to reproduce, and any
   relevant logs or screenshots.

You can expect an initial response within 72 hours.

## Security Tooling

CI runs the following security checks:

- **Bandit** -- static analysis for common Python security issues
- **CodeQL** -- GitHub code scanning (weekly schedule)
- **pip-audit** -- dependency vulnerability scanning against the PyPI vulnerability database (pip-audit's default service); a finding shows as a warning and does not fail the CI run
- **Ruff security rules** -- S (flake8-bandit) and B (flake8-bugbear) rulesets

## Dependency Policy

- Production dependencies use minimum version constraints (`>=`) and are audited
  on every CI run via `pip-audit`.
- Known CVEs in transitive dependencies of the development tools are avoided by minimum
  versions in the `dev` extra of `pyproject.toml`, with inline comments referencing the CVE
  identifier. They do not apply to an install without that extra.
