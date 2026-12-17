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
        # pg_trgm uses database LC_CTYPE for word extraction: under C it
        # generates no Cyrillic trigrams. An ASCII projection supplies an
        # indexable necessary condition. Collisions with Latin text are removed
        # by the original exact predicate; search semantics remain unchanged.
        ascii_letters = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456'
        project = lambda expression: "TRANSLATE(%s, '%s', '%s')" % (fold(expression), lower, ascii_letters)
        return ('(' + fold(lhs) + ' LIKE ' + fold(rhs) + ' AND '
                + project(lhs) + ' LIKE ' + project(rhs) + ')'), [
                    *lhs_params, *rhs_params, *lhs_params, *rhs_params]