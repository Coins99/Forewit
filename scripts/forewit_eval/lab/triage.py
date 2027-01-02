"""Chronological, synthetic shadow routing. Neither path owns a body reader or transport."""

import csv
import random
import tomllib
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from threadpoolctl import threadpool_limits

from mailbrief.domain.messages import (
    EmailContact,
    MessageImportance,
    NormalizedMessage,
    ProviderKind,
    RankedMessage,
    SenderHistory,
)
from mailbrief.services.ranking import (
    SENDER_HISTORY_DAYS,
    RankSignals,
    rank_messages,
    review_shortlist,
    sender_signals,
)
from scripts.forewit_eval.frozen_retrieval import OWNER
from tests.factories import make_message

from .common import HERE, Report, Timer

HEADS = ("action", "deadline", "tracked")
LIMIT = 3
BATCH = 5
START = {
    "train": datetime(2026, 11, 1, 4, 55, tzinfo=UTC),
    "development": datetime(2026, 12, 1, 4, 55, tzinfo=UTC),
    "holdout": datetime(2027, 1, 2, 4, 55, tzinfo=UTC),
}


@dataclass(frozen=True)
class Example:
    message: NormalizedMessage
    linked: bool
    labels: str

    @property
    def key(self) -> str:
        return str(self.message.provider_message_id)

    def features(self) -> str:
        msg = self.message
        metadata = [
            key
            for key, present in (
                ("islinked", self.linked),
                ("isstarred", msg.is_starred),
                ("unread", not msg.is_read),
                ("direct", bool(msg.to_recipients)),
                ("file", msg.has_attachments),
            )
            if present
        ]
        return " ".join([msg.subject, msg.body_preview, *metadata])


def samples(*, second_review: bool = False) -> dict[str, list[Example]]:
    """Two observations per thread at 23:55 and 00:05 Toronto (January holdout)."""
    with (HERE / "streams.tsv").open(encoding="utf-8") as file:
        records = list(csv.DictReader(file, delimiter="\t"))
    protocol = tomllib.loads((HERE.parent / "retrieval.toml").read_text("utf-8"))
    test = [r for r in records if r["split"] == "holdout"]
    if Counter(r["slice"] for r in test) != protocol["sequences"]:
        raise ValueError("Holdout slices changed")
    if second_review:
        # The reviewer labeled the first three heads in file order, before shuffling.
        with (HERE / "review.tsv").open(encoding="utf-8") as file:
            reviews = csv.DictReader(file, delimiter="\t")
            for i, (record, review) in enumerate(zip(test, reviews, strict=True), 1):
                if int(review["index"]) != i:
                    raise ValueError("Review does not align with the holdout")
                for field in ("first", "second"):
                    record[field] = review[field] + record[field][3:]
    if len({r["subject"] for r in records}) != len(records):
        raise ValueError("Repeated thread")
    seen: set[str] = set()
    parts: dict[str, list[Example]] = {}
    for part, start in START.items():
        examples: list[Example] = []
        threads = [r for r in records if r["split"] == part]
        if not threads or len(threads) % BATCH:
            raise ValueError("Incomplete synthetic batch")
        random.Random(217).shuffle(threads)
        for index, row in enumerate(threads):
            thread = f"{part}-{index}"
            for step, field in enumerate(("first", "second")):
                labels, preview = row[field].split(" ", 1)
                if (
                    len(labels) != 4
                    or not set(labels) <= {"0", "1", "?"}
                    or len(preview) > 160
                    or preview in seen
                    or row["task"] not in {"open", "waiting", "none"}
                    or (labels[2] == "1" and row["task"] == "none")
                ):
                    raise ValueError(f"Invalid fixture: {thread} {step}")
                seen.add(preview)
                received = start + timedelta(days=index // BATCH, minutes=10 * step)
                # Hold all sender identities outside other splits. Metadata depends
                # only on order, never on labels or the disposition of a later reply.
                sender = EmailContact(address=f"{thread}@synthetic.invalid")
                msg = make_message(
                    provider=ProviderKind.GMAIL,
                    provider_account_id=OWNER,
                    provider_message_id=f"{thread}-{step}",
                    internet_message_id=f"<{thread}-{step}@synthetic.invalid>",
                    conversation_id=thread,
                    sender=sender,
                    subject=row["subject"],
                    received_at_utc=received,
                    importance=MessageImportance.NORMAL,
                    to_recipients=(EmailContact(address=OWNER),) if index % 3 else (),
                    is_read=(index + step) % 4 == 1,
                    is_starred=(index + step) % 11 == 0,
                    has_attachments=(index + step) % 5 == 0,
                    body_preview=preview,
                )
                examples.append(Example(msg, row["task"] != "none", labels))
        parts[part] = sorted(examples, key=lambda e: e.message.received_at_utc)
    return parts


def predictions(parts: dict[str, list[Example]]) -> tuple[dict[str, list[float]], Report]:
    """Choose L2 strength on development Brier loss. Never fit on holdout text."""
    vectorizer = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True)
    train, dev, test = (parts[part] for part in START)
    x = vectorizer.fit_transform([e.features() for e in train])
    y = vectorizer.transform([e.features() for e in dev])
    z = vectorizer.transform([e.features() for e in test])
    scores: dict[str, list[float]] = {e.key: [] for e in test}
    calibration: Report = {}
    for head, name in enumerate(HEADS):

        def known(rows: list[Example], h: int = head) -> tuple[list[int], list[int]]:
            indices = [i for i, e in enumerate(rows) if e.labels[h] != "?"]
            return indices, [int(rows[i].labels[h]) for i in indices]

        fit, labels = known(train)
        valid, truth = known(dev)
        candidates = []
        for strength in (0.5, 2.0, 8.0):
            model = LogisticRegression(alpha=1.0 / strength, max_iter=300).fit(x[fit], labels)
            probs = model.predict_proba(y[valid])[:, 1]
            candidates.append((float(np.mean((probs - truth) ** 2)), strength, model))
        loss, chosen, model = min(candidates, key=lambda c: c[:2])
        probabilities = model.predict_proba(z)[:, 1]
        for example, probability in zip(test, probabilities, strict=True):
            scores[example.key].append(float(probability))
        valid, truth = known(test)
        calibration[name] = {
            "train_n": len(labels),
            "dev_n": len(probs),
            "dev_brier": round(loss, 4),
            "C": chosen,
            "n": len(truth),
            "positives": sum(truth),
            "unknown": len(test) - len(truth),
            "brier": round(float(np.mean((probabilities[valid] - truth) ** 2)), 4),
            "mean_prediction": round(float(np.mean(probabilities[valid])), 4),
        }
    return scores, calibration


def signal_at(batch: Sequence[Example]) -> RankSignals:
    """Apply only earlier, still-relevant synthetic feedback via production rules."""
    now = batch[0].message.received_at_utc
    feedback = [
        (now - timedelta(days=1), 0, SenderHistory(wanted=1)),
        (now - timedelta(days=14), 1, SenderHistory(skipped=2)),
        (now - timedelta(days=120), 2, SenderHistory(wanted=2)),
        (now + timedelta(hours=1), 3, SenderHistory(wanted=2)),
    ]
    history = {
        batch[i].message.sender.address: counts
        for when, i, counts in feedback
        if now - timedelta(days=SENDER_HISTORY_DAYS) <= when < now
    }
    return RankSignals(senders=sender_signals(history))


def batches(examples: list[Example]) -> Iterator[tuple[list[Example], list[RankedMessage]]]:
    for i in range(0, len(examples), BATCH):
        batch = examples[i : i + BATCH]
        now = batch[-1].message.received_at_utc
        tracked = {
            str(e.message.conversation_id): now - timedelta(days=2) for e in batch if e.linked
        }
        yield (
            batch,
            rank_messages(
                [e.message for e in batch],
                user_email=OWNER,
                now_utc=now,
                tracked=tracked,
                signals=signal_at(batch),
            ),
        )


def shadow(item: RankedMessage, scores: list[float], linked: bool) -> RankedMessage:
    """Bounded additive simulation. A negative action head cannot veto a change."""
    action, deadline, change = scores
    confidence = max(action, deadline, change if linked else 0.0)
    return item.model_copy(update={"score": item.score + round(30 * max(confidence - 0.5, 0))})


def replay(examples: list[Example], scores: dict[str, list[float]]) -> Report:
    totals: dict[str, Counter[str]] = {"rules": Counter(), "shadow": Counter()}
    changed: Counter[str] = Counter()
    severe: list[str] = []
    unknown_removed: list[str] = []
    unknown_added: list[str] = []
    deltas: list[int] = []
    for n, (batch, ranked) in enumerate(batches(examples)):
        codes = [e.key for e in batch]
        denied = frozenset(codes[:1] if n % 5 == 0 else ())
        declined = frozenset(codes[1:2] if n % 5 == 1 else ())
        excluded = tuple(codes[2:3] if n % 5 == 2 else ())
        included = tuple(codes[3:4] if n % 5 == 3 else ())
        carried = tuple(codes[4:] if n % 5 == 4 else ())
        allowed = set(codes) - denied - declined - set(excluded)
        adjusted = [
            shadow(item, scores[e.key], e.linked) for item, e in zip(ranked, batch, strict=True)
        ]
        useful = {e.key for e in batch if "1" in e.labels[:3]} & allowed
        uncertain = {e.key for e in batch if "?" in e.labels[:3] and "1" not in e.labels[:3]}
        urgent = {e.key for e in batch if e.labels[3] == "1"} & allowed
        tracked = {e.key for e in batch if e.labels[2] == "1"} & allowed
        selected: dict[str, set[str]] = {}
        for method, items in (("rules", ranked), ("shadow", adjusted)):
            picks = review_shortlist(
                items,
                limit=LIMIT,
                blocked=denied,
                declined=declined,
                carried=carried,
                include_ids=included,
                exclude_ids=excluded,
            )
            ids = {r.message.provider_message_id for r in picks}
            if not set(included + carried) <= ids <= allowed or len(ids) > LIMIT:
                raise ValueError("Policy mismatch")
            selected[method] = ids
            counts = totals[method]
            counts["windows"] += 1
            counts["reviewed"] += len(ids)
            counts["judged"] += len(ids - uncertain)
            counts["useful"] += len(ids & useful)
            counts["urgent_hits"] += len(ids & urgent)
            counts["urgent_n"] += len(urgent)
            counts["tracked_hits"] += len(ids & tracked)
            counts["tracked_n"] += len(tracked)
        removed = selected["rules"] - selected["shadow"]
        added = selected["shadow"] - selected["rules"]
        changed["changed_windows"] += int(bool(removed or added))
        changed["useful_demotions"] += len(removed & useful)
        changed["useful_promotions"] += len(added & useful)
        severe.extend(sorted(removed & (tracked | urgent)))
        unknown_removed.extend(sorted(removed & uncertain))
        unknown_added.extend(sorted(added & uncertain))
        deltas.append(len(added & useful) - len(removed & useful))
    # Two successive windows involve the same five threads. Bootstrap whole groups.
    pairs = np.array(deltas).reshape(-1, 2).mean(axis=1)
    draws = np.random.default_rng(217).choice(pairs, size=(2000, len(pairs))).mean(axis=1)
    result: Report = {}
    for method, counts in totals.items():
        result[method] = {
            **counts,
            "precision_at_limit": round(counts["useful"] / counts["judged"], 4),
            "useful_per_window": counts["useful"] / counts["windows"],
        }
    return {
        **result,
        **changed,
        "new_critical_misses": severe,
        "uncertain_removed": unknown_removed,
        "uncertain_added": unknown_added,
        "possible_useful_delta": [
            sum(deltas) - len(unknown_removed),
            sum(deltas) + len(unknown_added),
        ],
        "paired_useful_per_window_95": np.round(np.quantile(draws, [0.025, 0.975]), 4).tolist(),
        # All messages are new. Synthetic policy flags cannot demonstrate reuse or savings.
        "estimated_messages_avoided": None,
    }


def run() -> Report:
    timer = Timer()
    parts = samples()
    with threadpool_limits(limits=1):
        scores, metrics = predictions(parts)
    test = parts["holdout"]
    clarification = [replace(e, labels="1000") if e.key == "holdout-34-1" else e for e in test]
    return {
        "mode": "selector stress test only",
        "limit": LIMIT,
        "threads": {key: len(rows) // 2 for key, rows in parts.items()},
        "heads": metrics,
        "arrivals": len(test),
        "unique_messages": len({e.key for e in test}),
        "selection": replay(test, scores),
        "sensitivity": {
            "clarification_action": replay(clarification, scores),
            "second_review": replay(samples(second_review=True)["holdout"], scores),
        },
        **timer.report(),
    }
