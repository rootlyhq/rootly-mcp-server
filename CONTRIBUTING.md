# Contributing to Rootly MCP Server

## Submitting Changes

1. Fork the repository and create a feature branch
2. Make your changes with clear, atomic commits
3. Open a Pull Request with a description that clearly explains:
   - What the change does
   - Why it's needed
   - Any breaking changes or migration steps

## Developer Setup

### Prerequisites
- Python 3.12 or higher
- [`uv`](https://github.com/astral-sh/uv) for dependency management

### 1. Set Up Virtual Environment

Create and activate a virtual environment:

```bash
uv venv .venv
source .venv/bin/activate  # Always activate before running scripts
```

### 2. Install Dependencies

Install all project dependencies:

```bash
uv pip install .
```

To add new dependencies during development:
```bash
uv pip install <package>
```

### 3. Set Up Git Hooks (Recommended)

Install pre-commit hooks to automatically run the quality gate before commits:

```bash
make hooks   # or: ./scripts/setup-hooks.sh
```

The hook runs `make check` (lint, format check, type checks, unit tests) —
the same gate CI enforces.

### 4. Verify Installation

The server should now be ready to use with your MCP-compatible editor.

Additional testing tools are available in the `tests/` directory.

## Common Tasks

The `Makefile` wraps the toolchain; run `make help` to list every target.
Common ones: `make check` (pre-push gate), `make test`, and `make fetch-spec`
to refresh the bundled OpenAPI spec from source.

## Releases

Releases are cut by [release-please](https://github.com/googleapis/release-please).
PR titles become the squash commit, so write them as
[conventional commits](https://www.conventionalcommits.org/): `fix:` makes a
patch release, `feat:` a minor one, and `feat!:` or a `BREAKING CHANGE:` footer
a major one. `chore:`, `ci:`, `docs:`, `test:` and dependency bumps don't
trigger a release.

On every push to `main`, release-please keeps one open release PR up to date.
It bumps the version in `pyproject.toml`, `uv.lock` and `server.json`, and its
description holds the release notes. Merging that PR tags the release, creates
the GitHub Release with those notes and publishes the package to PyPI. Release
notes live only on [GitHub Releases](https://github.com/rootlyhq/rootly-mcp-server/releases);
`CHANGELOG.md` is frozen at 3.0.0. Don't bump versions by hand.

After PyPI serves the version in `server.json`, publish the matching release
to the [MCP Registry](https://registry.modelcontextprotocol.io/?q=com.rootly%2Fmcp-server).
Use the official `mcp-publisher` CLI and load the Ed25519 key for the existing
`rootly.com` DNS proof into `MCP_PRIVATE_KEY` through the secret manager.

```sh
mcp-publisher validate server.json
mcp-publisher login dns --domain rootly.com
mcp-publisher publish server.json
mcp-publisher logout
```

Confirm that the [latest registry entry](https://registry.modelcontextprotocol.io/v0.1/servers/com.rootly%2Fmcp-server/versions/latest)
matches the release and advertises the hosted Streamable HTTP endpoint.
