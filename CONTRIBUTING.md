# Contributing to Hydra

Thanks for helping make Hydra better. The project values small, tested changes
that keep the tool zero-dependency and provider-agnostic.

## Development setup

Requirements: Python 3.9+ and `git`. No third-party packages are needed for the
core or the test suite.

```bash
git clone https://github.com/Sean-McRae/Hydra.git
cd hydra
./hydra --help
python3 -m unittest discover -s tests -v
```

Run the self-contained demo (uses a local mock model server):

```bash
python3 demo/demo.py
```

## Design rules

- **No provider assumptions.** Never hardcode Ollama, Crucible, a hostname, or
  a specific model in new behavior. Add discoveries to the catalog instead.
- **Standard library only** for the core. Optional features (for example YAML
  parsing for an existing OMP config) must degrade gracefully.
- **Do not overwrite user config.** Back up once (`.hydra-bak`), preserve unknown
  keys, and refuse to edit a file you cannot parse safely.
- **Fail with a clear message.** Errors should say what failed and what to run next.
- **Dry-run must not mutate anything.** Config writes happen only after the dry-run
  branch in the client adapters.
- **Tests cover behavior, not just functions.** Mock servers are preferred over
  mocking internals.

## Adding a provider preset or discovery target

1. Add or update an entry in `hydra_cli/discovery.py` (`CATALOG` for discovery,
   `PRESETS` for named `hydra add <name>` defaults).
2. Use `protocol: "openai"` when the server reliably speaks OpenAI chat
   completions. Claude Code still works through the built-in bridge.
3. Only set a context or output hint when it is a documented model-independent
   limit; otherwise let Hydra probe `/v1/models`.
4. Add or update a test in `tests/test_config.py`.

## Adding a client adapter

1. Add the client to `CLIENTS` in `hydra_cli/clients.py`.
2. Write a `plan_<client>` function that returns a `Plan` without launching.
   Keep config file writes behind the `write` flag so `--dry-run` stays pure.
3. Add dispatch in `launch_client` and a short help entry in the CLI if needed.
4. Add a unit test in `tests/test_clients.py` and document the adapter in
   `docs/clients.md`.

## Pull requests

- Keep one logical change per pull request.
- Run `python3 -m unittest discover -s tests` and `bash -n install.sh`.
- Update `CHANGELOG.md` for user-visible changes.
- Describe what you tested, including the backend and client if applicable.
- Do not include real API keys, private hostnames, or personal paths.

## Reporting bugs

Use the GitHub issue forms. Include:

- Hydra version (`hydra version`), OS, and Python version.
- Provider type and protocol (not the secret key).
- The command you ran, plus output from `hydra doctor` and `hydra test <provider> --tools`.
- Whether the client works when pointed directly at the provider.

## Security

Please do not open a public issue for a vulnerability. See `SECURITY.md`.
