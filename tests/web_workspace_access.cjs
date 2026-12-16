/* Owner/guest fixture checks only: every request fulfilled/aborted locally. */
const { chromium } = require("playwright"),
  fs = require("fs"),
  path = require("path"),
  assert = require("node:assert/strict");
const fixtures = path.resolve(process.argv[2]),
  vendor = path.resolve(process.argv[3]),
  root = path.resolve(__dirname, "..");
const names = [
  "access-owner",
  "access-guest",
  "access-owner-team",
  "access-guest-team",
  "access-guest-chat-denied",
];
const report = { cases: [], interactions: [], failures: [] };
(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROMIUM_BIN,
    args: ["--no-sandbox"],
  });
  async function setup(name, width, theme) {
    const context = await browser.newContext({
      viewport: { width, height: 900 },
      colorScheme: theme,
    });
    await context.addInitScript((t) => localStorage.setItem("theme", t), theme);
    const page = await context.newPage(),
      errors = [],
      posts = [];
    page.on("pageerror", (e) => errors.push(e.message));
    await page.route("**/*", async (route) => {
      const req = route.request(),
        u = new URL(req.url());
      if (u.hostname !== "fixture.test") return route.abort();
      if (u.pathname.startsWith("/static/"))
        return route.fulfill({
          path: u.pathname.startsWith("/static/vendor/")
            ? path.join(vendor, path.basename(u.pathname))
            : path.join(root, "app", u.pathname),
        });
      if (u.pathname === "/web/notifications")
        return route.fulfill({
          contentType: "application/json",
          body: JSON.stringify({
            context: {
              workspace_id: name.includes("guest") ? 8 : 7,
              user_id: 101,
            },
            count: 0,
            notifications: [],
            complete: true,
            has_more: false,
          }),
        });
      if (req.method() === "POST") {
        const form = new URLSearchParams(req.postData());
        posts.push({
          path: u.pathname,
          csrf: form.get("_csrf"),
          tenant: form.get("tenant_id"),
        });
        return route.fulfill({
          contentType: "text/html",
          path: path.join(
            fixtures,
            u.pathname === "/workspaces/select"
              ? "access-guest.html"
              : "access-owner-team.html"
          ),
        });
      }
      if (u.pathname === "/" + name)
        return route.fulfill({
          path: path.join(fixtures, name + ".html"),
          contentType: "text/html",
        });
      return route.abort();
    });
    await page.goto("http://fixture.test/" + name);
    await page.waitForFunction(
      () => typeof Alpine !== "undefined" && document.querySelector("style")
    );
    return { page, context, errors, posts };
  }
  try {
    for (const name of names)
      for (const width of [375, 390, 768, 1440])
        for (const theme of ["light", "dark"]) {
          const f = await setup(name, width, theme);
          try {
            assert.equal(
              await f.page.evaluate(
                () => document.documentElement.scrollWidth <= innerWidth
              ),
              true,
              "horizontal overflow"
            );
            assert.equal(await f.page.locator("h1").count(), 1);
            assert.ok(
              (
                await f.page
                  .locator(".shell-account-panel .shell-workspace-current")
                  .first()
                  .textContent()
              ).includes(
                name.includes("guest")
                  ? "Доступ предоставлен"
                  : "Своё пространство"
              )
            );
            if (name.startsWith("access-owner")) {
              for (const href of ["/web/chat", "/web/tasks"])
                assert.ok(await f.page.locator(`a[href="${href}"]`).count());
            }
            if (name.includes("guest"))
              assert.equal(
                await f.page.locator('a[href="/web/chat"]').count(),
                0
              );
            if (name === "access-guest")
              assert.equal(
                await f.page.locator('a[href="/web/tasks"]').count(),
                0
              );
            if (name === "access-owner-team") {
              if (width < 640)
                assert.ok(
                  await f.page
                    .locator("[data-team-members] .settings-member")
                    .first()
                    .evaluate((el) => el.getBoundingClientRect().width > 250),
                  "member card must not squeeze labels"
                );
              assert.equal(
                await f.page.locator('form[action$="/disable"]').count(),
                1
              );
              assert.equal(
                await f.page
                  .locator('form[action="/web/settings/members/21/disable"]')
                  .count(),
                0
              );
              assert.equal(
                await f.page
                  .locator('form[action$="/disable"] input[name="_csrf"]')
                  .count(),
                1
              );
            }
            if (name === "access-guest-team")
              assert.equal(
                await f.page.locator('form[action$="/disable"]').count(),
                0
              );
            if (name.endsWith("chat-denied"))
              assert.ok(
                (
                  await f.page.locator("[data-section-denied]").innerText()
                ).includes("только владельцам")
              );
            assert.deepEqual(f.posts, []);
            assert.deepEqual(f.errors, []);
            report.cases.push({ name, width, theme });
            if (
              (name === "access-owner-team" || name === "access-guest") &&
              width === 375 &&
              theme === "dark"
            )
              await f.page.screenshot({
                path: path.join(fixtures, name + "-375-dark.png"),
              });
          } catch (e) {
            report.failures.push({
              name,
              width,
              theme,
              error: e.message,
              errors: f.errors,
            });
          } finally {
            await f.context.close();
          }
        }
    for (const width of [375, 1440])
      for (const theme of ["light", "dark"]) {
        const f = await setup("access-owner-team", width, theme);
        try {
          await f.page.locator(".settings-member-actions summary").click();
          const button = f.page.getByRole("button", {
            name: "Отключить доступ",
            exact: true,
          });
          await button.click();
          await f.page.locator("#ui-confirm [data-confirm-cancel]").click();
          assert.equal(f.posts.length, 0);
          await button.click();
          await f.page.locator("#ui-confirm [data-confirm-accept]").click();
          await f.page.waitForURL("**/web/settings/members/33/disable");
          assert.equal(f.posts.length, 1);
          assert.equal(f.posts[0].path, "/web/settings/members/33/disable");
          assert.equal(f.posts[0].csrf, "fixture-csrf");
          report.interactions.push({
            kind: "disable confirmation/cancel + scoped CSRF POST",
            width,
            theme,
          });
        } catch (e) {
          report.failures.push({
            kind: "disable",
            width,
            theme,
            error: e.message,
          });
        } finally {
          await f.context.close();
        }
        const g = await setup("access-owner", width, theme);
        try {
          if (width < 768) await g.page.locator(".shell-mobile-toggle").click();
          const trigger =
            width < 768
              ? g.page
                  .locator("#navigation-drawer .shell-account-trigger")
                  .first()
              : g.page.locator(".shell-account-trigger").first();
          await trigger.click();
          await g.page
            .locator(".shell-workspace-switcher:visible > summary")
            .click();
          const form = g.page
            .locator('form[action="/workspaces/select"]')
            .filter({
              has: g.page.locator('input[name="tenant_id"][value="8"]'),
            })
            .filter({ visible: true })
            .first();
          await form.locator("button").click();
          await g.page.waitForURL("**/workspaces/select");
          assert.equal(g.posts.length, 1);
          assert.equal(g.posts[0].path, "/workspaces/select");
          assert.equal(g.posts[0].tenant, "8");
          assert.equal(g.posts[0].csrf, "fixture-csrf");
          assert.equal(await g.page.locator('a[href="/web/chat"]').count(), 0);
          assert.ok(
            (
              await g.page
                .locator(".shell-account-panel .shell-workspace-current")
                .first()
                .textContent()
            ).includes("Доступ предоставлен")
          );
          report.interactions.push({
            kind: "owner-to-guest mock switch; no chat",
            width,
            theme,
          });
        } catch (e) {
          report.failures.push({
            kind: "switch",
            width,
            theme,
            error: e.message,
          });
        } finally {
          await g.context.close();
        }
      }
  } finally {
    await browser.close();
    fs.writeFileSync(
      path.join(fixtures, "access-browser-report.json"),
      JSON.stringify(report, null, 2)
    );
  }
  console.log(
    JSON.stringify(
      {
        cases: report.cases.length,
        interactions: report.interactions.length,
        failures: report.failures,
      },
      null,
      2
    )
  );
  if (report.failures.length) process.exitCode = 1;
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
