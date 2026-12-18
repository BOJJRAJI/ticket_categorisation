"""
Local text memory for ticket classification.

Stores taxonomy.json's own worked examples (and, later, human corrections)
as plain (text, category_id) records and retrieves the K most similar ones
for a new ticket via TF-IDF cosine similarity, computed entirely locally.

OpenRouter has no embeddings endpoint (verified against its live model
catalog - no model there exposes one), so rather than pull in a second
provider/API key just for embeddings, retrieval here is lexical (TF-IDF)
instead of semantic. That means OpenRouter remains the only external API
this project talks to. Trade-off: TF-IDF matches shared vocabulary, not
paraphrases - weaker than embeddings on tickets that mean the same thing in
very different words, but workable at this corpus size (a few thousand
short ticket texts) and needs nothing beyond numpy.
"""

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import numpy as np

TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


class TextStore:
    """Flat-file store of {text, category_id, source} records, one per line
    (meta.jsonl). No vectors are persisted - TF-IDF is rebuilt from the raw
    text whenever build_index() is called."""

    def __init__(self, persist_dir: Path):
        persist_dir.mkdir(parents=True, exist_ok=True)
        self._path = persist_dir / "meta.jsonl"
        self._records: list[dict] = []
        if self._path.exists():
            with open(self._path, "r", encoding="utf-8") as f:
                self._records = [json.loads(line) for line in f if line.strip()]

    def count(self) -> int:
        return len(self._records)

    @property
    def records(self) -> list[dict]:
        return self._records

    def add_many(self, records: list[dict]):
        self._records.extend(records)
        self._save()

    def _save(self):
        with open(self._path, "w", encoding="utf-8") as f:
            for r in self._records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")


@dataclass
class Index:
    """Precomputed TF-IDF matrix over a TextStore's current records, built
    once per run so per-ticket retrieval only has to vectorize the query."""

    matrix: np.ndarray  # (n_docs, vocab_size), L2-normalized rows
    vocab: dict
    idf: np.ndarray
    records: list[dict]


def build_index(store: TextStore) -> Index | None:
    records = store.records
    if not records:
        return None

    docs_tokens = [_tokenize(r["text"]) for r in records]
    df = Counter()
    for tokens in docs_tokens:
        df.update(set(tokens))

    n = len(docs_tokens)
    vocab = {term: i for i, term in enumerate(df.keys())}
    idf = np.zeros(len(vocab), dtype=np.float32)
    for term, i in vocab.items():
        idf[i] = math.log((1 + n) / (1 + df[term])) + 1.0

    matrix = np.zeros((n, len(vocab)), dtype=np.float32)
    for row, tokens in enumerate(docs_tokens):
        length = len(tokens) or 1
        for term, cnt in Counter(tokens).items():
            j = vocab.get(term)
            if j is not None:
                matrix[row, j] = (cnt / length) * idf[j]

    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    matrix = matrix / norms

    return Index(matrix=matrix, vocab=vocab, idf=idf, records=records)


def _vectorize(tokens: list[str], vocab: dict, idf: np.ndarray) -> np.ndarray:
    vec = np.zeros(len(vocab), dtype=np.float32)
    length = len(tokens) or 1
    for term, cnt in Counter(tokens).items():
        j = vocab.get(term)
        if j is not None:
            vec[j] = (cnt / length) * idf[j]
    norm = np.linalg.norm(vec)
    if norm > 0:
        vec = vec / norm
    return vec


def seed_if_empty(store: TextStore, taxonomy_path: Path) -> int:
    """Bootstraps the store from taxonomy.json's own examples so retrieval
    has something useful before any real corrections exist. No-op if the
    store already has anything in it (seed or corrections)."""
    if store.count() > 0:
        return 0

    records = seed_records(taxonomy_path)
    if records:
        store.add_many(records)
    return len(records)


def seed_records(taxonomy_path: Path) -> list[dict]:
    with open(taxonomy_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    records = []
    for group in data["categories"]:
        for sub in group.get("subcategories", []):
            for ex in sub.get("examples", []):
                records.append({"text": ex, "category_id": sub["id"], "source": "seed"})
    return records


def retrieve_similar(index: Index | None, ticket_text: str, k: int = 5, min_similarity: float = 0.0) -> list[dict]:
    if index is None or not ticket_text.strip():
        return []
    q_tokens = _tokenize(ticket_text)
    q_vec = _vectorize(q_tokens, index.vocab, index.idf)
    if not np.any(q_vec):
        return []  # ticket shares no vocabulary with the corpus at all

    sims = index.matrix @ q_vec
    top_idx = np.argsort(-sims)[:k]
    return [
        {
            "text": index.records[i]["text"],
            "category_id": index.records[i]["category_id"],
            "source": index.records[i].get("source", "seed"),
            "similarity": float(sims[i]),
        }
        for i in top_idx
        if sims[i] > 0 and sims[i] >= min_similarity
    ]


def add_correction(store: TextStore, ticket_text: str, category_id: str) -> None:
    """Records a human-corrected (text -> category_id) pair immediately, so
    the next run's index (rebuilt from disk) picks it up for retrieval."""
    store.add_many([{"text": ticket_text, "category_id": category_id, "source": "correction"}])
