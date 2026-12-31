"""Itemised prices: labour, parts (original, compatible or used) and other costs."""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import HTTPException, status

from app import schemas as s


def _cents(value: float) -> int:
    return int(round(value * 100))


def total_and_items(amount: float | None, items: Sequence[s.PriceItemIn]) -> tuple[int, list[dict]]:
    """The price in cents and its lines as stored. The lines decide the total when there are any."""
    if not items:
        if amount is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter a price")
        return _cents(amount), []
    lines = [
        {
            "kind": item.kind,
            "label": item.label,
            "amountCents": _cents(item.amount),
            "partType": item.part_type if item.kind == "part" else None,
        }
        for item in items
    ]
    total = sum(line["amountCents"] for line in lines)
    if total <= 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The total must be more than zero")
    if amount is not None and _cents(amount) != total:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The lines don't add up to the total")
    return total, lines


def items_out(items: Sequence[dict] | None) -> list[s.PriceItemOut]:
    return [
        s.PriceItemOut(kind=i["kind"], label=i["label"], amount=round(i["amountCents"] / 100, 2), part_type=i.get("partType"))
        for i in items or []
    ]
