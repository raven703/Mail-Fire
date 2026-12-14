# Compatible ML rule bindings

Rule editing filters exact artifact choices by the category ID. Binary RuBERT,
SetFit and 2HEAD require an exact category match; global TF-IDF requires the
category in its saved labels list. Unknown metadata, smoke models, and invalid
bindings are not accepted as new choices. Compatible inactive models remain
available for explicit selection, independently of the quality gate. Automatic
mode remains available for setup before models are trained; its displayed
thresholds include only compatible active models.

Existing incompatible or missing bindings are displayed with a warning and
their original SHA. They cannot be saved enabled. Saving them disabled preserves
their old ML configuration, or the administrator can explicitly change the
binding. For a new category, save it first before choosing an exact model.

This validates interactive standalone, formset and nested editors, not
historical restoration or direct database writes. No change to inference,
policies, existing records or artifact contents. Metadata is checked without
loading weights. Runtime diagnostics continue to handle missing/corrupt
artifacts and inconsistent model outputs.
