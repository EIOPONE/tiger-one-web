import pytest
from app import crud

SRC = "https://calendar.google.com/calendar/embed?height=600&wkst=2&bgcolor=%23ffffff&src=abc%40group.calendar.google.com&color=%23039BE5&ctz=Europe%2FLondon"


def test_accepts_link_or_full_iframe_snippet():
    assert crud.extract_calendar_embed_url(SRC) == SRC
    snippet = f'<iframe src="{SRC.replace("&", "&amp;")}" style="border:solid 1px #777" width="800" height="600" frameborder="0" scrolling="no"></iframe>'
    assert crud.extract_calendar_embed_url(snippet) == SRC
    assert crud.extract_calendar_embed_url("  ") == ""


@pytest.mark.parametrize("bad", ["https://evil.example/calendar/embed?x=1", "javascript:alert(1)",
                                 "https://calendar.google.com.evil.com/calendar/embed?x", "http://calendar.google.com/calendar/embed?x",
                                 '<iframe src="https://evil.example/x"></iframe>'])
def test_rejects_anything_that_is_not_a_google_calendar_embed(bad):
    with pytest.raises(ValueError):
        crud.extract_calendar_embed_url(bad)


def test_save_and_clear(db):
    crud.save_calendar_embed_url(db, SRC)
    assert crud.calendar_embed_url(db) == SRC
    crud.save_calendar_embed_url(db, "")
    assert crud.calendar_embed_url(db) == ""
