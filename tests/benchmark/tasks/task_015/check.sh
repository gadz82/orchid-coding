#!/bin/sh
set -eu

node --experimental-strip-types -e '
const fs = require("node:fs");
const vm = require("node:vm");
const { stripTypeScriptTypes } = require("node:module");
const source = fs.readFileSync("src/catalog.ts", "utf8") + "\nthis.capQuantity = capQuantity;\n";
const context = {};
vm.runInNewContext(stripTypeScriptTypes(source), context);
const item = { name: "a", price: 10, quantity: 25 };
if (context.capQuantity(item, 25).quantity !== 10) throw new Error("hard limit");
if (context.capQuantity(item, 4).quantity !== 4) throw new Error("caller limit");
if (item.quantity !== 25) throw new Error("input mutated");
'
