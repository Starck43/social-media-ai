/* Offline UI only: no server, database, secrets, live provider or external requests. */
const { chromium } = require("playwright");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const root = path.resolve(__dirname, "..");
const fixtures = path.resolve(process.argv[2]);
const vendor = path.resolve(process.argv[3]);
(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROMIUM_BIN || "/usr/bin/chromium",
    args: ["--no-sandbox"],
  });
  let passed = 0;
  try {
    for (const mode of process.argv.includes("--focused")
      ? ["catalog"]
      : ["catalog", "empty", "no-workspace"])
      for (const width of process.argv.includes("--focused")
        ? [390, 1440]
        : [320, 390, 768, 1440])
        for (const theme of ["light", "dark"]) {
          const context = await browser.newContext({
            viewport: { width, height: 1000 },
            colorScheme: theme,
          });
          const page = await context.newPage();
          const errors = [],
            external = [];
          page.on("pageerror", (error) => errors.push(error.message));
          await context.addInitScript(
            (t) => localStorage.setItem("theme", t),
            theme
          );
          await page.route("**/*", async (route) => {
            const url = new URL(route.request().url());
            if (url.hostname !== "fixture.test") {
              external.push(url.href);
              return route.abort();
            }
            if (url.pathname.startsWith("/static/"))
              return route.fulfill({
                path: url.pathname.startsWith("/static/vendor/")
                  ? path.join(vendor, path.basename(url.pathname))
                  : path.join(root, "app", url.pathname),
              });
            if (url.pathname === "/app/notifications")
              return route.fulfill({
                json: { items: [], unread_count: 0, attention: {} },
              });
            if (url.pathname === "/app/settings")
              return route.fulfill({
                path: path.join(fixtures, mode + ".html"),
                contentType: "text/html",
              });
            return route.fulfill({
              status: 200,
              contentType: "application/json",
              body: "{}",
            });
          });
          await page.goto("http://fixture.test/app/settings?tab=models");
          await page.waitForTimeout(300);
          const overflow = () =>
            page.evaluate(
              () => document.documentElement.scrollWidth > innerWidth + 1
            );
          assert.equal(
            await overflow(),
            false,
            `${mode}/${width}/${theme} initial overflow`
          );
          page.setDefaultTimeout(4000);
          const drawer = page.locator(".llm-drawer");
          const close = async () => {
            await page.keyboard.press("Escape");
            await drawer.waitFor({ state: "hidden" });
          };
          const settle = () =>
            page.evaluate(async () => {
              await new Promise(requestAnimationFrame);
              await Promise.all(
                document
                  .getAnimations()
                  .filter((a) => a instanceof CSSTransition)
                  .map((a) => a.finished.catch(() => {}))
              );
            });
          const capture = async (name) => {
            if (![390, 1440].includes(width) || mode !== "catalog") return;
            await settle();
            await page.screenshot({
              path: path.join(
                fixtures,
                name + "-" + width + "-" + theme + ".png"
              ),
            });
          };
          await page.evaluate(() => {
            window.posts = [];
            document.addEventListener("submit", (event) => {
              if (event.defaultPrevented) return;
              event.preventDefault();
              const data = new FormData(event.target, event.submitter);
              posts.push({
                action: event.target.action,
                ...Object.fromEntries(data),
                names: data.getAll("model_name"),
              });
            });
          });
          assert.equal(
            await page.locator("#agent-settings, .llm-provider[open]").count(),
            0
          );
          const catalog = page.locator(".llm-catalog");
          const before = (await catalog.boundingBox()).width;
          if (mode === "catalog") {
            const provider = page.locator(".llm-provider").first();
            assert.equal(
              await provider.locator(".llm-default").textContent(),
              "По умолчанию"
            );
            assert.equal(
              await page.getByText("Выбрана для чата", { exact: true }).count(),
              1
            );
            await capture("providers");
            await provider.locator("summary").click();
            await page.evaluate(() => {
              window.probes = [];
              window.fetch = async (url, opts) => {
                if (!url.endsWith("/models/probe"))
                  throw Error("Unexpected request");
                probes.push(Object.fromEntries(opts.body));
                return Response.json({
                  ok: true,
                  text: "Fixture response",
                  limit_hint: { message: "Quota" },
                });
              };
            });
            await provider.locator('[data-llm-open="test-31"]').click();
            await settle();
            const test = drawer.locator("#llm-test-31");
            if (width >= 1200) {
              await provider.locator('[data-llm-open="test-32"]').click();
              assert.ok(await drawer.locator("#llm-test-32").isVisible());
              assert.equal(
                await drawer.evaluate((el) => el.getAnimations().length),
                0
              );
              await provider.locator('[data-llm-open="test-31"]').click();
            }
            await test.locator("button").first().click();
            const feedback = page.locator(".llm-feedback");
            await feedback.getByText(/Fixture response/).waitFor();
            assert.match(await feedback.textContent(), /Quota/);
            await page.keyboard.press("Escape");
            const real = test.locator("[data-llm-request]");
            await real.click();
            await page.locator("[data-llm-cancel]").click();
            assert.equal(await page.evaluate(() => probes.length), 1);
            await real.click();
            await page.locator("button[name=consent]").click();
            await feedback.getByText(/Fixture response/).waitFor();
            const calls = await page.evaluate(() => probes);
            assert.deepEqual(
              calls.map((c) => c.mode),
              ["local", "real"]
            );
            assert.deepEqual(
              [calls[1].model_id, calls[1].consent, calls[1].tenant_id],
              ["31", "yes", "7"]
            );
            await page.keyboard.press("Escape");
            assert.ok(await test.isVisible());
            await close();
            await provider.locator("summary .llm-pencil").click();
            const editor = drawer.locator('[data-panel="edit-21"]');
            assert.equal(await editor.locator("details[open]").count(), 0);
            await editor.locator("[name=provider_uid]").fill("qwen-renamed");
            await editor.locator("[name=provider_name]").fill("Qwen New.AI");
            assert.equal(
              await editor.locator("[name=provider_uid]").inputValue(),
              "qwen-renamed"
            );
            assert.equal(
              await editor.locator("[name=provider_id]").inputValue(),
              "21"
            );
            await capture("edit");
            await close();
            await capture("expanded");
            const entry = provider.locator(".llm-model-entry").first();
            assert.equal(await entry.getByRole("switch").count(), 2);
            await entry.getByRole("switch").last().click();
            assert.deepEqual(
              await page.evaluate(() => [posts[0].model_id, posts[0].active]),
              ["31", "0"]
            );
            await entry.locator(".llm-pencil").click();
            const row = editor.locator("#llm-row-31");
            assert.ok(await row.locator("[data-model-api]").isVisible());
            await row.locator("[data-model-name]").fill("New name");

            assert.equal(
              await row.locator("[data-name]").textContent(),
              "New name"
            );
            await close();
          }
          await page.locator('[data-llm-open="edit-new"]').click();
          const form = drawer.locator("[data-llm-new]");
          await form.locator("[name=provider_name]").fill("Qwen.AI");
          assert.equal(
            await form.locator("[name=provider_uid]").inputValue(),
            "qwen"
          );
          await form.locator("[name=provider_uid]").fill("manual");
          await form.locator("[name=provider_name]").fill("Changed.AI");
          assert.equal(
            await form.locator("[name=provider_uid]").inputValue(),
            "manual"
          );
          const url = form.locator("[name=base_url]");
          await url.fill("http://fixture.invalid/v1");
          assert.equal(await url.evaluate((el) => el.checkValidity()), false);
          await url.fill("https://provider.fixture.invalid/v1");
          await settle();
          if (width >= 1280)
            assert.ok((await catalog.boundingBox()).width < before - 300);
          assert.equal(await form.locator("[data-llm-row]").count(), 0);
          assert.ok(await form.locator("[name=api_key]").isVisible());
          assert.equal(await form.evaluate((el) => el.checkValidity()), false);
          await form.locator("[name=api_key]").fill("fake-key");
          const add = form.locator("[data-llm-add]");
          await add.click();
          const rows = form.locator("[data-llm-row]");
          await rows.last().locator("[data-model-api]").fill("partial");

          assert.equal(await form.evaluate((el) => el.checkValidity()), false);
          await rows.last().locator("[data-llm-remove]").click();
          assert.equal(await rows.count(), 0);
          for (const name of ["Plus", "Max"]) {
            await add.click();
            const row = rows.last();
            await row
              .locator("[data-model-api]")
              .fill("qwen-" + name.toLowerCase());
            await row.locator("[data-model-name]").fill("Qwen " + name);
            await capture("adding");

            assert.ok(await add.isVisible());
            assert.equal(await form.locator("button[type=submit]").count(), 1);
          }
          if (mode !== "empty") {
            await form.locator("#llm-existing-trigger").press("ArrowDown");
            const box = await form
              .locator("#llm-existing-popover")
              .boundingBox();
            assert.ok(
              box.x >= 0 &&
                box.x + box.width <= width + 1 &&
                box.y >= 0 &&
                box.y + box.height <= 1001
            );
            await form.locator('[data-popover-option="21"]').press("Enter");
            for (const [key, value] of Object.entries({
              provider_id: "21",
              provider_name: "Qwen.AI",
              provider_uid: "qwen",
              base_url: "https://provider.fixture.invalid/v1",
            }))
              assert.equal(
                await form.locator("[name=" + key + "]").inputValue(),
                value
              );
          }
          await form.locator(".llm-footer button").click();
          const saves = await page.evaluate(() =>
            posts.filter((post) => post.action.endsWith("/models/save"))
          );
          assert.equal(saves.length, 1);
          assert.deepEqual(saves[0].names, ["Qwen Plus", "Qwen Max"]);
          assert.equal(saves[0].owner_user_id, undefined);
          const ids = await page
            .locator("[id]")
            .evaluateAll((els) => els.map((el) => el.id));
          assert.equal(new Set(ids).size, ids.length);
          assert.equal(await overflow(), false);
          assert.ok(
            await drawer.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)
          );
          await add.click();
          await form.locator(".llm-key summary").click();
          await form.locator("[name=api_key]").fill("synthetic-key");
          await close();
          await page.locator('[data-llm-open="edit-new"]').click();
          assert.equal(await rows.count(), 0);
          assert.equal(await form.locator("[name=api_key]").inputValue(), "");
          assert.equal(
            await form.locator("[name=provider_id]").inputValue(),
            ""
          );
          assert.equal(
            await form.locator("[name=provider_name]").inputValue(),
            ""
          );
          assert.ok(await add.isVisible());
          assert.deepEqual(external, []);
          assert.deepEqual(errors, []);
          passed++;
          await context.close();
        }
    console.log(JSON.stringify({ passed, failed: 0 }));
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
