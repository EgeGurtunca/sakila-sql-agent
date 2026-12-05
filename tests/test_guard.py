import pytest

from app.guard import GuardError, check, clean


def test_strips_fences_comments_and_semicolon():
    assert clean("```sql\nSELECT 1; -- hi\n```") == "SELECT 1"


def test_adds_limit_when_missing():
    assert check("SELECT title FROM film").endswith("LIMIT 200")


def test_subquery_limit_does_not_count():
    sql = "SELECT title FROM film WHERE film_id IN (SELECT film_id FROM inventory LIMIT 5)"
    assert check(sql).endswith("LIMIT 200")


def test_keeps_limit_with_offset():
    assert check("SELECT title FROM film LIMIT 5 OFFSET 10").endswith("LIMIT 5 OFFSET 10")


def test_keeps_existing_limit():
    assert check("SELECT title FROM film LIMIT 5") == "SELECT title FROM film LIMIT 5"


def test_allows_with_cte():
    assert check("WITH t AS (SELECT 1 AS x) SELECT x FROM t").startswith("WITH")


def test_allows_replace_function():
    assert check("SELECT REPLACE(title, ' ', '_') FROM film LIMIT 5").startswith("SELECT REPLACE(")


@pytest.mark.parametrize("bad", [
    "WITH t AS (SELECT 1) REPLACE INTO film(film_id) SELECT 1",
    "DROP TABLE film",
    "SELECT 1; DROP TABLE film",
    "PRAGMA table_info(film)",
    "UPDATE film SET title='x'",
    "SELECT 1 /* ; */ ; DELETE FROM film",
    "",
    "EXPLAIN SELECT 1",
])
def test_rejects(bad):
    with pytest.raises(GuardError):
        check(bad)
