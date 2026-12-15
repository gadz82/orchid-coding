"""Inventory ledger used by the coding benchmark."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class StockLedger:
    on_hand: int
    reserved: int = 0

    def available(self) -> int:
        return self.on_hand - self.reserved

    def reserve(self, quantity: int) -> int:
        self.reserved += quantity
        return self.reserved

    def release(self, quantity: int) -> int:
        self.reserved = max(0, self.reserved - quantity)
        return self.reserved
