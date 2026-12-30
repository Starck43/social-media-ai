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
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2XcAAAAASUVORK5CYII=")


@pytest.fixture
def account_server():
    # A real loopback 303 exercises native multipart navigation without a
    # database or user account. Playwright routing alone skips redirect hops.
    ctx = context("account")
    ctx["account_csrf"] = "fixture-bound-account-csrf"
    env = environment()
    env.globals.update(static_v=lambda path: "/static/" + path, url_for=lambda name, path: "/static/" + path)
    template = env.get_template("web/settings.html")
    posts = []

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
            yield f"http://127.0.0.1:{server.server_port}{ACCOUNT_PATH}", posts
        finally:
            server.shutdown()
            worker.join()


def avatar_mark_fits(button):
    # The corner glyph is not a separate control; its entire hit target is
    # the portrait button, including on narrow screens and with large text.
    return button.evaluate(
        """button => {
            const picture = button.querySelector(".shell-avatar").getBoundingClientRect();
            const hit = button.getBoundingClientRect();
            const mark = button.querySelector(".settings-avatar-mark");
            const glyph = mark.getBoundingClientRect();
            const corner = getComputedStyle(button).direction === "rtl" ? picture.left : picture.right;
            const x = glyph.left + glyph.width / 2;
            const y = glyph.top + glyph.height / 2;
            const isHit = (px, py) => button.contains(document.elementFromPoint(px, py));
            return hit.width >= 44 && hit.height >= 44 &&
                hit.width <= picture.width + 1 && hit.height <= picture.height + 1 &&
                glyph.width === glyph.height && glyph.width < picture.width / 2 &&
                Math.abs(x - corner) <= 1 && Math.abs(y - picture.top) <= 1 &&
                glyph.left >= 0 && glyph.right <= document.documentElement.clientWidth &&
                glyph.top >= 0 && glyph.bottom <= document.documentElement.clientHeight &&
                getComputedStyle(mark).borderTopLeftRadius === "50%" &&
                // An overflowing badge must remain clickable, not clipped by the tile.
                isHit(x, y - glyph.height / 4) &&
                isHit(x + (corner === picture.right ? 1 : -1) * glyph.width / 4, y);
        }"""
    )


def assert_avatar_dialog_layout(dialog, secondary, save):
    # The preview, file chooser and help share the left column. The neutral
    # secondary action and outlined save stack in the right column.
    preview = dialog.locator("[data-avatar-current] .shell-avatar").bounding_box()
    picker = dialog.get_by_role("button", name="Выбрать файл").bounding_box()
    help_box = dialog.locator("#account-avatar-status").bounding_box()
    leave = secondary.bounding_box()
    submit = save.bounding_box()
    assert preview["width"] >= 112 and abs(preview["width"] - preview["height"]) <= 1
    assert picker["y"] >= preview["y"] + preview["height"]
    assert help_box["y"] >= picker["y"] + picker["height"]
    assert picker["x"] >= preview["x"] - 1 and help_box["x"] >= preview["x"] - 1
    assert picker["x"] + picker["width"] <= preview["x"] + preview["width"] + 1
    assert help_box["x"] + help_box["width"] <= preview["x"] + preview["width"] + 1
    assert leave["x"] >= preview["x"] + preview["width"]
    assert abs(leave["x"] - submit["x"]) <= 1
    assert abs(leave["width"] - submit["width"]) <= 1
    assert submit["y"] >= leave["y"] + leave["height"]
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
                style.borderTopColor === style.color;
        }"""
    )


@pytest.mark.parametrize(("width", "height", "theme"), [(1440, 900, "dark"), (390, 844, "light"), (844, 390, "dark")])
def test_avatar_add_replace_cancel_and_restore_initials(account_server, width, height, theme):
    account_url, posts = account_server

    def intercept(route):
        req, url = route.request, urlsplit(route.request.url)
        if url.netloc != urlsplit(account_url).netloc:
            return route.abort()
        if url.path.startswith("/static/") and (asset := ROOT / "app" / url.path[1:]).is_file():
            return route.fulfill(path=asset)
        if req.is_navigation_request() or url.path == AVATAR:
            return route.continue_()
        return route.fulfill(json={})

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None)
        page = browser.new_page(
            viewport={"width": width, "height": height}, reduced_motion="reduce" if width == 390 else "no-preference"
        )
        page.set_default_timeout(3500)
        page.route("**/*", intercept)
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
        assert badge.evaluate("el => getComputedStyle(el).color") == "rgb(248, 250, 252)"
        assert avatar_mark_fits(opener)
        expect(file).to_be_hidden()
        expect(page.get_by_text("Изображение до 512 КБ")).to_be_hidden()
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
        badge.click()
        expect(dialog.get_by_role("alert")).to_be_hidden()
        expect(save).to_be_disabled()
        assert posts == []
        file.set_input_files({"name": "empty.png", "mimeType": "image/png", "buffer": b""})
        expect(dialog.get_by_role("alert")).to_contain_text("пуст")
        file.set_input_files({"name": "new-avatar.png", "mimeType": "image/png", "buffer": PNG})
        expect(dialog.get_by_text("new-avatar.png")).to_be_visible()
        expect(save).to_be_enabled()
        keep_initials.click()
        expect(opener).to_be_focused()
        opener.locator(".shell-avatar").click()
        expect(save).to_be_disabled()
        expect(dialog.get_by_text("new-avatar.png")).to_have_count(0)
        assert posts == []
        page.keyboard.press("Escape")
        expect(opener).to_be_focused()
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
        assert_avatar_dialog_layout(dialog, reset, save)
        file.set_input_files({"name": "replacement.png", "mimeType": "image/png", "buffer": PNG})
        expect(dialog.get_by_text("replacement.png", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Закрыть").click()
        expect(edit).to_be_focused()
        assert len(posts) == 1
        pencil.click()
        expect(save).to_be_disabled()
        file.set_input_files({"name": "invalid.png", "mimeType": "image/png", "buffer": b"not an image"})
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
