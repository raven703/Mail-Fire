"""Opt-in real CPU tests: prepared assets and anonymized upstream samples only.

MICE_RUSSIAN_DOCS_TEST_ASSETS and MICE_RUSSIAN_DOCS_TEST_SAMPLES must point to
local directories. Never downloads assets or touches application data.
"""
import os
from pathlib import Path
import unittest


@unittest.skipUnless(os.environ.get('MICE_RUSSIAN_DOCS_TEST_ASSETS') and
                     os.environ.get('MICE_RUSSIAN_DOCS_TEST_SAMPLES'), 'Local ONNX assets/samples required')
class RealInferenceTests(unittest.TestCase):
    def test_cpu_passports_variants_and_other_documents(self):
        from PIL import Image, ImageOps
        import app.russian_docs as docs
        original = docs.ROOT
        docs.session.cache_clear()
        docs.ROOT = Path(os.environ['MICE_RUSSIAN_DOCS_TEST_ASSETS'])
        try:
            self.assertEqual(docs.session()[0].get_providers(), ['CPUExecutionProvider'])
            samples = Path(os.environ['MICE_RUSSIAN_DOCS_TEST_SAMPLES'])
            for name in ('6_CR_INTPASSPORT_2011.jpg', '6_CR_INTPASSPORT_2001.jpg',
                         '11_CR_INTPASSPORT_2001.JPG'):
                with Image.open(samples / name) as source:
                    image = source.convert('RGB')
                for variant in (image, image.resize((160, 220)), ImageOps.grayscale(image),
                                image.rotate(18, expand=True, fillcolor='white')):
                    with self.subTest(sample=name, size=variant.size, mode=variant.mode):
                        self.assertTrue(docs.recognize(variant, allowed={'passport_ru'}))
            for name in ('1_CR_SNILS_2002.jpg', '1_SYN_BIRTHCERT_2020.jpg'):
                with Image.open(samples / name) as image:
                    self.assertEqual(docs.recognize(image, allowed={'passport_ru'}), [])
            for color in ('white', 'black', 'red'):
                self.assertEqual(docs.recognize(Image.new('RGB', (640, 480), color)), [])
        finally:
            docs.session.cache_clear()
            docs.ROOT = original