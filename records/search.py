"""Case-insensitive substring search for Russian text even in PostgreSQL C locales."""
from django.db.models import CharField, TextField
from django.db.models.lookups import Contains


@CharField.register_lookup
@TextField.register_lookup
class UnicodeIContains(Contains):
    lookup_name = 'unicode_icontains'

    def as_postgresql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        upper = 'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ'
        lower = 'абвгдеёжзийклмнопрстуфхцчшщъыьэюя'
        # TRANSLATE handles Cyrillic explicitly; UPPER handles ASCII under C.
        # Contains.process_rhs retains Django's escaping of %, _ and backslash.
        fold = lambda expression: "UPPER(TRANSLATE(CAST(%s AS text), '%s', '%s'))" % (expression, upper, lower)
        # Fixed, developer-owned literals match the functional trigram indexes.
        # All user input stays in bound parameters.
        return fold(lhs) + ' LIKE ' + fold(rhs), [*lhs_params, *rhs_params]