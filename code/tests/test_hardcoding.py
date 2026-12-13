"""Hardcoding guard (architecture v6, R41): agent code must not name scored or
sample cases. Case IDs belong in tests/ and docs/ only, so no answer can be
keyed to a case. Covers every text file under agent/ (code, and prompt files
once they exist), comments and strings included."""
import re
import unittest
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent.parent / "agent"
TEXT_SUFFIXES = {".py", ".txt", ".md", ".json", ".yaml", ".yml", ".j2"}
CASE_ID = re.compile(r"\bcase_\d+\b")


class HardcodingGuardTest(unittest.TestCase):
    def test_no_case_id_literals_in_agent(self):
        hits = []
        files = [p for p in AGENT_DIR.rglob("*")
                 if p.is_file() and p.suffix in TEXT_SUFFIXES and "__pycache__" not in p.parts]
        self.assertTrue(files)
        for path in files:
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if CASE_ID.search(line):
                    hits.append(f"{path.relative_to(AGENT_DIR.parent)}:{n}: {line.strip()}")
        self.assertEqual(hits, [], "case IDs in agent/:\n" + "\n".join(hits))

    def test_agent_does_not_import_scripts_or_tests(self):
        for path in AGENT_DIR.rglob("*.py"):
            src = path.read_text(encoding="utf-8")
            self.assertNotRegex(src, r"(?m)^\s*(from|import)\s+(scripts|tests)\b", str(path))

    def test_new_modules_do_not_import_rules(self):
        """Allocation, verification and output never branch on the question type
        or read the taxonomy's pattern tables (architecture §2.6.5)."""
        for name in ("allocator", "verifier", "creative", "creative_baseline", "builders",
                     "writer", "pipeline", "vision", "llm/client", "llm/batching", "llm/quota",
                     "llm/cache", "llm/ledger", "llm/plan", "interpret/layer", "readings"):
            src = (AGENT_DIR / f"{name}.py").read_text(encoding="utf-8")
            self.assertNotRegex(src, r"(?m)^\s*from\s+\.?rules\b|^\s*import\s+.*\brules\b|"
                                     r"from\s+\.\s+import\s+.*\brules\b", name)


if __name__ == "__main__":
    unittest.main()
