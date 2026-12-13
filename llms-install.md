# The Harness — AI Agent Installation Guide

This guide is written for an AI coding agent (Claude Code, Codex, Cursor, etc.) installing and configuring **The Harness & Ghost Bot** on a user's behalf. Follow the steps in order and stop if a prerequisite is missing.

## 1. Check the local environment

Check what is already installed before installing anything:

- Python 3.11+ (`python3 --version` or `python --version`)
- Optional package managers: `uv --version`, `npm --version`, or `brew --version` (macOS Apple Silicon)
- Existing install: check whether `the-harness` is already on `PATH`.

If neither Python 3.11+ nor the Desktop App installer is available, ask the user whether they want to download the standalone Desktop App from <https://github.com/EvolvingLMMs-Lab/the-harness/releases/latest> (which bundles Python and `the-harness` CLI) instead of installing Python manually.

## 2. Install `the-harness`

Pick the cleanest method available on this machine (do not install duplicate copies):

- **macOS (Apple Silicon) Desktop App + CLI**:
  ```bash
  brew tap EvolvingLMMs-Lab/tap && brew install --cask EvolvingLMMs-Lab/tap/the-harness
  ```
- **CLI via `uv` (preferred when `uv` is available)**:
  ```bash
  uv tool install the-harness
  ```
- **CLI via `npm` or `pip`**:
  ```bash
  npm install -g @lmmslab/harness
  # or:
  pip install the-harness
  ```

## 3. Run diagnostics

Run the built-in environment check:

```bash
the-harness doctor --json
```

Inspect the output for missing prerequisites or broken paths before proceeding. Do not overwrite unrelated user files or existing `~/.harness/config.toml` settings unless the user explicitly asks.

## 4. Connect a model source (respect secret boundaries)

- **Zero-key path (preferred first)**: Check whether the user is already signed in to Claude Code, Codex, or Gemini CLI. First launch (`the-harness` or `the-harness setup`) auto-detects these agents and runs under the user's existing sign-in.
- **API key / custom provider path**: Never invent, reuse, or hardcode API keys. If the user wants a cloud or OpenAI-compatible provider (OpenRouter, OpenAI, Ollama, etc.), ask the user for the provider name or base URL and have them provide or set the API key locally, then guide them through `the-harness setup` (or `the-harness model`).

## 5. Verify and hand off to the user

- Confirm `the-harness doctor` passes without fatal errors.
- If a model source is already configured, optionally run a minimal non-interactive sanity check:
  ```bash
  the-harness run "Reply with ok only." -p
  ```
- Tell the user clearly what was installed, whether any model setup still needs their interactive sign-in/key, and how to start:
  - Desktop UI: `the-harness app`
  - Terminal chat: `the-harness`
  - Re-run onboarding anytime: `the-harness setup`
