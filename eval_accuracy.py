#!/usr/bin/env python3
"""
Leave-one-out accuracy benchmark for the classifier.

Uses the labelled example tickets in taxonomy.json as ground truth: each one is
classified with itself removed from the retrieval memory (so RAG can't just
look the answer up), and the prediction is compared with its labelled
category. Caveats: the examples are short/truncated, and a few labels in the
taxonomy are themselves debatable, so treat the absolute number as a guide for
comparing configurations, not as production accuracy.

Usage:
    python eval_accuracy.py --config A_norag_full --config B_rag_compact
    python eval_accuracy.py --config C_rag_full --limit 60
"""

import argparse
import json
import os
import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from openai import OpenAI

import classify_tickets_csv as c
import rag_memory as rm

CONFIGS = {
    "A_norag_full": dict(block="full", rag=False),
    "B_rag_compact": dict(block="compact", rag=True),
    "C_rag_full": dict(block="full", rag=True),
    "D_full_all_examples": dict(block="full", rag=False, all_examples=True),
}


def examples_section(examples):
    """Every labelled example, grouped by category id, appended to the taxonomy block."""
    by_cat = {}
    for ex in examples:
        by_cat.setdefault(ex["category_id"], []).append(ex["text"])
    lines = ["\nLABELLED EXAMPLES (real past tickets and the category each was filed under):"]
    for cat_id in sorted(by_cat):
        lines.append(f"[{cat_id}]")
        lines.extend(f'- "{t}"' for t in by_cat[cat_id])
    return "\n".join(lines)


def load_examples(taxonomy_path: Path):
    return rm.seed_records(taxonomy_path)


def run_config(name, cfg, examples, ids, leaf, blocks, client, model, workers, extra):
    def one(i):
        ex = examples[i]
        index = None
        if cfg["rag"]:
            index = rm.build_index(SimpleNamespace(records=[r for j, r in enumerate(examples) if j != i]))
        block = blocks[cfg["block"]]
        if cfg.get("all_examples"):
            block += examples_section([r for j, r in enumerate(examples) if j != i])
        r = c.classify_ticket(client, model, block, ex["text"], ids, index, 5, **extra)
        return i, r

    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(one, range(len(examples))))

    rows = []
    for i, r in results:
        truth = examples[i]["category_id"]
        pred = r["category_id"]
        rows.append({
            "truth": truth, "pred": pred, "alt": r.get("alternative_category_id", ""), "conf": r["confidence"], "correct": pred == truth,
            "group_correct": bool(pred in leaf) and leaf[pred]["parent_id"] == leaf[truth]["parent_id"],
            "invalid": pred not in leaf, "text": examples[i]["text"][:100],
            "pt": r["usage"]["prompt_tokens"], "ct": r["usage"]["completion_tokens"],
        })

    n = len(rows)
    acc = sum(r["correct"] for r in rows) / n
    print(f"\n===== {name} (n={n}) =====")
    print(f"exact-leaf accuracy : {acc:.1%}")
    print(f"top-2 accuracy      : {sum(r['correct'] or r['alt'] == r['truth'] for r in rows) / n:.1%}  (answer or runner-up matches the label)")
    print(f"same-group accuracy : {sum(r['group_correct'] for r in rows) / n:.1%}")
    print(f"invalid/blank ids   : {sum(r['invalid'] for r in rows)}")
    ok = [r["conf"] for r in rows if r["correct"]]
    bad = [r["conf"] for r in rows if not r["correct"]]
    print(f"mean confidence     : correct {sum(ok) / max(1, len(ok)):.2f} | wrong {sum(bad) / max(1, len(bad)):.2f}")
    hi = [r for r in rows if r["conf"] >= 0.9]
    print(f"conf>=0.9           : {len(hi)} answers, {sum(r['correct'] for r in hi) / max(1, len(hi)):.1%} correct")
    print("top confusions (truth -> predicted):", Counter((r["truth"], r["pred"]) for r in rows if not r["correct"]).most_common(6))
    pt, ct = sum(r["pt"] for r in rows), sum(r["ct"] for r in rows)
    pricing = c.fetch_model_pricing(model)
    cost = f"${pt * pricing['prompt'] + ct * pricing['completion']:.3f}" if pricing else "n/a"
    print(f"tokens/ticket       : {pt / n:.0f} prompt | total cost {cost}")
    return rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--config", action="append", choices=list(CONFIGS), required=True)
    p.add_argument("--limit", type=int, default=None, help="Random sample size (default: all)")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--model", default=c.DEFAULT_MODEL)
    p.add_argument("--min-similarity", type=float, default=None)
    p.add_argument("--save", default=None, help="Write per-example results JSON here")
    args = p.parse_args()

    tax = Path(c.DEFAULT_TAXONOMY_PATH)
    ids, leaf, full_block, compact_block = c.load_taxonomy(tax)
    examples = load_examples(tax)
    random.Random(0).shuffle(examples)
    if args.limit:
        examples = examples[: args.limit]

    client = OpenAI(base_url=c.OPENROUTER_BASE_URL, api_key=os.environ["OPENROUTER_API_KEY"])
    extra = {} if args.min_similarity is None else {"min_similarity": args.min_similarity}
    out = {}
    for name in args.config:
        out[name] = run_config(name, CONFIGS[name], examples, ids, leaf, {"full": full_block, "compact": compact_block},
                               client, args.model, args.workers, extra)
    if args.save:
        Path(args.save).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
