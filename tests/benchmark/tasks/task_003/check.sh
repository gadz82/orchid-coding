#!/bin/sh
set -eu

node --experimental-strip-types --input-type=module -e '
const { total } = await import("./src/index.ts");
const items = [
  { name: "bulk", price: 100, quantity: 25 },
  { name: "small", price: 50, quantity: 2 },
];
const value = total(items);
if (value !== 1100) {
  throw new Error(`expected 1100, got ${value}`);
}
'
