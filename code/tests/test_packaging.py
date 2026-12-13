"""code.zip contents (v7 fix 6, architecture §5): built into a temp dir and
listed. code/runs/ (caches, quota, ledger, queue, measured tokens, sample
runs) and code/traces/ are excluded, as are caches, .env files and keys."""
import importlib.util
import tempfile
import unittest
import zipfile
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("package", CODE_DIR / "scripts" / "package.py")
package = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(package)


class PackagingTest(unittest.TestCase):
    def check(self, names):
        for n in names:
            self.assertTrue(n.startswith("code/"), n)
            parts = n.split("/")
            self.assertNotIn(parts[1], ("runs", "traces"), n)
            self.assertNotIn("__pycache__", parts, n)
            self.assertFalse(n.endswith((".pyc", ".zip", ".pem", ".key")), n)
            self.assertNotEqual(parts[-1], ".env", n)

    def test_synthetic_tree(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "code"
            files = ["main.py", "agent/x.py", "agent/__pycache__/x.cpython-313.pyc",
                     "runs/llm_quota.json", "runs/llm_cache/vision/a.json",
                     "runs/llm_usage.jsonl", "runs/llm_queue.json", "runs/llm_measured.json",
                     "traces/case_1.json", ".env", ".env.example", "docs/a.md",
                     "agent/llm/prompts/vision.md", "secret.pem", ".DS_Store",
                     "evaluation/traces/kept.json"]
            for f in files:
                (root / f).parent.mkdir(parents=True, exist_ok=True)
                (root / f).write_text("x")
            out = Path(d) / "code.zip"
            names = package.build_zip(out, root, stage_dir=Path(d) / "submission-stage")
            self.check(names)
            self.assertEqual(sorted(names), sorted(
                ["code/main.py", "code/agent/x.py", "code/.env.example", "code/docs/a.md",
                 "code/agent/llm/prompts/vision.md", "code/evaluation/traces/kept.json"]))
            staged = sorted("code/" + p.relative_to(Path(d) / "submission-stage" / "code")
                            .as_posix() for p in (Path(d) / "submission-stage").rglob("*")
                            if p.is_file())
            self.assertEqual(staged, sorted(names))

    def test_real_code_dir(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "code.zip"
            names = package.build_zip(out)
            with zipfile.ZipFile(out) as z:
                self.assertEqual(sorted(z.namelist()), sorted(names))
        self.check(names)
        self.assertEqual(names, package.staged_files())
        for must in ("code/main.py", "code/agent/pipeline.py", "code/agent/readings.py",
                     "code/agent/llm/prompts/interpret_question.md",
                     "code/docs/architecture.md", "code/docs/interpret_review.md",
                     "code/evaluation/regression.py", "code/scripts/package.py"):
            self.assertIn(must, names)


if __name__ == "__main__":
    unittest.main()
