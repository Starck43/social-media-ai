"""Offline Chromium with real IndexedDB and OPFS stand-ins for native picker handles."""

from pathlib import Path

from playwright.sync_api import sync_playwright

__source_only__ = True

LIBRARY = Path(__file__).resolve().parents[2] / "app/static/js/folder-device-grants.js"
ORIGIN = "https://device-grants.test"
HARNESS = """
async () => {
    const root = await navigator.storage.getDirectory();
    const parentA = await root.getDirectoryHandle('parent-A', {create: true});
    const parentB = await root.getDirectoryHandle('parent-B', {create: true});
    const a = await parentA.getDirectoryHandle('same name', {create: true});
    const b = await parentB.getDirectoryHandle('same name', {create: true});
    const c = await root.getDirectoryHandle('other', {create: true});
    const dirs = {a, b, c};
    const getDirectory = root.getDirectoryHandle.bind(root);
    window.makeFolders = async count => {
        for (let i = 0; i < count; i++) dirs[i] = await getDirectory('folder-' + i, {create: true});
    };
    window.permissionRequests = 0;
    window.verify = async () => window.current !== false;
    window.grants = FolderDeviceGrants.forScope(4, 9, window.verify);
    window.showDirectoryPicker = async options => {
        if (options.mode !== 'read') throw Error('Non-read mode');
        if (window.cancelPicker) throw new DOMException('Cancelled', 'AbortError');
        if (window.holdPicker) {
            await new Promise(resolve => window.releasePicker = resolve);
        }
        return dirs[window.which || 'a'];
    };
    FileSystemHandle.prototype.queryPermission = async function (options) {
        if (options.mode !== 'read') throw Error('Non-read permission query');
        if (window.stale && await this.isSameEntry(a)) throw new DOMException('Missing', 'NotFoundError');
        return window.blocked ? 'prompt' : 'granted';
    };
    FileSystemHandle.prototype.requestPermission = async function (options) {
        if (options.mode !== 'read') throw Error('Non-read permission request');
        window.permissionRequests++;
        if (window.holdPermission) {
            await new Promise(resolve => window.releasePermission = resolve);
        }
        return window.blocked ? 'denied' : 'granted';
    };
    for (const key of ['entries', 'values', 'keys', 'getDirectoryHandle', 'getFileHandle', 'resolve']) {
        if (key in FileSystemDirectoryHandle.prototype) {
            FileSystemDirectoryHandle.prototype[key] = () => { throw Error('Unexpected directory traversal'); };
        }
    }
    window.outcome = promise => promise.then(value => value, error => error.name);
}
"""


def test_device_grants_read_only_scope_revocation_and_pending_browser_prompts():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        network = []

        def route(request):
            network.append((request.request.method, request.request.url))
            request.fulfill(content_type="text/html", body="<title>Offline device grants</title>")

        context.route("**/*", route)
        page, other = [context.new_page() for _ in range(2)]
        for tab in (page, other):
            tab.goto(ORIGIN)
            tab.add_script_tag(path=LIBRARY)
            tab.evaluate(HARNESS)

        a = page.evaluate("grants.choose()")
        b = page.evaluate("window.which = 'b'; grants.choose()")
        assert a["ref"] != b["ref"]
        assert a["label"] == b["label"] == "same name"
        assert set(a) == {"ref", "label", "status"}
        assert a["status"] == b["status"] == "ready"
        assert page.evaluate("grants.choose()") == b
        assert other.evaluate("grants.list()") == [a, b]
        assert page.evaluate("window.permissionRequests") == 0
        assert other.evaluate("window.permissionRequests") == 0
        assert page.evaluate("refs => grants.validateMany(refs)", [b["ref"], a["ref"]]) == [b, a]
        for user, tenant in [(4, 10), (5, 9)]:
            assert (
                page.evaluate(
                    "([user, tenant, ref]) => outcome(FolderDeviceGrants.forScope(user, tenant).validate(ref))",
                    [user, tenant, a["ref"]],
                )
                == "NotFoundError"
            )
        assert page.evaluate("FolderDeviceGrants.forScope(5, 9).list()") == []

        assert page.evaluate("window.cancelPicker = true; outcome(grants.choose())") == "AbortError"
        assert page.evaluate("window.cancelPicker = false; window.blocked = true; outcome(grants.choose())") == (
            "NotAllowedError"
        )
        assert {row["status"] for row in page.evaluate("grants.list()")} == {"permission-required"}
        page.evaluate("window.blocked = false; window.stale = true")
        assert [row["status"] for row in page.evaluate("grants.list()")] == ["stale", "ready"]
        page.evaluate("window.stale = false")
        assert page.evaluate("grants.list()") == [a, b]

        # Revoke and restore from the second tab while the first tab waits on the native prompt.
        page.evaluate(
            "ref => { window.holdPermission = true; window.blocked = true; window.pending = outcome(grants.restore(ref)); }",
            a["ref"],
        )
        page.wait_for_function("() => typeof window.releasePermission === 'function'")
        page.evaluate("window.blocked = false")
        revoked = other.evaluate("ref => grants.revoke(ref)", a["ref"])
        assert revoked["ref"] != a["ref"] and revoked["status"] == "revoked"
        assert page.evaluate("ref => grants.validate(ref)", b["ref"]) == b
        assert page.evaluate("ref => outcome(grants.validate(ref))", revoked["ref"]) == "NotFoundError"
        restored = other.evaluate("ref => grants.restore(ref)", revoked["ref"])
        assert restored["ref"] not in {a["ref"], revoked["ref"]}
        assert other.evaluate("ref => grants.validate(ref)", restored["ref"]) == restored
        assert page.evaluate("window.blocked = false; window.releasePermission(); window.pending") == "NotFoundError"
        assert page.evaluate("window.permissionRequests") == 1
        assert other.evaluate("window.permissionRequests") == 0
        assert other.evaluate("refs => outcome(grants.validateMany(refs))", [a["ref"], b["ref"]]) == "NotFoundError"
        assert other.evaluate("ref => grants.validate(ref)", b["ref"]) == b

        # Native picker completion after the UI/verifier scope changed cannot write a grant.
        page.evaluate(
            """
        () => {
            window.which = 'c';
            window.holdPicker = true;
            window.pending = outcome(grants.choose());
        }
        """
        )
        page.wait_for_function("() => typeof window.releasePicker === 'function'")
        assert page.evaluate("window.current = false; window.releasePicker(); window.pending") == "NotAllowedError"
        assert other.evaluate("grants.list()") == [restored, b]
        assert network == [("GET", ORIGIN + "/")] * 2
        browser.close()


def test_forget_revoked_device_grant_reclaims_capacity_without_replaying_old_refs():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<title>Fixture</title>"))
        page, other = [context.new_page() for _ in range(2)]
        for tab in (page, other):
            tab.goto(ORIGIN)
            tab.add_script_tag(path=LIBRARY)
            tab.evaluate(HARNESS)
        page.evaluate("makeFolders(33)")
        rows = page.evaluate(
            """
        async () => {
            const rows = [];
            for (let i = 0; i < 32; i++) {
                window.which = String(i);
                rows.push(await grants.choose());
            }
            return rows;
        }"""
        )
        revoked = page.evaluate("ref => grants.revoke(ref)", rows[0]["ref"])
        assert other.evaluate("grants.list()")[0] == revoked
        assert page.evaluate("window.which = '32'; outcome(grants.choose())") == "QuotaExceededError"
        assert page.evaluate("ref => outcome(grants.forget(ref))", rows[1]["ref"]) == "NotFoundError"
        other.evaluate("window.current = false")
        assert other.evaluate("ref => outcome(grants.forget(ref))", revoked["ref"]) == "NotAllowedError"
        assert page.evaluate("grants.list()")[0] == revoked

        other.evaluate("window.current = true")
        other.evaluate("ref => grants.forget(ref)", revoked["ref"])
        assert page.evaluate("ref => outcome(grants.restore(ref))", revoked["ref"]) == "NotFoundError"
        replacement = page.evaluate("window.which = '0'; grants.choose()")
        assert replacement["label"] == rows[0]["label"]
        assert replacement["ref"] not in {rows[0]["ref"], revoked["ref"]}
        for ref in (rows[0]["ref"], revoked["ref"]):
            assert other.evaluate("ref => outcome(grants.validate(ref))", ref) == "NotFoundError"
            assert other.evaluate("ref => outcome(grants.forget(ref))", ref) == "NotFoundError"
        assert other.evaluate("grants.list()") == rows[1:] + [replacement]
        browser.close()
