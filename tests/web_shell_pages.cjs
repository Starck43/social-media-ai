/* Offline strict-fixture smoke and interaction tests. All HTTP intercepted;
 * never launches ASGI, queries DB, sends messages or calls providers.
 * node tests/web_shell_pages.cjs <fixtures> <offline-vendor-dir> */
const { chromium } = require("playwright");
const fs = require("fs"),
  path = require("path"),
  assert = require("node:assert/strict");
const fixtures = path.resolve(process.argv[2]),
  vendor = path.resolve(process.argv[3]);
const root = path.resolve(__dirname, "..");
const contractsOnly = process.argv.includes("--contracts-only");
const report = { cases: [], interactions: [], failures: [] };
(async () => {
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROMIUM_BIN,
    args: ["--no-sandbox"],
  });
  async function setup(name, width = 390, theme = "light") {
    const context = await browser.newContext({
      viewport: { width, height: 900 },
      colorScheme: theme === "system" ? "dark" : theme,
    });
    await context.addInitScript(
      (mode) => localStorage.setItem("theme", mode),
      theme,
    );
    const page = await context.newPage(),
      errors = [],
      calls = [];
    let inviteStatus = 200;
    page.on("pageerror", (e) => errors.push(e.message));
    await page.route("**/*", async (route) => {
      const request = route.request(),
        u = new URL(request.url());
      if (u.hostname !== "fixture.test") return route.abort();
      if (u.pathname.startsWith("/static/"))
        return route.fulfill({
          path: u.pathname.startsWith("/static/vendor/")
            ? path.join(vendor, path.basename(u.pathname))
            : path.join(root, "app", u.pathname),
        });
      if (request.method() === "GET" && u.pathname === "/web/notifications/preferences")
        return route.fulfill({json: {user_id: 101, preferences: {
          version: 1, connections: true, tasks: true, popup: false, quiet: false, start: "22:00", end: "08:00"
        }}});
      if (request.method() === "GET" && u.pathname === "/web/chat/workspace/tasks" && name.startsWith("chat"))
        return route.fulfill({json: {tasks: [], has_more: false}});
      if (u.pathname === "/web/notifications")
        return route.fulfill({
          contentType: "application/json",
          body: JSON.stringify({
            context: { workspace_id: 7, user_id: 101 }, count: 1, complete: true, has_more: false,
            notifications: [
              {
                id: 1, key: "notification:7:1", kind: "notification", scope: "workspace", workspace_id: 7,
                read_id: 1, action: "read", state: "unread", destination: "",
                title: "Мок",
                message: "Изолированная проверка",
                created_at: "fixture",
                is_read: false,
              },
            ],
          }),
        });
      if (u.pathname === "/workspaces/select") {
        const fields = new URLSearchParams(request.postData());
        calls.push({
          url: u.pathname,
          method: request.method(),
          csrf: fields.get("_csrf"),
          tenant: fields.get("tenant_id"),
        });
        return route.fulfill({
          contentType: "text/html",
          body: "<p>Mock workspace selection only</p>",
        });
      }
      if (u.pathname === "/web/settings/invites") {
        calls.push({ url: u.pathname, method: request.method() });
        return route.fulfill({
          status: inviteStatus,
          contentType: "text/html",
          body:
            inviteStatus === 200
              ? fs.readFileSync(
                  path.join(fixtures, "invite-partial.html"),
                  "utf8",
                )
              : "Forbidden",
        });
      }
      if (u.pathname === "/" + name)
        return route.fulfill({
          contentType: "text/html",
          path: path.join(fixtures, name + ".html"),
        });
      calls.push({ url: u.pathname, method: request.method() });
      return route.abort();
    });
    await page.goto("http://fixture.test/" + name);
    await page.waitForFunction(
      () => typeof Alpine !== "undefined" && document.querySelector("style"),
    );
    await page.waitForTimeout(200);
    return {
      page,
      context,
      errors,
      calls,
      deny: () => {
        inviteStatus = 403;
      },
    };
  }
  try {
    const allNames = JSON.parse(
      fs.readFileSync(path.join(fixtures, "pages.json")),
    );
    const names = contractsOnly
      ? allNames.filter((name) => name.endsWith("-viewer") || name === "panel")
      : allNames;
    for (const name of names) {
      await Promise.all([375, 390, 768, 1440].map(async width => {
        for (const theme of ["light", "dark", "system"]) {
          const f = await setup(name, width, theme);
          try {
            assert.equal(
              await f.page.locator("h1").count(),
              1,
              "one navbar heading",
            );
            assert.equal(
              await f.page
                .locator('[data-dialog-open="context-panel"]')
                .count(),
              ["cases","communications","documents","followups","knowledge","panel","sources","web_research"].includes(name) ? 1 : 0,
              "no phantom context toggle",
            );
            if (name.endsWith("-viewer")) {
              if (name === "chat-viewer") {
                assert.equal(await f.page.locator("#page-actions .chat-panel-tab").count(), 1);
                assert.equal(await f.page.locator("#page-actions .chat-header-button:visible").count(), 0);
              }
              assert.equal(
                await f.page
                  .locator(name === "chat-viewer" ? "#page-actions button:not(.chat-panel-tab):not(.chat-header-button), #page-actions form" : "#page-actions button, #page-actions form")
                  .count(),
                0,
                "read-only actions gated",
              );
              assert.equal(
                await f.page.locator("[data-invite-open]").count(),
                0,
                "read-only invite entry gated",
              );
            }
            assert.equal(
              await f.page.locator(".shell-navbar").count(),
              0,
              "section navigation belongs to the sidebar",
            );
            const metrics = await f.page.evaluate(() => ({
              w: document.documentElement.scrollWidth,
              viewport: innerWidth,
              mainWidth: document.querySelector("main").clientWidth,
              mainScroll: document.querySelector("main").scrollWidth,
              dark: document.documentElement.classList.contains("dark"),
            }));
            assert.ok(
              metrics.w <= width,
              `horizontal overflow ${metrics.w}/${width}`,
            );
            assert.ok(
              metrics.mainScroll <= metrics.mainWidth + 1,
              `main horizontal overflow ${metrics.mainScroll}/${metrics.mainWidth}`,
            );
            assert.equal(metrics.dark, theme !== "light", "theme application");
            const main = await f.page.locator("main").boundingBox(),
              dock = await f.page
                .locator(".shell-notification-dock")
                .boundingBox();
            // The bell floats over the scrollport. At the end of the page
            // it must not cover any actionable control (including split layouts).
            if (dock && main.y + main.height > dock.y) {
              const covered = await f.page.locator("main").evaluate((el, bell) => {
                el.scrollTop = el.scrollHeight;
                return [...el.querySelectorAll("a[href], button, input, textarea, select, summary")]
                  .filter(node => {
                    const r = node.getBoundingClientRect();
                    return r.width && r.height && r.left < bell.x + bell.width && r.right > bell.x &&
                      r.top < bell.y + bell.height && r.bottom > bell.y &&
                      getComputedStyle(node).visibility !== "hidden";
                  }).map(node => node.id || node.className);
              }, dock);
              assert.deepEqual(covered, [], "last controls clear the floating bell");
            }
            if (name.startsWith("chat")) {
              await f.page.locator("main").evaluate(el => el.scrollTop = el.scrollHeight);
              const composer = await f.page
                .locator(".chat-composer")
                .boundingBox();
              assert.ok(
                composer && (!dock || composer.y + composer.height <= dock.y + 1),
                "composer below fold must remain outside bell band",
              );
            }
            assert.deepEqual(f.errors, [], "no runtime errors");
            assert.deepEqual(
              f.calls,
              [],
              "lazy invites; no unexpected endpoint calls",
            );
            if (
              ["chat", "source_detail", "task_hub_detail", "onboarding"].includes(
                name,
              ) &&
              width === 390 &&
              theme === "light"
            )
              await f.page.screenshot({
                path: path.join(fixtures, name + "-390-light.png"),
              });
            report.cases.push({ name, width, theme });
          } catch (e) {
            report.failures.push({
              name,
              width,
              theme,
              error: e.message,
              errors: f.errors,
            });
            console.log("FAIL", name, width, theme, e.message);
          }
          await f.context.close();
        }
      }));
      console.log("Checked", name);
    }
    // Account utilities precede the expandable workspace controls.
    for (const width of [375, 390, 768, 1440])
      for (const theme of ["light", "dark", "system"])
        for (const manager of [true, false]) {
          const f = await setup(manager ? "settings" : "settings-viewer", width, theme);
          try {
            if (width < 768)
              await f.page.locator('.shell-mobile-toggle').click();
            const scope = f.page.locator(width < 768 ? "#navigation-drawer" : ".shell-sidebar");
            await scope.locator(".shell-account-trigger").click();
            const settings = scope.locator('a[href="/web/settings?tab=account"]');
            const tariff = scope.locator(".shell-account-tariff");
            const invite = scope.locator("[data-invite-open]");
            const summary = scope.locator(".shell-workspace-switcher > summary");
            assert.equal(await settings.count(), 1);
            assert.equal(await invite.count(), manager ? 1 : 0);
            assert.equal(await scope.locator(".shell-workspaces").isVisible(), false);
            assert.equal(await invite.isVisible(), false);
            await settings.focus();
            for (const target of [tariff, summary]) {
              await f.page.keyboard.press("Tab");
              assert.ok(await target.evaluate(el => document.activeElement === el));
            }
            await summary.press("Enter");
            assert.ok(await scope.locator(".shell-workspaces").isVisible());
            const targets = [settings, tariff, summary];
            if (manager) targets.push(invite);
            let bottom = 0;
            for (const target of targets) {
              const box = await target.boundingBox();
              assert.ok(await target.evaluate(el => [...el.querySelectorAll("span")].every(span => {
                if (!span.clientWidth || span.children.length) return true;
                const ctx = document.createElement("canvas").getContext("2d");
                ctx.font = getComputedStyle(span).font;
                return span.textContent.trim().split(/\s+/).every(word =>
                  ctx.measureText(word).width <= span.clientWidth + 1);
              })), "action words fit their labels");
              assert.ok(box.y >= bottom - 1, "account actions follow visual order");
              bottom = box.y + box.height;
              assert.ok(box.height >= (width < 768 ? 44 : 36) && box.x >= 0 && box.x + box.width <= width,
                "mobile 44px and desktop 36px targets contained in viewport");
              assert.ok(await target.evaluate(el => el.scrollWidth <= el.clientWidth + 1),
                "label has no horizontal overflow");
            }
            if (manager) {
              await scope.locator(".shell-workspaces button").last().focus();
              await f.page.keyboard.press("Tab");
              assert.ok(await invite.evaluate(el => document.activeElement === el));
            }
            assert.deepEqual(f.calls, [], "opening menu never preloads invites");
            assert.deepEqual(f.errors, []);
            if (manager && theme === "dark" && [375, 1440].includes(width))
              await f.page.screenshot({ path: path.join(fixtures, `workspace-actions-${width}-dark.png`) });
            report.interactions.push({ name: "account-and-workspace", width, theme, manager });
          } catch (e) {
            report.failures.push({ name: "account-and-workspace", width, theme, manager, error: e.message });
          } finally {
            await f.context.close();
          }
        }
    for (const width of [390, 1440]) {
      const f = await setup("dashboard", width);
      try {
        if (width < 768)
          await f.page
            .locator('.shell-mobile-toggle')
            .click();
        const scope = f.page.locator(
          width < 768 ? "#navigation-drawer" : ".shell-sidebar",
        );
        await scope.locator(".shell-account-trigger").click();
        assert.equal(
          await scope.locator(".shell-workspace-current").count(),
          1,
          "one active workspace, no duplicate context row",
        );
        assert.equal(
          await scope.locator('form[action="/workspaces/select"]').count(),
          2,
          "all alternate workspace switches",
        );
        assert.equal(
          await scope.locator('a[href="/web/invite"]').count(),
          0,
          "join is not a daily workspace action",
        );
        await f.page.screenshot({
          path: path.join(fixtures, `workspace-menu-${width}.png`),
        });
        await scope.locator(".shell-workspace-switcher > summary").click();
        await scope
          .getByRole("button", {
            name: "Переключиться в пространство «Команда аналитики»",
            exact: true,
          })
          .click();
        await f.page.waitForURL("**/workspaces/select");
        assert.deepEqual(f.calls, [
          {
            url: "/workspaces/select",
            method: "POST",
            csrf: "local-fixture-only",
            tenant: "8",
          },
        ]);
        assert.deepEqual(f.errors, []);
        report.interactions.push({
          name: "grouped-workspace-post-csrf",
          width,
        });
      } catch (e) {
        report.failures.push({
          name: "workspace-switch",
          width,
          error: e.message,
          errors: f.errors,
        });
      } finally {
        await f.context.close();
      }
    }
    for (const width of [390, 1440]) {
      const f = await setup("settings", width);
      try {
        const mobile = width < 768;
        const navOpen = f.page.locator(
          '.shell-mobile-toggle',
        );
        if (mobile) await navOpen.click();
        const account = f.page.locator(
          mobile
            ? "#navigation-drawer .shell-account-trigger"
            : ".shell-sidebar .shell-account-trigger",
        );
        await account.click();
        const switcher = f.page.locator(".shell-workspace-switcher:visible");
        if (!(await switcher.evaluate(el => el.open))) await switcher.locator("summary").click();
        await f.page
          .locator(
            mobile
              ? "#navigation-drawer [data-invite-open]"
              : ".shell-sidebar [data-invite-open]",
          )
          .click();
        await f.page.locator("[data-issued-invite]").waitFor();
        assert.equal(f.calls.length, 1, "first open fetches exactly once");
        assert.equal(
          await f.page.locator("#navigation-drawer").evaluate((d) => d.open),
          false,
        );
        const forms = await f.page
          .locator("#invite-body form")
          .evaluateAll((forms) =>
            forms.map((form) => ({
              method: form.method,
              action: form.getAttribute("action"),
              csrf: form.querySelector('[name="_csrf"]')?.value,
            })),
          );
        assert.equal(forms.length, 2, "issue and revoke remain available");
        assert.ok(
          forms.every(
            (form) =>
              form.method === "post" && form.csrf === "local-fixture-only",
          ),
        );
        assert.equal(
          await f.page
            .locator('#invite-days-popover [role="option"]')
            .count(),
          3,
        );
        const close = f.page.locator("#invite-dialog [data-dialog-close]");
        await close.focus();
        await f.page.keyboard.press("Shift+Tab");
        assert.ok(
          await f.page
            .locator("#invite-body form")
            .last()
            .locator("button")
            .evaluate((e) => document.activeElement === e),
          "wrap focus backwards",
        );
        await f.page.keyboard.press("Tab");
        assert.ok(
          await close.evaluate((e) => document.activeElement === e),
          "wrap focus forwards",
        );
        await f.page.keyboard.press("Escape");
        await f.page.waitForTimeout(60);
        assert.ok(
          await (mobile ? navOpen : account).evaluate(
            (e) => document.activeElement === e,
          ),
          "restore visible launcher",
        );
        f.deny();
        if (mobile) await navOpen.click();
        await account.click();
        if (!(await switcher.evaluate(el => el.open))) await switcher.locator("summary").click();
        await f.page
          .locator(
            mobile
              ? "#navigation-drawer [data-invite-open]"
              : ".shell-sidebar [data-invite-open]",
          )
          .click();
        await f.page
          .getByRole("button", { name: "Повторить", exact: true })
          .waitFor();
        assert.equal(f.calls.length, 2, "reopen rechecks authorization");
        assert.equal(
          await f.page.locator("[data-issued-invite]").count(),
          0,
          "forbidden reopen removes previous code/list",
        );
        await f.page.keyboard.press("Escape");
        assert.deepEqual(f.errors, []);
        report.interactions.push({
          name: "lazy-invite-focus-forbidden-reopen",
          width,
        });
      } catch (e) {
        report.failures.push({
          name: "invites",
          width,
          error: e.message,
          errors: f.errors,
        });
      } finally {
        await f.context.close();
      }
      const p = await setup("panel", width);
      try {
        const trigger = p.page.locator('[data-dialog-open="context-panel"]');
        await trigger.click();
        assert.equal(await trigger.getAttribute("aria-expanded"), "true");
        const close = p.page.locator("#context-panel [data-dialog-close]");
        await close.focus();
        await p.page.keyboard.press("Shift+Tab");
        assert.equal(
          await p.page
            .locator("#context-panel button")
            .last()
            .evaluate((e) => document.activeElement === e),
          true,
        );
        await p.page.keyboard.press("Tab");
        assert.equal(
          await close.evaluate((e) => document.activeElement === e),
          true,
        );
        await p.page.keyboard.press("Escape");
        await p.page.waitForTimeout(60);
        assert.equal(await trigger.getAttribute("aria-expanded"), "false");
        assert.equal(
          await trigger.evaluate((e) => document.activeElement === e),
          true,
        );
        report.interactions.push({ name: "right-panel-trap-return", width });
      } catch (e) {
        report.failures.push({ name: "panel", width, error: e.message });
      } finally {
        await p.context.close();
      }
    }
    const rail = await setup("dashboard", 1440);
    try {
      await rail.page.locator("[data-sidebar-collapse]").click();
      assert.equal(
        await rail.page
          .locator("[data-sidebar-collapse]")
          .getAttribute("aria-expanded"),
        "false",
      );
      assert.equal(
        await rail.page
          .locator("[data-sidebar-collapse]")
          .getAttribute("aria-label"),
        "Развернуть навигацию",
      );
      assert.equal(
        await rail.page.evaluate(() =>
          localStorage.getItem("app.sidebar.collapsed"),
        ),
        "true",
      );
      await rail.page.screenshot({
        path: path.join(fixtures, "compact-sidebar.png"),
      });
      await rail.page
        .locator(".shell-sidebar .shell-sidebar-footer [aria-controls=theme-popover-desktop]")
        .click();
      const panel = rail.page.locator("#theme-popover-desktop");
      const box = await panel.boundingBox();
      assert.ok(
        box.x >= 0 && box.y >= 0 && box.x + box.width <= 1440,
        "footer theme stays inside viewport",
      );
      await rail.page.screenshot({
        path: path.join(fixtures, "footer-theme.png"),
      });
      await panel.locator('[data-theme-choice="dark"]').click();
      await rail.page.waitForFunction(() =>
        document.documentElement.classList.contains("dark"),
      );
      assert.ok(
        await rail.page
          .locator(".shell-sidebar .shell-sidebar-footer [aria-controls=theme-popover-desktop]")
          .evaluate((e) => document.activeElement === e),
      );
      await rail.page.reload();
      await rail.page.waitForFunction(
        () => document.documentElement.dataset.sidebarCollapsed === "true",
      );
      assert.deepEqual(rail.errors, []);
      report.interactions.push({
        name: "compact-rail-persistence-footer-theme",
      });
    } catch (e) {
      report.failures.push({
        name: "rail-footer",
        error: e.message,
        errors: rail.errors,
      });
    } finally {
      await rail.context.close();
    }
    for (const name of ["scenario_wizard"]) {
      const f = await setup(name, 390);
      try {
        const form = await f.page
          .locator('#scenario-form .scenario-form-footer button[type="submit"]')
          .evaluate((b) => ({
            id: b.form?.id,
            csrf: b.form?.querySelector('[name="_csrf"]')?.value,
          }));
        assert.equal(form.id, "scenario-form");
        assert.equal(form.csrf, "local-fixture-only");
        assert.deepEqual(f.errors, []);
        report.interactions.push({ name: "save-form-owner-" + name });
      } catch (e) {
        report.failures.push({
          name: "save-form-" + name,
          error: e.message,
          errors: f.errors,
        });
      } finally {
        await f.context.close();
      }
    }
  } finally {
    await browser.close();
    fs.writeFileSync(
      path.join(
        fixtures,
        contractsOnly
          ? "shell-contracts-report.json"
          : "shell-pages-report.json",
      ),
      JSON.stringify(report, null, 2),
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
      2,
    ),
  );
  if (report.failures.length) process.exitCode = 1;
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
