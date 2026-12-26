#!/usr/bin/env node
const { spawnSync } = require("node:child_process");
const { join } = require("node:path");
const root = process.cwd();
const python = join(process.env.VIRTUAL_ENV || join(root, ".venv"), "bin", "python");
const result = spawnSync(python, ["-m", "scripts.ops.upgrade_existing", ...process.argv.slice(2)], {
    cwd: root, stdio: "inherit"
});
if (result.error) console.error("Запустите из корня проекта с установленным окружением Python.");
process.exitCode = result.status ?? 1;
