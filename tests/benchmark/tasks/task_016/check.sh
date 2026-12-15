#!/bin/sh
set -eu

node --experimental-strip-types -e '
const fs = require("node:fs");
const vm = require("node:vm");
const { stripTypeScriptTypes } = require("node:module");
const source = fs.readFileSync("src/format.ts", "utf8") + "\nthis.formatCents = formatCents; this.parseCents = parseCents;\n";
const context = {};
vm.runInNewContext(stripTypeScriptTypes(source), context);
if (context.formatCents(250) !== "$2.50") throw new Error("format");
if (context.parseCents("$2.50") !== 250) throw new Error("parse decimals");
if (context.parseCents("$2") !== 200) throw new Error("parse whole");
'
