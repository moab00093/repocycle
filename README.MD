# Repo Cycle

A lightweight Windows desktop companion for local-repo coding loops with web/chat LLMs.

Instead of manually copying files, running commands, and pasting terminal logs back and forth, **Repo Cycle** pairs a **local CTX Scout** (powered by a small local LLM) with a **clipboard-driven atomic patch runner**.

---

## How It Works

1. **Scout & Copy (`Task` → Clipboard)**
   - Indexes your repository (`.py` AST + `.js`/`.mjs`/`.ts`/`.tsx`/`.jsx`/`.css`/`.html` symbols, skipping build/vendor folders).
   - Runs a fast **2-pass local LLM Scout** (decompose task into goals → curate exact targets from the repo map and symbol probe), then expands small called helpers from the same file.
   - Redacts API keys, tokens, private keys, and password values, and skips secret files (`.env*`, `*.pem`, `*.key`, credentials, …) while bundling.
   - Bundles `AGENTS.md`, `REPO MAP`, `SCOUT REASONING`, `NECESSARY CODE LIST`, and `FETCHED CODE` into `inspect_ctx.txt` and copies the prompt to your clipboard.
2. **Paste & Get an Atomic Patch**
   - Paste the bundled context into your coding LLM and ask for an **atomic patch script** (single script that edits files safely and runs checks/tests).
3. **Watch, Verify & Run (`Ctrl+Enter`)**
   - Repo Cycle watches your clipboard, detects copied code snippets, classifies them (`repo_map`, `inspect`, `patch`, or `other`), and flags risky patterns (`find_dangers`).
   - **Auto Inspects** runs only strictly allowlisted `repo_map` / AST-verified `inspect` snippets automatically when they come from a known AI Studio window; everything else waits for **Run**.
   - Snippets execute in a **temporary directory** against your repo (leaving no stray runner files behind), with **live streamed output** in the console.
   - Copies the exit code, clipped output, and `git status --short` / `git diff --stat` (or updated `inspect_ctx.txt`) straight back to your clipboard. On failures it also appends **crash-site context** (numbered source lines around the reported file/line) so you can paste a self-contained bug report back to your LLM.

---

## Requirements

- **Windows 10/11** (for Win32 clipboard & toast UI; pure-logic tests work cross-platform)
- **Python 3.10+** (`python` and `pythonw` on `PATH`)
- **Git** (optional, used for patch status & diff summaries)
- **A local LLM with an OpenAI-compatible `/v1/chat/completions` endpoint** (optional but recommended):
  - Suited out of the box for **LM Studio**: the app finds `lms.exe` on `PATH` or at `%USERPROFILE%\.lmstudio\bin\lms.exe` and can start the daemon/server and load the model from the UI.
  - **Any other running local LLM server** (Ollama, llama.cpp server, vLLM, etc.) also works.
  - **`minicpm5-2b`** is our choice for the local Scout (fast, low-VRAM, handles structured JSON well).
- **Offline mode**: without `lms.exe` or a running server, Scout is disabled but the clipboard runner, fast classifier, deterministic block picking, and Run Tests still work.

---

## Setup & Usage

### Option A: With LM Studio (`run.cmd`)

1. Install [LM Studio](https://lmstudio.ai/) and download **`minicpm5-2b`** (or set your preferred model key in `config.json`).
2. Edit `config.json` (or click **Browse Repo…** after launch) to point `repo_dir` to your target repository:
   ```json
   {
     "repo_dir": "C:\\path\\to\\your\\repo",
     "llm_url": "http://127.0.0.1:1234/v1/chat/completions",
     "model": "minicpm5-2b",
     "context_length": 32768,
     "eval_batch_size": 512,
     "llm_params": {
       "temperature": 0.7,
       "top_p": 0.95,
       "min_p": 0.0,
       "reasoning_effort": "none"
     },
     "source_title_hints": ["chat"],
     "test_cmd": "",
     "auto_run_inspects": true,
     "confirm_dangerous": true,
     "allow_dirty_tree": false,
     "stop_lm_studio_on_exit": true
   }
   ```
3. Double-click or run:
   ```cmd
   run.cmd
   ```
   `run.cmd` now only checks Python and launches the UI. Use **Load LLM** in the app to start the LM Studio daemon/server and load the configured model; **Unload LLM** releases it. The header shows the live LLM status.

### Option B: With Any Other Local LLM Server

1. Start your local OpenAI-compatible server (e.g., on `http://127.0.0.1:1234/v1/chat/completions`).
2. Set `llm_url`, `model` (or `"auto"`), and `"stop_lm_studio_on_exit": false` in `config.json`.
3. Launch directly:
   ```cmd
   pythonw repo_cycle.py
   ```

> If the endpoint rejects `reasoning_effort`, Repo Cycle retries without it, and Scout still works with whatever reasoning the server returns.

---

## Shortcuts & UI Tips

- **`Enter`** in Task box: Run **Scout & Copy** (`Shift+Enter` inserts a newline)
- **`Ctrl+Enter`**: Run the loaded snippet in `repo_dir`
- **Watch Copy**: Automatically detects copied snippets from matching window titles (`source_title_hints`; fenced code is detected anywhere, but loose/unfenced snippets need a trusted title to avoid false positives); the toggle is saved to `config.json`
- **Auto Inspects**: Auto-runs only safe inspect/repo_map copies from a known AI Studio window (strict allowlist; disable to require **Run** for everything); the toggle is saved to `config.json`
- **Reasoning**: Dropdown in the LLM bar (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`); the choice is saved to `config.json`
- **Load / Unload LLM**: Start or release the local model directly from the UI (requires `lms.exe`)
- **Allow dirty tree**: Appends a clean-tree override note to Scout prompts and patch warnings, and hides untracked files from `git status` inside patch scripts; the toggle is saved to `config.json`
- **Confirm dangerous**: Asks before running snippets that match risky patterns; uncheck to run them immediately (saved to `config.json`)
- **AGENTS + Map**: Attach `AGENTS.md` + REPO MAP to the next Scout prompt, then auto-uncheck so follow-ups send code slices only (startup default comes from `include_header` in `config.json`)
- **Run Tests**: Auto-detects `tests/run_all.py`, `test_repo_cycle.py`, `pytest`, `cargo test`, or `npm test`; set `test_cmd` to override
- **History ◀ ▶ / Copy Shown**: Step back through recent Scout prompts and run replies, then copy the one you need
- **Cancel**: Stops the active run (the app and LLM stay running); failed patches/commands show a red status and toast, with output still copied
- **Console ▲ / Log**: Toggle the streamed console or open `repo_cycle.log`

---

## Configuration Reference

| Key | Default | Meaning |
| --- | --- | --- |
| `repo_dir` | — | Repository to Scout and run snippets in |
| `llm_url` | `http://127.0.0.1:1234/v1/chat/completions` | OpenAI-compatible endpoint |
| `model` | `minicpm5-2b` | Model key; `"auto"` picks the first non-embedding loaded model |
| `context_length` / `eval_batch_size` | `32768` / `512` | Passed to LM Studio when loading |
| `llm_params` | see sample | Sampling params + `reasoning_effort` |
| `python_exe` | `""` | `""` = repo `.venv` if present, else `python` from `PATH` |
| `source_title_hints` | `["chat"]` | Window-title fragments treated as trusted AI Studio sources; empty list disables loose-snippet detection and Auto Inspects |
| `exec_timeout_sec` / `max_output_chars` | `600` / `60000` | Run timeout and clipboard output cap |
| `test_cmd` | `""` | `""` = auto-detect; otherwise a shell command |
| `auto_run_inspects` | `true` | Auto-run allowlisted inspect/repo_map copies |
| `confirm_dangerous` | `true` | Ask before running snippets that match danger patterns (toggle in the action bar) |
| `allow_dirty_tree` | `false` | Override clean-tree checks for Scout/patch and hide untracked files from child `git status` |
| `watch_copy` | `true` | Watch the clipboard for copied snippets (toggle in the header) |
| `include_header` | `true` | Attach `AGENTS.md` + REPO MAP to Scout prompts (toggle in the action bar) |
| `stop_lm_studio_on_exit` | `true` | Unload the model and stop LM Studio on quit |

---

## Running Tests

```bash
python test_repo_cycle.py
```

---

## License

[MIT](LICENSE) © 2026 Prophet

Contributions are welcome — feel free to open an issue or pull request.
