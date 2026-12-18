#!/usr/bin/env python3
"""
Batch-classify support tickets in a CSV against taxonomy.json, using Gemini
via OpenRouter's OpenAI-compatible SDK. Adds category_id, category_name,
confidence, and reasoning columns and writes the result back to a CSV.

By default, classification is backed by a local text memory (rag_memory.py):
taxonomy.json's own worked examples are seeded into it once, and the K most
similar known examples - by TF-IDF lexical similarity, computed locally, no
extra API - are retrieved per ticket and shown to the model as concrete
precedent, alongside the full compact taxonomy list (so no category is ever
hidden from consideration). Pass --no-rag to fall back to the old design
(full category descriptions, no retrieval).

OpenRouter has no embeddings endpoint, so retrieval here is lexical (TF-IDF)
rather than semantic - this keeps OpenRouter the only external API the
script uses, at some cost to retrieval quality on heavily paraphrased
tickets. See rag_memory.py for the trade-off.

Usage:
    python classify_tickets_csv.py --input tickets.csv --text-column "Ticket Text"

    # Record a human correction (also teaches the local memory):
    python classify_tickets_csv.py --input tickets.csv --text-column "Ticket Text" \\
        --correct-row 42 --correct-category-id G01-S02

    # Also verify "the QA report says I said X but I didn't" disputes against
    # the session audio (ElevenLabs Scribe v2). See audio_check.py.
    python classify_tickets_csv.py --input tickets.csv --text-column "Ticket Text" \\
        --audio-check --session-column "Session ID"

Requires OPENROUTER_API_KEY - in the environment or a .env file. Get one at
https://openrouter.ai/keys. --audio-check also needs ELEVENLABS_API_KEY.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv
from openai import OpenAI

import audio_check
import rag_memory
from llm_utils import OPENROUTER_BASE_URL, extract_json, fetch_model_pricing, make_llm  # noqa: F401 (re-exported for other scripts)

load_dotenv()

DEFAULT_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_TAXONOMY_PATH = Path(__file__).resolve().parent / "taxonomy.json"
DEFAULT_MEMORY_PATH = Path(__file__).resolve().parent / "vector_memory"
COST_LOG_PATH = Path(__file__).resolve().parent / "cost_log.csv"
DEFAULT_AUDIO_DIR = Path(__file__).resolve().parent / "audio_cache"
AUDIO_COLUMNS = ("audio_dispute", "audio_claims", "audio_check_verdict", "audio_check_evidence", "audio_transcript_excerpt", "resolution", "resolution_reason")



def load_taxonomy(path: Path):
    """Returns (category_ids, leaf_index, full_description_block, compact_id_name_block)."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)

    leaf_index = {}
    full_lines = []
    compact_lines = []
    for group in data["categories"]:
        full_lines.append(f"## {group['name']} ({group['id']})")
        compact_lines.append(f"## {group['name']} ({group['id']})")
        for sub in group.get("subcategories", []):
            if sub["id"] in leaf_index:
                raise ValueError(f"Duplicate subcategory id in taxonomy: {sub['id']}")
            entry = dict(sub)
            entry["parent_id"] = group["id"]
            entry["parent_name"] = group["name"]
            leaf_index[sub["id"]] = entry
            full_lines.append(
                f"- id: {sub['id']}\n  name: {sub['name']}\n  description: {sub.get('description', '')}"
            )
            compact_lines.append(f"- id: {sub['id']}, name: {sub['name']}")

    return list(leaf_index.keys()), leaf_index, "\n".join(full_lines), "\n".join(compact_lines)


def build_system_prompt(taxonomy_block: str, fewshot: list[dict] | None = None) -> str:
    fewshot_block = ""
    if fewshot is not None:
        lines = [
            f'- "{ex["text"]}" -> {ex["category_id"]} '
            f'[{"human-corrected, weight heavily" if ex["source"] == "correction" else "seed example"}]'
            for ex in fewshot
        ] or ["(no similar prior examples found)"]
        fewshot_block = (
            "\nSIMILAR PAST EXAMPLES (retrieved because they resemble this ticket; some come from\n"
            "corrected human labels and should be weighted heavily as ground truth):\n" + "\n".join(lines) + "\n"
        )

    return f"""You are a support-ticket intent classifier. Tickets are routed by
subcategory, and each subcategory maps to a specific team, so precision matters
more than picking "close enough."

TAXONOMY (choose exactly one category_id - a subcategory id - from this list):
{taxonomy_block}
{fewshot_block}
RULES:
1. Pick the single best-matching category_id from the taxonomy above. Never invent an id.
2. confidence should reflect your true certainty (0.0-1.0), not be inflated.
3. reasoning should be concise (1-2 sentences), referencing what in the text drove the decision.
4. alternative_category_id is the second most likely id (a different valid id), or null if you are certain.
5. Respond with ONLY a JSON object, no markdown fences, no extra text, exactly matching:
   {{"category_id": "<id>", "alternative_category_id": "<id or null>", "confidence": <0.0-1.0>, "reasoning": "<short reasoning>"}}
"""


def classify_ticket(
    client,
    model,
    taxonomy_block,
    ticket_text,
    category_ids,
    index=None,
    fewshot_k=5,
    max_retries=3,
    min_similarity=0.0,
):
    empty_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    if not ticket_text or not str(ticket_text).strip():
        return {"category_id": "", "alternative_category_id": "", "confidence": 0.0, "reasoning": "empty ticket text", "usage": empty_usage}

    fewshot = None
    if index is not None:
        fewshot = rag_memory.retrieve_similar(index, str(ticket_text), k=fewshot_k, min_similarity=min_similarity)

    system_prompt = build_system_prompt(taxonomy_block, fewshot)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Ticket:\n{ticket_text}"},
    ]

    usage_total = dict(empty_usage)
    last_error = None
    invalid_id = None
    for attempt in range(1, max_retries + 1):
        try:
            completion = client.chat.completions.create(
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0,
            )
        except Exception as e:
            last_error = e
            if attempt < max_retries:
                time.sleep(2 ** attempt)
            continue

        usage = completion.usage
        usage_total["prompt_tokens"] += getattr(usage, "prompt_tokens", 0) or 0
        usage_total["completion_tokens"] += getattr(usage, "completion_tokens", 0) or 0
        raw = completion.choices[0].message.content or ""

        # At temperature 0 an identical retry reproduces the same bad reply, so
        # malformed JSON and invalid ids are re-asked with the problem spelled out.
        try:
            result = extract_json(raw)
        except Exception as e:
            last_error = e
            messages = messages + [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": f"That was not valid JSON ({e}). Reply again with ONLY one valid JSON object."},
            ]
            continue

        category_id = result.get("category_id", "")
        if category_id not in category_ids:
            invalid_id = category_id
            messages = messages + [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": f'"{category_id}" is not a valid category_id. Answer again using exactly one id that appears in the TAXONOMY list.'},
            ]
            continue

        alternative = result.get("alternative_category_id")
        if alternative not in category_ids or alternative == category_id:
            alternative = ""
        return {
            "category_id": category_id,
            "alternative_category_id": alternative,
            "confidence": float(result.get("confidence", 0.0) or 0.0),
            "reasoning": result.get("reasoning", ""),
            "usage": usage_total,
        }

    # Blank id keeps the row pending, so the next run retries it.
    reason = f"[model kept returning invalid category_id '{invalid_id}']" if invalid_id is not None else f"[error after {max_retries} attempts] {last_error}"
    return {"category_id": "", "alternative_category_id": "", "confidence": 0.0, "reasoning": reason, "usage": usage_total}


def atomic_save(df: pd.DataFrame, path: Path):
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, path)


def log_run_cost(model: str, rows_classified: int, prompt_tokens: int, completion_tokens: int, estimated_cost):
    is_new = not COST_LOG_PATH.exists()
    with open(COST_LOG_PATH, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(["timestamp_utc", "model", "rows_classified", "prompt_tokens", "completion_tokens", "estimated_cost_usd"])
        writer.writerow([
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            model,
            rows_classified,
            prompt_tokens,
            completion_tokens,
            f"{estimated_cost:.6f}" if estimated_cost is not None else "",
        ])


def run_audio_phase(df, args, llm, elevenlabs_key, output_path):
    """Screens tickets for 'the QA report says I said X but I didn't' disputes,
    then checks each disputed claim against a Scribe v2 transcript of the
    session audio. Returns LLM token usage for the cost log."""
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    audio_dir = Path(args.audio_dir)

    to_detect = [i for i in df.index if not df.at[i, "audio_dispute"].strip() and str(df.at[i, args.text_column]).strip()]
    if args.limit:
        to_detect = to_detect[: args.limit]
    print(f"Audio check: screening {len(to_detect)} tickets for 'I didn't say that' disputes.")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(audio_check.detect_disputes, llm, str(df.at[i, args.text_column])): i for i in to_detect}
        for n, future in enumerate(as_completed(futures), 1):
            i = futures[future]
            try:
                result, usage = future.result()
            except Exception as e:
                print(f"  [warn] dispute detection failed for row {i}, will retry next run: {e}", file=sys.stderr)
                continue
            usage_total["prompt_tokens"] += usage["prompt_tokens"]
            usage_total["completion_tokens"] += usage["completion_tokens"]

            df.at[i, "audio_dispute"] = "yes" if result["audio_dispute"] else "no"
            df.at[i, "audio_claims"] = json.dumps(result["claims"], ensure_ascii=False) if result["claims"] else ""
            if not result["audio_dispute"]:
                df.at[i, "resolution"] = audio_check.NEEDS_REVIEW
                df.at[i, "resolution_reason"] = audio_check.NOT_CHECKABLE_REASON
            print(f"[screen {n}/{len(to_detect)}] row {i} -> {'DISPUTE' if result['audio_dispute'] else 'no dispute'}")
    atomic_save(df, output_path)

    def needs_check(i):
        verdict = df.at[i, "audio_check_verdict"].strip()
        return df.at[i, "audio_dispute"] == "yes" and (not verdict or verdict.startswith(("skipped", "error")))

    jobs = []
    for i in df.index:
        if needs_check(i):
            explicit = df.at[i, args.session_column] if args.session_column else None
            session_id = audio_check.extract_session_id(str(df.at[i, args.text_column]), explicit)
            jobs.append((i, json.loads(df.at[i, "audio_claims"] or "[]"), session_id))
    if args.limit:
        jobs = jobs[: args.limit]
    print(f"Audio check: {len(jobs)} disputed tickets to verify against audio.")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(audio_check.check_claims, llm, claims, session_id, audio_dir, elevenlabs_key, args.audio_window): i
            for i, claims, session_id in jobs
        }
        for n, future in enumerate(as_completed(futures), 1):
            i = futures[future]
            result = future.result()
            usage_total["prompt_tokens"] += result["usage"]["prompt_tokens"]
            usage_total["completion_tokens"] += result["usage"]["completion_tokens"]

            df.at[i, "audio_check_verdict"] = result["verdict"]
            df.at[i, "audio_check_evidence"] = result["evidence"]
            df.at[i, "audio_transcript_excerpt"] = result["excerpt"]
            resolution, reason = audio_check.decide_resolution(result, args.auto_resolve_min_asr, args.trust_silence)
            df.at[i, "resolution"] = resolution
            df.at[i, "resolution_reason"] = reason
            print(f"[audio {n}/{len(jobs)}] row {i} -> {result['verdict']} => {resolution}")
    atomic_save(df, output_path)
    print("Resolutions:", dict(Counter(v for v in df["resolution"] if v)))
    return usage_total


def run_correction(df, output_path, args, category_ids, leaf_index, store):
    if args.correct_row not in df.index:
        sys.exit(f"--correct-row {args.correct_row} is out of range (0..{len(df) - 1}).")
    if args.correct_category_id not in category_ids:
        sys.exit(f"--correct-category-id '{args.correct_category_id}' is not a known taxonomy id.")
    if store is None:
        sys.exit("Recording a correction requires the local memory - don't pass --no-rag.")

    text = str(df.at[args.correct_row, args.text_column])
    rag_memory.add_correction(store, text, args.correct_category_id)

    leaf = leaf_index[args.correct_category_id]
    df.at[args.correct_row, "category_id"] = args.correct_category_id
    df.at[args.correct_row, "category_name"] = leaf["name"]
    df.at[args.correct_row, "confidence"] = 1.0
    df.at[args.correct_row, "reasoning"] = "Corrected by human reviewer."
    atomic_save(df, output_path)
    print(f"Row {args.correct_row} corrected to {args.correct_category_id} ({leaf['name']}) and written into local memory.")


def main():
    parser = argparse.ArgumentParser(description="Classify tickets in a CSV using Gemini via OpenRouter, with RAG-backed memory.")
    parser.add_argument("--input", required=True, help="Path to input CSV")
    parser.add_argument("--output", default=None, help="Path to output CSV (default: overwrite --input in place)")
    parser.add_argument("--text-column", required=True, help="Name of the column containing ticket text")
    parser.add_argument("--taxonomy", default=str(DEFAULT_TAXONOMY_PATH), help="Path to taxonomy.json")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="OpenRouter model id")
    parser.add_argument("--workers", type=int, default=5, help="Concurrent API requests")
    parser.add_argument("--checkpoint-every", type=int, default=20, help="Save progress every N classified rows")
    parser.add_argument("--limit", type=int, default=None, help="Only classify the first N unclassified rows (for testing)")
    parser.add_argument("--no-rag", action="store_true", help="Disable local memory: use the full static taxonomy description block instead of retrieval")
    parser.add_argument("--fewshot-k", type=int, default=5, help="Number of similar past examples to retrieve per ticket")
    parser.add_argument("--memory-path", default=str(DEFAULT_MEMORY_PATH), help="Local memory persistence directory")
    parser.add_argument("--correct-row", type=int, default=None, help="Instead of classifying, record a human correction for this 0-based row index")
    parser.add_argument("--correct-category-id", default=None, help="The correct category_id for --correct-row")
    parser.add_argument("--audio-check", action="store_true", help="Also verify 'I didn't say that' disputes against session audio transcribed with ElevenLabs Scribe v2")
    parser.add_argument("--session-column", default=None, help="Column holding the session id/link (default: look for a session UUID inside the ticket text)")
    parser.add_argument("--audio-dir", default=str(DEFAULT_AUDIO_DIR), help="Folder of <session_id>.mp3/.wav audio files (downloads and transcripts are cached here too)")
    parser.add_argument("--audio-window", type=float, default=30.0, help="Seconds of transcript to include either side of a claimed timestamp")
    parser.add_argument("--auto-resolve-min-asr", type=float, default=0.80, help="Minimum mean ASR word confidence for a ticket to be auto-resolved (not yet tuned on real audio)")
    parser.add_argument("--trust-silence", action="store_true", help="Auto-resolve 'QA wrong' when Scribe heard no speech at the claimed time (risky: it may have missed quiet/distant speech)")
    args = parser.parse_args()

    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        sys.exit("OPENROUTER_API_KEY not set. Put it in a .env file or the environment (see .env.example).")

    elevenlabs_key = os.getenv("ELEVENLABS_API_KEY")
    if args.audio_check and not elevenlabs_key:
        sys.exit("--audio-check needs ELEVENLABS_API_KEY (Scribe v2 transcription). Add it to .env (see .env.example).")

    use_rag = not args.no_rag

    input_path = Path(args.input)
    output_path = Path(args.output) if args.output else input_path

    df = pd.read_csv(input_path, dtype=str, keep_default_na=False)
    if args.text_column not in df.columns:
        sys.exit(f"Column '{args.text_column}' not found. Available columns: {list(df.columns)}")

    new_columns = ("category_id", "category_name", "alt_category_id", "alt_category_name", "confidence", "reasoning") + (AUDIO_COLUMNS if args.audio_check else ())
    for col in new_columns:
        if col not in df.columns:
            df[col] = ""
    if args.session_column and args.session_column not in df.columns:
        sys.exit(f"--session-column '{args.session_column}' not found. Available columns: {list(df.columns)}")

    category_ids, leaf_index, full_block, compact_block = load_taxonomy(Path(args.taxonomy))

    store = None
    index = None
    if use_rag:
        store = rag_memory.TextStore(Path(args.memory_path))
        seeded = rag_memory.seed_if_empty(store, Path(args.taxonomy))
        if seeded:
            print(f"Seeded local memory with {seeded} examples from taxonomy.json.")
        index = rag_memory.build_index(store)

    if args.correct_row is not None:
        if args.correct_category_id is None:
            sys.exit("--correct-row requires --correct-category-id.")
        run_correction(df, output_path, args, category_ids, leaf_index, store)
        return

    taxonomy_block = compact_block if use_rag else full_block
    client = OpenAI(base_url=OPENROUTER_BASE_URL, api_key=api_key)

    pending = [i for i in df.index if not str(df.at[i, "category_id"]).strip()]
    if args.limit:
        pending = pending[: args.limit]

    print(f"{len(pending)} of {len(df)} rows need classification (model={args.model}, workers={args.workers}, rag={use_rag}).")
    if not pending and not args.audio_check:
        return

    pricing = fetch_model_pricing(args.model)
    total_prompt_tokens = 0
    total_completion_tokens = 0

    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                classify_ticket,
                client,
                args.model,
                taxonomy_block,
                df.at[i, args.text_column],
                category_ids,
                index,
                args.fewshot_k,
            ): i
            for i in pending
        }
        for future in as_completed(futures):
            i = futures[future]
            result = future.result()

            df.at[i, "category_id"] = result["category_id"]
            leaf = leaf_index.get(result["category_id"])
            df.at[i, "category_name"] = leaf["name"] if leaf else ""
            alt = leaf_index.get(result["alternative_category_id"])
            df.at[i, "alt_category_id"] = result["alternative_category_id"]
            df.at[i, "alt_category_name"] = alt["name"] if alt else ""
            df.at[i, "confidence"] = result["confidence"]
            df.at[i, "reasoning"] = result["reasoning"]

            total_prompt_tokens += result["usage"]["prompt_tokens"]
            total_completion_tokens += result["usage"]["completion_tokens"]

            done += 1
            print(f"[{done}/{len(pending)}] row {i} -> {result['category_id']} ({result['confidence']})")

            if done % args.checkpoint_every == 0:
                atomic_save(df, output_path)

    if pending:
        atomic_save(df, output_path)

    if args.audio_check:
        audio_usage = run_audio_phase(df, args, make_llm(client, args.model), elevenlabs_key, output_path)
        total_prompt_tokens += audio_usage["prompt_tokens"]
        total_completion_tokens += audio_usage["completion_tokens"]

    estimated_cost = None
    if pricing:
        estimated_cost = total_prompt_tokens * pricing["prompt"] + total_completion_tokens * pricing["completion"]
        print(f"Estimated cost: ${estimated_cost:.4f} ({total_prompt_tokens} prompt + {total_completion_tokens} completion tokens)")
    else:
        print(f"Tokens used: {total_prompt_tokens} prompt + {total_completion_tokens} completion (live pricing lookup failed, no cost estimate)")

    if total_prompt_tokens or total_completion_tokens:
        log_run_cost(args.model, len(pending), total_prompt_tokens, total_completion_tokens, estimated_cost)
        print(f"Done. Wrote {output_path}. Run cost appended to {COST_LOG_PATH.name}.")
    else:
        print(f"Done. Wrote {output_path}. No LLM calls this run, nothing logged.")


if __name__ == "__main__":
    main()
