#!/bin/sh
set -eu

node --experimental-strip-types -e '
const fs = require("node:fs");
const vm = require("node:vm");
const { stripTypeScriptTypes } = require("node:module");
const source = fs.readFileSync("src/catalog.ts", "utf8") + "\nthis.InventoryReport = InventoryReport; this.Catalog = Catalog;\n";
const context = {};
vm.runInNewContext(stripTypeScriptTypes(source), context);
if (new context.InventoryReport(7).describe() !== "inventory:7") throw new Error("report");
if (new context.Catalog([]).value() !== 0) throw new Error("catalog");
'
