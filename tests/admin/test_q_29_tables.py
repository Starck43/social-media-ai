"""Admin table presentation using real view metadata and synthetic rows."""

from types import SimpleNamespace

import pytest
from jinja2 import ChoiceLoader, Environment, FileSystemLoader, PackageLoader
from sqladmin.pagination import Pagination
from starlette.requests import Request

from app.admin import views

__source_only__ = True


@pytest.mark.parametrize("name", views.__all__)
def test_list_metadata(name):
    view = getattr(views, name)()
    assert view.list_hint
    assert all(key in view._column_labels for key in view._list_prop_names)
    assert all(key in view._column_labels for key in view._search_fields)


def render_list(rows, query="", allowed=True, writable=False):
    env = Environment(
        loader=ChoiceLoader([FileSystemLoader("app/templates"), PackageLoader("sqladmin", "templates")]),
        autoescape=True,
        enable_async=True,
    )
    view = views.LLMModelAdmin()
    view.can_export = view.can_create = writable
    view.check_can_export = view.check_can_create = lambda request: writable
    view._can_delete_any = lambda request: False
    view._visible_custom_actions = lambda request: {}
    view.check_can_view_details = view.check_can_delete = view.check_can_edit = lambda request, row: False
    view.get_list_value = lambda row, name, request: (row, row if name == "name" else "1")
    request = Request(
        {
            "type": "http",
            "scheme": "http",
            "path": "/admin/llm-model/list",
            "headers": [],
            "query_string": query.encode(),
            "session": {},
        }
    )
    return env.get_template("sqladmin/list.html").render(
        request=request,
        admin=SimpleNamespace(_menu=SimpleNamespace(items=[])),
        model_view=view,
        can_list=allowed,
        pagination=Pagination(rows=rows, page=1, page_size=25, count=len(rows)),
        url_for=lambda route, **kw: "/" + route + "/" + kw.get("path", ""),
        csrf_token=lambda: "",
        get_object_identifier=str,
        is_list=lambda value: isinstance(value, list),
    )


def test_empty_and_search_states():
    empty = render_list([])
    assert "Записей пока нет" in empty and "1–0" not in empty
    filtered = render_list([], "search=abc&page=4&sort=asc")
    assert "По запросу ничего не найдено" in filtered
    assert 'href="/admin/llm-model/list?sort=asc"' in filtered


def test_list_permission_and_escaping():
    denied = render_list(["private"], allowed=False)
    assert "нет прав" in denied and "private" not in denied and "Записей ·" not in denied
    visible = render_list(["<script>"], "sortBy=name&sort=desc")
    assert "&lt;script&gt;" in visible and "1–1 из 1" in visible
    assert 'aria-sort="descending"' in visible
    assert "+ Создать" not in visible
    assert "+ Создать" in render_list(["row"], writable=True)
