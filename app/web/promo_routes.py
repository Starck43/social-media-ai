"""Exact anonymous GET/HEAD pages; no public prefix matched by the web guard."""

PROMO_HOME = "/"
PROMO_EXAMPLE = "/example"
PROMO_TARIFFS = "/tariffs"
PROMO_READ_PATHS = frozenset({PROMO_HOME, PROMO_EXAMPLE, PROMO_TARIFFS, PROMO_EXAMPLE + "/", PROMO_TARIFFS + "/"})
