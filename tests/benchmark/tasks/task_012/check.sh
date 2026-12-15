#!/bin/sh
set -eu

node --experimental-strip-types -e '
const fs = require("node:fs");
const vm = require("node:vm");
const { stripTypeScriptTypes } = require("node:module");
const source = fs.readFileSync("src/catalog.ts", "utf8") + "\nthis.stockValue = stockValue;\n";
const context = {};
vm.runInNewContext(stripTypeScriptTypes(source), context);
if (context.stockValue([{ name: "a", price: 100, quantity: 1 }]) !== 110) throw new Error("fee");
if (context.stockValue([]) !== 0) throw new Error("empty");
if (context.stockValue([{ name: "a", price: 150, quantity: 1 }]) !== 165) throw new Error("floor");
if (context.stockValue([{ name: "a", price: 105, quantity: 1 }]) !== 115) throw new Error("round down");
'
