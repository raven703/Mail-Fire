from django.db import connection
from django.db.models import CharField, Value
from django.db.models.functions import Collate
from django.test import TestCase

from records.models import Category


class SearchLocaleTests(TestCase):
    def test_cyrillic_search_with_explicit_c_collation(self):
        Category.objects.create(pk='locale-search', name='not-used', mode='custom')
        for value, query, expected in [('ПРИВЕТ ЁЖ', 'привет ёж', True),
                                       ('привет ёж', 'ПРИВЕТ ЁЖ', True),
                                       ('Тест 100%_\\', '100%_\\', True),
                                       ('Тест 100ab', '100%_', False)]:
            with self.subTest(value=value, query=query):
                rows = Category.objects.alias(search=Collate(Value(value, output_field=CharField()), 'C'))
                self.assertEqual(rows.filter(search__unicode_icontains=query).exists(), expected)

    def test_lookup_handles_expression_rhs(self):
        Category.objects.create(pk='locale-expression', name='ПРИВЕТ', mode='custom')
        rows = Category.objects.alias(search=Collate('name', 'C'))
        self.assertTrue(rows.filter(search__unicode_icontains=Value('привет')).exists())