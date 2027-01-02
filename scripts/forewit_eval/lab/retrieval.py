"""Compare saved-mail rankers on the frozen synthetic projection. No model downloads."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

import numpy as np
from numpy.typing import NDArray
from sklearn.decomposition import TruncatedSVD
from sklearn.feature_extraction.text import TfidfVectorizer
from threadpoolctl import threadpool_limits

from mailbrief.domain.search import SearchKind, query_terms
from mailbrief.ports.related import MailScope
from mailbrief.services.search import SearchService
from mailbrief.storage.database import Database
from scripts.forewit_eval.frozen_retrieval import (
    OWNER,
    SCOPE,
    Rankings,
    _interval,
    load,
    replay,
    summarize,
)

from .common import HERE, Report, Timer

type Matrix = NDArray[np.float32]
K = 20
MODELS = {
    "minilm": "sentence-transformers/all-MiniLM-L6-v2",
    "e5": "intfloat/multilingual-e5-small",
}
# Written from GROUPS in the old 40-query development diagnostic only.
ALIASES = {
    "broadband": "internet",
    "bill": "invoice",
    "apartment": "lease",
    "contract": "lease",
    "pay": "salary",
    "raise": "compensation",
    "scrapped": "cancelled",
    "lodging": "hotel",
    "shipment": "delivery",
    "patch": "code",
    "rescheduled": "moved",
}


class Encoder(Protocol):
    def encode(self, texts: list[str], *, query: bool) -> Matrix: ...


class Latent:
    """Unsupervised control, fit on indexed text alone. No transformer weights."""

    def __init__(self, texts: list[str]) -> None:
        self.words = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5))
        self.projection = TruncatedSVD(n_components=32, random_state=217)
        self.projection.fit(self.words.fit_transform(texts))

    def encode(self, texts: list[str], *, query: bool) -> Matrix:
        return np.asarray(self.projection.transform(self.words.transform(texts)), dtype=np.float32)


def checked_files(folder: Path, family: str) -> Report:
    """Require an explicit local receipt for a trusted, single-file ONNX export."""
    receipt: Report = json.loads((folder / "receipt.json").read_text("utf-8"))
    if receipt["model"] != MODELS[family] or not re.fullmatch("[0-9a-f]{40}", receipt["revision"]):
        raise ValueError("Unexpected local model or revision")
    for name in ("tokenizer.json", "model.onnx"):
        with (folder / name).open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != receipt[name]:
                raise ValueError("Encoder receipt mismatch")
    return {k: receipt[k] for k in ("model", "revision", "model.onnx", "tokenizer.json")}


def prefix(family: str, query: bool) -> str:
    if family == "e5":
        return "query: " if query else "passage: "
    return ""


class Local:
    """Only the optional developer environment imports the CPU inference runtime."""

    def __init__(self, folder: Path, family: str) -> None:
        self.receipt = checked_files(folder, family)
        from onnxruntime import InferenceSession, SessionOptions
        from tokenizers import Tokenizer

        settings = SessionOptions()
        settings.intra_op_num_threads = 1
        settings.inter_op_num_threads = 1
        self.family = family
        self.session = InferenceSession(
            str(folder / "model.onnx"), settings, providers=["CPUExecutionProvider"]
        )
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=256 if family == "minilm" else 512)
        self.tokenizer.enable_padding(pad_id=0 if family == "minilm" else 1)

    def encode(self, texts: list[str], *, query: bool) -> Matrix:
        result: list[Matrix] = []
        for start in range(0, len(texts), 8):
            batch = self.tokenizer.encode_batch(
                [prefix(self.family, query) + text for text in texts[start : start + 8]]
            )
            features = {
                "input_ids": np.array([item.ids for item in batch], dtype=np.int64),
                "attention_mask": np.array([item.attention_mask for item in batch], dtype=np.int64),
                "token_type_ids": np.array([item.type_ids for item in batch], dtype=np.int64),
            }
            inputs = {item.name: features[item.name] for item in self.session.get_inputs()}
            tokens = self.session.run(["last_hidden_state"], inputs)[0]
            mask = features["attention_mask"][:, :, None].astype(np.float32)
            if tokens.shape != (*mask.shape[:2], 384):
                raise ValueError("Unsupported encoder output")
            result.append((tokens * mask).sum(axis=1) / mask.sum(axis=1))
        return np.vstack(result).astype(np.float32)


def normalized(values: Matrix, rows: int) -> Matrix:
    if values.ndim != 2 or len(values) != rows or not np.isfinite(values).all():
        raise ValueError("Invalid embedding matrix")
    lengths = np.linalg.norm(values, axis=1, keepdims=True)
    return np.divide(values, lengths, out=np.zeros_like(values), where=lengths > 0)


def projection(message: Report, chars: int) -> str:
    if chars not in (80, 160):
        raise ValueError("Unapproved preview length")
    return "\n".join(
        (
            message["subject"],
            message["sender"],
            message["sender_address"],
            message["preview"][:chars],
        )
    )


class Index:
    """One immutable generation of the verified, single-account synthetic Gmail set."""

    def __init__(self, scope: MailScope, mail: dict[str, str], encoder: Encoder) -> None:
        self.scope = scope
        self.keys = list(mail)
        self.encoder = encoder
        self.matrix = normalized(encoder.encode(list(mail.values()), query=False), len(mail))

    def find(self, scope: MailScope, text: str) -> list[str]:
        if scope != self.scope or not query_terms(text):
            return []
        query = normalized(self.encoder.encode([text], query=True), 1)[0]
        if not query.any():
            return []
        scores = self.matrix @ query
        return [self.keys[i] for i in np.argsort(-scores, kind="stable")[:K]]


def fuse(exact: list[str], lists: Sequence[list[str]], threads: dict[str, str]) -> list[str]:
    """Protect literal hits, sum 1-based reciprocal ranks and defer repeated threads."""
    scores: dict[str, float] = defaultdict(float)
    for candidates in lists:
        eligible = dict.fromkeys(key for key in candidates if key in threads)
        for rank, key in enumerate(list(eligible)[:K], start=1):
            scores[key] += 1.0 / (60 + rank)
    pinned = list(dict.fromkeys(key for key in exact if key in threads))[:K]
    result = pinned.copy()
    seen = {threads[key] for key in pinned}
    deferred: list[str] = []
    for key in sorted(scores, key=scores.__getitem__, reverse=True):
        if key not in pinned:
            (deferred if threads[key] in seen else result).append(key)
            seen.add(threads[key])
    return (result + deferred)[:K]


def expanded(text: str) -> str | None:
    terms = query_terms(text)
    aliases = [ALIASES.get(w.lower(), w) for w in terms]
    return None if aliases == list(terms) else " ".join(aliases)


async def lexical(
    messages: list[Report], queries: dict[str, str], chars: int
) -> tuple[Rankings, dict[str, float], dict[str, str | None]]:
    """Reuse the hash-pinned product replay, then time the SQL path once per query."""
    alternatives = {k: q for k, text in queries.items() if (q := expanded(text))}
    combined = {**queries, **{"alias_" + key: q for key, q in alternatives.items()}}
    threads = {m["id"]: m["thread"] for m in messages}
    timings = {}
    choices: dict[str, str | None] = {}
    with TemporaryDirectory(prefix="forewit-offline-") as folder:
        path = Path(folder) / "fixture.sqlite"
        database = Database.from_path(path)
        try:
            await database.create_schema_for_tests()
            async with database.session() as session:
                ranks = await replay(session, path, messages, combined, chars)
                search = SearchService(session)
                for key, query in queries.items():
                    timer = Timer()
                    result = await search.search(
                        query,
                        account_email=OWNER,
                        provider_account_id=OWNER,
                        related=True,
                        related_row_limit=10_000,
                        limit=K,
                    )
                    timings[key] = timer.ms()
                    row = ranks[key]
                    mail = [item.message_id for item in result.hits if item.kind is SearchKind.MAIL]
                    if mail != row["overlap"]:
                        raise ValueError("SQL replay drift")
                    rewrite = ranks.pop("alias_" + key, None)
                    if alternatives:
                        row["aliases"] = (
                            fuse(row["exact"], [row["overlap"], rewrite["overlap"]], threads)
                            if rewrite is not None
                            else row["overlap"]
                        )
                    exact = set(row["exact"])
                    if rewrite is not None:
                        exact.update(rewrite["exact"])
                    choices[key] = next(iter(exact)) if len(exact) == 1 else None
        finally:
            await database.dispose()
    return ranks, timings, choices


def single_source(choices: dict[str, str | None], expected: dict[str, list[list[str]]]) -> Report:
    """Score a unique all-terms link separately from ranked candidate lists."""
    if choices.keys() != expected.keys():
        raise ValueError("Missing single-source judgment")
    empty = [key for key, groups in expected.items() if not groups]
    selected = {key: value for key, value in choices.items() if value is not None}
    wrong = [key for key, value in selected.items() if [value] not in expected[key]]
    return {
        "selected": selected,
        "wrong": wrong,
        "correct_links": len(selected) - len(wrong),
        "empty_refusals": [sum(key not in selected for key in empty), len(empty)],
        "answerable_refusals": sum(
            bool(groups) and k not in selected for k, groups in expected.items()
        ),
    }


async def alias_slice() -> Report:
    """Run independently judged questions on a separate temporary mailbox."""
    fixture = json.loads((HERE / "aliases.json").read_text("utf-8"))
    queries = fixture["questions"]
    messages = [
        {
            "id": key,
            "thread": key,
            "received_utc": f"2027-02-01T10:{i:02d}:00Z",
            "sender": sender,
            "sender_address": f"{key}@synthetic.invalid",
            "subject": subject,
            "preview": preview,
        }
        for i, (key, (sender, subject, preview)) in enumerate(fixture["mail"].items())
    ]
    ranks, _, choices = await lexical(messages, queries, 160)
    labels = json.loads((HERE / "alias_labels.json").read_text("utf-8"))
    if any(target and target not in fixture["mail"] for target in labels.values()):
        raise ValueError("Unknown alias target")
    targets = {key: [[value]] if value else [] for key, value in labels.items()}
    return {
        "expansions": sum(expanded(query) is not None for query in queries.values()),
        "questions": len(queries),
        "methods": {
            method: {
                "hit_at_5": sum(target in ranks[key][method][:5] for key, target in labels.items()),
                "answerable": sum(bool(value) for value in labels.values()),
                "empty_with_hits": sum(bool(ranks[k][method]) for k, v in labels.items() if not v),
            }
            for method in ("overlap", "aliases")
        },
        "single_source": single_source(choices, targets),
    }


def diagnostics(ranks: Rankings, labels: dict[str, Report], method: str) -> Report:
    totals = summarize(ranks, labels, method)
    differences: dict[str, list[int]] = defaultdict(list)
    wins: list[str] = []
    losses: list[str] = []
    multi: Counter[str] = Counter()
    for key, row in labels.items():
        groups = row["accepted_source_sets"]
        if not groups:
            continue
        wanted = {source for group in groups for source in group}
        actual, baseline = ranks[key][method], ranks[key]["overlap"]
        diff = int(bool(wanted.intersection(actual[:5]))) - int(
            bool(wanted.intersection(baseline[:5]))
        )
        if diff:
            (wins if diff > 0 else losses).append(key)
        differences[row["thread_cluster"]].append(diff)
        if row["tags"]["multiple_sources"]:
            multi["sources"] += len(wanted)
            multi["returned"] += len(wanted.intersection(actual))
            multi["queries"] += 1
            multi["complete"] += int(any(set(group) <= set(actual) for group in groups))
    return {
        "hit_at_5": totals.get("hit_at_5", 0),
        "answerable": totals["queries"],
        "by_slice": {
            part: [counts["hit_at_5"], counts["queries"]]
            for part, counts in totals["slices"].items()
        },
        "recall_at_20": [totals["sources_returned"], totals["sources"]],
        "complete_at_20": totals["all_required_at_20"],
        "multiple_at_20": multi,
        "empty_with_hits": [totals["empty_with_results"], totals["empty_queries"]],
        "wins_vs_sql": wins,
        "losses_vs_sql": losses,
        "protected_losses": [
            k for k in losses if labels[k]["primary_slice"] in ("identifiers", "fragments")
        ],
        "paired_delta_pp_95_vs_sql": _interval(differences),
    }


def compare(
    ranks: Rankings,
    messages: list[Report],
    queries: dict[str, str],
    timings: dict[str, float],
    chars: int,
    family: str,
    folder: Path | None,
) -> Report:
    timer = Timer()
    texts = {m["id"]: projection(m, chars) for m in messages}
    threads = {m["id"]: m["thread"] for m in messages}
    encoder: Encoder
    details: Report = {}
    if folder is None:
        encoder = Latent(list(texts.values()))
    else:
        encoder = Local(folder, family)
        details["receipt"] = encoder.receipt
    details["encoder_setup_ms"] = timer.ms()
    build = Timer()
    index = Index(SCOPE, texts, encoder)
    details["index_ms"] = build.ms()
    details["vectors_bytes"] = index.matrix.nbytes
    latency = []
    rows = {}
    for key, query in queries.items():
        row = ranks[key]
        sample = Timer()
        dense = index.find(SCOPE, query)
        hybrid = fuse(row["exact"], [row["overlap"], dense], threads)
        latency.append(timings[key] + sample.ms())
        rows[key] = {family: dense, family + "_fusion": hybrid}
    # Publish a whole comparison only after every query has succeeded.
    for key, results in rows.items():
        ranks[key].update(results)
    details["combined_p95_ms"] = round(float(np.percentile(latency, 95)), 3)
    return {**details, **timer.report()}


async def run(models: dict[str, Path | None]) -> list[Report]:
    messages, queries, labels = load()
    reports = []
    with threadpool_limits(limits=1):
        for chars in (80, 160):
            timer = Timer()
            ranks, timings, choices = await lexical(messages, queries, chars)
            expansions = sum(expanded(query) is not None for query in queries.values())
            runtime: Report = {
                "sql_p95_ms": round(float(np.percentile(list(timings.values()), 95)), 3)
            }
            for family, folder in models.items():
                if family != "lsa" and folder is None:
                    runtime[family] = "no local export supplied"
                    continue
                try:
                    runtime[family] = compare(
                        ranks, messages, queries, timings, chars, family, folder
                    )
                except Exception as error:
                    if family == "lsa":
                        raise
                    runtime[family] = {"unavailable": type(error).__name__}
            reports.append(
                {
                    "preview_chars": chars,
                    "alias_expansions": expansions,
                    "alias_status": "exercised" if expansions else "unexercised",
                    "questions": len(queries),
                    "single_source": single_source(
                        choices, {k: label["accepted_source_sets"] for k, label in labels.items()}
                    ),
                    "methods": {
                        method: diagnostics(ranks, labels, method)
                        for method in next(iter(ranks.values()))
                    },
                    "runtime": runtime,
                    **timer.report(),
                }
            )
    return reports
