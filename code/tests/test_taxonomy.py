"""Taxonomy coverage (architecture §2.5, R35).

- all 500 scored requests are classified;
- every multi-match (same pass or across passes) has an explicit PRECEDENCE
  entry, and every PRECEDENCE entry is used;
- per-type counts are pinned, so a regex change that moves a case fails here.

Run with -v (or as a script) to print the per-type counts.
"""
import unittest
from pathlib import Path
from collections import Counter

from agent.loader import shared_dataset
from agent.rules import (DEFAULT_HANDLER, HANDLER_KEYS, PRECEDENCE, TYPES, TaxonomyError,
                         classify, handler_key, match_all)

# Counts from this classifier (phase 1). They differ from the v5 table in
# six types; see code/docs/architecture.md "Implementation notes (phase 1)".
EXPECTED = {
    "benchmark_validity": 57, "next_spend_breakdown": 44, "commit_today": 40,
    "creative_earns": 36, "proxy_metric_credit": 34, "usable_spend_timing": 34,
    "single_edit_credit": 30, "revise_creative": 20, "placement_review": 20,
    "max_outcomes_count": 18, "ab_readout": 18, "net_value_lead": 16, "split_markets": 16,
    "test_pricing": 21, "block_quote": 12, "funnel_disagreement": 12,
    "creative_compliance": 46, "ab_readout_freeform": 12, "audit_gate": 10, "language_ab": 4,
}

# Spot checks on cases discussed in the architecture revision log.
PINNED = {
    "case_162": "creative_compliance",   # R35 residue
    "case_303": "creative_compliance",   # R35 residue
    "case_61": "placement_review",       # R32 twin tie
    "case_132": "placement_review",
    "case_36": "net_value_lead",         # per-ad value terms in text (R6)
    "case_52": "creative_compliance",    # precedence over ab_readout_freeform
    "case_426": "test_pricing",          # precedence over creative_compliance
    "case_642": "language_ab",           # "audit handoff" is not a creative handoff
    "case_640": "language_ab",
}


def classify_all():
    ds = shared_dataset()
    return {r.case_id: classify(r.question, strict=False) for r in ds.requests}


def report(results) -> str:
    counts = Counter(c.type for c in results.values())
    by_pass = Counter((c.pass_no, c.type) for c in results.values())
    lines = [f"{'type':24} {'pass':>4} {'n':>4}"]
    for (p, t), n in sorted(by_pass.items(), key=lambda x: (x[0][0] or 9, -x[1])):
        lines.append(f"{str(t):24} {str(p):>4} {n:>4}")
    lines.append(f"{'total classified':24} {'':>4} {sum(v for k, v in counts.items() if k):>4} / {len(results)}")
    lines.append(f"resolved by precedence: {sum(1 for c in results.values() if (c.resolved_by or '').startswith('precedence'))}")
    return "\n".join(lines)


class TaxonomyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.results = classify_all()
        print("\n" + report(cls.results))

    def test_500_of_500_classified(self):
        self.assertEqual(len(self.results), 500)
        missing = [cid for cid, c in self.results.items() if c.type is None]
        self.assertEqual(missing, [], f"unclassified scored cases: {missing}")

    def test_no_multi_match_without_precedence(self):
        offenders = {}
        for cid, c in self.results.items():
            every = frozenset(c.pass1 + c.pass2)
            if len(every) > 1 and every not in PRECEDENCE:
                offenders[cid] = sorted(every)
        self.assertEqual(offenders, {})
        # strict mode must agree
        ds = shared_dataset()
        for r in ds.requests:
            try:
                classify(r.question, strict=True)
            except TaxonomyError as e:  # pragma: no cover - reported via offenders
                self.fail(f"{r.case_id}: {e}")

    def test_every_precedence_entry_is_used(self):
        used = {frozenset(c.pass1 + c.pass2) for c in self.results.values()}
        stale = [sorted(k) for k in PRECEDENCE if k not in used]
        self.assertEqual(stale, [])
        for key, (winner, _why) in PRECEDENCE.items():
            self.assertIn(winner, key)

    def test_expected_counts(self):
        counts = Counter(c.type for c in self.results.values())
        self.assertEqual(dict(counts), EXPECTED)
        self.assertEqual(sum(EXPECTED.values()), 500)
        self.assertEqual(set(EXPECTED), set(TYPES))

    def test_pinned_cases(self):
        for cid, t in PINNED.items():
            self.assertEqual(self.results[cid].type, t, cid)

    def test_facets_keep_losing_types(self):
        c = self.results["case_52"]
        self.assertIn("ab_readout_freeform", c.facets)
        self.assertEqual(self.results["case_61"].facets, ("creative_compliance",))

    def test_whitespace_insensitive(self):
        q = shared_dataset().request("case_61").question
        self.assertEqual(match_all(q)[:2], match_all(q.replace(" ", "  \n"))[:2])

    def test_samples_do_not_raise(self):
        # Sample questions use different wording; they need not classify, but
        # must never hit an unresolved multi-match.
        for r in shared_dataset().sample_requests:
            classify(r.question, strict=True)


class DefaultHandlerTest(unittest.TestCase):
    """The core must not depend on question type: sample questions mostly
    match no pattern and must route to the default handler."""

    def test_unclassified_samples_get_type_none_and_default_handler(self):
        samples = shared_dataset().sample_requests
        results = {r.case_id: classify(r.question) for r in samples}
        none = sorted(c for c, k in results.items() if k.type is None)
        typed = {c: k.type for c, k in results.items() if k.type is not None}
        print(f"\n  samples with type None: {len(none)}/{len(samples)}; classified: {typed}")
        self.assertEqual(len(samples), 37)
        self.assertEqual(len(none), 36)
        self.assertEqual(typed, {"case_24": "creative_compliance"})
        for c in none:
            k = results[c]
            self.assertEqual((k.pass_no, k.pass1, k.pass2, k.resolved_by), (None, (), (), None), c)
            self.assertEqual(handler_key(k), DEFAULT_HANDLER)
        self.assertEqual(handler_key(results["case_24"]), "creative_compliance")

    def test_handler_keys(self):
        self.assertEqual(HANDLER_KEYS[-1], DEFAULT_HANDLER)
        self.assertNotIn(DEFAULT_HANDLER, TYPES)
        self.assertEqual(set(HANDLER_KEYS), set(TYPES) | {DEFAULT_HANDLER})

    def test_core_modules_do_not_import_rules(self):
        """Core modules must not see the question type."""
        import agent.audit, agent.extract, agent.limits, agent.loader, agent.measurement
        import agent.metrics, agent.retrieval
        for mod in (agent.loader, agent.retrieval, agent.limits, agent.measurement,
                    agent.extract, agent.audit, agent.metrics):
            src = Path(mod.__file__).read_text(encoding="utf-8")
            self.assertNotRegex(src, r"\bfrom \.rules\b|\bimport rules\b|\bagent\.rules\b|"
                                     r"\bclassify\(", mod.__name__)

    def test_extract_reexported_from_rules(self):
        import agent.extract, agent.rules
        self.assertIs(agent.rules.extract_reference_delivery_ids,
                      agent.extract.extract_reference_delivery_ids)


if __name__ == "__main__":
    print(report(classify_all()))
    unittest.main()
