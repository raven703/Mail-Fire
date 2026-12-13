from datetime import datetime, timedelta, timezone
from unittest import TestCase

from records.mail_threads import ThreadMail, group_messages, normalize_subject


class ThreadMatchingTests(TestCase):
    def mail(self, key, *, own=(), parents=(), day=0, reply=False, people=("a@x", "b@y"), subject="contract"):
        return ThreadMail(key, subject, frozenset(people), frozenset(own),
                          frozenset(parents), datetime(2026, 12, 1, tzinfo=timezone.utc)
                          + timedelta(days=day), reply)

    def test_header_priority_and_late_parent(self):
        a = self.mail("a", own=("a@x",))
        b = self.mail("b", parents=("a@x",), day=20, people=("c@x", "d@y"))
        self.assertEqual(group_messages([b, a]), [(("a", "b"), "headers")])

    def test_missing_common_parent(self):
        a = self.mail("a", parents=("missing@x",))
        b = self.mail("b", parents=("missing@x",))
        self.assertEqual(group_messages([a, b]), [(("a", "b"), "headers")])

    def test_heuristic_requires_reply_and_participants(self):
        a = self.mail("a")
        b = self.mail("b", day=1, reply=True)
        c = self.mail("c", day=2, people=("a@x", "c@y"), reply=True)
        self.assertEqual(group_messages([a,b,c]), [(("a","b"),"heuristic"), (("c",),"single")])

    def test_ambiguous_subject_stays_separate(self):
        a = self.mail("a")
        b = self.mail("b", day=1)
        c = self.mail("c", day=2, reply=True)
        self.assertEqual(len(group_messages([a,b,c])), 3)

    def test_window(self):
        self.assertEqual(len(group_messages([self.mail("a"), self.mail("b", day=15, reply=True)])), 2)

    def test_subject(self):
        self.assertEqual(normalize_subject("RE: Fwd: Ответ:  Договор "), "договор")

    def test_conflicting_message_ids_never_join(self):
        rows = [self.mail("a", own=("reused@x",)),
                self.mail("b", own=("reused@x",), people=("other@x", "else@y")),
                self.mail("c", parents=("reused@x",), reply=True)]
        self.assertEqual(len(group_messages(rows)), 3)

    def test_id_local_part_is_case_sensitive(self):
        rows = [self.mail("a", own=("Case@x",)), self.mail("b", parents=("case@x",))]
        self.assertEqual(len(group_messages(rows)), 2)
