"""Saved engagement rendering, including unavailable and untrusted input."""

from pathlib import Path

from jinja2 import Environment, FileSystemLoader

__source_only__ = True


def render_post(**fields):
    env = Environment(
        loader=FileSystemLoader(Path(__file__).resolve().parents[2] / "app/web/templates"), autoescape=True
    )
    env.filters["human_dt"] = lambda value, tz=None: str(value)
    post = {"id": 1, "external_id": "p1", "metrics": {}, **fields}
    return env.get_template("web/_post_evidence_list.html").render(posts=[post])


def test_saved_people_and_comment_text_are_expandable_and_escaped():
    html = render_post(
        metrics={"reactions": 5, "comments": 2},
        reaction_people=[{"name": "<script>actor</script>", "label": "Нравится", "url": "https://vk.com/id1"}],
        saved_comments=[{"author_name": "Анна", "title": "Заголовок", "text": "<script>comment</script>"}],
    )
    assert html.count('<details class="task-result-engagement">') == 2
    assert "Реакции: 5" in html and "Комментарии: 2" in html
    assert "https://vk.com/id1" in html and "Анна" in html and "Заголовок" in html
    assert "&lt;script&gt;actor&lt;/script&gt;" in html
    assert "&lt;script&gt;comment&lt;/script&gt;" in html
    assert "<script>" not in html
    assert 'aria-label="Нравится"' in html
    assert "Показаны" not in html


def test_unknown_counts_still_allow_details_without_inventing_zero():
    html = render_post()
    assert "Реакции: —" in html and "Комментарии: —" in html
    assert "Сведения об участниках реакций не сохранены или недоступны." in html
    assert "Тексты комментариев не сохранены или недоступны." in html
