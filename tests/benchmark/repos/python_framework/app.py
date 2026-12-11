"""Small order-pricing module used by the coding benchmark."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LineItem:
    name: str
    price: int
    quantity: int = 1

    def subtotal(self) -> int:
        return self.price * self.quantity


def total(items: list[LineItem]) -> int:
    return sum(item.subtotal() for item in items)


def format_total(items: list[LineItem]) -> str:
    return f"{total(items)} cents"
