"""OCR work selection is separate from physical page coverage."""
from app.ocr_limits import sampled_pages


def page_targets(documents, mode, background, limit=15):
    # Office containers expose each picture as a one-page document. Apply
    # the attachment budget once, including on background retries.
    if mode != "full" and len(documents) > 1 and all(d["pages"] <= 1 for d in documents):
        leaves = [i for i, d in enumerate(documents) if d["pages"] and d["required"] != []]
        for position in sampled_pages(len(leaves), mode, limit=limit):
            yield leaves[position - 1], 1
        return
    for leaf, document in enumerate(documents):
        total = document["pages"]
        required = range(1, total + 1) if document["required"] is None else set(document["required"])
        sample = sampled_pages(total, mode, required, limit)
        yield from ((leaf, page) for page in sample if page in required)
        if background and mode == "full":
            sample = set(sample)
            yield from ((leaf, page) for page in sorted(required) if page not in sample)


def coverage(progress):
    documents = progress["documents"] or []
    total = sum(doc["pages"] if doc["required"] is None else len(doc["required"]) for doc in documents)
    done = sum(page.get("state") == "done" for page in progress["pages"].values())
    complete = (progress["documents"] is not None and not progress.get("incomplete")
                and not any(doc.get("error") for doc in documents) and done == total)
    return done, total, complete


def page_key(target):
    return f"{target[0]}:{target[1]}"


def sample_complete(progress, values):
    done, _, complete = coverage(progress)
    return bool(
        progress["documents"] and not complete and done and values["mode"] != "full"
        and not progress.get("error") and not progress.get("incomplete")
        and not any(doc.get("error") for doc in progress["documents"])
        and all(page["state"] == "done" for page in progress["pages"].values())
        and all(progress["pages"].get(page_key(pair), {}).get("state") == "done"
                for pair in page_targets(progress["documents"], values["mode"], False, values["sample_limit"]))
    )
