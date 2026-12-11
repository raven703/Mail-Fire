"""Synthetic EML and genuine OLE MSG generated in memory; no private fixtures."""
import base64
import importlib.util
import io
import struct
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest
from extract_msg.ole_writer import OleWriter

from app.trainer_mail import MailImportError, MailReader


def eml(subject="root", child=None, fmt="eml", rfc=False):
    message = EmailMessage(policy=policy.SMTP)
    message["Subject"] = subject
    message.set_content("Own synthetic body " + subject)
    if child is not None:
        if rfc:
            from email.parser import BytesParser
            message.add_attachment(BytesParser(policy=policy.default).parsebytes(child))
        else:
            message.add_attachment(child, maintype="application", subtype="octet-stream", filename="child." + fmt.upper())
    return message.as_bytes()


def msg(subject="root", child=None, fmt="eml", embedded=False, html=False):
    writer = OleWriter()
    writer.addEntry("__nameid_version1.0", storage=True)
    for tag in ("00020102", "00030102", "00040102"):
        writer.addEntry(["__nameid_version1.0", "__substg1.0_" + tag], b"")

    def populate(prefix, subject, child, fmt, embedded, nested=False):
        def entry(name, value):
            writer.addEntry(prefix + [name], value)

        props = b"\x00" * (24 if nested else 32)
        props += struct.pack("<IIII", 0x340D0003, 7, 0x40000, 0)
        entry("__properties_version1.0", props)
        for tag, text in (("001A001F", "IPM.Note"), ("0037001F", subject)):
            entry("__substg1.0_" + tag, text.encode("utf-16-le"))
        if html:
            entry("__substg1.0_10130102", b"<html><body><p>HTML body</p><script>hidden</script></body></html>")
        else:
            entry("__substg1.0_1000001F", ("Own synthetic body " + subject).encode("utf-16-le"))
        if child is not None:
            att = prefix + ["__attach_version1.0_#00000000"]
            writer.addEntry(att, storage=True)
            writer.addEntry(att + ["__properties_version1.0"], b"\0" * 8 +
                            struct.pack("<IIII", 0x37050003, 7, 5 if embedded else 1, 0))
            writer.addEntry(att + ["__substg1.0_3707001F"], ("child." + fmt).encode("utf-16-le"))
            if embedded:
                storage = att + ["__substg1.0_3701000D"]
                writer.addEntry(storage, storage=True)
                populate(storage, child, None, "msg", False, True)
            else:
                writer.addEntry(att + ["__substg1.0_37010102"], child)

    populate([], subject, child, fmt, embedded)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("outer,inner", [(a, b) for a in ("eml", "msg") for b in ("eml", "msg")])
def test_all_combinations(tmp_path, outer, inner):
    child = eml("nested") if inner == "eml" else msg("nested")
    raw = eml("root", child, inner) if outer == "eml" else msg("root", child, inner)
    path = tmp_path / ("source." + outer.upper())
    path.write_bytes(raw)
    reader = MailReader()
    rows = reader.read(path, "positive", ["threat"])
    assert len(rows) == 2
    assert rows[0]["labels"] == ["threat"]
    assert rows[1]["labels"] == [] and rows[1]["annotation_status"] == "pending"
    assert rows[1]["sources"][0]["parent_id"] == rows[0]["id"]
    assert rows[0]["group_id"] == rows[1]["group_id"]
    assert "nested" not in rows[0]["text"]
    assert reader.stats["nested_messages"] == 1 and reader.stats["errors"] == 0
    assert path.read_bytes() == raw


def test_embedded_outlook_and_html(tmp_path):
    path = tmp_path / "embedded.msg"
    path.write_bytes(msg(child="embedded", fmt="msg", embedded=True))
    rows = MailReader().read(path, "unknown", None)
    assert len(rows) == 2 and rows[1]["subject"] == "embedded"
    path.write_bytes(msg(html=True))
    body = MailReader().read(path, "unknown", None)[0]["body"]
    assert "HTML body" in body and "hidden" not in body and "<" not in body


def test_rfc822_and_multilevel(tmp_path):
    leaf = eml("leaf")
    middle = msg("middle", leaf, "eml")
    root = eml("root", middle, "msg")
    path = tmp_path / "multi.eml"
    path.write_bytes(root)
    assert len(MailReader().read(path, "unknown", None)) == 3
    path.write_bytes(eml("root", leaf, rfc=True))
    assert len(MailReader().read(path, "unknown", None)) == 2
    encoded = (b'Subject: root\r\nContent-Type: multipart/mixed; boundary="x"\r\n\r\n'
               b'--x\r\nContent-Type: text/plain\r\n\r\nOwn body\r\n--x\r\n'
               b'Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n' +
               base64.b64encode(leaf) + b'\r\n--x--\r\n')
    path.write_bytes(encoded)
    assert len(MailReader().read(path, "unknown", None)) == 2


@pytest.mark.parametrize("formats", [(a, b, c) for a in ("eml", "msg")
                                     for b in ("eml", "msg") for c in ("eml", "msg")])
def test_all_three_level_combinations(tmp_path, formats):
    raw = None
    for level in reversed(range(3)):
        factory = eml if formats[level] == "eml" else msg
        raw = factory(f"level-{level}", raw, formats[min(level + 1, 2)])
    path = tmp_path / ("three." + formats[0])
    path.write_bytes(raw)
    rows = MailReader().read(path, "unknown", None)
    assert len(rows) == 3
    assert [r["sources"][0]["depth"] for r in rows] == [0, 1, 2]


@pytest.mark.parametrize("limits", [{"max_depth": 1}, {"max_messages": 1},
                                  {"max_file_bytes": 20}, {"max_extracted_bytes": 20},
                                  {"max_total_bytes": 20}])
def test_limits_are_errors(tmp_path, limits):
    path = tmp_path / "limit.eml"
    path.write_bytes(eml("root", eml("middle", eml("leaf"))))
    reader = MailReader(**limits)
    reader.read(path, "unknown", None)
    assert reader.status in ("partial", "failed")
    assert reader.issues


def test_invalid_mail_and_no_partial_output(tmp_path, monkeypatch, capsys):
    folder = Path(__file__).resolve().parents[1] / "tools/mice-trainer"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("dataset_nested", folder / "dataset_tools.py")
    tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tools)
    from types import SimpleNamespace
    for fmt in ("eml", "msg"):
        source = tmp_path / ("invalid." + fmt)
        source.write_bytes(b"not a mail")
        output = tmp_path / "output.jsonl"
        with pytest.raises(ValueError, match="Empty dataset"):
            tools.import_dataset(SimpleNamespace(input=source, output=output, format="auto",
                                                 label=[], negative=False))
        assert not output.exists()
        output.with_suffix(".errors.jsonl").unlink()
    assert '"errors": 1' in capsys.readouterr().out


def test_mixed_directory_cli_import(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools/mice-trainer"))
    from dataset_tools import import_dataset
    from types import SimpleNamespace
    import json

    for folder in ("positive", "hard_negative", "negative", "unknown"):
        (tmp_path / folder).mkdir()
    (tmp_path / "positive/one.EML").write_bytes(eml("eml-root"))
    (tmp_path / "unknown/two.mSg").write_bytes(msg("msg-root"))
    output = tmp_path / "mixed.jsonl"
    import_dataset(SimpleNamespace(input=tmp_path, output=output, format="auto",
                                   label=None, negative=False, review_folders=True))
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    assert len(rows) == 2
    assert {r["sources"][0]["format"] for r in rows} == {"eml", "msg"}
    assert all(r["annotation_status"] == "pending" for r in rows)


def test_shared_nested_mail_unifies_roots(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools/mice-trainer"))
    from dataset_tools import deduplicate
    rows = []
    for name in ("first", "second"):
        path = tmp_path / (name + ".eml")
        path.write_bytes(eml(name, eml("shared")))
        rows.extend(MailReader().read(path, "unknown", None))
    clean, duplicates = deduplicate(rows)
    assert len(clean) == 3 and len(duplicates) == 1
    assert len({r["group_id"] for r in clean}) == 1
    shared = next(r for r in clean if r["subject"] == "shared")
    assert len(shared["sources"]) == 2
    rows[0]["split"] = "train"
    rows[-1]["split"] = "test"
    with pytest.raises(ValueError):
        deduplicate(rows)


def test_resilient_import_balance_and_partial_guard(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools/mice-trainer"))
    from dataset_tools import import_dataset
    (tmp_path / "good.eml").write_bytes(eml("good"))
    (tmp_path / "bad.msg").write_bytes(b"not MSG")
    (tmp_path / "partial.eml").write_bytes(
        b'Subject: damaged\r\nContent-Type: multipart/mixed; boundary="x"\r\n\r\n'
        b'--x\r\nContent-Type: text/plain\r\n\r\nAvailable body\r\n')
    output = tmp_path / "result.jsonl"
    import_dataset(SimpleNamespace(input=tmp_path, output=output, format="auto", label=None,
                                   negative=True))
    summary = json.loads(capsys.readouterr().out)
    assert summary["source_status"] == {"failed": 1, "ok": 1, "partial": 1}
    assert summary["balance_ok"] and summary["input_total"] == 3
    rows = [json.loads(line) for line in output.read_text().splitlines()]
    partial = next(r for r in rows if r["parse_status"] == "partial")
    assert "Available body" in partial["text"] and partial["annotation_status"] == "pending"
    assert len(output.with_suffix(".errors.jsonl").read_text().splitlines()) == 2
    import trainer
    partial["annotation_status"] = "reviewed"
    with pytest.raises(ValueError, match="Pending"):
        trainer.prepare([partial])