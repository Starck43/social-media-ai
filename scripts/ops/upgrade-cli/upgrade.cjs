#!/usr/bin/env node
const { existsSync } = require("node:fs");
const { spawnSync } = require("node:child_process");
const { join } = require("node:path");
const root = process.cwd();
const venv = join(process.env.VIRTUAL_ENV || join(root, ".venv"), "bin", "python");
const args = process.argv.slice(2);
const menu = !args.length && process.stdin.isTTY;
const entry = menu ? "deploy_menu" : "upgrade_existing";
if (!existsSync(join(root, "scripts", "ops", entry + ".py"))) {
    console.error("Запустите из корня проекта.");
    process.exit(2);
}
const result = spawnSync(existsSync(venv) ? venv : "python3", ["-m", "scripts.ops." + entry, ...args], {
    cwd: root, stdio: "inherit"
});
if (result.error) console.error("Проверьте установку Python 3 и окружение проекта.");
process.exitCode = result.status ?? 1;
