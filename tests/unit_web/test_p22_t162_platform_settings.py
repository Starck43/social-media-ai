"""Exercise both social forms using real shared macros, controllers and submitted values."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader
from playwright.sync_api import sync_playwright

from app.services.collection.intent import platform_collection

ROOT = Path(__file__).resolve().parents[2] / "app"
PLATFORMS = {"vk": "ВКонтакте", "telegram": "Telegram", "max": "MAX"}


def test_mixed_provider_execution_filters_saved_options_without_mutating_plan():
    collection = {
        "content_types": ["posts", "comments"],
        "engagement_types": ["likes", "reposts"],
        "comments": {"total": 5},
        "city": {"name": "Киров"},
        "queries": ["one", "two"],
        "queries_match": "all",
        "discovery": {"city": {"name": "Киров", "id": 1}, "people": True, "communities": True},
    }
    for search in ([], ["telegram"], ["vk"], ["vk", "telegram"], None):
        params = {"collection": collection, "search_platforms": search}
        tg = platform_collection(params, "telegram")
        assert tg["engagement_types"] == [] and "comments" in tg["content_types"]
        assert "city" not in tg and "city" not in tg["discovery"]
        mx = platform_collection(params, "max")
        assert mx["content_types"] == ["posts"] and not mx["engagement_types"] and not mx["discovery"]
        assert "comments" not in mx and "city" not in mx
        vk = platform_collection(params, "vk")
        assert vk["engagement_types"] == ["likes", "reposts"]
        if search is not None:
            for key, block in (("vk", vk), ("telegram", tg)):
                assert bool(block["discovery"]) == (key in search)
                if key in search:
                    assert block["discovery"]["queries_match"] == "all"
    assert collection["discovery"]["city"]["id"] == 1


def form_html(wizard):
    macro = Environment(loader=FileSystemLoader(ROOT / "web/templates")).get_template("web/_social_fields.html").module
    rows = [dict(id=i, platform=k, name=v, source_type="group") for i, (k, v) in enumerate(PLATFORMS.items(), 1)]
    defaults = {"scenario_defaults": {"1": dict(comments=True, likes=True, reposts=True)}}
    platforms = macro.platforms(PLATFORMS, [])
    sources = macro.sources(rows, PLATFORMS, [], [], {}, wizard=wizard)
    sources += f'<div data-vk-city-box>{macro.city_picker({"city":"Киров", "city_id": 1})}</div>'
    sources += "<div data-telegram-discovery>Telegram</div>"
    details = macro.engagement(defaults, "1", {})
    period = f"""<div data-inline-period-box>{macro.period('since')}
        <input type="date" name="start_date" value="2026-05-12">
        <label data-inline-window-end data-window-end-field><input type="date" name="end_date"></label></div>"""
    if wizard:
        return f"""<form data-task-editor data-initial-step="platform" id="task-edit">
        <input type="hidden" name="task_type" value="social">
        <div data-task-step-controls><p data-task-summary></p></div>
        <section data-task-step="platform">{platforms}<button type="button" data-task-go="sources" data-task-next>Далее</button></section>
        <section data-task-step="sources">{sources}{details}<button type="button" data-task-go="period" data-task-next>Далее</button></section>
        <section data-task-step="period">{period}<button type="button" data-task-go="review" data-task-next>Далее</button></section>
        <button name="intent" data-task-save value="publish">Сохранить</button></form>"""
    return f"""<div data-task-card="1"><div data-task-workspace-grid>
    <button data-type-toggle>Сбор</button>
    <form id="task-edit" data-track-dirty><div data-inline-social-fields data-inline-plan-editor>
    {platforms}{details}{sources}{period}</div><button data-task-save>Сохранить</button></form>
    <dialog><aside data-type-sidebar id="settings" class="task-methodology-panel" hidden>
    <div data-type-fields></div><button form="task-edit" data-type-save-btn>Сохранить</button>
    </aside></dialog></div></div>"""


@pytest.mark.parametrize("wizard", [False, True])
@pytest.mark.parametrize("width,theme", [(375, "dark"), (1200, "light"), (375, "light"), (1200, "dark")])
def test_provider_matrix(wizard, width, theme):
    css = "".join((ROOT / f"static/css/{name}.css").read_text() for name in ("theme", "ui", "shell", "task-editor"))
    scripts = "".join(
        f"<script>{(ROOT / f'static/js/{name}.js').read_text()}</script>"
        for name in ("shell", "task-editor", "task-editor-dialog", "task-methodology-sidebar")
    )
    html = f'<html class="{theme}" data-theme="{theme}"><meta charset="utf-8"><style>{css}</style><body class="task-editor">{form_html(wizard)}{scripts}</body></html>'
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 780})
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html))
        page.goto("http://synthetic.test/")
        page.set_default_timeout(2000)
        if not wizard:
            page.click("[data-type-toggle]")
        assert not errors
        page.evaluate(
            """() => {
            const form = document.querySelector('#task-edit');
            window.submitted = 0;
            form.addEventListener('submit', e => { if (!e.defaultPrevented) submitted++; e.preventDefault(); });
            window.values = key => new FormData(form).getAll(key);
            window.setField = (key, val) => {
                const el = document.querySelector('[name="'+key+'"]');
                el.value=val; el.dispatchEvent(new Event('change',{bubbles:true}));
            };
        }"""
        )
        assert page.locator("[data-platform-required]").is_visible()
        page.locator("[name=platforms][value=vk]").press("Space")
        if wizard:
            page.click('[data-task-go="sources"]')
        assert page.locator("[data-sources-fieldset]").is_visible()
        assert not page.locator("[data-match-mode]").is_visible()
        page.fill("[name=queries]", "один\n \nдва")
        page.evaluate("setField('queries_match','all')")
        page.fill("[name=queries]", "один")
        assert page.evaluate("values('queries_match')") == []
        page.fill("[name=queries]", "один\nдва")
        assert page.evaluate("values('queries_match')") == ["all"]
        page.locator('[name=source_ids][value="1"]').press("Space")
        page.evaluate(
            """() => {
            const check = (ok, msg) => {if (!ok) throw new Error(msg)};
            const by = sel => document.querySelector(sel);
            const select = (el, state) => {el.checked=state;el.dispatchEvent(new Event('change',{bubbles:true}))};
            const platform = key => by('[name=platforms][value='+key+']');
            select(platform('vk'),false);
            check(!values('source_ids').length,'hidden source submitted');
            select(platform('vk'),true);
            check(values('source_ids').join()==='1','draft source lost');
            for(let mask=0;mask<8;mask++){
                ['vk','telegram','max'].forEach((k,i)=>select(platform(k),!!(mask&(1<<i))));
                for(let local=0;local<8;local++){
                    [...document.querySelectorAll('[name=source_ids]')].forEach((el,i)=>select(el,!!(local&(1<<i))));
                    for(const q of ['', 'one', 'one\\ntwo']){
                        setField('queries',q);
                        const discovery=mask & ~local;
                        const invalid=!mask || !!(discovery&4) || (!q && !!discovery);
                        check(!!by('[data-social-search]').dataset.scopeError===invalid,'scope '+[mask,local,q]);
                        check(by('[data-vk-city-box]').hidden===!(discovery&1),'city');
                        check(by('[data-telegram-discovery]').hidden===!(discovery&2),'telegram');
                        check(by('[data-max-setup]').hidden===!(mask&4),'max');
                        check(by('[data-source-address-row]').hidden===!(mask&3),'address');
                        check(values('collection_engagement_types').length===(mask&1?2:0),'likes');
                        check(values('collection_content_types').length===(mask&3?1:0),'comments');
                        check(values('source_ids').join()===[1,2,3].filter(i=>mask&local&(1<<(i-1))).join(),'sources');
                        if(by('[data-type-save-btn]'))check(by('[data-type-save-btn]').disabled===invalid,'sidebar');
                        if(by('[data-task-next]'))check(by('[data-task-go=sources]').disabled===!mask,'platform');
                    }
                }
            }
        }"""
        )
        page.locator("[data-source-address-toggle]").press("Space")
        page.fill("[name=usernames]", "https://example.com/no")
        assert page.locator("[data-social-search]").get_attribute("data-scope-error")
        page.evaluate("document.querySelector('form').requestSubmit(document.querySelector('[data-task-save]'))")
        assert page.evaluate("submitted") == 0
        page.fill("[name=usernames]", "vk.com/club123, @channel")
        assert not page.locator("[data-social-search]").get_attribute("data-scope-error")
        page.evaluate(
            """() => {
            const el = document.querySelector('[name=platforms][value=vk]');
            el.click();
            if(values('usernames')[0]!=='@channel')throw new Error('deselected address');
            el.click();
            if(!values('usernames')[0].includes('club123'))throw new Error('draft address');
        }"""
        )
        if wizard:
            page.click('[data-task-go="period"]')
        page.evaluate("setField('window_type','fixed')")
        assert page.locator("[name=end_date]").is_visible()
        page.fill("[name=end_date]", "2026-05-01")
        assert page.locator("[data-period-error]").is_visible()
        page.fill("[name=end_date]", "2026-05-13")
        assert not page.locator("[data-period-error]").is_visible()
        page.evaluate("setField('window_type','since')")
        assert not page.evaluate("values('end_date')")
        page.evaluate("document.querySelector('form').requestSubmit(document.querySelector('[data-task-save]'))")
        assert page.evaluate("submitted") == 1
        assert not errors
        browser.close()
