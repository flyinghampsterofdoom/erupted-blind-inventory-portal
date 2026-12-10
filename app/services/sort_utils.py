from __future__ import annotations

import re
from decimal import Decimal

_MG_PATTERN = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)\s*mg\b", re.IGNORECASE)


def normalize_sort_text(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def extract_mg_value(value: str | None) -> Decimal | None:
    match = _MG_PATTERN.search(value or "")
    return Decimal(match.group(1)) if match else None


def _label_without_strength(value: str | None) -> str:
    # Strip catalog decoration around strengths, preserving the product/flavor.
    return normalize_sort_text(_MG_PATTERN.sub("", value or "")).strip(" *-–—/|(),")


def variation_sort_key(variation_name: str | None) -> tuple:
    mg = extract_mg_value(variation_name)
    return (_label_without_strength(variation_name), mg is None,
            mg if mg is not None else Decimal(0), normalize_sort_text(variation_name))


def item_variation_sort_key(*, item_name: str | None, variation_name: str | None) -> tuple:
    """Product, flavor, then ascending nicotine; never change catalog identity."""
    mg = extract_mg_value(variation_name)
    if mg is None:
        mg = extract_mg_value(item_name)
    return (_label_without_strength(item_name), _label_without_strength(variation_name),
            mg is None, mg if mg is not None else Decimal(0),
            normalize_sort_text(item_name), normalize_sort_text(variation_name))
