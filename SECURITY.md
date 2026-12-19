# Security policy

## Supported versions

Security fixes are applied to the latest released version on `main`.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting on this repository
(Security → Report a vulnerability) rather than a public issue. Include the
affected version, a reproduction, and the impact. You can expect an initial
response within a few days.

## Security model and notes

- Hydra runs on the user's machine and talks only to the endpoints the user
  configures. It has no telemetry and makes no network calls on its own.
- Provider configuration lives at `~/.config/hydra/config.json` with mode `600`.
  API keys can be stored there or referenced through environment variables with
  `--api-key-env`. Environment references are recommended.
- `hydra env` prints real environment values so it can be used with `eval`.
  Use `hydra env --redact` before pasting output into an issue.
- `hydra gateway` binds to `127.0.0.1` by default and has no authentication.
  Do not bind it to a public interface without your own access control.
- `--bypass` disables approval prompts in the launched agent. Use it only for
  local models and trusted workspaces. Hydra never enables bypass by default.
- Pi and OMP config files may contain the API key for keyed providers. Hydra
  writes those files with mode `600` and keeps a one-time `.hydra-bak` backup.
- Client configs written by Hydra (OpenCode) or merged by Hydra (Pi, OMP) keep
  a backup and preserve unrelated entries. Hydra refuses to edit files it cannot
  parse.
