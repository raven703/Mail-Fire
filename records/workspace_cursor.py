"""Pure keyset boundary logic for date order with an ascending PK tie-break."""
def seek_plan(order, backwards):
    ascending = order == "asc"
    date_gt = ascending != backwards
    return ("gt" if date_gt else "lt", "lt" if backwards else "gt",
            "created_at" if date_gt else "-created_at",
            "-pk" if backwards else "pk")
