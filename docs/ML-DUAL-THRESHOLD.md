# Optional 2HEAD dual threshold

Disabled by default; exact rubert-multitask binding only. Lower threshold is the model metadata, upper is the explicit rule cutoff. Existing rules remain unchanged.

Primary inference sees the same complete prepared document. In the intermediate band, consider explicit content fields and BIO/exact-hit neighbourhoods, at most three unique candidate blocks (1600 Unicode characters maximum, at least three words). Never classify a cut-off word alone, never recursively classify. Full source is retained, no universal boilerplate deletion is attempted. Candidate boundaries are heuristic and require validation on real positive/negative examples, especially negations and quoted content.

One cache acquisition per dual call; inference within it uses the same loaded model. A failed secondary inference without a positive confirmation marks coverage incomplete. Store raw score, both thresholds, original BIO (prepared coordinates), local offsets/scores and decision in trace. A local score above upper becomes the effective detector score, still evaluated by existing group and policy machinery. Priority thresholds cannot bypass the dual rule cutoff.

Validate on existing private experiment materials; compare against baseline, no automatic changes to models or rules. No production deployment or real data in Git.
