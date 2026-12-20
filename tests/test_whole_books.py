"""Books of the Bible: logged whole, by name, with no page count."""

import importlib
from datetime import date

import pytest
from fastapi.testclient import TestClient

import app as app_module
import scoring


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "whole.db"))
    import db as db_module

    importlib.reload(db_module)
    db_module.init_db()
    monkeypatch.setattr(app_module, "db", db_module)
    monkeypatch.setattr(app_module, "LOG_PIN", "")
    monkeypatch.setattr(app_module, "SLASH_TOKEN_READ", "")
    monkeypatch.setattr(app_module, "SLASH_TOKEN_BOOK", "")
    monkeypatch.setattr(app_module, "_today", lambda: date(2026, 11, 25))
    c = TestClient(app_module.app)
    c.db = db_module
    return c


def rows(client):
    with client.db.get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM sessions ORDER BY id")]


def slash(client, text):
    return client.post("/slash/read", data={"text": text}).json()["text"]


def whole_books(catalog):
    return {k: b for k, b in catalog.items() if b.get("whole_book_pages")}


def test_the_whole_bible_is_there(catalog):
    books = whole_books(catalog)
    assert len(books) == 73
    for key, b in books.items():
        assert key.startswith("bible-") and b["title"].startswith("Bible - ")
        assert isinstance(b["whole_book_pages"], int) and b["whole_book_pages"] > 0
        # A bare "mark" or "job" alias would capture unrelated titles.
        assert all(a.startswith("bible ") for a in b["aliases"])


def test_every_title_logs_itself_through_slash_read(client, catalog):
    books = whole_books(catalog)
    for b in books.values():
        slash(client, f"alex {b['title']}")
    logged = rows(client)
    assert [r["book_key"] for r in logged] == list(books)
    assert all(r["finished"] for r in logged)


@pytest.mark.parametrize(
    "typed, key",
    [
        ("Bible - Genesis", "bible-genesis"),
        ('"Bible - Genesis" min=40', "bible-genesis"),
        ("genesis", "bible-genesis"),
        ("Bible - Genesis finished", "bible-genesis"),
        ("the book of Ruth", "bible-ruth"),
        ("Gospel of John", "bible-john"),
        ("1 John", "bible-1-john"),
        ("First John", "bible-1-john"),
        ("bible 2nd Kings", "bible-2-kings"),
        ("Psalms", "bible-psalms"),
        ("Song of Songs", "bible-song-of-solomon"),
        ("Bible - Revelation", "bible-revelation"),
    ],
)
def test_accepted_names(client, typed, key):
    slash(client, f"alex {typed}")
    assert [r["book_key"] for r in rows(client)] == [key]


@pytest.mark.parametrize(
    "typed",
    ["Bible", "The Bible", "John 3", "Bible - John 3", "Bible - Genisis", "The Hobbit",
     "revelation",  # an Animorphs title that already owned this name
     "Bible - Genesis pages=10", "Bible - John on page 1100"],
)
def test_anything_else_logs_nothing(client, typed):
    slash(client, f"alex {typed}")
    assert rows(client) == []


def test_points_follow_length(client, catalog):
    slash(client, "alex Bible - Genesis")
    slash(client, "alex Bible - Jude")
    genesis, jude = rows(client)
    b = catalog["bible-genesis"]
    expected = scoring.compute_points(b, "alex", b["whole_book_pages"])["points"]
    assert genesis["points"] == expected
    assert genesis["points"] > 40 * jude["points"] > 0


def test_web_form_and_command_bar(client):
    post = lambda **b: client.post("/api/log", json=b)  # noqa: E731
    assert post(reader="alex", book_key="bible-ruth").json()["finished"] is True
    assert post(reader="alex", book="Bible - Jonah").json()["ok"]
    assert post(command="alex Bible - Jude").json()["ok"]
    assert [r["book_key"] for r in rows(client)] == ["bible-ruth", "bible-jonah", "bible-jude"]
    for bad in (
        dict(reader="alex", book_key="bible-ruth", pages=5),
        dict(reader="alex", book_key="bible-ruth", page=1100),
        dict(command="alex Bible - John on page 1100"),
        dict(reader="alex", book_key="hobbit"),
        dict(reader="alex", book="The Hobbit"),
        dict(command="alex The Hobbit"),
    ):
        assert post(**bad).status_code == 400, bad
    assert len(rows(client)) == 3


def test_book_lookup_shows_the_whole_book_total(client):
    text = client.post("/slash/book", data={"text": "Bible - Genesis"}).json()["text"]
    assert "no page count needed" in text


@pytest.mark.parametrize("title", ["Action Bible", "Beginners Bible", "John Adams"])
def test_other_titles_are_not_mistaken_for_a_bible_book(client, title):
    assert "don't recognise" in slash(client, f'alex "{title}" pages=20')


def test_logging_a_whole_book_earns_no_speed_squares(client):
    """Exodus is 131 pages' worth in one entry, but not read in one sitting."""
    text = slash(client, "sam Bible - Exodus")
    assert "in one day" not in text and "sitting" not in text and "in 3 days" not in text
    assert "Read a classic" in text  # squares about the book itself still count
    # ...nor may it top up a later session's day total.
    assert "in one day" not in slash(client, 'sam "The Hobbit" pages=5')
