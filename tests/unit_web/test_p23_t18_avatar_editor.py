"""Account avatar editor at the actual Settings entry point, with offline synthetic HTTP."""

import base64
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.shared.settings_layout_fixtures import ROOT, context, environment, offline

__source_only__ = True
ACCOUNT_PATH = "/web/settings?tab=account"
AVATAR = "/web/settings/account/avatar"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="40"><circle cx="40" cy="20" r="16"/></svg>'
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2XcAAAAASUVORK5CYII=")


@pytest.fixture
def account_server(request):
    # A real loopback 303 exercises native multipart navigation without a
    # database or user account. Playwright routing alone skips redirect hops.
    ctx = context("account")
    variant = getattr(request, "param", None)
    if isinstance(variant, str):
        ctx["user"].display_name = variant
    elif isinstance(variant, dict):
        ctx.update(variant)
    ctx["account_csrf"] = "fixture-bound-account-csrf"
    env = environment()
    env.globals.update(static_v=lambda path: "/static/" + path, url_for=lambda name, path: "/static/" + path)
    template = env.get_template("web/settings.html")
    posts = []
    previews = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            if self.path.startswith(ACCOUNT_PATH):
                body = offline(template.render(**ctx)).encode()
                ctx.pop("avatar_error", None)
                mime = "text/html; charset=utf-8"
            elif urlsplit(self.path).path == AVATAR:
                body, mime = PNG, "image/png"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == AVATAR + "/preview":
                assert b"fixture-bound-account-csrf" in raw
                previews.append(raw)
                bad = b'filename="unreadable.png"' in raw
                photo = b"image/svg+xml" not in raw
                body = b'{"detail":"Invalid image"}' if bad else PNG if photo else SVG
                self.send_response(422 if bad else 200)
                self.send_header(
                    "Content-Type", "application/json" if bad else "image/png" if photo else "image/svg+xml"
                )
                self.end_headers()
                self.wfile.write(body)
                return
            posts.append((self.path, raw))
            fragment = "#account-profile"
            if self.path == AVATAR and b'filename="invalid.png"' in raw:
                ctx["avatar_error"] = "Не удалось прочитать изображение."
                fragment = "#account-avatar-error"
            elif self.path == AVATAR:
                ctx["user"].avatar_etag = "fixture-portrait"
            elif self.path == AVATAR + "/delete":
                ctx["user"].avatar_etag = None
            else:
                self.send_error(404)
                return
            self.send_response(303)
            self.send_header("Location", ACCOUNT_PATH + fragment)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{ACCOUNT_PATH}", posts, previews
        finally:
            server.shutdown()
            worker.join()


def avatar_mark_fits(button):
    return button.evaluate(
        """el => {
            const box = el.querySelector(".shell-avatar").getBoundingClientRect();
            const badge = el.querySelector(".settings-avatar-mark");
            const mark = badge.getBoundingClientRect();
            const style = getComputedStyle(badge);
            const cx = mark.x + mark.width / 2, cy = mark.y + mark.height / 2;
            const hit = (x, y) => el.contains(document.elementFromPoint(x, y));
            return box.width >= 44 && box.height >= 44 &&
                Math.abs(cx - box.right) < 1 && Math.abs(cy - box.top) < 1 &&
                Math.abs(mark.width - mark.height) < 1 && mark.width < box.width / 2 &&
                style.borderTopLeftRadius === "50%" &&
                hit(box.x + box.width / 2, box.y + box.height / 2) &&
                hit(cx + mark.width / 4, cy - mark.height / 4) &&
                mark.right <= document.documentElement.clientWidth;
        }"""
    )


def assert_avatar_dialog_layout(dialog, secondary, save):
    preview = dialog.locator("[data-avatar-current] .shell-avatar").bounding_box()
    picker = dialog.locator("[data-avatar-choose]").bounding_box()
    help_box = dialog.locator("#account-avatar-status").bounding_box()
    leave, submit = secondary.bounding_box(), save.bounding_box()
    assert preview["width"] >= 112 and abs(preview["width"] - preview["height"]) <= 1
    assert abs(picker["x"] + picker["width"] / 2 - preview["x"] - preview["width"] / 2) <= 1
    assert picker["y"] >= preview["y"] + preview["height"]
    assert help_box["y"] >= picker["y"] + picker["height"]
    assert abs(leave["y"] - submit["y"]) <= 2 and leave["x"] + leave["width"] < submit["x"]
    assert submit["y"] >= help_box["y"] + help_box["height"]
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    # Compare actual theme tokens, not just class names. Both actions remain
    # outlined and the saved portrait's reset is ordinary neutral text.
    assert secondary.evaluate(
        """el => {
            const style = getComputedStyle(el);
            const surface = getComputedStyle(el.closest("dialog"));
            return style.borderTopStyle === "solid" && parseFloat(style.borderTopWidth) >= 1 &&
                style.borderTopColor !== "rgba(0, 0, 0, 0)" &&
                style.color === surface.color;
        }"""
    )
    assert save.evaluate(
        """el => {
            const style = getComputedStyle(el);
            const surface = getComputedStyle(el.closest("dialog"));
            return style.borderTopStyle === "solid" && parseFloat(style.borderTopWidth) >= 1 &&
                style.backgroundColor === surface.backgroundColor &&
                (el.disabled || style.borderTopColor === style.color);
        }"""
    )


@pytest.mark.parametrize(
    ("width", "height", "theme"),
    [(1440, 900, "dark"), (1440, 900, "light"), (390, 844, "light"), (390, 844, "dark"), (844, 390, "dark")],
)
def test_avatar_add_replace_cancel_and_restore_initials(account_server, width, height, theme):
    account_url, posts, previews = account_server

    def intercept(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.netloc != urlsplit(account_url).netloc:
            return route.abort()
        if url.path.startswith("/static/") and (asset := ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=asset)
        if req.is_navigation_request() or url.path in {AVATAR, AVATAR + "/preview"}:
            return route.continue_()
        return route.fulfill(json={})

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(
            viewport={"width": width, "height": height}, reduced_motion="reduce" if width == 390 else "no-preference"
        )
        page.set_default_timeout(3500)
        page.route("**/*", intercept)
        page.add_init_script(
            """(() => {
            const revoke = URL.revokeObjectURL.bind(URL);
            window.revokedUrls = [];
            URL.revokeObjectURL = url => { window.revokedUrls.push(url); revoke(url); };
        })()"""
        )
        page.goto(account_url)
        page.evaluate("mode => window.AppTheme.setMode(mode)", theme)
        opener = page.get_by_role("button", name="Добавить аватар")
        dialog = page.get_by_role("dialog", name="Аватар профиля")
        file = page.locator("#account-avatar-file")
        expect(opener).to_be_visible()
        expect(opener).to_have_attribute("aria-haspopup", "dialog")
        expect(opener).to_have_text("SE")
        assert opener.locator(".shell-avatar").count() == 1
        badge = opener.locator(".settings-avatar-mark")
        expect(badge.locator("svg path")).to_have_attribute("d", "M12 5v14M5 12h14")
        assert float(opener.locator(".shell-avatar").evaluate("e => parseFloat(getComputedStyle(e).fontSize)")) >= 40
        expect(badge.locator("svg")).to_have_css("opacity", "1")
        assert avatar_mark_fits(opener)
        expect(file).to_be_hidden()
        expect(page.get_by_text("Фото или SVG · до 512 КБ")).to_be_hidden()
        opener.press("Enter")
        picker = dialog.get_by_role("button", name="Выбрать файл")
        save = dialog.get_by_role("button", name="Сохранить")
        expect(picker).to_be_focused()
        expect(file).to_be_hidden()
        expect(save).to_be_disabled()
        expect(dialog.get_by_role("button", name="Вернуть инициалы")).to_have_count(0)
        keep_initials = dialog.get_by_role("button", name="Оставить инициалы")
        expect(keep_initials).to_be_visible()
        assert_avatar_dialog_layout(dialog, keep_initials, save)
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        box = dialog.bounding_box()
        assert box["width"] <= min(width - 16, 432) and box["height"] <= height

        with page.expect_file_chooser() as chooser:
            picker.press("Enter")
        chooser.value.set_files({"name": "too-large.png", "mimeType": "image/png", "buffer": b"0" * (512 * 1024 + 1)})
        expect(dialog.get_by_role("alert")).to_contain_text("512 КБ")
        expect(save).to_be_disabled()
        keep_initials.click()
        expect(opener).to_be_focused()
        expect(dialog).to_be_hidden()
        badge.click(position={"x": 18, "y": 6})
        expect(dialog.get_by_role("alert")).to_be_hidden()
        expect(save).to_be_disabled()
        assert posts == []
        file.set_input_files({"name": "empty.png", "mimeType": "image/png", "buffer": b""})
        expect(dialog.get_by_role("alert")).to_contain_text("пуст")
        file.set_input_files({"name": "new-avatar.png", "mimeType": "image/png", "buffer": PNG})
        expect(dialog.get_by_text("new-avatar.png", exact=True)).to_be_visible()
        expect(dialog.locator("[data-avatar-pending] img")).to_be_visible()
        expect(save).to_be_enabled()
        keep_initials.click()
        expect(opener).to_be_focused()
        opener.locator(".shell-avatar").click()
        expect(save).to_be_disabled()
        expect(dialog.get_by_text("new-avatar.png")).to_have_count(0)
        assert posts == []
        page.evaluate(
            """() => {
            const realFetch = window.fetch.bind(window);
            window.fetch = async (url, opts) => {
                if (!String(url).endsWith("/avatar/preview") || opts.body.get("avatar").name !== "delayed.png")
                    return realFetch(url, opts);
                const response = await realFetch(url, {...opts, signal: undefined});
                return new Promise(resolve => window.releaseAvatarPreview = () => resolve(response));
            };
        }"""
        )
        file.set_input_files({"name": "delayed.png", "mimeType": "image/png", "buffer": PNG})
        page.wait_for_function("typeof releaseAvatarPreview === 'function'")
        expect(save).to_be_disabled()
        file.set_input_files({"name": "logo.svg", "mimeType": "image/svg+xml", "buffer": SVG})
        preview = dialog.locator("[data-avatar-pending] img")
        expect(preview).to_be_visible()
        assert preview.evaluate(
            "e => e.naturalWidth === 80 && e.naturalHeight === 40 && getComputedStyle(e).objectFit === 'contain'"
        )
        page.evaluate("releaseAvatarPreview()")
        expect(dialog.get_by_text("logo.svg", exact=True)).to_be_visible()
        preview_url = preview.get_attribute("src")
        assert preview_url.startswith("blob:")
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        page.wait_for_function("url => revokedUrls.includes(url)", arg=preview_url)
        assert previews and not posts
        opener.click()
        expect(save).to_be_disabled()
        expect(dialog.get_by_text("new-avatar.png")).to_have_count(0)
        assert posts == []

        file.set_input_files({"name": "new-avatar.png", "mimeType": "image/png", "buffer": PNG})
        save.click()
        edit = page.get_by_role("button", name="Изменить аватар")
        expect(edit).to_be_visible()
        expect(edit).to_have_text("")
        expect(edit.locator(".shell-avatar-img")).to_be_visible()
        pencil = edit.locator(".settings-avatar-mark")
        expect(pencil.locator("svg path")).to_have_attribute(
            "d", "M4 20h4L18.5 9.5a2.1 2.1 0 0 0-3-3L5 17v3ZM13.5 6.5l3 3"
        )
        assert avatar_mark_fits(edit)
        assert len(posts) == 1 and posts[0][0] == AVATAR
        assert b'name="avatar"; filename="new-avatar.png"' in posts[0][1]
        assert b'name="_csrf"' in posts[0][1] and b"fixture-bound-account-csrf" in posts[0][1]
        assert PNG in posts[0][1]
        edit.locator(".shell-avatar-img").click()
        reset = dialog.get_by_role("button", name="Вернуть инициалы")
        expect(reset).to_be_visible()
        expect(keep_initials).to_have_count(0)
        picker = dialog.get_by_role("button", name="Заменить файл")
        expect(picker).to_be_visible()
        assert_avatar_dialog_layout(dialog, reset, save)
        file.set_input_files({"name": "replacement.png", "mimeType": "image/png", "buffer": PNG})
        expect(dialog.get_by_text("replacement.png", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Закрыть").click()
        expect(edit).to_be_focused()
        assert len(posts) == 1
        pencil.click(position={"x": 18, "y": 6})
        expect(save).to_be_disabled()
        file.set_input_files({"name": "unreadable.png", "mimeType": "image/png", "buffer": b"not an image"})
        expect(dialog.get_by_role("alert")).to_be_visible()
        expect(save).to_be_disabled()
        file.set_input_files({"name": "invalid.png", "mimeType": "image/png", "buffer": PNG})
        save.click()
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("alert")).to_have_text("Не удалось прочитать изображение.")
        expect(picker).to_be_focused()
        expect(save).to_be_disabled()
        expect(reset).to_be_visible()
        file.set_input_files({"name": "replacement.png", "mimeType": "image/png", "buffer": PNG})
        expect(dialog.get_by_role("alert")).to_be_hidden()
        save.click()
        expect(edit).to_be_visible()
        assert b'filename="replacement.png"' in posts[-1][1]
        edit.click()
        reset.click()
        confirm = page.locator("#ui-confirm")
        expect(confirm).to_be_visible()
        page.keyboard.press("Escape")
        expect(reset).to_be_focused()
        assert len(posts) == 3
        reset.click()
        confirm.locator("[data-confirm-accept]").click()
        expect(opener).to_be_visible()
        assert len(posts) == 4 and posts[-1][0] == AVATAR + "/delete"
        assert parse_qs(posts[-1][1].decode()) == {"_csrf": ["fixture-bound-account-csrf"]}
        browser.close()


@pytest.mark.parametrize(
    ("account_server", "initials"),
    [("ßß-example", "SSSS"), ("李明明", "李明"), ("Sergey", "SE")],
    indirect=["account_server"],
)
def test_avatar_initials_fit_rendered_width_after_resize_and_font_change(account_server, initials):
    account_url, posts, previews = account_server

    def intercept(route):
        url = urlsplit(route.request.url)
        if url.netloc != urlsplit(account_url).netloc:
            return route.abort()
        if url.path.startswith("/static/") and (asset := ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=asset)
        if route.request.is_navigation_request():
            return route.continue_()
        return route.fulfill(json={})

    # Measure the actual rendered text rectangle rather than the font-size
    # declaration or the fixed-size avatar box. The original markup falls
    # back to its bare text node, so the same assertion exposes old clipping.
    fit = """selector => {
        const avatar = document.querySelector(selector);
        if (!avatar) return false;
        const tile = avatar.getBoundingClientRect();
        const text = document.createRange();
        text.selectNodeContents(avatar.querySelector("[data-avatar-initials]") || avatar);
        const glyph = text.getBoundingClientRect();
        return tile.width > 0 && glyph.width >= tile.width * .68 &&
            glyph.left >= tile.left + 1 && glyph.right <= tile.right - 1 &&
            glyph.top >= tile.top && glyph.bottom <= tile.bottom &&
            Math.abs((glyph.left + glyph.right) - (tile.left + tile.right)) <= 3;
    }"""
    tile = ".settings-avatar-trigger .shell-avatar"
    preview = "#account-avatar-dialog [data-avatar-current] .shell-avatar"
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(3500)
        page.route("**/*", intercept)
        page.goto(account_url)
        opener = page.get_by_role("button", name="Добавить аватар")
        dialog = page.get_by_role("dialog", name="Аватар профиля")
        expect(opener).to_have_text(initials)
        for shell_avatar in page.locator(".shell-account-trigger .shell-avatar").all():
            assert shell_avatar.text_content().strip() == initials
        page.wait_for_function(fit, arg=tile)
        assert avatar_mark_fits(opener)
        opener.press("Enter")
        expect(dialog.locator("[data-avatar-current]")).to_have_text(initials)
        page.wait_for_function(fit, arg=preview)
        # Switch font metrics after the first paint. The fitter must observe
        # the changed intrinsic width even when the tile size is unchanged.
        page.evaluate(
            """() => {
            document.querySelectorAll("[data-avatar-initials]").forEach(el => {
                el.style.fontFamily = "sans-serif";
                el.style.letterSpacing = "12px";
            });
        }"""
        )
        page.wait_for_function(fit, arg=tile)
        page.wait_for_function(fit, arg=preview)
        page.set_viewport_size({"width": 844, "height": 390})
        page.wait_for_function(fit, arg=preview)
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_function(fit, arg=tile)
        opener.click()
        page.wait_for_function(fit, arg=preview)
        expect(dialog.locator("[data-avatar-current]")).to_have_text(initials)
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        assert posts == [] and previews == []
        browser.close()


@pytest.mark.parametrize(
    ("account_server", "width", "height", "theme", "unlinked"),
    [
        (
            {
                "social_signin_profiles": [
                    {"id": "google", "label": "Google", "linked": True, "configured": True},
                    {"id": "yandex", "label": "Яндекс ID", "linked": False, "configured": True},
                ]
            },
            1440,
            900,
            "dark",
            "yandex",
        ),
        (
            {
                "social_signin_profiles": [
                    {"id": "google", "label": "Google", "linked": False, "configured": True},
                    {"id": "yandex", "label": "Яндекс ID", "linked": True, "configured": True},
                ]
            },
            1440,
            900,
            "light",
            "google",
        ),
        (
            {
                "social_signin_profiles": [
                    {"id": "google", "label": "Google", "linked": True, "configured": True},
                    {"id": "yandex", "label": "Яндекс ID", "linked": False, "configured": True},
                ]
            },
            390,
            844,
            "light",
            "yandex",
        ),
        (
            {
                "social_signin_profiles": [
                    {"id": "google", "label": "Google", "linked": False, "configured": True},
                    {"id": "yandex", "label": "Яндекс ID", "linked": True, "configured": False},
                ]
            },
            390,
            844,
            "dark",
            "google",
        ),
    ],
    indirect=["account_server"],
)
def test_external_profiles_status_and_link_affordance(account_server, width, height, theme, unlinked):
    account_url, posts, previews = account_server
    captured = []

    def intercept(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.netloc != urlsplit(account_url).netloc:
            return route.abort()
        if url.path.startswith("/static/") and (asset := ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=asset)
        if req.method == "POST":
            captured.append((url.path, parse_qs(req.post_data)))
            return route.fulfill(content_type="text/html", body="<p>Offline sign-in request captured.</p>")
        if req.is_navigation_request():
            return route.continue_()
        return route.fulfill(json={})

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_default_timeout(3500)
        page.route("**/*", intercept)
        page.goto(account_url)
        page.evaluate("mode => window.AppTheme.setMode(mode)", theme)
        status = page.get_by_text("Подключён", exact=True)
        expect(status).to_be_visible()
        assert status.evaluate(
            """el => {
            const probe = document.createElement("span");
            probe.style.color = "var(--color-success)";
            el.append(probe);
            const result = getComputedStyle(el).color === getComputedStyle(probe).color &&
                !el.closest("a, button, [role=button], [tabindex='0']") && el.tabIndex === -1;
            probe.remove();
            return result;
        }"""
        )
        link = page.get_by_role("button", name="Подключить", exact=True)
        expect(link).to_be_visible()
        expect(link).to_have_css("text-decoration-line", "underline")
        link.hover()
        expect(link).to_have_css("text-decoration-line", "underline")
        link.focus()
        expect(link).to_be_focused()
        expect(link).to_have_css("text-decoration-line", "underline")
        assert link.evaluate("el => el.form.method === 'post' && el.form.dataset.socialWidget === '" + unlinked + "'")
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        link.press("Enter")
        assert captured == [
            (f"/web/auth/oauth/{unlinked}/start", {"_csrf": ["fixture-bound-account-csrf"], "mode": ["link"]})
        ]
        assert posts == [] and previews == []
        browser.close()
