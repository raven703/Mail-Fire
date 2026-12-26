"""Model identities explicitly assigned to a rule."""


def model_hashes(config):
    if sha := config.get("model_sha256"):
        return (sha,)
    return tuple(config.get("legacy_model_sha256s", ()))


def legacy_binding(hashes):
    hashes = sorted(set(hashes))
    if len(hashes) == 1:
        return {"model_sha256": hashes[0], "legacy_ml_inference": True}
    return {"legacy_model_sha256s": hashes} if hashes else {}
