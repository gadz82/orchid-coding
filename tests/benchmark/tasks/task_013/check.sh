#!/bin/sh
set -eu

node --experimental-strip-types -e '
const fs = require("node:fs");
const vm = require("node:vm");
const { stripTypeScriptTypes } = require("node:module");
const source = fs.readFileSync("src/catalog.ts", "utf8") + "\nthis.discountedValue = discountedValue;\n";
const context = {};
vm.runInNewContext(stripTypeScriptTypes(source), context);
if (context.discountedValue({ name: "a", price: 1000, quantity: 2 }, 10) !== 1800) throw new Error("discount");
if (context.discountedValue({ name: "a", price: 1000, quantity: 2 }, 0) !== 2000) throw new Error("full");
if (context.discountedValue({ name: "a", price: 105, quantity: 1 }, 10) !== 94) throw new Error("round down");
'
