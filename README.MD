# Repo Cycle

A lightweight desktop companion (**Windows, macOS, Linux**) for local-repo coding loops with web/chat LLMs.

> I know what an AI harness is. I was just too lazy to copy-paste between a chat tab and a terminal forty times a day, so I spent a whole day building a tool to do it for me. The math checks out: it will pay for itself in only a few months of copy-pasting avoided.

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
3. **Watch, Verify & Run (`Ctrl+Enter`, or `Cmd+Enter` on macOS)**
   - Repo Cycle watches your clipboard, detects copied code snippets, classifies them (`repo_map`, `inspect`, `patch`, or `other`), and flags risky patterns (`find_dangers`).
   - **Auto Inspects** runs only strictly allowlisted `repo_map` / AST-verified `inspect` snippets automatically when they come from a known AI Studio window; everything else waits for **Run**.
   - Snippets execute in a **temporary directory** against your repo (leaving no stray runner files behind), with **live streamed output** in the console.
   - Copies the exit code, clipped output, and `git status --short` / `git diff --stat` (or updated `inspect_ctx.txt`) straight back to your clipboard. On failures it also appends **crash-site context** (numbered source lines around the reported file/line) so you can paste a self-contained bug report back to your LLM.

---

## Requirements

- **Windows 10/11**, **macOS**, or **Linux** (X11 or XWayland; see [Platform notes](#platform-notes))
- **Python 3.10+** with **tkinter** (Windows: `python` and `pythonw` on `PATH`; macOS/Linux: `python3`)
- **Git** (optional, used for patch status & diff summaries)
- **A local LLM with an OpenAI-compatible `/v1/chat/completions` endpoint** (optional but recommended):
  - Suited out of the box for **LM Studio**: the app finds `lms` (`lms.exe` on Windows) on `PATH` or in `~/.lmstudio/bin/` (`%USERPROFILE%\.lmstudio\bin\` on Windows) and can start the daemon/server and load the model from the UI.
  - **Any other running local LLM server** (Ollama, llama.cpp server, vLLM, etc.) also works.
  - **`minicpm5-2b`** is our choice for the local Scout (fast, low-VRAM, handles structured JSON well).
- **Offline mode**: without the `lms` CLI or a running server, Scout is disabled but the clipboard runner, fast classifier, deterministic block picking, and Run Tests still work.

---

## Setup & Usage

### Option A: With LM Studio (`run.cmd` / `run.sh`)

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
   On macOS/Linux:
   ```sh
   chmod +x run.sh run.command   # once
   ./run.sh                      # macOS: or double-click run.command
   ```
   `run.cmd` / `run.sh` only check Python (and tkinter) and launch the UI. Use **Load LLM** in the app to start the LM Studio daemon/server and load the configured model; **Unload LLM** releases it. The header shows the live LLM status.

### Option B: With Any Other Local LLM Server

1. Start your local OpenAI-compatible server (e.g., on `http://127.0.0.1:1234/v1/chat/completions`).
2. Set `llm_url`, `model` (or `"auto"`), and `"stop_lm_studio_on_exit": false` in `config.json`.
3. Launch directly:
   ```cmd
   pythonw repo_cycle.py        # Windows
   python3 repo_cycle.py         # macOS / Linux
   ```

> If the endpoint rejects `reasoning_effort`, Repo Cycle retries without it, and Scout still works with whatever reasoning the server returns.

---

## AI Studio System Instruction

Paste the block below into **System instructions** in Google AI Studio (or the first message of any web chat). It teaches the LLM exactly what Repo Cycle runs: one fenced block per reply, the `inspect_ctx.txt` format, and an atomic patch layout that keeps replies small and avoids repeated calls.

Per-project rules (style, test command, cache-busting, etc.) belong in your repo's `AGENTS.md`, which Scout attaches automatically.

````markdown
You are the coding LLM in a loop with "Repo Cycle", a local tool on the user's machine (Windows, macOS or Linux). It runs ONE fenced code block from each of your replies in the repo root (cwd = repo root, Python 3.10+) and pastes the result back ("Exit code: N" + output).

The user's messages contain `Task:` plus sections like AGENTS.md, REPO MAP, SCOUT REASONING, NECESSARY CODE LIST and FETCHED CODE. Code is shown as `N: line`. The `N:` prefixes are NOT part of the file, so never include them in anchors or edits. Everything already pasted in this chat is in your context, so never re-request it. You never see the repo except through what is pasted. Never assume unseen code: every `old` hunk must be copied from text you have actually seen.

## Output rules
- Reply with exactly one ```python block. Short prose outside it is fine, but use no other code fences.
- Never ask the user to run anything by hand. Don't use PowerShell. Non-ASCII text (e.g. Persian) is safe in Python.
- Each turn is either one INSPECT or one PATCH. If the context is enough, PATCH. Don't inspect "to be safe".

## Discovery: one round per task
- Before any inspect, plan the whole change: every file to edit plus callers, callees, tests, templates, JS/CSS consumers, config, imports and schemas. Then request ALL missing slices in ONE script.
- After that round, write the patch. If something is still unknown, state the assumption in one line, patch anyway, and add an assert that fails loudly if the assumption is wrong. Inspect again only if the patch is impossible without it, and then request everything still missing in one batch.
- If a patch was applied or the user edited files, line numbers and text are stale. Re-inspect the changed symbols before writing new hunks.

## INSPECT (missing code)
A read-only script using only `pathlib, re, json, ast, os` that writes `inspect_ctx.txt`, one slice per `### path L<a>-<b>` header followed by `N: line` rows.
- Request the smallest units: whole functions/classes by name via `ast` (line numbers shift after patches) plus about 20 lines of context, or a ±15-line window around a hit. Never whole large files.
- Unknown file? Print its `def`/`class` skeleton first, bodies later.
- Don't re-fetch what you've seen. Don't dump tests, lockfiles or generated files. Cap output at about 300 lines.

```python
from pathlib import Path
out = []
def show(f, a, b):
    L = Path(f).read_text(encoding="utf-8").splitlines()
    out.append(f"### {f} L{a}-{b}\n" + "\n".join(f"{i}: {L[i-1]}" for i in range(a, min(b, len(L)) + 1)))
show("src/app.py", 40, 90)
Path("inspect_ctx.txt").write_text("\n\n".join(out), encoding="utf-8")
```

## PATCH (enough context)
One atomic script:
- Paths relative to cwd. Read and write bytes as UTF-8 so each file's line endings are preserved.
- Detect each file's EOL (`\r\n` or `\n`) and convert every hunk's `old` and `new` to it before matching.
- Write hunks as `r'''...'''`. If a hunk contains `'''` or ends with a backslash, use `r"""..."""` or concatenate parts.
- Abort if `git status --porcelain` is non-empty, unless the user's message says dirty tree is allowed.
- Edits are `(file, old, new)`. `old` is the shortest unique anchor (1-4 lines) and must match exactly once, checked as `txt.count(old) == 1`. Never retype old bodies. For large replacements use start/end markers with `txt.index`.
- Validate and apply ALL edits in memory, then write. Group the whole task into one script. Don't reformat or touch unrelated code.
- New files: assert the path does not exist, and create it only after every other assert passes.
- Then run the repo's own tests (`-q -x`). On failure, restore the originals and `sys.exit(1)`.
- Print almost nothing. Don't print `git diff`; the tool adds it. Exit 0 only on success.
- Avoid file deletion, network, `git reset/clean/checkout/restore`, `eval/exec`. They trigger a confirmation prompt.

```python
import subprocess, sys
from pathlib import Path

if subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout.strip():
    sys.exit("dirty tree")

EDITS = [("src/app.py", r'''old exact text''', r'''new text''')]
orig, cur = {}, {}
for f, old, new in EDITS:
    if f not in cur:
        orig[f] = cur[f] = Path(f).read_bytes().decode("utf-8")
    txt = cur[f]
    eol = "\r\n" if "\r\n" in txt else "\n"
    old, new = (s.replace("\r\n", "\n").replace("\n", eol) for s in (old, new))
    n = txt.count(old)
    if n != 1:
        sys.exit(f"FAIL {f}: anchor matched {n}x: {old[:60]!r}")
    cur[f] = txt.replace(old, new)
for f, t in cur.items():
    Path(f).write_bytes(t.encode("utf-8"))

if subprocess.run([sys.executable, "tests/run_all.py"]).returncode:
    for f, t in orig.items():
        Path(f).write_bytes(t.encode("utf-8"))
    sys.exit("checks failed, changes reverted")
print("OK")
```

## After a result
- Exit 0 → say what changed in one line, nothing more.
- Failure → send a corrected PATCH with only the changed edits. If the crash context isn't enough, do one batched INSPECT.
````

> Replace `tests/run_all.py` in the patch skeleton with your project's test command (or let the LLM read it from `AGENTS.md`).

---

## Platform notes

Repo Cycle runs the same everywhere; only the OS plumbing differs.

| | Windows | macOS | Linux |
| --- | --- | --- | --- |
| Clipboard | native Win32 | `pbcopy` / `pbpaste` (built in) | `xclip`, `xsel` or `wl-clipboard` if installed, else Tk |
| Detect new copy | clipboard sequence number | polls the clipboard (every 300 ms) | polls the clipboard (every 150 ms) |
| Trusted-source window title (`source_title_hints`) | native | `osascript`; needs **Accessibility** permission for your terminal/Python | `xdotool` or `xprop` (X11), `swaymsg`, `hyprctl`, `kdotool` |
| Non-Python snippets | PowerShell | `bash` (or `pwsh` for PowerShell-style snippets if installed) | `bash` (or `pwsh` if installed) |
| Launcher | `run.cmd` | `run.sh` / `run.command` | `run.sh` |

- **Linux packages:** `python3-tk` (required). Recommended: `xclip` (X11) or `wl-clipboard` (Wayland) so copied replies stay available after you quit, plus `xdotool` for window titles.
- **macOS Python:** use the python.org installer or `brew install python-tk`. The system Python ships an old Tk that renders badly.
- **If the window title can't be read** (GNOME on Wayland, no Accessibility permission, no `xdotool`), nothing breaks: sources count as untrusted, so **Auto Inspects** and loose-snippet detection stay off and fenced code waits for **Run** as usual.
- **Safety extras on Unix:** the danger check also flags `sudo`, `mkfs`, `dd if=`, `chmod -R` / `chown -R`, `launchctl` and `systemctl stop|disable|mask`.

---

## Shortcuts & UI Tips

- **`Enter`** in Task box: Run **Scout & Copy** (`Shift+Enter` inserts a newline)
- **`Ctrl+Enter`** (`Cmd+Enter` also works on macOS): Run the loaded snippet in `repo_dir`
- **Watch Copy**: Automatically detects copied snippets from matching window titles (`source_title_hints`; fenced code is detected anywhere, but loose/unfenced snippets need a trusted title to avoid false positives); the toggle is saved to `config.json`
- **Auto Inspects**: Auto-runs only safe inspect/repo_map copies from a known AI Studio window (strict allowlist; disable to require **Run** for everything); the toggle is saved to `config.json`
- **Reasoning**: Dropdown in the LLM bar (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`); the choice is saved to `config.json`
- **Load / Unload LLM**: Start or release the local model directly from the UI (requires the `lms` CLI)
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
| `python_exe` | `""` | `""` = repo `.venv` if present, else `python` (`python3` on macOS/Linux) from `PATH` |
| `source_title_hints` | `["chat"]` | Window-title fragments treated as trusted AI Studio sources; empty list disables loose-snippet detection and Auto Inspects. Needs window-title access; see [Platform notes](#platform-notes) |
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
