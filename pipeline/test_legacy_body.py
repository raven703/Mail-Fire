from email.message import EmailMessage
from unittest import TestCase
from unittest.mock import patch

from app.semantic_text import body_representations


class LegacyBodyTests(TestCase):
    def test_worker_without_optional_html_parser(self):
        message = EmailMessage()
        message.set_content("Учебный текст")
        with patch.dict("sys.modules", {"bs4": None}):
            text, parts = body_representations(message.as_bytes())
            self.assertEqual(text.strip(), "Учебный текст")
            self.assertEqual(parts, [{"start": 0, "end": len(text), "mime": "text/plain"}])
            message.add_alternative("<p>Учебный текст</p>", subtype="html")
            self.assertEqual(body_representations(message.as_bytes()), ("", []))
