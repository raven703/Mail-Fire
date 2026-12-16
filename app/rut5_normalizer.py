"""Local CPU-only RuT5. Never accept generated text as exact DLP evidence."""
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from time import monotonic

MODEL_PATH = Path("/app/.venv/share/mice/rut5")
REVISION = "e8b8b9093503603eee9f2ebc7dd581675b4d211a"
WEIGHTS_SHA = "caf06bd752da50da95338e9c6830d24c628a11d08f33d3ea934499736375b8e8"
FILES = {"config.json", "model.safetensors", "spiece.model", "tokenizer_config.json",
         "special_tokens_map.json", "README.md"}
WORDS = re.compile(r"\w+", re.UNICODE)
RUSSIAN = re.compile("[А-Яа-яЁё]")
# Only lexical-preserving candidates may enter production inference.
# RuT5 is a denoising generator, not a proof of what was in the message.
SENTENCE = re.compile(r"[^.!?\n]+(?:[.!?]+|$)|[.!?\n]+")
MAX_TOKENS = 256
BATCH = 8


@lru_cache(maxsize=1)
def load():
    import torch
    from transformers import T5ForConditionalGeneration, T5Tokenizer

    manifest = json.loads((MODEL_PATH / "manifest.json").read_text())
    if (manifest.get("revision") != REVISION or set(manifest.get("files", {})) != FILES
            or manifest["files"]["model.safetensors"] != WEIGHTS_SHA):
        raise ValueError("Unverified RuT5 manifest")
    for name, expected in manifest["files"].items():
        with (MODEL_PATH / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("RuT5 file digest mismatch")
    tokenizer = T5Tokenizer.from_pretrained(str(MODEL_PATH), local_files_only=True)
    model = T5ForConditionalGeneration.from_pretrained(
        str(MODEL_PATH), local_files_only=True, use_safetensors=True).to("cpu").float().eval()
    return tokenizer, model


def generate_batch(texts):
    import torch
    tokenizer, model = load()
    outputs = [None] * len(texts)
    # Never silently truncate a sentence. Long sentences remain unchanged.
    selected = [(i, s) for i, s in enumerate(texts)
                if len(tokenizer.encode(s, add_special_tokens=True)) <= MAX_TOKENS]
    for start in range(0, len(selected), BATCH):
        batch = selected[start:start+BATCH]
        encoded = tokenizer([s for _, s in batch], padding=True, return_tensors="pt",
                            truncation=False)
        with torch.inference_mode():
            result = model.generate(**encoded, do_sample=False, num_beams=1,
                                    max_new_tokens=MAX_TOKENS)
        for (i, _), value in zip(batch, tokenizer.batch_decode(result, skip_special_tokens=True), strict=True):
            outputs[i] = value
    return outputs


def safe_candidate(source, candidate):
    # Reject insertion, deletion, replacement or reordering of words, numbers,
    # negation, and changes of technical fields. Only presentation may change.
    from app.text_normalizer import PROTECTED
    if not candidate or len(candidate) > len(source) * 2 + 16:
        return False
    if PROTECTED.search(source) or PROTECTED.search(candidate):
        return False
    if [m.group().casefold() for m in WORDS.finditer(source)] != [
            m.group().casefold() for m in WORDS.finditer(candidate)]:
        return False
    # Interior punctuation can change meaning too. Permit only casing,
    # whitespace and an optional final period in the production candidate.
    def structural(text):
        return re.sub(r"\s+", "", text).casefold().removesuffix(".")
    return structural(source) == structural(candidate)


def restore(text, changed_ranges, scope="selective", generator=None):
    """Return accepted result and candidate diagnostics, without claiming literal offsets."""
    tick = monotonic()
    generator = generator or generate_batch
    if scope not in {"selective", "all"}:
        raise ValueError("Unknown RuT5 scope")
    parts = list(SENTENCE.finditer(text))
    eligible = [(i, m) for i, m in enumerate(parts) if RUSSIAN.search(m.group())
                and (scope == "all" or any(a < m.end() and b > m.start()
                                          for a, b in changed_ranges))]
    accepted, skipped, candidates, replacements = 0, 0, [], []
    # Batch and retain only bounded diagnostic counts during ordinary analysis.
    for offset in range(0, len(eligible), BATCH):
        batch = eligible[offset:offset+BATCH]
        values = generator([m.group().strip() for _, m in batch])
        for (_, match), candidate in zip(batch, values, strict=True):
            if candidate is None:
                skipped += 1
                continue
            original = match.group()
            stripped = original.strip()
            ok = candidate != stripped and safe_candidate(stripped, candidate)
            if candidate != stripped:
                candidates.append({"start": match.start(), "end": match.end(),
                                   "accepted": ok, "candidate": candidate})
            if ok:
                left = len(original) - len(original.lstrip())
                right = len(original.rstrip())
                replacements.append((match.start()+left, match.start()+right, candidate))
                accepted += 1
    return replacements, {"attempted": len(eligible), "accepted": accepted,
                          "rejected": len(candidates)-accepted, "skipped_long": skipped,
                          "duration_ms": round((monotonic()-tick)*1000, 3),
                          "candidates": candidates}
