"""Offline lab tests. No installed weights or model downloads required."""

import asyncio
import csv
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np

from mailbrief.ports.related import MailScope

from . import retrieval, triage
from .common import HERE, verify


class FakeEncoder:
    def encode(self, texts: list[str], *, query: bool) -> retrieval.Matrix:
        # The longer vector should lose after normalization.
        return np.array([[1, 0]] if query else [[30, 40], [1, 0]], dtype=np.float32)


class RetrievalTest(unittest.TestCase):
    def test_frozen_search_regressions(self) -> None:
        verify()
        short, full = asyncio.run(retrieval.run({"lsa": None}))
        for run in (short, full):
            self.assertEqual(run["alias_expansions"], 0)
            self.assertEqual(run["alias_status"], "unexercised")
            self.assertNotIn("aliases", run["methods"])
            self.assertEqual(run["single_source"]["empty_refusals"], [15, 15])
            self.assertFalse(run["single_source"]["wrong"])
            self.assertFalse(run["methods"]["lsa_fusion"]["protected_losses"])
        self.assertEqual(full["methods"]["overlap"]["hit_at_5"], 68)
        fused = full["methods"]["lsa_fusion"]
        self.assertEqual(fused["by_slice"]["identifiers"], [15, 15])
        self.assertEqual(fused["by_slice"]["fragments"], [15, 15])
        self.assertEqual(fused["by_slice"]["paraphrases"], [12, 25])

    def test_exercised_aliases_and_refusals(self) -> None:
        verify()
        report = asyncio.run(retrieval.alias_slice())
        self.assertEqual(report["expansions"], 14)
        self.assertEqual(report["methods"]["overlap"]["hit_at_5"], 8)
        self.assertEqual(report["methods"]["aliases"]["hit_at_5"], 9)
        expected = json.loads((HERE / "alias_labels.json").read_text("utf-8"))
        decision = report["single_source"]
        self.assertEqual(decision["selected"], {k: v for k, v in expected.items() if v})
        self.assertEqual(decision["empty_refusals"], [5, 5])
        self.assertEqual(decision["wrong"], [])

    def test_single_source_rejects_wrong_or_partial_support(self) -> None:
        score = retrieval.single_source(
            {"one": "b", "both": "a", "empty": "b"},
            {"one": [["a"]], "both": [["a", "b"]], "empty": []},
        )
        self.assertEqual(score["wrong"], ["one", "both", "empty"])
        self.assertEqual(score["empty_refusals"], [0, 1])
        self.assertEqual(score["correct_links"], 0)

    def test_projection(self) -> None:
        message = {
            "subject": "s",
            "sender": "name",
            "sender_address": "address",
            "preview": "a" * 200,
            "body": "private",
            "attachment": "private",
            "thread": "private",
        }
        self.assertEqual(retrieval.projection(message, 80), "s\nname\naddress\n" + "a" * 80)
        with self.assertRaises(ValueError):
            retrieval.projection(message, 200)

    def test_dot_product_scope(self) -> None:
        scope = MailScope("dataset", "account", "owner")
        index = retrieval.Index(scope, {"a": "x", "b": "y"}, FakeEncoder())
        self.assertEqual(index.find(scope, "demo"), ["b", "a"])
        self.assertEqual(index.find(scope, ""), [])
        self.assertEqual(index.find(replace(scope, provider_account_id="other"), "demo"), [])
        self.assertEqual(index.find(replace(scope, dataset="new"), "demo"), [])
        with self.assertRaises(ValueError):
            retrieval.normalized(np.array([[np.nan]], dtype=np.float32), 1)
        self.assertFalse(retrieval.normalized(np.zeros((1, 2), dtype=np.float32), 1).any())

    def test_fusion_pins_deduplicates_and_defers(self) -> None:
        threads = {"literal": "a", "repeat": "a", "both": "b", "first": "c"}
        self.assertEqual(
            retrieval.fuse(
                ["literal"],
                [["first", "first", "repeat", "both", "other"], ["both", "repeat"]],
                threads,
            ),
            ["literal", "both", "first", "repeat"],
        )
        ids = [str(i) for i in range(24)]
        self.assertEqual(retrieval.fuse([], [ids], {k: k for k in ids}), ids[:20])
        self.assertEqual(retrieval.expanded("broadband bill"), "internet invoice")
        self.assertIsNone(retrieval.expanded("XYZ"))

    def test_model_files_are_bound_to_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = {"model": retrieval.MODELS["minilm"], "revision": "0" * 40}
            for name in ("model.onnx", "tokenizer.json"):
                (root / name).write_bytes(b"fixture")
                receipt[name] = hashlib.sha256(b"fixture").hexdigest()
            (root / "receipt.json").write_text(json.dumps(receipt), "utf-8")
            self.assertEqual(retrieval.checked_files(root, "minilm"), receipt)
            with self.assertRaises(ValueError):
                retrieval.checked_files(root, "e5")
            (root / "model.onnx").write_bytes(b"changed")
            with self.assertRaises(ValueError):
                retrieval.checked_files(root, "minilm")

    def test_e5_pooling_excludes_padding(self) -> None:
        model = object.__new__(retrieval.Local)
        model.family = "e5"
        model.tokenizer = Mock()
        model.tokenizer.encode_batch.return_value = [
            SimpleNamespace(ids=[1, 2, 0], attention_mask=[1, 1, 0], type_ids=[0, 0, 0])
        ]
        model.session = Mock()
        model.session.get_inputs.return_value = [SimpleNamespace(name="input_ids")]
        data = np.repeat(np.array([[[1.0], [3.0], [90.0]]]), 384, axis=2)
        model.session.run.return_value = [data]
        vector = model.encode(["hello"], query=True)
        self.assertEqual(vector.shape, (1, 384))
        self.assertTrue((vector == 2).all())
        model.tokenizer.encode_batch.assert_called_once_with(["query: hello"])
        self.assertEqual(retrieval.prefix("e5", False), "passage: ")
        self.assertEqual(retrieval.prefix("minilm", True), "")


class TriageTest(unittest.TestCase):
    def test_independent_review_denominators(self) -> None:
        root = Path(__file__).parent
        with (root / "streams.tsv").open(encoding="utf-8") as file:
            rows = [r for r in csv.DictReader(file, delimiter="\t") if r["split"] == "holdout"]
        with (root / "review.tsv").open(encoding="utf-8") as file:
            reviews = list(csv.DictReader(file, delimiter="\t"))
        self.assertEqual([int(r["index"]) for r in reviews], list(range(1, 51)))
        pairs = [
            (row[name][:3], review[name])
            for row, review in zip(rows, reviews, strict=True)
            for name in ("first", "second")
        ]
        self.assertTrue(all(len(b) == 3 and set(b) <= set("01?") for _, b in pairs))
        for i, (agreed, total) in enumerate(((95, 97), (98, 99), (96, 97))):
            known = [a[i] == b[i] for a, b in pairs if "?" not in (a[i], b[i])]
            self.assertEqual((sum(known), len(known)), (agreed, total))

    def test_freeze_and_disjoint_splits(self) -> None:
        verify()
        parts = triage.samples()
        self.assertEqual(list(map(len, parts.values())), [60, 20, 100])
        for earlier, later in (("train", "development"), ("development", "holdout")):
            left = parts[earlier]
            right = parts[later]
            self.assertLess(left[-1].message.received_at_utc, right[0].message.received_at_utc)
            self.assertTrue(
                {e.message.sender for e in left}.isdisjoint(e.message.sender for e in right)
            )
            self.assertTrue(
                {e.message.conversation_id for e in left}.isdisjoint(
                    e.message.conversation_id for e in right
                )
            )

    def test_only_arrival_information(self) -> None:
        batch, ranked = next(triage.batches(triage.samples()["holdout"]))
        history = triage.signal_at(batch).senders
        self.assertEqual(set(history), {e.message.sender.address for e in batch[:2]})
        for example in batch:
            self.assertEqual(example.features(), replace(example, labels="????").features())
        original = ranked[0]
        boosted = triage.shadow(original, [0.0, 0.0, 1.0], True)
        self.assertEqual(boosted.score, original.score + 15)
        self.assertEqual(triage.shadow(original, [0.0, 0.0, 1.0], False), original)

    def test_training_and_selector(self) -> None:
        parts = triage.samples()
        scores, heads = triage.predictions(parts)
        self.assertEqual(len(scores), 100)
        self.assertEqual(heads["tracked"]["unknown"], 2)
        self.assertTrue(
            all(len(row) == 3 and min(row) >= 0 and max(row) <= 1 for row in scores.values())
        )
        results = triage.replay(parts["holdout"], scores)
        for key in ("rules", "shadow"):
            self.assertEqual(results[key]["windows"], 20)
            self.assertLessEqual(results[key]["reviewed"], 60)
        zero = triage.replay(parts["holdout"], {k: [0.0, 0.0, 0.0] for k in scores})
        self.assertEqual(zero["rules"], zero["shadow"])
        self.assertEqual(zero["new_critical_misses"], [])

    def test_label_sensitivity_and_new_critical_misses(self) -> None:
        report = triage.run()
        self.assertEqual(report["arrivals"], report["unique_messages"])
        original = report["selection"]
        self.assertEqual(original["uncertain_removed"], ["holdout-34-1"])
        self.assertEqual(original["possible_useful_delta"], [0, 1])
        self.assertEqual(original["rules"]["useful"], 41)
        scenarios = report["sensitivity"]
        self.assertEqual(set(scenarios), {"clarification_action", "second_review"})
        for result in [original, *scenarios.values()]:
            self.assertEqual(result["shadow"]["useful"], 42)
            self.assertEqual(
                result["new_critical_misses"], ["holdout-12-1", "holdout-27-1", "holdout-44-1"]
            )
            self.assertIsNone(result["estimated_messages_avoided"])
        for alternate in scenarios.values():
            self.assertEqual(alternate["rules"]["useful"], 42)
