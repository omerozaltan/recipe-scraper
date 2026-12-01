"""`--urls`: work on the pages a list names, and only on them."""

import sys

import httpx
import pytest

from recipe_scraper import cli, config, db, fetch, pipeline, supabase
from recipe_scraper.models import RecipeData

from .conftest import RECIPE_HTML
from .test_push import remote  # noqa: F401 - fixture

SITE = "food.test"


def _list(tmp_path, *lines: str):
    path = tmp_path / "urls.txt"
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return path


def _status(url: str) -> str | None:
    with db.connect() as conn:
        row = conn.execute("SELECT status FROM pages WHERE url = ?", (url,)).fetchone()
    return row["status"] if row else None


def _recipe(url: str, title: str = "Recipe") -> None:
    db.upsert_pages(SITE, [(url, None)])
    db.save_recipe(SITE, url, RecipeData(original_name=title, ingredients_raw="flour",
                                         instructions_raw="1. Bake", extraction_method="jsonld"))
    db.set_titles([(url, title)])


def _fetcher(monkeypatch, routes: dict) -> list[str]:
    """Route every Fetcher the pipeline makes through `routes`; return the URLs requested."""
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        status, body = routes.get(str(request.url), (404, ""))
        return httpx.Response(status, text=body)

    def make() -> fetch.Fetcher:
        f = fetch.Fetcher()
        f.client.close()
        f.client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True,
                                headers={"User-Agent": config.USER_AGENT})
        f.delay = 0
        return f

    monkeypatch.setattr(pipeline, "Fetcher", make)
    return requested


def test_the_list_is_read_with_comments_blanks_and_duplicates_dropped(tmp_path):
    path = _list(tmp_path, "# chosen", "https://food.test/a", "", "https://www.food.test/b",
                 "https://food.test/a")
    assert pipeline.read_url_list("https://food.test", path) == [
        "https://food.test/a", "https://www.food.test/b"]


@pytest.mark.parametrize("line, reason", [
    ("https://other.test/a", "not on food.test"),
    ("food.test/a", r"not an http\(s\) URL"),
])
def test_a_url_off_the_site_or_not_a_url_is_refused(tmp_path, line, reason):
    """The queue, the stats and the push are all per site, so a stray host would be scraped
    under the wrong site and its counts would land on the wrong job."""
    with pytest.raises(ValueError, match=reason):
        pipeline.read_url_list("https://food.test", _list(tmp_path, "https://food.test/ok", line))


def test_an_empty_list_is_refused(tmp_path):
    with pytest.raises(ValueError, match="lists no URLs"):
        pipeline.read_url_list("https://food.test", _list(tmp_path, "# nothing yet"))


def test_run_with_urls_reads_no_sitemap_and_queues_exactly_the_list(data_dir, tmp_path, monkeypatch):
    path = _list(tmp_path, "https://food.test/a", "https://food.test/b")
    requested = _fetcher(monkeypatch, {
        "https://food.test/robots.txt": (200, "User-agent: *\nAllow: /\n"),
        "https://food.test/a": (200, RECIPE_HTML),
        "https://food.test/b": (200, RECIPE_HTML),
    })
    monkeypatch.setattr(pipeline, "discover", lambda *a, **k: pytest.fail("sitemaps were read"))
    monkeypatch.setattr(pipeline, "titles_step", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "export_step", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["recipe-scraper", "run", "https://food.test", "--urls", str(path),
                                      "--data-dir", str(data_dir)])

    cli.main()

    assert not any("sitemap" in u for u in requested)
    with db.connect() as conn:
        assert {r["url"] for r in conn.execute("SELECT url FROM pages")} == {
            "https://food.test/a", "https://food.test/b"}
    assert _status("https://food.test/a") == "extracted"


def test_fetch_and_extract_leave_the_rest_of_the_queue_alone(data_dir, monkeypatch):
    """An earlier whole-site discover leaves thousands of pages queued; a run on five chosen
    pages must not fetch them."""
    db.upsert_pages(SITE, [("https://food.test/other", None)])
    pipeline.queue_urls_step("https://food.test", ["https://food.test/a"])
    requested = _fetcher(monkeypatch, {
        "https://food.test/robots.txt": (200, "User-agent: *\nAllow: /\n"),
        "https://food.test/a": (200, RECIPE_HTML),
    })

    pipeline.fetch_step(SITE, None, urls={"https://food.test/a"})
    pipeline.extract_step(SITE, None, urls={"https://food.test/a"})

    assert "https://food.test/other" not in requested
    assert _status("https://food.test/other") == "discovered"
    assert _status("https://food.test/a") == "extracted"


def test_a_listed_page_robots_txt_disallows_is_skipped_and_the_rest_arrive(data_dir, monkeypatch):
    listed = ["https://food.test/ok", "https://food.test/private/no"]
    pipeline.queue_urls_step("https://food.test", listed)
    requested = _fetcher(monkeypatch, {
        "https://food.test/robots.txt": (200, "User-agent: *\nDisallow: /private/\n"),
        "https://food.test/ok": (200, RECIPE_HTML),
    })

    pipeline.fetch_step(SITE, None, urls=set(listed))
    pipeline.extract_step(SITE, None, urls=set(listed))

    assert "https://food.test/private/no" not in requested
    with db.connect() as conn:
        row = conn.execute("SELECT status, error FROM pages WHERE url = ?", (listed[1],)).fetchone()
        assert (row["status"], row["error"]) == ("skipped", "disallowed by robots.txt")
        assert [r["source_url"] for r in conn.execute("SELECT source_url FROM recipes")] == [listed[0]]


def test_a_listed_page_that_failed_before_is_tried_again(data_dir):
    url = "https://food.test/a"
    db.upsert_pages(SITE, [(url, None)])
    db.set_page(url, status="failed", error="HTTP 503")
    pipeline.queue_urls_step("https://food.test", [url])
    assert _status(url) == "discovered"


def test_a_listed_page_already_extracted_keeps_its_status(data_dir):
    url = "https://food.test/a"
    _recipe(url)
    db.set_page(url, status="extracted")
    pipeline.queue_urls_step("https://food.test", [url])
    assert _status(url) == "extracted"


def test_push_with_urls_sends_only_the_listed_recipes(data_dir, remote):  # noqa: F811
    """Without the filter a push sends every unpushed recipe of the site, which would carry
    an earlier job's leftovers into the pool under this job's name."""
    _recipe("https://food.test/listed", "Listed")
    _recipe("https://food.test/leftover", "Leftover")

    pipeline.push_step(SITE, "raw_recipes", None, dry_run=False, allow_untitled=False,
                       urls={"https://food.test/listed"})

    assert [r["source_url"] for r in remote["posted"]] == ["https://food.test/listed"]
    with db.connect() as conn:
        assert conn.execute("SELECT pushed_at FROM recipes WHERE source_url = ?",
                            ("https://food.test/leftover",)).fetchone()["pushed_at"] is None


def test_an_untitled_recipe_outside_the_list_does_not_block_the_push(data_dir, remote):  # noqa: F811
    _recipe("https://food.test/listed", "Listed")
    db.upsert_pages(SITE, [("https://food.test/raw", None)])
    db.save_recipe(SITE, "https://food.test/raw", RecipeData(
        original_name="The BEST", ingredients_raw="x", instructions_raw="1. y", extraction_method="jsonld"))

    pipeline.push_step(SITE, "raw_recipes", None, dry_run=False, allow_untitled=False,
                       urls={"https://food.test/listed"})

    assert [r["source_url"] for r in remote["posted"]] == ["https://food.test/listed"]


def test_push_cli_refuses_a_list_off_the_site(data_dir, tmp_path, monkeypatch):
    path = _list(tmp_path, "https://other.test/a")
    monkeypatch.setattr(supabase, "from_env", lambda table=supabase.TABLE: pytest.fail("pushed"))
    monkeypatch.setattr(sys, "argv", ["recipe-scraper", "push", "https://food.test", "--urls", str(path),
                                      "--data-dir", str(data_dir)])
    with pytest.raises(SystemExit, match=r"\[urls\].*not on food.test"):
        cli.main()
