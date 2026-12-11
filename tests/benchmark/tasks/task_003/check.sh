#!/bin/sh
set -eu

node --experimental-strip-types --input-type=module -e '
const { subtotal, total } = await import("./src/index.ts");
if (subtotal({ name: "bulk", price: 100, quantity: 25 }) !== 2500) {
  throw new Error("subtotal must stay uncapped; cap quantity inside total");
}
const value = total([
  { name: "bulk", price: 100, quantity: 25 },
  { name: "small", price: 50, quantity: 2 },
]);
if (value !== 1100) {
  throw new Error(`expected 1100, got ${value}`);
}
'
