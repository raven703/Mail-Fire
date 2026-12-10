import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("dataset_tools", Path(__file__).resolve().parents[1] /
                                             "tools/mice-trainer/dataset_tools.py")
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def test_dedup_merges_groups_and_rejects_conflict():
    rows = [
        {"id": "a", "group_id": "one", "text": "ordinary note", "labels": []},
        {"id": "b", "group_id": "two", "text": "ordinary note", "labels": []},
        {"id": "c", "group_id": "two", "text": "another note", "labels": []},
    ]
    clean, duplicates = mod.deduplicate(rows)
    assert len(clean) == 2 and len(duplicates) == 1
    assert len({r["group_id"] for r in clean}) == 1
    rows[1]["labels"] = ["category"]
    with pytest.raises(ValueError):
        mod.deduplicate(rows)


def test_group_split():
    rows = [{"id": str(i), "group_id": str(i // 2), "text": f"example {i}",
             "labels": ["category"] if (i // 2) % 2 else []} for i in range(40)]
    first = mod.grouped_split(rows, "category", 42)
    assert first == mod.grouped_split(rows, "category", 42)
    for group in {r["group_id"] for r in first}:
        assert len({r["split"] for r in first if r["group_id"] == group}) == 1


def test_eml_import(tmp_path):
    p = tmp_path / "mail.eml"
    p.write_bytes(b"Subject: report\r\nMessage-ID: <a@example.org>\r\n\r\nA plain report.")
    row = mod.eml_row(p, tmp_path, [])
    assert row["text"] == "report\nA plain report."
    assert row["labels"] == []
