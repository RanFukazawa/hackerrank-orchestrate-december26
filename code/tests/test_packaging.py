"""code.zip contents (architecture §5): built into a temp dir and listed.
code/runs/ (caches, quota, ledger, queue, measured tokens, sample runs) is
excluded, as are caches, .env files and keys; code/traces/ (the scored agent
traces, SUBMISSION.md) is included. Every staged text file, the traces and
docs included, is scanned for absolute paths, the home-directory username
and key-like strings."""
import importlib.util
import re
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
            self.assertNotEqual(parts[1], "runs", n)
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
                 "code/agent/llm/prompts/vision.md", "code/evaluation/traces/kept.json",
                 "code/traces/case_1.json"]))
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
                     "code/evaluation/regression.py", "code/scripts/package.py",
                     "code/docs/conditional_rules.md", "code/evaluation/applied_rules.py"):
            self.assertIn(must, names)
        traces = [n for n in names if n.startswith("code/traces/")]
        if (CODE_DIR / "traces").is_dir():
            self.assertEqual(len(traces), len(list((CODE_DIR / "traces").glob("*.json"))))


# Patterns are assembled from pieces so this file does not match itself.
_KEYLIKE = [re.compile(p) for p in (
    "AI" + "za",                                    # Google API key prefix
    r"\bsk-[A-Za-z0-9_-]{16,}",                     # OpenAI / Anthropic style
    r"\b(?:gh" + r"p|gho|ghs|github_pat)_[A-Za-z0-9_]{16,}",
    r"\bAK" + r"IA[0-9A-Z]{16}\b",                   # AWS access key ID
    r"\bxox[abpr]-[A-Za-z0-9-]{10,}",                # Slack token
    "-----BEGIN [A-Z ]*PRIVATE " + "KEY-----",
    r"(?i)\b(?:api[_-]?key|secret|token)\b[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{24,}")]
_ROOTS = ["/" + "Users/", "/" + "home/", "/" + "private/var/", "/" + "var/folders/"]
_ABS_PATH = re.compile(r"(?<![\w.])(?:" + "|".join(map(re.escape, _ROOTS)) + "|"
                       r"[A-Za-z]:\\(?:Users|Documents and Settings)\\)")


def leaks(text: str, username: str | None) -> list[str]:
    """Absolute paths, the username and key-like strings found in ``text``."""
    out = [f"key-like {m.group(0)[:12]}..." for p in _KEYLIKE for m in p.finditer(text)]
    out += [f"absolute path {m.group(0)}" for m in _ABS_PATH.finditer(text)]
    if username and len(username) >= 3 and re.search(
            r"(?<![A-Za-z0-9])" + re.escape(username) + r"(?![A-Za-z0-9])", text, re.I):
        out.append("home-directory username")
    return out


class LeakScanTest(unittest.TestCase):
    def test_scanner_catches_synthetic_leaks(self):
        user = "jdoe" + "x"
        bad = ["see " + _ROOTS[0] + user + "/repo/code/main.py", "C:\\Users\\x\\code",
               _ROOTS[1] + user + "/x", "key " + "AI" + "za" + "SyD0000000000000000000000000000000",
               "token: " + "a" * 30, "-----BEGIN RSA PRIVATE " + "KEY-----",
               "gh" + "p_" + "A" * 36, "hello " + user + " here"]
        for b in bad:
            self.assertTrue(leaks(b, user), b)
        for ok in ("code/traces/case_1.json", "python3 code/main.py", "x-goog-api-key",
                   "GEMINI_API_KEY=", "media/ad_12/clip.mp4", "risk-adjusted"):
            self.assertEqual(leaks(ok, user), [], ok)

    def test_staged_files_have_no_paths_usernames_or_keys(self):
        username = Path.home().name
        found = {}
        for n in package.staged_files():
            path = CODE_DIR / Path(n).relative_to("code")
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            hits = leaks(text, username)
            if hits:
                found[n] = sorted(set(hits))[:3]
        self.assertEqual(found, {})
        self.assertTrue(any(n.startswith("code/traces/") for n in package.staged_files())
                        or not (CODE_DIR / "traces").is_dir())


if __name__ == "__main__":
    unittest.main()
