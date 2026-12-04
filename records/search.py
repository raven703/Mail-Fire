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
        sql = 'UPPER(TRANSLATE(CAST(%s AS text), %%s, %%s)) LIKE UPPER(TRANSLATE(%s, %%s, %%s))' % (lhs, rhs)
        return sql, [*lhs_params, upper, lower, *rhs_params, upper, lower]