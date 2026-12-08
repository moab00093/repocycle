# Repo Cycle

A lightweight Windows desktop companion for local-repo coding loops with web/chat LLMs.

Instead of manually copying files, running commands, and pasting terminal logs back and forth, **Repo Cycle** pairs a **local CTX Scout** (powered by a small local LLM) with a **clipboard-driven atomic patch runner**.

---

## How It Works

1. **Scout & Copy (`Task` → Clipboard)**
   - Indexes your repository (`.py` AST + `.js`/`.ts`/`.css`/`.html` symbols, skipping build/vendor folders).
   - Runs a fast **2-pass local LLM Scout** (decompose task → local symbol/line probe → pick exact slices + small called helpers).
   - Bundles `AGENTS.md`, `REPO MAP`, `SCOUT REASONING`, `NECESSARY CODE LIST`, and `FETCHED CODE` into `inspect_ctx.txt` and copies the prompt to your clipboard.
2. **Paste & Get an Atomic Patch**
   - Paste the bundled context into your coding LLM and ask for an **atomic patch script** (single script that edits files safely and runs checks/tests).
3. **Watch, Verify & Run (`Ctrl+Enter`)**
   - Repo Cycle detects copied code snippets from your clipboard, classifies them (`repo_map`, `inspect`, `patch`, or `other`), flags risky patterns (`find_dangers`), and executes them in a **temporary directory** against your repo (leaving no stray runner files behind).
   - Copies the exit code, clipped output, and `git status --short` / `git diff --stat` (or updated `inspect_ctx.txt`) straight back to your clipboard.

---

## Requirements

- **Windows 10/11** (for Win32 clipboard & toast UI; pure-logic tests work cross-platform)
- **Python 3.10+** (`python` and `pythonw` on `PATH`)
- **Git** (optional, used for patch status & diff summaries)
- **A running local LLM** with an OpenAI-compatible `/v1/chat/completions` endpoint:
  - Suited out of the box for **LM Studio** (`lms` CLI + HTTP server), though **any running local LLM server** (Ollama, llama.cpp server, vLLM, etc.) will work.
  - **`minicpm5-2b`** is our choice for the local Scout (fast, low-VRAM, handles structured JSON well).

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
     "context_length": 12288,
     "eval_batch_size": 512,
     "source_title_hints": [],
     "confirm_dangerous": true,
     "allow_dirty_tree": false,
     "stop_lm_studio_on_exit": true
   }
   ```
3. Double-click or run:
   ```cmd
   run.cmd
   ```
   This starts the LM Studio headless daemon & API server, loads the configured model if not already in VRAM, and opens Repo Cycle.

### Option B: With Any Other Local LLM Server
1. Start your local OpenAI-compatible server (e.g., on `http://127.0.0.1:1234/v1/chat/completions`).
2. Set `llm_url`, `model` (or `"auto"`), and `"stop_lm_studio_on_exit": false` in `config.json`.
3. Launch directly:
   ```cmd
   pythonw repo_cycle.py
   ```

---

## Shortcuts & Workflow Tips

- **`Enter`** in Task box: Run **Scout & Copy** (`Shift+Enter` inserts a newline)
- **`Ctrl+Enter`**: Run the loaded snippet in `repo_dir`
- **`Watch Copy`**: Automatically detects copied snippets from matching window titles (`source_title_hints`; set to `[]` to watch copies from any window)
- **`Allow dirty tree`**: Appends a clean-tree override note to Scout prompts and patch warnings

---

## Running Tests

```bash
python test_repo_cycle.py
```

---

## License

[MIT](LICENSE) © 2026 Prophet

Contributions are welcome — feel free to open an issue or pull request.