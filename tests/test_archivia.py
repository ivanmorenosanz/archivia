import contextlib
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import OrderedDict
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bs4 import BeautifulSoup

import captcha_solver
import config
import doh_proxy
import domain_resolver
import profile_store
import ranking
import data_fetcher
import bot
import local_catalog
import import_catalog


class FakeResp:
    def __init__(self, status_code=200, text="", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json_data = json_data

    def json(self):
        return self._json_data

    def raise_for_status(self):
        if isinstance(self.status_code, int) and self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, timeout=None, stream=False, **kwargs):
        self.calls.append({"url": url, "params": params, "timeout": timeout, "stream": stream})
        return self.handler(url, params, timeout)


class FakeStreamResp:
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=65536):
        return [b"hello world"]


def libgen_row(title, author, year, size, ext, md5):
    return (
        "<tr>"
        f'<td><a href="edition.php?id=1">{title}</a></td>'
        f"<td>{author}</td><td>Series</td><td>{year}</td><td>English</td><td></td>"
        f"<td>{size}</td><td>{ext}</td>"
        f'<td><a href="file.php?md5={md5}">file</a> '
        f'<a href="ads.php?md5={md5}">mirrors</a></td>'
        "</tr>"
    )


def make_book(i=1, **overrides):
    book = {
        "title": f"Book {i}",
        "author": "Jane Author",
        "year": "2020",
        "extension": "EPUB",
        "size": "1.0 MB",
        "size_bytes": 1024 * 1024,
        "md5": f"{i:032d}",
        "url": f"https://libgen.li/edition.php?id={i}",
        "source": "libgen",
        "downloadable": True,
    }
    book.update(overrides)
    return book


class TestConfig(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(config.USER_AGENT, "ArchiviaBot/2.0 (+https://github.com/ivanmorenosanz/archivia)")
        self.assertIn("Mozilla/5.0", config.BROWSER_USER_AGENT)
        self.assertIn("Chrome", config.BROWSER_USER_AGENT)
        self.assertEqual(config.MAX_DOWNLOAD_BYTES, 2 * 1024 * 1024 * 1024)
        self.assertEqual(config.MAX_TELEGRAM_BYTES, 50 * 1024 * 1024)
        self.assertTrue(config.BOOKS_DIR.endswith("/Books"))
        self.assertIsInstance(config.DOMAIN_CACHE_TTL, int)
        self.assertGreater(config.DOMAIN_CACHE_TTL, 0)
        self.assertIsInstance(config.BOT_TOKEN, str)
        self.assertTrue(config.TOR_PROXY.startswith("socks5"))
        self.assertIsInstance(config.ANNAS_DOMAINS_OVERRIDE, list)
        self.assertIsInstance(config.LIBGEN_DOMAINS_OVERRIDE, list)


class TestDomainResolverParsing(unittest.TestCase):
    def test_wikipedia_parsing_excludes_software_phishing_and_dedupes(self):
        wikitext = (
            "{{URL|https://annas-archive.pk/}} and {{URL|https://annas-archive.gd}} "
            "{{URL|https://software.annas-archive.pk/}} "
            "{{URL|https://annas-archive.is/}} {{URL|https://annas-archive.pk/}} "
            "{{URL|https://annas-archive.cc/}} {{URL|https://annas-archive.su/}} "
            "{{URL|https://ANNAS-ARCHIVE.GL/}}"
        )
        self.assertEqual(
            domain_resolver.parse_wikipedia_annas_domains(wikitext),
            ["annas-archive.pk", "annas-archive.gd", "annas-archive.gl"],
        )

    def test_wikipedia_empty(self):
        self.assertEqual(domain_resolver.parse_wikipedia_annas_domains(""), [])
        self.assertEqual(domain_resolver.parse_wikipedia_annas_domains("no templates"), [])

    def test_openslum_parsing_sections(self):
        html = """
        <h2>Anna's Archive</h2>
        <ul>
          <li>annas-archive.pk - UP</li>
          <li>annas-archive.gl - PROTECTED</li>
          <li>software.annas-archive.pk - UP</li>
          <li>annas-archive.is - UP</li>
        </ul>
        <h2>Library Genesis</h2>
        <ul>
          <li>libgen.li - UP</li>
          <li>libgen.bz - DEGRADED</li>
        </ul>
        <h2>Randombook</h2>
        <ul>
          <li>libgen.pw - UP</li>
          <li>libgen.me - DOWN</li>
          <li>libgen.xyz - UP</li>
        </ul>
        """
        annas, libgen = domain_resolver.parse_openslum_statuses(html)
        self.assertEqual(annas, {"annas-archive.pk": "UP", "annas-archive.gl": "PROTECTED"})
        self.assertEqual(libgen, {"libgen.li": "UP", "libgen.bz": "DEGRADED"})

    def test_openslum_without_headings_excludes_randombook_and_phishing(self):
        html = (
            "<ul><li>libgen.pw UP</li><li>libgen.la UP</li>"
            "<li>annas-archive.pk DOWN</li><li>annas-archive.is UP</li></ul>"
        )
        annas, libgen = domain_resolver.parse_openslum_statuses(html)
        self.assertEqual(annas, {"annas-archive.pk": "DOWN"})
        self.assertEqual(libgen, {"libgen.la": "UP"})

    def test_fetch_wikipedia_uses_timeout_and_user_agent(self):
        wikitext = "{{URL|https://annas-archive.pk/}} {{URL|https://annas-archive.is/}}"
        payload = {"query": {"pages": {"1": {"revisions": [{"slots": {"main": {"content": wikitext}}}]}}}}
        with mock.patch.object(domain_resolver.requests, "get", return_value=FakeResp(200, json_data=payload)) as mocked:
            result = domain_resolver.fetch_wikipedia_annas_domains()
        self.assertEqual(result, ["annas-archive.pk"])
        self.assertEqual(mocked.call_args.kwargs["timeout"], 10)
        self.assertEqual(mocked.call_args.kwargs["headers"]["User-Agent"], config.USER_AGENT)

    def test_fetch_openslum(self):
        html = "<h2>Library Genesis</h2><ul><li>libgen.li - UP</li></ul>"
        with mock.patch.object(domain_resolver.requests, "get", return_value=FakeResp(200, text=html)) as mocked:
            annas, libgen = domain_resolver.fetch_openslum_statuses()
        self.assertEqual(libgen, {"libgen.li": "UP"})
        self.assertEqual(mocked.call_args.kwargs["timeout"], 10)


class TestDomainResolverCache(unittest.TestCase):
    def setUp(self):
        self._orig_annas_override = list(config.ANNAS_DOMAINS_OVERRIDE)
        self._orig_libgen_override = list(config.LIBGEN_DOMAINS_OVERRIDE)
        domain_resolver._reset_cache()

    def tearDown(self):
        config.ANNAS_DOMAINS_OVERRIDE = self._orig_annas_override
        config.LIBGEN_DOMAINS_OVERRIDE = self._orig_libgen_override
        domain_resolver._reset_cache()

    def _patched_fetchers(self, wiki, annas_statuses, libgen_statuses):
        return (
            mock.patch.object(domain_resolver, "fetch_wikipedia_annas_domains", return_value=wiki),
            mock.patch.object(domain_resolver, "fetch_openslum_statuses", return_value=(annas_statuses, libgen_statuses)),
        )

    def test_blocklist_rejected_even_when_injected_everywhere(self):
        config.ANNAS_DOMAINS_OVERRIDE = ["annas-archive.cc", "annas-archive.su"]
        wiki_patch, slum_patch = self._patched_fetchers(
            ["annas-archive.is", "annas-archive.pk"],
            {"annas-archive.is": "UP", "annas-archive.gd": "UP"},
            {"libgen.li": "UP"},
        )
        with wiki_patch, slum_patch:
            domain_resolver.refresh_domains(force=True)
            domains = domain_resolver.get_annas_domains()
        for phishing in domain_resolver.PHISHING_BLOCKLIST:
            self.assertNotIn(phishing, domains)
        self.assertIn("annas-archive.pk", domains)
        self.assertIn("annas-archive.gd", domains)

    def test_status_based_ordering(self):
        wiki_patch, slum_patch = self._patched_fetchers(
            [],
            {"annas-archive.gl": "DOWN", "annas-archive.pk": "UP", "annas-archive.gd": "DEGRADED"},
            {"libgen.bz": "DOWN", "libgen.li": "UP"},
        )
        with wiki_patch, slum_patch:
            domain_resolver.refresh_domains(force=True)
            annas = domain_resolver.get_annas_domains()
            libgen = domain_resolver.get_libgen_domains()
        self.assertEqual(annas[:3], ["annas-archive.pk", "annas-archive.gd", "annas-archive.gl"])
        self.assertEqual(libgen[0], "libgen.li")
        self.assertGreater(libgen.index("libgen.bz"), libgen.index("libgen.li"))

    def test_mark_domain_failed_demotes(self):
        wiki_patch, slum_patch = self._patched_fetchers([], {"annas-archive.pk": "UP"}, {})
        with wiki_patch, slum_patch:
            domain_resolver.refresh_domains(force=True)
            self.assertEqual(domain_resolver.get_annas_domains()[0], "annas-archive.pk")
            domain_resolver.mark_domain_failed("annas", "annas-archive.pk")
            domains = domain_resolver.get_annas_domains()
        self.assertNotEqual(domains[0], "annas-archive.pk")
        self.assertEqual(domains[-1], "annas-archive.pk")

    def test_env_overrides_included(self):
        config.ANNAS_DOMAINS_OVERRIDE = ["annas-archive.example"]
        config.LIBGEN_DOMAINS_OVERRIDE = ["libgen.example"]
        wiki_patch, slum_patch = self._patched_fetchers([], {}, {})
        with wiki_patch, slum_patch:
            domain_resolver.refresh_domains(force=True)
            self.assertIn("annas-archive.example", domain_resolver.get_annas_domains())
            self.assertIn("libgen.example", domain_resolver.get_libgen_domains())
            self.assertIn(domain_resolver.get_primary_annas_domain(), domain_resolver.get_annas_domains())

    def test_snapshot_shape_and_copy_isolation(self):
        wiki_patch, slum_patch = self._patched_fetchers(["annas-archive.pk"], {"annas-archive.pk": "UP"}, {"libgen.li": "UP"})
        with wiki_patch, slum_patch:
            snapshot = domain_resolver.get_status_snapshot(force_refresh=True)
        self.assertEqual(set(snapshot.keys()), {"annas", "libgen", "updated_at", "sources"})
        self.assertIn(("annas-archive.pk", "UP"), snapshot["annas"])
        self.assertIn(("libgen.li", "UP"), snapshot["libgen"])
        self.assertTrue(snapshot["sources"]["wikipedia"])
        self.assertTrue(snapshot["sources"]["openslum"])
        domains = domain_resolver.get_annas_domains()
        domains.append("mutated.example")
        self.assertNotIn("mutated.example", domain_resolver.get_annas_domains())


class TestRanking(unittest.TestCase):
    def test_normalize_text(self):
        self.assertEqual(ranking.normalize_text("Résumé Café!"), "resume cafe")
        self.assertEqual(ranking.normalize_text("  Hello,   WORLD...  "), "hello world")
        self.assertEqual(ranking.normalize_text(""), "")
        self.assertEqual(ranking.normalize_text(None), "")

    def test_tokenize(self):
        self.assertEqual(ranking.tokenize("I am a robot"), ["am", "robot"])
        self.assertEqual(ranking.tokenize("a b c"), ["a", "b", "c"])
        self.assertEqual(ranking.tokenize("Résumé Writing"), ["resume", "writing"])

    def test_extract_year(self):
        self.assertEqual(ranking.extract_year("2023"), 2023)
        self.assertEqual(ranking.extract_year("Jan 2020 edition"), 2020)
        self.assertEqual(ranking.extract_year(1999), 1999)
        self.assertEqual(ranking.extract_year("unknown"), 0)
        self.assertEqual(ranking.extract_year(None), 0)
        self.assertEqual(ranking.extract_year("999"), 0)
        self.assertEqual(ranking.extract_year("2100"), 0)

    def test_exact_title_beats_newer_unrelated(self):
        exact_old = {"title": "Dune", "author": "Frank Herbert", "year": "1965", "downloadable": False}
        unrelated_new = {"title": "Dune Messiah Fan Guide Cookbook", "author": "Someone Else", "year": "2024", "downloadable": True}
        ordered = ranking.sort_results([unrelated_new, exact_old], "Dune", "relevance")
        self.assertIs(ordered[0], exact_old)
        self.assertGreater(ranking.relevance_score(exact_old, "Dune"), ranking.relevance_score(unrelated_new, "Dune"))

    def test_newer_edition_wins_tie_on_same_title(self):
        old = {"title": "Dune", "author": "Frank Herbert", "year": "1965"}
        new = {"title": "Dune", "author": "Frank Herbert", "year": "2021"}
        ordered = ranking.sort_results([old, new], "Dune", "relevance")
        self.assertIs(ordered[0], new)

    def test_isbn_exact_match(self):
        book = {"title": "Some Book", "author": "A B", "year": "2020", "isbn": "978-0-13-468599-1"}
        self.assertGreaterEqual(ranking.relevance_score(book, "9780134685991"), 120.0)
        self.assertGreaterEqual(ranking.relevance_score(book, "978-0-13-468599-1"), 120.0)

    def test_accent_and_case_insensitive(self):
        book = {"title": "Résumé Writing", "author": "Someone", "year": "2022"}
        self.assertGreater(ranking.relevance_score(book, "RESUME writing"), 100.0)

    def test_newest_sort_mode(self):
        exact_old = {"title": "Dune", "author": "Frank Herbert", "year": "1965"}
        unrelated_new = {"title": "Totally Different Book", "author": "X Y", "year": "2024"}
        ordered = ranking.sort_results([exact_old, unrelated_new], "Dune", "newest")
        self.assertIs(ordered[0], unrelated_new)

    def test_sort_does_not_mutate_input(self):
        books = [{"title": "B Book", "year": "2001"}, {"title": "A Book", "year": "2002"}]
        original = list(books)
        ranking.sort_results(books, "book", "newest")
        self.assertEqual(books, original)

    def test_dedupe_keeps_distinct_formats_without_md5(self):
        pdf = {"title": "Same Title", "author": "Same Author", "extension": "PDF", "source": "libgen"}
        epub = {"title": "Same Title", "author": "Same Author", "extension": "EPUB", "source": "libgen"}
        self.assertEqual(len(ranking.dedupe_books([pdf, epub])), 2)

    def test_dedupe_by_md5_prefers_better_entry(self):
        weak = {"title": "T", "author": "A", "md5": "ABC123", "extension": "PDF", "source": "libgen", "downloadable": False}
        strong = {"title": "T", "author": "A", "md5": "abc123", "extension": "PDF", "source": "libgen", "downloadable": True, "year": "2020", "size": "1 MB"}
        deduped = ranking.dedupe_books([weak, strong])
        self.assertEqual(len(deduped), 1)
        self.assertIs(deduped[0], strong)


class TestProfileStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "profiles.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_legacy_migration(self):
        import sqlite3
        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE profiles (user_id INTEGER PRIMARY KEY, format TEXT NOT NULL, updated_at INTEGER DEFAULT 0)"
        )
        conn.execute("INSERT INTO profiles (user_id, format, updated_at) VALUES (7, 'PDF', 123)")
        conn.commit()
        conn.close()
        self.assertEqual(profile_store.get_profile(7, db_path=self.db), {"format": "PDF", "sort_by": "relevance"})
        conn = sqlite3.connect(self.db)
        columns = [r[1] for r in conn.execute("PRAGMA table_info(profiles)").fetchall()]
        conn.close()
        self.assertIn("sort_by", columns)

    def test_format_and_sort_roundtrip(self):
        self.assertIsNone(profile_store.get_profile(1, db_path=self.db))
        self.assertEqual(profile_store.get_sort(1, db_path=self.db), "relevance")
        profile_store.set_format(1, "PDF", db_path=self.db)
        self.assertEqual(profile_store.get_format(1, db_path=self.db), "PDF")
        profile_store.set_sort(1, "newest", db_path=self.db)
        self.assertEqual(profile_store.get_profile(1, db_path=self.db), {"format": "PDF", "sort_by": "newest"})
        profile_store.set_format(1, "EPUB", db_path=self.db)
        self.assertEqual(profile_store.get_profile(1, db_path=self.db), {"format": "EPUB", "sort_by": "newest"})
        for fmt in ("ALL", "MOBI"):
            profile_store.set_format(1, fmt, db_path=self.db)
            self.assertEqual(profile_store.get_format(1, db_path=self.db), fmt)

    def test_set_sort_new_user_defaults_all(self):
        profile_store.set_sort(2, "newest", db_path=self.db)
        self.assertEqual(profile_store.get_profile(2, db_path=self.db), {"format": "ALL", "sort_by": "newest"})

    def test_validation_errors(self):
        with self.assertRaises(ValueError):
            profile_store.set_format(1, "AZW", db_path=self.db)
        with self.assertRaises(ValueError):
            profile_store.set_sort(1, "oldest", db_path=self.db)

    def test_clear_and_reset_defaults(self):
        profile_store.set_format(3, "MOBI", db_path=self.db)
        profile_store.set_sort(3, "newest", db_path=self.db)
        profile_store.clear(3, db_path=self.db)
        self.assertIsNone(profile_store.get_profile(3, db_path=self.db))
        profile_store.set_format(3, "PDF", db_path=self.db)
        profile_store.reset_defaults(3, db_path=self.db)
        self.assertEqual(profile_store.get_profile(3, db_path=self.db), {"format": "ALL", "sort_by": "relevance"})


class TestDataFetcherHelpers(unittest.TestCase):
    def test_parse_size_bytes(self):
        self.assertEqual(data_fetcher.parse_size_bytes("3 MB"), 3 * 1024 * 1024)
        self.assertEqual(data_fetcher.parse_size_bytes("1780 KB"), 1780 * 1024)
        self.assertEqual(data_fetcher.parse_size_bytes("12.4 MB"), int(12.4 * 1024 * 1024))
        self.assertEqual(data_fetcher.parse_size_bytes("1 B"), 1)
        self.assertIsNone(data_fetcher.parse_size_bytes(""))
        self.assertIsNone(data_fetcher.parse_size_bytes("garbage"))
        self.assertIsNone(data_fetcher.parse_size_bytes(None))

    def test_build_annas_search_url(self):
        url = data_fetcher.build_annas_search_url("annas-archive.pk", "clean code")
        self.assertTrue(url.startswith("https://annas-archive.pk/search?q="))
        self.assertNotIn("ext=", url)
        self.assertIn("clean", url)
        self.assertEqual(
            data_fetcher.build_annas_search_url("annas-archive.pk", "clean code", "PDF"),
            "https://annas-archive.pk/search?q=clean+code&ext=pdf",
        )
        self.assertNotIn("ext=", data_fetcher.build_annas_search_url("annas-archive.pk", "x", "ALL"))
        self.assertIn("&ext=mobi", data_fetcher.build_annas_search_url("annas-archive.gd", "x", "mobi"))

    def test_is_challenge_page(self):
        self.assertTrue(data_fetcher.is_challenge_page(403, ""))
        self.assertTrue(data_fetcher.is_challenge_page(429, ""))
        self.assertTrue(data_fetcher.is_challenge_page(503, ""))
        self.assertTrue(data_fetcher.is_challenge_page(200, "DDoS-Guard protecting this site"))
        self.assertTrue(data_fetcher.is_challenge_page(200, "cf-browser-verification"))
        self.assertTrue(data_fetcher.is_challenge_page(200, "Just a moment..."))
        self.assertTrue(data_fetcher.is_challenge_page(200, "Attention Required! | Cloudflare"))
        self.assertFalse(data_fetcher.is_challenge_page(200, "<html>normal results</html>"))


class TestLibgenSearch(unittest.TestCase):
    def _merged_handler(self, url, params, timeout):
        topic = (params or {}).get("topics[]")
        if topic == "l":
            html = "<table>" + libgen_row("Same Title", "An Author", "2020", "1 MB", "EPUB", "a" * 32) + "</table>"
        else:
            html = "<table>" + libgen_row("Same Title", "An Author", "2020", "2 MB", "PDF", "b" * 32) + "</table>"
        return FakeResp(200, text=html)

    def test_filter_by_format_before_dedupe_pdf_after_epub_bug(self):
        session = FakeSession(self._merged_handler)
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.li"]):
            result = data_fetcher.libgen_search_books("Same Title", "PDF")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["domain"], "libgen.li")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["extension"], "PDF")
        self.assertEqual(result["results"][0]["md5"], "b" * 32)
        self.assertEqual(result["results"][0]["source"], "libgen")
        self.assertEqual(result["results"][0]["libgen_domain"], "libgen.li")
        self.assertTrue(result["results"][0]["downloadable"])

    def test_all_formats_kept_and_both_topics_fetched_with_joined_columns(self):
        session = FakeSession(self._merged_handler)
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.li"]):
            result = data_fetcher.libgen_search_books("Same Title", "ALL")
        self.assertEqual(sorted(r["extension"] for r in result["results"]), ["EPUB", "PDF"])
        topics = [c["params"]["topics[]"] for c in session.calls]
        self.assertEqual(topics, ["l", "f"])
        for call in session.calls:
            self.assertEqual(call["params"]["columns[]"], "t,a")
            self.assertEqual(call["params"]["objects[]"], "f")
            self.assertEqual(str(call["params"]["res"]), "50")
            self.assertEqual(call["timeout"], (10, 25))

    def test_mirror_fallback_marks_failed(self):
        def handler(url, params, timeout):
            if "libgen.bad" in url:
                return FakeResp(503, text="down")
            return self._merged_handler(url, params, timeout)

        session = FakeSession(handler)
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.bad", "libgen.li"]), \
             mock.patch.object(domain_resolver, "mark_domain_failed") as mark_failed:
            result = data_fetcher.libgen_search_books("Same Title", "ALL")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["domain"], "libgen.li")
        mark_failed.assert_called_with("libgen", "libgen.bad")

    def test_pdf_plus_epub_and_format_fallback(self):
        md5_pdf = "a" * 32
        md5_epub = "b" * 32
        md5_mobi = "c" * 32
        html_mixed = (
            "<table>"
            + libgen_row("Book A", "Author", "2024", "5 MB", "pdf", md5_pdf)
            + libgen_row("Book B", "Author", "2026", "4 MB", "epub", md5_epub)
            + libgen_row("Book C", "Author", "2025", "3 MB", "mobi", md5_mobi)
            + "</table>"
        )
        session = FakeSession(
            lambda url, params, timeout: FakeResp(
                200, text=html_mixed if params["topics[]"] == "l" else "<table></table>"
            )
        )
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.gl"]):
            res_both = data_fetcher.libgen_search_books("Book", "PDF+EPUB")
        self.assertEqual(sorted(r["extension"] for r in res_both["results"]), ["EPUB", "PDF"])
        self.assertNotIn("note", res_both)

        # When only EPUB exists and user requests PDF, fall back to showing EPUB with a note
        html_epub_only = "<table>" + libgen_row("Terraform at Scale", "Robert Glenn", "2026", "9 MB", "epub", md5_epub) + "</table>"
        session2 = FakeSession(
            lambda url, params, timeout: FakeResp(
                200, text=html_epub_only if params["topics[]"] == "l" else "<table></table>"
            )
        )
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session2), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.gl"]):
            res_fb = data_fetcher.libgen_search_books("Terraform at Scale", "PDF")
        self.assertEqual([r["extension"] for r in res_fb["results"]], ["EPUB"])
        self.assertIn("No PDF found", res_fb["note"])

    def test_unavailable_when_all_mirrors_fail(self):
        session = FakeSession(lambda url, params, timeout: FakeResp(503, text="down"))
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.li"]), \
             mock.patch.object(domain_resolver, "mark_domain_failed"):
            result = data_fetcher.libgen_search_books("Nope", None)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["results"], [])

    def test_extract_isbn_formats(self):
        self.assertEqual(data_fetcher.extract_isbn("9781098116736"), "9781098116736")
        self.assertEqual(data_fetcher.extract_isbn("978-1-098-11673-6"), "9781098116736")
        self.assertEqual(data_fetcher.extract_isbn("ISBN: 0-201-63361-2"), "0201633612")
        self.assertEqual(data_fetcher.extract_isbn("012345678x"), "012345678X")
        self.assertIsNone(data_fetcher.extract_isbn("Terraform: Up and Running"))
        self.assertIsNone(data_fetcher.extract_isbn("12345"))

    def test_isbn_search_uses_i_column_strips_hyphens_and_cleans_edition_badge(self):
        md5_epub = "a" * 32
        html_isbn = (
            "<table><tr>"
            '<td><a href="edition.php?id=146077039">Terraform: Up and Running, 3rd Edition <i>3</i></a>'
            '<br/><a><i><font color="green"> 9781098116736; 9781098116743</font></i></a></td>'
            "<td>Yevgeniy Brikman</td><td>O'Reilly</td><td>2022</td><td>English</td>"
            '<td>451</td><td><a href="/file.php?id=1">9 MB</a></td><td>epub</td>'
            f'<td><a href="/ads.php?md5={md5_epub}">1</a></td></tr></table>'
        )
        session = FakeSession(lambda url, params, timeout: FakeResp(200, text=html_isbn if params["topics[]"] == "l" else "<table></table>"))
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.gl"]):
            result = data_fetcher.libgen_search_books("978-1-098-11673-6", "ALL")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["results"]), 1)
        book = result["results"][0]
        self.assertEqual(book["title"], "Terraform: Up and Running, 3rd Edition")
        self.assertIn("9781098116736", book["isbn"])
        self.assertEqual(session.calls[0]["params"]["columns[]"], "i")
        self.assertEqual(session.calls[0]["params"]["req"], "9781098116736")

    def test_isbn_epub_match_resolves_sibling_pdfs_when_profile_is_pdf(self):
        md5_epub = "a" * 32
        md5_pdf = "b" * 32
        html_isbn = (
            "<table><tr>"
            '<td><a href="edition.php?id=1">Terraform: Up and Running, 3rd Edition <i>3</i></a></td>'
            "<td>Yevgeniy Brikman</td><td>O'Reilly</td><td>2022</td><td>English</td>"
            '<td>451</td><td><a href="/file.php?id=1">9 MB</a></td><td>epub</td>'
            f'<td><a href="/ads.php?md5={md5_epub}">1</a></td></tr></table>'
        )
        html_title = (
            "<table><tr>"
            '<td><a href="edition.php?id=2">Terraform: Up and Running <i>3</i></a></td>'
            "<td>Yevgeniy Brikman</td><td>O'Reilly</td><td>2022</td><td>English</td>"
            '<td>451</td><td><a href="/file.php?id=2">10 MB</a></td><td>pdf</td>'
            f'<td><a href="/ads.php?md5={md5_pdf}">1</a></td></tr></table>'
        )
        def handler(url, params, timeout):
            if params["columns[]"] == "i" and params["topics[]"] == "l":
                return FakeResp(200, text=html_isbn)
            if params["columns[]"] == "t,a" and params["topics[]"] == "l":
                return FakeResp(200, text=html_title)
            return FakeResp(200, text="<table></table>")

        session = FakeSession(handler)
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.gl"]):
            result = data_fetcher.libgen_search_books("9781098116736", "PDF")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["extension"], "PDF")
        self.assertEqual(result["resolved_title"], "Terraform: Up and Running")
        self.assertIn("9781098116736", result["note"])
        self.assertIn("showing PDF editions", result["note"])

    def test_isbn_falls_back_to_available_format_when_no_sibling_pdf(self):
        md5_epub = "a" * 32
        html_isbn = (
            "<table><tr>"
            '<td><a href="edition.php?id=1">Unique EPUB Book</a></td>'
            "<td>Author</td><td>Pub</td><td>2023</td><td>English</td>"
            '<td>200</td><td><a href="/file.php?id=1">2 MB</a></td><td>epub</td>'
            f'<td><a href="/ads.php?md5={md5_epub}">1</a></td></tr></table>'
        )
        def handler(url, params, timeout):
            if params["columns[]"] == "i" and params["topics[]"] == "l":
                return FakeResp(200, text=html_isbn)
            return FakeResp(200, text="<table></table>")

        session = FakeSession(handler)
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.gl"]):
            result = data_fetcher.libgen_search_books("9781098116736", "PDF")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["extension"], "EPUB")
        self.assertIn("showing available formats", result["note"])


class TestAnnasSearch(unittest.TestCase):
    def test_protected_on_ddos_guard_403(self):
        session = FakeSession(lambda url, params, timeout: FakeResp(403, text="DDoS-Guard challenge"))
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_annas_domains", return_value=["annas-archive.pk", "annas-archive.gd", "annas-archive.gl"]):
            result = data_fetcher.annas_search_books("Dune", "PDF")
        self.assertEqual(result["status"], "protected")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["domain"], "annas-archive.pk")
        self.assertIn("annas-archive.pk", result["search_url"])
        self.assertIn("ext=pdf", result["search_url"])
        self.assertEqual(len(session.calls), 2)
        for call in session.calls:
            self.assertEqual(call["timeout"], (10, 15))

    def test_md5_cards_parsed_and_filtered(self):
        html = (
            "<div><h3><a href=\"/md5/" + "a" * 32 + "\">EPUB Book</a></h3>"
            "<div>Some Author · 2021 · EPUB · 2 MB</div></div>"
            "<div><h3><a href=\"/md5/" + "b" * 32 + "\">PDF Book</a></h3>"
            "<div>Other Author · 2022 · PDF · 3 MB</div></div>"
        )
        session = FakeSession(lambda url, params, timeout: FakeResp(200, text=html))
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_annas_domains", return_value=["annas-archive.pk"]):
            result = data_fetcher.annas_search_books("Book", "EPUB")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["domain"], "annas-archive.pk")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["extension"], "EPUB")
        self.assertEqual(result["results"][0]["md5"], "a" * 32)

    def test_md5_cards_with_cover_anchor_before_title_anchor(self):
        md5 = "d" * 32
        html = (
            f'<div><a href="/md5/{md5}"><img src="cover.jpg"></a>'
            f'<h3><a href="/md5/{md5}">Cover Book Title</a></h3>'
            "<span>Jane Doe · 2019 · MOBI · 4 MB</span></div>"
        )
        session = FakeSession(lambda url, params, timeout: FakeResp(200, text=html))
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session), \
             mock.patch.object(domain_resolver, "get_annas_domains", return_value=["annas-archive.pk"]):
            result = data_fetcher.annas_search_books("Cover", None)
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["title"], "Cover Book Title")
        self.assertEqual(result["results"][0]["author"], "Jane Doe")
        self.assertEqual(result["results"][0]["extension"], "MOBI")


class TestForcoderSearch(unittest.TestCase):
    HTML = (
        '<div class="posts">'
        '<article class="latestPost excerpt">'
        '<header><h2 class="title front-view-title">'
        '<a href="https://forcoder.net/picking-pico/">Picking the Pico</a>'
        '</h2><div class="post-info"><span class="thetime date updated">'
        '<span>December 24, 2026</span></span></div></header>'
        '<div class="front-view-content full-post">'
        '<p style="text-align:center;">English | 2026 | ISBN: 9781806380039 | '
        '334 Pages | PDF, EPUB | 363 MB</p></div>'
        '</article>'
        '<article class="latestPost excerpt">'
        '<header><h2 class="title front-view-title">'
        '<a href="/python-cybersecurity/">Introduction to Python for Cybersecurity</a>'
        '</h2></header>'
        '<div class="front-view-content full-post">'
        '<p>English | 2027 | ISBN: 9798994775509 | 214 Pages | EPUB | 12 MB</p>'
        '</div></article>'
        '<article class="latestPost excerpt">'
        '<header><h2 class="title front-view-title">'
        '<a href="https://forcoder.net/learn-ai-coding-course/">Learn AI Coding</a>'
        '</h2></header>'
        '<div class="front-view-content full-post">'
        '<p>English | MP4 | AVC 1920×1080 | AAC 44KHz 2ch | 3 Lessons (1h 5m) | 536 MB</p>'
        '</div></article>'
        '</div>'
    )

    def test_build_forcoder_search_url(self):
        self.assertEqual(
            data_fetcher.build_forcoder_search_url("clean code"),
            "https://forcoder.net/?s=clean+code",
        )
        self.assertEqual(
            data_fetcher.build_forcoder_search_url("C++ & Rust", "https://mirror.example/"),
            "https://mirror.example/?s=C%2B%2B+%26+Rust",
        )

    def test_parse_results_metadata_and_skips_courses(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(self.HTML, "html.parser")
        results = data_fetcher.parse_forcoder_results(soup, "https://forcoder.net/?s=python")
        self.assertEqual(len(results), 2)
        first = results[0]
        self.assertEqual(first["title"], "Picking the Pico")
        self.assertEqual(first["url"], "https://forcoder.net/picking-pico/")
        self.assertEqual(first["year"], "2026")
        self.assertEqual(first["extension"], "PDF, EPUB")
        self.assertEqual(first["size"], "363 MB")
        self.assertEqual(first["size_bytes"], 363 * 1024 * 1024)
        self.assertEqual(first["isbn"], "9781806380039")
        self.assertEqual(first["source"], "forcoder")
        self.assertFalse(first["downloadable"])
        second = results[1]
        self.assertEqual(second["url"], "https://forcoder.net/python-cybersecurity/")
        self.assertEqual(second["extension"], "EPUB")

    def test_parse_applies_preferred_format_filter(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(self.HTML, "html.parser")
        pdf_results = data_fetcher.parse_forcoder_results(soup, preferred_format="PDF")
        self.assertEqual(len(pdf_results), 1)
        self.assertEqual(pdf_results[0]["title"], "Picking the Pico")
        self.assertEqual(pdf_results[0]["extension"], "PDF")
        mobi_results = data_fetcher.parse_forcoder_results(soup, preferred_format="MOBI")
        self.assertEqual(mobi_results, [])

    def test_search_ok_via_flaresolverr_session(self):
        data_fetcher._forcoder_session_ready = False
        calls = []

        def fake_post(payload, timeout):
            calls.append(payload)
            if payload["cmd"] == "sessions.create":
                return {"status": "ok"}
            self.assertEqual(payload["cmd"], "request.get")
            self.assertEqual(payload["session"], data_fetcher._FORCODER_SESSION)
            return {"status": "ok", "solution": {"status": 200, "response": self.HTML}}

        with mock.patch.object(data_fetcher, "_forcoder_flare_post", side_effect=fake_post):
            result = data_fetcher.forcoder_search_books("python", "ALL")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["domain"], "forcoder.net")
        self.assertEqual(result["search_url"], "https://forcoder.net/?s=python")
        self.assertEqual(len(result["results"]), 2)
        create_calls = [c for c in calls if c["cmd"] == "sessions.create"]
        self.assertEqual(create_calls[0]["proxy"], {"url": ""})
        self.assertTrue(any(c["cmd"] == "request.get" and c["url"] == "https://forcoder.net/?s=python" for c in calls))
        data_fetcher._forcoder_session_ready = False

    def test_search_returns_protected_on_challenge(self):
        with mock.patch.object(
            data_fetcher, "_forcoder_fetch_html", side_effect=data_fetcher.ForcoderBlocked("challenge")
        ):
            result = data_fetcher.forcoder_search_books("Dune", None)
        self.assertEqual(result["status"], "protected")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["search_url"], "https://forcoder.net/?s=Dune")

    def test_search_returns_unavailable_on_error(self):
        with mock.patch.object(
            data_fetcher, "_forcoder_fetch_html", side_effect=RuntimeError("connection refused")
        ):
            result = data_fetcher.forcoder_search_books("Dune", None)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["results"], [])


class TestGutendexAndOpenLibrary(unittest.TestCase):
    def test_gutendex_picks_epub_for_all(self):
        payload = {"results": [{
            "title": "Pride and Prejudice",
            "authors": [{"name": "Austen, Jane"}],
            "formats": {
                "application/epub+zip": "https://example.org/p.epub",
                "text/html": "https://example.org/p.html",
            },
        }]}
        session = FakeSession(lambda url, params, timeout: FakeResp(200, json_data=payload))
        with mock.patch.object(data_fetcher, "_get_direct_session", return_value=session):
            result = data_fetcher.gutendex_search_books("Pride", "ALL")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["results"]), 1)
        book = result["results"][0]
        self.assertEqual(book["source"], "gutendex")
        self.assertEqual(book["extension"], "EPUB")
        self.assertEqual(book["download_url"], "https://example.org/p.epub")
        self.assertTrue(book["downloadable"])

    def test_gutendex_pdf_returns_empty_cleanly(self):
        session = FakeSession(lambda url, params, timeout: FakeResp(200, json_data={"results": []}))
        with mock.patch.object(data_fetcher, "_get_direct_session", return_value=session):
            result = data_fetcher.gutendex_search_books("Pride", "PDF")
        self.assertEqual(result["results"], [])
        self.assertEqual(session.calls, [])

    def test_openlibrary_catalog_entry(self):
        payload = {"docs": [{
            "key": "/works/OL123W",
            "title": "Dune",
            "author_name": ["Frank Herbert"],
            "first_publish_year": 1965,
            "isbn": ["9780441172719", "0441172717"],
            "ebook_access": "public",
        }]}
        session = FakeSession(lambda url, params, timeout: FakeResp(200, json_data=payload))
        with mock.patch.object(data_fetcher, "_get_direct_session", return_value=session):
            result = data_fetcher.openlibrary_search_books("Dune", None)
        self.assertEqual(result["status"], "ok")
        book = result["results"][0]
        self.assertEqual(book["source"], "openlibrary")
        self.assertEqual(book["extension"], "")
        self.assertEqual(book["url"], "https://openlibrary.org/works/OL123W")
        self.assertEqual(book["isbn"], "9780441172719")
        self.assertFalse(book["downloadable"])


class TestDownloadBookDirect(unittest.TestCase):
    def test_direct_download_url_streams(self):
        session = FakeSession(lambda url, params, timeout: FakeStreamResp())
        book = {"title": "Direct Book", "extension": "EPUB", "source": "gutendex",
                "download_url": "https://example.org/book.epub"}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(data_fetcher, "_get_direct_session", return_value=session):
            path, filename, size = data_fetcher.download_book(book, dest_dir=tmp)
            self.assertEqual(size, len(b"hello world"))
            self.assertTrue(filename.endswith(".epub"))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"hello world")

    def test_link_only_book_raises(self):
        with self.assertRaises(data_fetcher.DownloadError):
            data_fetcher.download_book({"source": "annas", "title": "X"})

    def test_tor_health(self):
        session = FakeSession(lambda url, params, timeout: FakeResp(200, json_data={"IsTor": True}))
        with mock.patch.object(data_fetcher, "_get_tor_session", return_value=session):
            self.assertTrue(data_fetcher.check_tor_health())
        self.assertEqual(session.calls[0]["timeout"], 10)
        self.assertIn("check.torproject.org", session.calls[0]["url"])

    def test_libgen_download_tries_book_domain_then_fallbacks(self):
        md5 = "c" * 32

        class AdsSession:
            def get(self, url, params=None, timeout=None, stream=False):
                if "ads.php" in url:
                    if "libgen.bad" in url:
                        return FakeResp(404, "")
                    return FakeResp(200, f'<a href="get.php?md5={md5}&amp;key=KEY">get</a>')
                return FakeStreamResp()

        book = {"title": "Fallback Book", "extension": "PDF", "md5": md5,
                "source": "libgen", "libgen_domain": "libgen.bad", "size": "1 MB"}
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(data_fetcher, "_get_tor_session", return_value=AdsSession()), \
             mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.bad", "libgen.li"]):
            path, filename, size = data_fetcher.download_book(book, dest_dir=tmp)
        self.assertEqual(size, len(b"hello world"))
        self.assertTrue(filename.endswith(".pdf"))


def make_state(books, sid="abc123", query="Dune", sort_by="relevance", **extra):
    state = {
        "sid": sid,
        "query": query,
        "results": list(books),
        "sort_by": sort_by,
        "annas_search_url": "https://annas-archive.pk/search?q=Dune",
        "annas_domain": "annas-archive.pk",
    }
    state.update(extra)
    return state


def all_buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


class TestBotRendering(unittest.TestCase):
    def test_httpx_logger_silenced(self):
        import logging
        self.assertEqual(logging.getLogger("httpx").level, logging.WARNING)
        self.assertEqual(logging.getLogger("httpcore").level, logging.WARNING)

    def test_html_escaping(self):
        books = [make_book(1, title="<b>Bad & Title</b>", author="<i>Evil</i> & Co",
                           url="https://example.org/?a=1&b=2")]
        text, _markup = bot.render_search_page(make_state(books, query="<script>&alert</script>"), 0)
        self.assertNotIn("<script>", text)
        self.assertNotIn("<b>Bad & Title</b>", text)
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("&amp;", text)

    def test_no_raw_markdown_and_card_format(self):
        book = make_book(1, title="Dune", author="Frank Herbert", year="2021",
                         extension="PDF", size="12.4 MB", source="libgen",
                         url="https://libgen.li/edition.php?id=1")
        text, _markup = bot.render_search_page(make_state([book]), 0)
        self.assertNotIn("**", text)
        self.assertIn("<b>1.</b>", text)
        self.assertIn('<a href="https://libgen.li/edition.php?id=1">Dune</a>', text)
        self.assertIn("<i>Frank Herbert</i>", text)
        self.assertIn("2021", text)
        self.assertIn("<code>PDF</code>", text)
        self.assertIn("12.4 MB", text)
        self.assertIn("📚 LibGen", text)

    def test_length_guarantee_with_huge_title_and_url(self):
        books = []
        for i in range(1, 6):
            books.append(make_book(i, title="x" * 5000, author="y" * 1000,
                                   url="https://example.org/" + "z" * 5000))
        text, _markup = bot.render_search_page(
            make_state(books, query="q" * 5000, annas_search_url="https://annas-archive.pk/search?q=" + "q" * 5000), 0)
        self.assertLessEqual(len(text), 3900)
        self.assertIn("xxxxx", text)

    def test_pagination_buttons(self):
        books = [make_book(i, title=f"Book {i}") for i in range(1, 13)]
        text0, markup0 = bot.render_search_page(make_state(books), 0)
        self.assertIn("Book 1", text0)
        self.assertIn("Book 5", text0)
        self.assertNotIn("Book 6", text0)
        buttons0 = all_buttons(markup0)
        self.assertTrue(any(b.text == "▶️" for b in buttons0))
        self.assertFalse(any(b.text == "◀️" for b in buttons0))
        self.assertTrue(any(b.text == "Page 1/3" and b.callback_data == "noop" for b in buttons0))

        text1, markup1 = bot.render_search_page(make_state(books), 1)
        self.assertIn("Book 6", text1)
        self.assertIn("Book 10", text1)
        self.assertNotIn("Book 11", text1)
        buttons1 = all_buttons(markup1)
        self.assertTrue(any(b.callback_data == "pg:abc123:0" for b in buttons1))
        self.assertTrue(any(b.callback_data == "pg:abc123:2" for b in buttons1))

        _text2, markup2 = bot.render_search_page(make_state(books), 2)
        self.assertFalse(any(b.text == "▶️" for b in all_buttons(markup2)))

    def test_download_button_row_compact(self):
        books = [make_book(i, title=f"Book {i}") for i in range(1, 8)]
        _text, markup = bot.render_search_page(make_state(books), 0)
        download_rows = [row for row in markup.inline_keyboard if row and row[0].text.startswith("⬇️")]
        self.assertEqual(len(download_rows), 1)
        self.assertEqual(len(download_rows[0]), 5)
        self.assertEqual([b.text for b in download_rows[0]], ["⬇️ 1", "⬇️ 2", "⬇️ 3", "⬇️ 4", "⬇️ 5"])
        self.assertEqual(
            [b.callback_data for b in download_rows[0]],
            [f"dl:abc123:{i}" for i in range(5)],
        )
        _text1, markup1 = bot.render_search_page(make_state(books), 1)
        callbacks1 = [b.callback_data for b in all_buttons(markup1) if str(b.callback_data).startswith("dl:")]
        self.assertEqual(callbacks1, ["dl:abc123:5", "dl:abc123:6"])

    def test_sort_toggle_button(self):
        books = [make_book(1)]
        _t, markup = bot.render_search_page(make_state(books, sort_by="relevance"), 0)
        self.assertTrue(any(b.text == "⇅ Newest" and b.callback_data == "so:abc123:newest" for b in all_buttons(markup)))
        _t, markup = bot.render_search_page(make_state(books, sort_by="newest"), 0)
        self.assertTrue(any(b.text == "⇅ Relevance" and b.callback_data == "so:abc123:relevance" for b in all_buttons(markup)))

    def test_annas_url_button(self):
        books = [make_book(1)]
        _t, markup = bot.render_search_page(make_state(books), 0)
        annas_buttons = [
            b for b in all_buttons(markup)
            if b.url == "https://annas-archive.pk/search?q=Dune"
        ]
        self.assertEqual(len(annas_buttons), 1)
        self.assertIn("🌐 Search on Anna's Archive (annas-archive.pk)", annas_buttons[0].text)

    def test_forcoder_url_button(self):
        books = [make_book(1)]
        _t, markup = bot.render_search_page(make_state(books), 0)
        last_row = markup.inline_keyboard[-1]
        self.assertEqual(len(last_row), 1)
        self.assertEqual(last_row[0].url, "https://forcoder.net/?s=Dune")
        self.assertIn("forcoder.net", last_row[0].text)

    def test_forcoder_status_note_when_empty(self):
        state = make_state([], query="Dune", forcoder_status="protected")
        text, _markup = bot.render_search_page(state, 0)
        self.assertIn("forcoder.net protected by Cloudflare", text)

    def test_annas_domain_derived_from_url(self):
        state = make_state([make_book(1)])
        del state["annas_domain"]
        _t, markup = bot.render_search_page(state, 0)
        annas_buttons = [
            b for b in all_buttons(markup)
            if b.url == "https://annas-archive.pk/search?q=Dune"
        ]
        self.assertIn("annas-archive.pk", annas_buttons[0].text)

    def test_empty_results(self):
        text, markup = bot.render_search_page(make_state([], libgen_status="unavailable", annas_status="protected"), 0)
        self.assertIn("No results", text)
        self.assertIn("LibGen mirrors unreachable", text)
        self.assertIn("DDoS-Guard", text)
        self.assertTrue(any(b.text == "Page 1/1" for b in all_buttons(markup)))


@contextlib.contextmanager
def patched_extra_sources():
    """Keep bot search-flow tests offline: stub the megathread sources."""
    extra_names = [
        "ebookhunter_search_books",
        "oceanofpdf_search_books",
        "scanlibs_search_books",
        "coderprog_search_books",
        "freemagazines_search_books",
        "getcomics_search_books",
    ]
    with contextlib.ExitStack() as stack:
        for name in extra_names:
            stack.enter_context(
                mock.patch.object(
                    bot.data_fetcher, name,
                    return_value={"results": [], "status": "ok"},
                )
            )
        yield


def make_context(user_data=None):
    context = mock.MagicMock()
    context.user_data = {} if user_data is None else user_data
    context.bot.send_chat_action = mock.AsyncMock()
    context.bot.send_document = mock.AsyncMock()
    context.bot.send_message = mock.AsyncMock()
    return context


def make_callback_update(data, user_id=42):
    update = mock.MagicMock()
    update.message = None
    update.effective_user.id = user_id
    update.effective_chat.id = user_id
    query = mock.MagicMock()
    query.data = data
    query.answer = mock.AsyncMock()
    query.edit_message_text = mock.AsyncMock()
    update.callback_query = query
    return update


class TestBotCallbacks(unittest.IsolatedAsyncioTestCase):
    async def test_noop_single_answer(self):
        update = make_callback_update("noop")
        await bot.handle_callback(update, make_context())
        self.assertEqual(update.callback_query.answer.await_count, 1)

    async def test_pagination_single_answer_and_html_edit(self):
        books = [make_book(i, title=f"Book {i}") for i in range(1, 13)]
        state = make_state(books)
        update = make_callback_update("pg:abc123:1")
        context = make_context({"searches": OrderedDict([("abc123", state)])})
        await bot.handle_callback(update, context)
        self.assertEqual(update.callback_query.answer.await_count, 1)
        kwargs = update.callback_query.edit_message_text.call_args.kwargs
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        self.assertIn("Book 6", kwargs.get("args", ())[0] if kwargs.get("args") else update.callback_query.edit_message_text.call_args.args[0])

    async def test_format_callback_single_answer(self):
        update = make_callback_update("fmt:PDF")
        with mock.patch.object(bot.profile_store, "set_format") as set_format, \
             mock.patch.object(bot.profile_store, "get_profile", return_value={"format": "PDF", "sort_by": "relevance"}):
            await bot.handle_callback(update, make_context())
        self.assertEqual(update.callback_query.answer.await_count, 1)
        set_format.assert_called_once_with(42, "PDF")
        self.assertEqual(update.callback_query.edit_message_text.call_args.kwargs.get("parse_mode"), "HTML")

    async def test_search_sort_toggle_single_answer_and_reorders(self):
        old = make_book(1, title="Alpha", year="2000")
        new = make_book(2, title="Beta", year="2024", md5="f" * 32)
        state = make_state([old, new], query="")
        update = make_callback_update("so:abc123:newest")
        context = make_context({"searches": OrderedDict([("abc123", state)])})
        await bot.handle_callback(update, context)
        self.assertEqual(update.callback_query.answer.await_count, 1)
        self.assertEqual(state["sort_by"], "newest")
        edited = update.callback_query.edit_message_text.call_args.args[0]
        self.assertLess(edited.index("Beta"), edited.index("Alpha"))

    async def test_download_callback_single_answer_success(self):
        book = make_book(1, title="Dune")
        state = make_state([book])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "dune.epub")
            with open(path, "wb") as fh:
                fh.write(b"payload")
            update = make_callback_update("dl:abc123:0")
            context = make_context({"searches": OrderedDict([("abc123", state)])})
            with mock.patch.object(bot.data_fetcher, "download_book", return_value=(path, "dune.epub", 7)):
                await bot.handle_callback(update, context)
            self.assertEqual(update.callback_query.answer.await_count, 1)
            self.assertEqual(context.bot.send_document.await_count, 1)
            # File must remain saved on disk (never deleted after sending)
            self.assertTrue(os.path.exists(path))
            self.assertIn(path, context.bot.send_document.call_args.kwargs.get("caption", ""))

    async def test_download_callback_large_file_saves_to_disk_without_telegram_upload(self):
        book = make_book(
            1,
            title="Terraform in Depth",
            size="58 MB",
            size_bytes=58 * 1024 * 1024,
            resolved_download_url="https://libgen.gl/get.php?md5=abc&key=XYZ",
        )
        state = make_state([book])
        text, markup = bot.render_search_page(state, 0)
        self.assertIn("Terraform in Depth", text)
        self.assertTrue(any(b.text == "💾 1" for b in all_buttons(markup)))

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "Terraform in Depth.pdf")
            with open(path, "wb") as fh:
                fh.write(b"x")
            update = make_callback_update("dl:abc123:0")
            context = make_context({"searches": OrderedDict([("abc123", state)])})
            with mock.patch.object(
                bot.data_fetcher,
                "download_book",
                return_value=(path, "Terraform in Depth.pdf", 58 * 1024 * 1024),
            ):
                await bot.handle_callback(update, context)
            self.assertEqual(update.callback_query.answer.await_count, 1)
            self.assertEqual(context.bot.send_document.await_count, 0)
            self.assertEqual(context.bot.send_message.await_count, 1)
            msg = context.bot.send_message.call_args.kwargs["text"]
            self.assertIn(path, msg)
            self.assertIn("58.0 MB", msg)
            self.assertIn("https://libgen.gl/get.php?md5=abc&amp;key=XYZ", msg)
            self.assertIn("Direct download", msg)
            self.assertIn("Book page", msg)
            self.assertTrue(os.path.exists(path))

    def test_unique_dest_path_avoids_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = data_fetcher._unique_dest_path(tmp, "Book.pdf", "abcdef123456")
            self.assertEqual(p1, os.path.join(tmp, "Book.pdf"))
            with open(p1, "wb") as fh:
                fh.write(b"1")
            p2 = data_fetcher._unique_dest_path(tmp, "Book.pdf", "abcdef123456")
            self.assertEqual(p2, os.path.join(tmp, "Book (abcdef12).pdf"))

    async def test_download_callback_single_answer_on_error_escapes_html(self):
        book = make_book(1, title="<Bad & Title>")
        state = make_state([book])
        update = make_callback_update("dl:abc123:0")
        context = make_context({"searches": OrderedDict([("abc123", state)])})
        with mock.patch.object(bot.data_fetcher, "download_book", side_effect=data_fetcher.DownloadError("nope <x>")):
            await bot.handle_callback(update, context)
        self.assertEqual(update.callback_query.answer.await_count, 1)
        kwargs = context.bot.send_message.call_args.kwargs
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        self.assertIn("&lt;Bad &amp; Title&gt;", kwargs["text"])
        self.assertNotIn("<Bad", kwargs["text"])

    async def test_expired_search_single_answer(self):
        update = make_callback_update("dl:missing:0")
        await bot.handle_callback(update, make_context({"searches": OrderedDict()}))
        self.assertEqual(update.callback_query.answer.await_count, 1)

    async def test_status_refresh_single_answer(self):
        update = make_callback_update("st:refresh")
        snapshot = {
            "annas": [("annas-archive.pk", "UP")],
            "libgen": [("libgen.li", "UP")],
            "updated_at": 123.0,
            "sources": {"wikipedia": True, "openslum": True},
        }
        with mock.patch.object(bot.domain_resolver, "get_status_snapshot", return_value=snapshot), \
             mock.patch.object(bot.data_fetcher, "check_tor_health", return_value=True):
            await bot.handle_callback(update, make_context())
        self.assertEqual(update.callback_query.answer.await_count, 1)
        edited = update.callback_query.edit_message_text.call_args.args[0]
        self.assertIn("annas-archive.pk", edited)
        self.assertIn("Tor", edited)
        self.assertEqual(update.callback_query.edit_message_text.call_args.kwargs.get("parse_mode"), "HTML")


class TestBotMessageFlow(unittest.IsolatedAsyncioTestCase):
    def make_message_update(self, text):
        update = mock.MagicMock()
        update.effective_user.id = 42
        update.effective_chat.id = 42
        update.message.text = text
        sent = mock.MagicMock()
        sent.edit_text = mock.AsyncMock()
        update.message.reply_text = mock.AsyncMock(return_value=sent)
        return update, sent

    async def test_first_message_shows_picker_and_stores_pending(self):
        update, _sent = self.make_message_update("Dune")
        context = make_context()
        with mock.patch.object(bot.profile_store, "get_profile", return_value=None), \
             mock.patch.object(bot.profile_store, "get_format", return_value=None), \
             mock.patch.object(bot.profile_store, "get_sort", return_value="relevance"):
            await bot.handle_message(update, context)
        self.assertEqual(context.user_data.get("pending_query"), "Dune")
        kwargs = update.message.reply_text.call_args.kwargs
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        buttons = all_buttons(kwargs["reply_markup"])
        self.assertTrue(any(b.callback_data == "fmt:ALL" for b in buttons))
        self.assertTrue(any(b.callback_data == "fmt:PDF" for b in buttons))

    async def test_picking_format_executes_pending_search(self):
        update = make_callback_update("fmt:ALL")
        book = make_book(1, title="Dune", year="2021")
        context = make_context({"pending_query": "Dune"})
        with mock.patch.object(bot.profile_store, "set_format") as set_format, \
             mock.patch.object(bot.profile_store, "get_profile", return_value={"format": "ALL", "sort_by": "relevance"}), \
             patched_extra_sources(), \
             mock.patch.object(bot.data_fetcher, "libgen_search_books", return_value={"results": [book], "domain": "libgen.li", "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "annas_search_books", return_value={"results": [], "domain": "annas-archive.pk", "status": "protected", "search_url": "https://annas-archive.pk/search?q=Dune"}), \
             mock.patch.object(bot.data_fetcher, "gutendex_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "forcoder_search_books", return_value={"results": [], "status": "ok", "search_url": "https://forcoder.net/?s=Dune"}), \
             mock.patch.object(bot.data_fetcher, "openlibrary_search_books", return_value={"results": [], "status": "ok"}):
            await bot.handle_callback(update, context)
        self.assertEqual(update.callback_query.answer.await_count, 1)
        set_format.assert_called_once_with(42, "ALL")
        self.assertNotIn("pending_query", context.user_data)
        self.assertEqual(len(context.user_data["searches"]), 1)
        edited_texts = [c.args[0] for c in update.callback_query.edit_message_text.call_args_list]
        self.assertTrue(any("Dune" in t for t in edited_texts))
        for call in update.callback_query.edit_message_text.call_args_list:
            self.assertEqual(call.kwargs.get("parse_mode"), "HTML")

    async def test_message_with_profile_executes_search(self):
        update, sent = self.make_message_update("<Dune & Co>")
        context = make_context()
        book = make_book(1, title="Dune")
        with mock.patch.object(bot.profile_store, "get_profile", return_value={"format": "ALL", "sort_by": "relevance"}), \
             patched_extra_sources(), \
             mock.patch.object(bot.data_fetcher, "libgen_search_books", return_value={"results": [book], "domain": "libgen.li", "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "annas_search_books", return_value={"results": [], "domain": "annas-archive.pk", "status": "protected", "search_url": "https://annas-archive.pk/search?q=Dune"}), \
             mock.patch.object(bot.data_fetcher, "gutendex_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "forcoder_search_books", return_value={"results": [], "status": "ok", "search_url": "https://forcoder.net/?s=Dune"}), \
             mock.patch.object(bot.data_fetcher, "openlibrary_search_books", return_value={"results": [], "status": "ok"}):
            await bot.handle_message(update, context)
        # First reply is the searching status (escaped), then it is edited.
        searching_kwargs = update.message.reply_text.call_args.kwargs
        self.assertEqual(searching_kwargs.get("parse_mode"), "HTML")
        self.assertIn("&lt;Dune &amp; Co&gt;", searching_kwargs["args"][0] if searching_kwargs.get("args") else update.message.reply_text.call_args.args[0])
        self.assertEqual(sent.edit_text.await_count, 1)
        self.assertEqual(sent.edit_text.call_args.kwargs.get("parse_mode"), "HTML")
        sid = next(iter(context.user_data["searches"]))
        self.assertEqual(len(sid), 6)

    async def test_search_merges_forcoder_result_as_link_only(self):
        update, sent = self.make_message_update("Picking the Pico")
        context = make_context()
        forcoder_book = {
            "title": "Picking the Pico", "author": "", "year": "2026",
            "extension": "PDF, EPUB", "size": "363 MB",
            "size_bytes": 363 * 1024 * 1024, "md5": "",
            "url": "https://forcoder.net/picking-pico/", "download_url": "",
            "source": "forcoder", "downloadable": False,
        }
        with mock.patch.object(bot.profile_store, "get_profile", return_value={"format": "ALL", "sort_by": "relevance"}), \
             patched_extra_sources(), \
             mock.patch.object(bot.data_fetcher, "libgen_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "annas_search_books", return_value={"results": [], "status": "ok", "search_url": "https://annas-archive.pk/search?q=x"}), \
             mock.patch.object(bot.data_fetcher, "gutendex_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "openlibrary_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.local_catalog, "search_local_catalog", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "forcoder_search_books", return_value={
                 "results": [forcoder_book], "status": "ok",
                 "search_url": "https://forcoder.net/?s=Picking+the+Pico",
             }):
            await bot.handle_message(update, context)
        state = next(iter(context.user_data["searches"].values()))
        self.assertEqual(len(state["primary_results"]), 1)
        self.assertEqual(state["primary_results"][0]["source"], "forcoder")
        self.assertEqual(state["forcoder_status"], "ok")
        self.assertEqual(state["forcoder_search_url"], "https://forcoder.net/?s=Picking+the+Pico")
        edited_kwargs = sent.edit_text.call_args.kwargs
        edited_text = sent.edit_text.call_args.args[0]
        self.assertIn("forcoder.net", edited_text)
        button_urls = [b.url for row in edited_kwargs["reply_markup"].inline_keyboard for b in row if b.url]
        self.assertIn("https://forcoder.net/?s=Picking+the+Pico", button_urls)
        # Link-only result: no download callback button is offered.
        callback_data = [b.callback_data for row in edited_kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertFalse(any(str(c or "").startswith("dl:") for c in callback_data))


class TestLocalCatalogExtract(unittest.TestCase):
    def test_config_catalog_db(self):
        self.assertIsInstance(config.CATALOG_DB, str)
        self.assertTrue(config.CATALOG_DB.endswith("catalog.db"))

    def test_zlib3_wrapped_record(self):
        rec = local_catalog.extract_aac_record({
            "aacid": "aacid__zlib3_records__20240101T000000Z__deadbeef",
            "metadata": {
                "md5": "A" * 32,
                "title": "Dune",
                "author": "Frank Herbert",
                "year": 1965,
                "extension": "pdf",
                "filesize": 2000000,
                "language": "en",
                "isbns": ["978-0-441-17271-9", "0441172717"],
            },
        })
        self.assertIsNotNone(rec)
        self.assertEqual(rec["md5"], "a" * 32)
        self.assertEqual(rec["title"], "Dune")
        self.assertEqual(rec["author"], "Frank Herbert")
        self.assertEqual(rec["year"], 1965)
        self.assertEqual(rec["extension"], "PDF")
        self.assertEqual(rec["filesize"], 2000000)
        self.assertEqual(rec["language"], "en")
        self.assertEqual(rec["collection"], "zlib3_records")
        self.assertEqual(rec["isbns"], ["9780441172719", "0441172717"])

    def test_libgenli_wrapped_and_md5_reported(self):
        rec = local_catalog.extract_aac_record({
            "aacid": "aacid__libgenli_records__20240202__cafe",
            "metadata": {
                "md5_reported": "B" * 32,
                "Title": "Flat Book",
                "Author": "Some Author",
                "Year": "2020",
                "Extension": ".epub",
                "size": "12345",
                "Language": "EN",
                "isbn13": "9780134685991",
            },
        })
        self.assertIsNotNone(rec)
        self.assertEqual(rec["md5"], "b" * 32)
        self.assertEqual(rec["title"], "Flat Book")
        self.assertEqual(rec["extension"], "EPUB")
        self.assertEqual(rec["filesize"], 12345)
        self.assertEqual(rec["language"], "en")
        self.assertEqual(rec["collection"], "libgenli_records")
        self.assertEqual(rec["isbns"], ["9780134685991"])

    def test_md5_reported_fallback_and_nested_file_unified_data(self):
        rec = local_catalog.extract_aac_record({
            "md5": "not-valid",
            "md5_reported": "c" * 32,
            "title": "Reported Book",
        })
        self.assertEqual(rec["md5"], "c" * 32)
        rec2 = local_catalog.extract_aac_record({
            "title": "Nested Book",
            "file_unified_data": {"md5": "D" * 32},
        })
        self.assertEqual(rec2["md5"], "d" * 32)

    def test_list_authors_flat_capitalized_fields_and_comma_filesize(self):
        rec = local_catalog.extract_aac_record({
            "md5": "e" * 32,
            "Title": "Multi Author Book",
            "authors": ["Tim O'Reilly", "Second Author"],
            "date": "2021-05-01",
            "format": ".mobi",
            "filesize_reported": "1,500",
            "lang": "English",
        })
        self.assertEqual(rec["author"], "Tim O'Reilly, Second Author")
        self.assertEqual(rec["year"], 2021)
        self.assertEqual(rec["extension"], "MOBI")
        self.assertEqual(rec["filesize"], 1500)
        self.assertEqual(rec["language"], "english")

    def test_isbn_extraction_dedupes_cleans_and_identifier(self):
        rec = local_catalog.extract_aac_record({
            "md5": "f" * 32,
            "title": "ISBN Book",
            "isbns": ["978-0-13-468599-1", "9780134685991", "0-441-17271-7"],
            "isbn": "9780134685991",
            "identifier": "urn:isbn:9781098116736",
        })
        self.assertEqual(
            rec["isbns"],
            ["9780134685991", "0441172717", "9781098116736"],
        )

    def test_year_out_of_range_becomes_zero(self):
        rec = local_catalog.extract_aac_record({
            "md5": "1" * 32, "title": "Future Book", "year": 2100,
        })
        self.assertEqual(rec["year"], 0)
        rec2 = local_catalog.extract_aac_record({
            "md5": "2" * 32, "title": "Old Book", "date": "unknown",
        })
        self.assertEqual(rec2["year"], 0)

    def test_invalid_records_return_none(self):
        cases = [
            {"title": "No MD5", "author": "X"},
            {"md5": "xyz", "title": "Bad MD5"},
            {"md5": "g" * 32, "title": "Non-hex MD5"},
            {"md5": "a" * 31, "title": "Short MD5"},
            {"md5": "a" * 32, "title": ""},
            {"md5": "a" * 32, "title": "   "},
            {"md5": "a" * 32},
            None,
            ["not", "a", "dict"],
            "string",
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNone(local_catalog.extract_aac_record(case))


def _local_catalog_records():
    """(valid records, raw lines) for import/search tests."""
    records = [
        {  # Dune PDF (wrapped zlib3)
            "aacid": "aacid__zlib3_records__2024__x1",
            "metadata": {
                "md5": "a" * 32, "title": "Dune", "author": "Frank Herbert",
                "year": 1965, "extension": "pdf", "filesize": 2000000,
                "language": "en", "isbns": ["9780441172719", "0441172717"],
            },
        },
        {  # Dune EPUB
            "md5": "b" * 32, "title": "Dune", "author": "Frank Herbert",
            "year": 1965, "extension": "EPUB", "filesize": 1500000,
            "language": "en", "isbns": ["9780441172719"],
        },
        {  # Dune MOBI, unknown size
            "md5": "c" * 32, "title": "Dune", "author": "Frank Herbert",
            "year": 1969, "extension": "MOBI", "filesize": 0,
            "language": "en", "isbns": [],
        },
        {  # Terraform EPUB only (format-fallback target)
            "md5": "d" * 32, "title": "Terraform: Up and Running",
            "author": "Yevgeniy Brikman", "year": 2022, "extension": "EPUB",
            "filesize": 9000000, "language": "en",
            "isbns": ["9781098116736"],
        },
        {  # C++ / O'Reilly punctuation target
            "md5_reported": "e" * 32, "Title": "C++ Programming: A Guide",
            "authors": ["Tim O'Reilly", "Second Author"], "date": "2021-05-01",
            "format": ".epub", "filesize_reported": "1500", "lang": "English",
            "isbn13": "9780134685991",
        },
        {  # Oversized PDF (not downloadable)
            "md5": "f" * 32, "title": "Huge Manual", "author": "Big Author",
            "year": 2020, "extension": "PDF",
            "filesize": 3 * 1024 * 1024 * 1024, "language": "en",
        },
        {  # Spanish book (language-filter target)
            "md5": "9" * 32, "title": "El Quijote",
            "author": "Miguel de Cervantes", "year": 1605,
            "extension": "EPUB", "filesize": 800000, "language": "es",
        },
    ]
    raw_lines = [json.dumps(r) for r in records]
    raw_lines.append("{not valid json")
    raw_lines.append(json.dumps({"title": "No MD5 Book", "author": "Nobody"}))
    return records, raw_lines


class TestLocalCatalogImportSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "catalog.db")
        self.records, self.raw_lines = _local_catalog_records()
        self.dump = self._write_lines("main.jsonl", self.raw_lines)
        self.import_result = local_catalog.import_dump_file(self.dump, db_path=self.db)
        domain_patch = mock.patch.object(
            domain_resolver, "get_primary_annas_domain",
            return_value="annas-archive.pk",
        )
        domain_patch.start()
        self.addCleanup(domain_patch.stop)

    def _write_lines(self, name, lines):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")
        return path

    def _subdir_db(self, sub):
        path = os.path.join(self.tmp.name, sub, "catalog.db")
        return path

    def test_import_plain_jsonl_counts_and_stats(self):
        # 7 valid + 1 malformed JSON + 1 missing-MD5 record.
        self.assertEqual(self.import_result, {"seen": 9, "imported": 7, "skipped": 2})
        stats = local_catalog.get_catalog_stats(db_path=self.db)
        self.assertTrue(stats["exists"])
        self.assertEqual(stats["books"], 7)
        # (isbn, md5) pairs: Dune PDF 2 + Dune EPUB 1 + Terraform 1 + C++ 1.
        self.assertEqual(stats["isbns"], 5)
        self.assertEqual(stats["path"], self.db)
        self.assertGreater(stats["size_bytes"], 0)

    def test_catalog_meta_updated(self):
        import sqlite3
        conn = sqlite3.connect(self.db)
        try:
            meta = dict(conn.execute("SELECT key, value FROM catalog_meta").fetchall())
        finally:
            conn.close()
        self.assertIn("updated_at", meta)
        self.assertEqual(meta.get("imported_files"), "1")

    @unittest.skipUnless(shutil.which("zstd"), "zstd binary not available")
    def test_import_zst_streaming(self):
        zst_path = os.path.join(self.tmp.name, "main.jsonl.zst")
        subprocess.run(
            ["zstd", "-f", "-q", self.dump, "-o", zst_path], check=True
        )
        db2 = self._subdir_db("zstd")
        result = local_catalog.import_dump_file(zst_path, db_path=db2)
        self.assertEqual(result["imported"], 7)
        out = local_catalog.search_local_catalog("Dune", db_path=db2)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(len(out["results"]), 3)

    def test_import_gz_streaming(self):
        gz_path = os.path.join(self.tmp.name, "main.jsonl.gz")
        with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
            for line in self.raw_lines:
                fh.write(line + "\n")
        db2 = self._subdir_db("gz")
        result = local_catalog.import_dump_file(gz_path, db_path=db2)
        self.assertEqual(result["imported"], 7)

    def test_import_formats_filter(self):
        db2 = self._subdir_db("fmt")
        result = local_catalog.import_dump_file(
            self.dump, db_path=db2, formats={"PDF", "EPUB"}
        )
        # Only the MOBI Dune is filtered out of the 7 valid records.
        self.assertEqual(result["imported"], 6)
        self.assertEqual(local_catalog.get_catalog_stats(db_path=db2)["books"], 6)
        out = local_catalog.search_local_catalog("Dune", db_path=db2)
        self.assertNotIn("MOBI", {r["extension"] for r in out["results"]})

    def test_import_languages_filter(self):
        db2 = self._subdir_db("lang")
        result = local_catalog.import_dump_file(
            self.dump, db_path=db2, languages={"en"}
        )
        # Only the Spanish Quijote is filtered out; "en" matches
        # "en" and "english" (the C++ book) records.
        self.assertEqual(result["imported"], 6)
        out = local_catalog.search_local_catalog("Quijote", db_path=db2)
        self.assertEqual(out["results"], [])
        out_cpp = local_catalog.search_local_catalog("Programming", db_path=db2)
        self.assertEqual(len(out_cpp["results"]), 1)

    def test_import_limit(self):
        db2 = self._subdir_db("limit")
        result = local_catalog.import_dump_file(self.dump, db_path=db2, limit=2)
        self.assertEqual(result["seen"], 2)
        self.assertEqual(result["imported"], 2)

    def test_reimport_upserts_without_duplicates(self):
        local_catalog.import_dump_file(self.dump, db_path=self.db)
        self.assertEqual(local_catalog.get_catalog_stats(db_path=self.db)["books"], 7)
        out = local_catalog.search_local_catalog("Dune", db_path=self.db)
        md5s = [r["md5"] for r in out["results"]]
        self.assertEqual(len(md5s), len(set(md5s)))
        meta_stats = local_catalog.get_catalog_stats(db_path=self.db)
        self.assertEqual(meta_stats["isbns"], 5)

    def test_search_missing_db_is_empty_and_creates_nothing(self):
        missing = os.path.join(self.tmp.name, "nope", "catalog.db")
        out = local_catalog.search_local_catalog("Dune", db_path=missing)
        self.assertEqual(out, {"results": [], "status": "empty"})
        self.assertFalse(os.path.exists(missing))
        stats = local_catalog.get_catalog_stats(db_path=missing)
        self.assertEqual(
            stats,
            {"exists": False, "books": 0, "isbns": 0, "size_bytes": 0, "path": missing},
        )

    def test_search_fts_title_and_author(self):
        out = local_catalog.search_local_catalog("Dune", db_path=self.db)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(len(out["results"]), 3)
        out = local_catalog.search_local_catalog("Frank Herbert", db_path=self.db)
        self.assertEqual(len(out["results"]), 3)
        out = local_catalog.search_local_catalog("Brikman", db_path=self.db)
        self.assertEqual([r["title"] for r in out["results"]],
                         ["Terraform: Up and Running"])

    def test_search_isbn13_hyphenated_and_isbn10(self):
        out13 = local_catalog.search_local_catalog("9780441172719", db_path=self.db)
        self.assertEqual({r["md5"] for r in out13["results"]}, {"a" * 32, "b" * 32})
        out_hyph = local_catalog.search_local_catalog(
            "978-0-441-17271-9", db_path=self.db
        )
        self.assertEqual({r["md5"] for r in out_hyph["results"]}, {"a" * 32, "b" * 32})
        out10 = local_catalog.search_local_catalog("0441172717", db_path=self.db)
        self.assertEqual([r["md5"] for r in out10["results"]], ["a" * 32])

    def test_search_special_punctuation_no_fts_error(self):
        cpp = local_catalog.search_local_catalog("C++", db_path=self.db)
        self.assertEqual(len(cpp["results"]), 1)
        self.assertIn("C++", cpp["results"][0]["title"])
        oreilly = local_catalog.search_local_catalog("O'Reilly", db_path=self.db)
        self.assertEqual(len(oreilly["results"]), 1)
        self.assertIn("O'Reilly", oreilly["results"][0]["author"])
        colon = local_catalog.search_local_catalog("Terraform: Up", db_path=self.db)
        self.assertEqual(len(colon["results"]), 1)
        self.assertEqual(colon["results"][0]["extension"], "EPUB")

    def test_search_fts_or_fallback(self):
        # >2 tokens, AND matches nothing; OR fallback must still find Dune.
        out = local_catalog.search_local_catalog(
            "Dune Frank Nonexistentword Zzznohit", db_path=self.db
        )
        self.assertEqual(out["status"], "ok")
        self.assertEqual(len(out["results"]), 3)

    def test_search_preferred_format_pdf_plus_epub(self):
        out = local_catalog.search_local_catalog(
            "Dune", preferred_format="PDF+EPUB", db_path=self.db
        )
        self.assertEqual({r["extension"] for r in out["results"]}, {"PDF", "EPUB"})
        self.assertEqual(len(out["results"]), 2)
        self.assertNotIn("note", out)
        out_all = local_catalog.search_local_catalog("Dune", "ALL", db_path=self.db)
        self.assertEqual(len(out_all["results"]), 3)

    def test_search_format_fallback_note(self):
        out = local_catalog.search_local_catalog(
            "Terraform: Up", preferred_format="PDF", db_path=self.db
        )
        self.assertEqual([r["extension"] for r in out["results"]], ["EPUB"])
        self.assertEqual(
            out.get("note"),
            "No PDF in local catalog — showing available formats",
        )

    def test_search_result_shape_and_downloadable(self):
        out = local_catalog.search_local_catalog("9780441172719", db_path=self.db)
        pdf = next(r for r in out["results"] if r["extension"] == "PDF")
        self.assertEqual(pdf["source"], "annas_local")
        self.assertEqual(pdf["url"], "https://annas-archive.pk/md5/" + "a" * 32)
        self.assertEqual(pdf["md5"], "a" * 32)
        self.assertIn("9780441172719", pdf["isbn"])
        self.assertIn("0441172717", pdf["isbn"])
        self.assertEqual(pdf["size_bytes"], 2000000)
        self.assertTrue(pdf["size"].endswith("MB"))
        self.assertEqual(pdf["year"], "1965")
        self.assertTrue(pdf["downloadable"])

        mobi = next(
            r for r in local_catalog.search_local_catalog(
                "Dune", db_path=self.db)["results"]
            if r["extension"] == "MOBI"
        )
        self.assertIsNone(mobi["size_bytes"])
        self.assertEqual(mobi["size"], "")
        self.assertTrue(mobi["downloadable"])

        huge = local_catalog.search_local_catalog(
            "Huge Manual", db_path=self.db)["results"][0]
        self.assertFalse(huge["downloadable"])
        self.assertEqual(huge["size_bytes"], 3 * 1024 * 1024 * 1024)

    def test_download_book_dispatches_annas_local_to_libgen(self):
        book = {
            "title": "Dune", "extension": "PDF", "source": "annas_local",
            "md5": "a" * 32,
            "url": "https://annas-archive.pk/md5/" + "a" * 32,
        }
        sentinel = ("/tmp/Dune.pdf", "Dune.pdf", 123)
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(
                 data_fetcher, "download_libgen_book", return_value=sentinel
             ) as mocked:
            result = data_fetcher.download_book(book, dest_dir=tmp)
        self.assertIs(result, sentinel)
        mocked.assert_called_once_with(book, tmp)


class TestImportCatalogCLI(unittest.TestCase):
    def test_main_imports_with_filters_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            dump = os.path.join(tmp, "dump.jsonl")
            db = os.path.join(tmp, "catalog.db")
            with open(dump, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "md5": "a" * 32, "title": "CLI Book", "extension": "pdf",
                    "language": "en",
                }) + "\n")
                fh.write(json.dumps({
                    "md5": "b" * 32, "title": "Libro CLI", "extension": "epub",
                    "language": "es",
                }) + "\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = import_catalog.main(
                    [dump, "--db", db, "--formats", "pdf,epub", "--langs", "en"]
                )
            self.assertEqual(rc, 0)
            self.assertIn("imported=1", out.getvalue())
            self.assertEqual(local_catalog.get_catalog_stats(db_path=db)["books"], 1)

            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                rc2 = import_catalog.main(["--db", db, "--stats"])
            self.assertEqual(rc2, 0)
            self.assertIn("1 books", out2.getvalue())

            out3 = io.StringIO()
            with contextlib.redirect_stdout(out3):
                rc3 = import_catalog.main(
                    ["--db", os.path.join(tmp, "missing.db"), "--stats"]
                )
            self.assertEqual(rc3, 0)
            self.assertIn("not imported yet", out3.getvalue())


class TestBotLocalCatalog(unittest.TestCase):
    def test_annas_local_badge_rendered(self):
        book = make_book(
            1, title="Dune", source="annas_local",
            url="https://annas-archive.pk/md5/" + "a" * 32,
        )
        text, _markup = bot.render_search_page(make_state([book]), 0)
        self.assertIn("🗂 Anna's Catalog", text)

    def test_status_text_shows_local_catalog_books(self):
        snapshot = {
            "annas": [("annas-archive.pk", "UP")],
            "libgen": [("libgen.li", "UP")],
            "updated_at": 123.0,
            "sources": {},
        }
        text = bot._build_status_text(
            snapshot, True,
            catalog_stats={
                "exists": True, "books": 125400, "isbns": 90000,
                "size_bytes": 42 * 1024 * 1024, "path": "/tmp/catalog.db",
            },
        )
        self.assertIn("<b>🗂 Local catalog:</b>", text)
        self.assertIn("125,400 books", text)
        self.assertIn("42.0 MB", text)

    def test_status_text_shows_not_imported(self):
        snapshot = {"annas": [], "libgen": [], "updated_at": 0.0, "sources": {}}
        text = bot._build_status_text(
            snapshot, False,
            catalog_stats={"exists": False, "books": 0, "size_bytes": 0},
        )
        self.assertIn("not imported yet — run import_catalog.py", text)


class TestBotLocalCatalogSearchFlow(unittest.IsolatedAsyncioTestCase):
    def _make_update(self, text):
        update = mock.MagicMock()
        update.effective_user.id = 42
        update.effective_chat.id = 42
        update.message.text = text
        sent = mock.MagicMock()
        sent.edit_text = mock.AsyncMock()
        update.message.reply_text = mock.AsyncMock(return_value=sent)
        return update, sent

    async def test_execute_search_merges_local_dedupes_preferring_libgen(self):
        update, _sent = self._make_update("Dune")
        context = make_context()
        libgen_book = make_book(1, title="Dune", md5="a" * 32, source="libgen")
        local_same_md5 = make_book(
            2, title="Dune", md5="a" * 32, source="annas_local",
            url="https://annas-archive.pk/md5/" + "a" * 32,
        )
        local_unique = make_book(
            3, title="Dune Unique Local", md5="b" * 32, source="annas_local",
            url="https://annas-archive.pk/md5/" + "b" * 32,
        )
        with mock.patch.object(bot.profile_store, "get_profile", return_value={"format": "ALL", "sort_by": "relevance"}), \
             mock.patch.object(bot.profile_store, "get_format", return_value="ALL"), \
             mock.patch.object(bot.profile_store, "get_sort", return_value="relevance"), \
             patched_extra_sources(), \
             mock.patch.object(bot.data_fetcher, "libgen_search_books", return_value={"results": [libgen_book], "domain": "libgen.li", "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "annas_search_books", return_value={"results": [], "domain": "annas-archive.pk", "status": "protected", "search_url": "https://annas-archive.pk/search?q=Dune"}), \
             mock.patch.object(bot.data_fetcher, "gutendex_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "openlibrary_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "forcoder_search_books", return_value={"results": [], "status": "ok", "search_url": "https://forcoder.net/?s=Dune"}), \
             mock.patch.object(bot.local_catalog, "search_local_catalog", return_value={"results": [local_same_md5, local_unique], "status": "ok"}) as local_search:
            await bot.handle_message(update, context)
        local_search.assert_called_once_with("Dune", "ALL")
        self.assertEqual(len(context.user_data["searches"]), 1)
        state = next(iter(context.user_data["searches"].values()))
        primary = state["primary_results"]
        same_md5 = [b for b in primary if b.get("md5") == "a" * 32]
        self.assertEqual(len(same_md5), 1)
        self.assertEqual(same_md5[0]["source"], "libgen")
        self.assertTrue(
            any(b.get("source") == "annas_local" and b.get("md5") == "b" * 32
                for b in primary)
        )
        self.assertEqual(state.get("local_catalog_status"), "ok")


class TestDohProxy(unittest.TestCase):
    def setUp(self):
        doh_proxy.clear_cache()

    def tearDown(self):
        doh_proxy.close()

    def test_resolve_host_prefers_doh(self):
        payload = {"Answer": [
            {"type": 5, "data": "alias.example"},
            {"type": 1, "data": "104.26.13.50"},
        ]}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(payload).encode()

        with mock.patch.object(doh_proxy.urllib.request, "urlopen", return_value=_Resp()):
            self.assertEqual(doh_proxy.resolve_host("oceanofpdf.com"), "104.26.13.50")

    def test_resolve_host_caches_and_falls_back(self):
        calls = {"doh": 0, "sys": 0}

        def fake_doh(host, resolver_url=None, timeout=5):
            calls["doh"] += 1
            return "1.2.3.4" if host == "cached.example" else None

        def fake_sys(host):
            calls["sys"] += 1
            return "9.9.9.9"

        with mock.patch.object(doh_proxy, "_doh_lookup", side_effect=fake_doh), \
             mock.patch.object(doh_proxy, "_system_lookup", side_effect=fake_sys):
            self.assertEqual(doh_proxy.resolve_host("cached.example"), "1.2.3.4")
            self.assertEqual(doh_proxy.resolve_host("cached.example"), "1.2.3.4")
            self.assertEqual(doh_proxy.resolve_host("fallback.example"), "9.9.9.9")
        self.assertEqual(calls["doh"], 2)
        self.assertEqual(calls["sys"], 1)

    def test_ip_literal_does_not_resolve(self):
        with mock.patch.object(doh_proxy, "_doh_lookup") as doh:
            self.assertEqual(doh_proxy.resolve_host("127.0.0.1"), "127.0.0.1")
        doh.assert_not_called()

    def test_disabled_proxy_returns_none(self):
        with mock.patch.object(doh_proxy.config, "DOH_ENABLED", False):
            self.assertIsNone(doh_proxy.ensure_proxy())
            self.assertEqual(doh_proxy.proxies(), {})

    def test_proxy_starts_on_localhost(self):
        url = doh_proxy.ensure_proxy()
        self.assertTrue(url.startswith("http://127.0.0.1:"))
        self.assertEqual(doh_proxy.proxies(), {"http": url, "https": url})
        self.assertEqual(doh_proxy.ensure_proxy(), url)


class TestCaptchaSolver(unittest.TestCase):
    def test_not_configured_returns_none(self):
        with mock.patch.object(captcha_solver.config, "CAPTCHA_SOLVER_API_KEY", ""):
            self.assertFalse(captcha_solver.is_configured())
            self.assertIsNone(captcha_solver.solve_hcaptcha("sk", "https://x"))
            self.assertIn("not configured", captcha_solver.describe_status())

    def test_hcaptcha_submits_and_polls(self):
        posts = []

        def fake_post(url, data, timeout):
            posts.append(data)
            return {"status": 1, "request": "req-1"}

        with mock.patch.object(captcha_solver.config, "CAPTCHA_SOLVER_API_KEY", "key123"), \
             mock.patch.object(captcha_solver, "_http_post", side_effect=fake_post), \
             mock.patch.object(captcha_solver, "_http_get_json", return_value={"status": 1, "request": "TOKEN123"}), \
             mock.patch.object(captcha_solver, "_INITIAL_WAIT", 0), \
             mock.patch.object(captcha_solver, "_POLL_INTERVAL", 0):
            token = captcha_solver.solve_hcaptcha("sitekey-1", "https://scanlibs.com/x")
        self.assertEqual(token, "TOKEN123")
        self.assertEqual(posts[0]["method"], "hcaptcha")
        self.assertEqual(posts[0]["sitekey"], "sitekey-1")
        self.assertEqual(posts[0]["pageurl"], "https://scanlibs.com/x")
        self.assertEqual(posts[0]["key"], "key123")

    def test_solver_rejection_returns_none(self):
        with mock.patch.object(captcha_solver.config, "CAPTCHA_SOLVER_API_KEY", "key123"), \
             mock.patch.object(captcha_solver, "_http_post", return_value={"status": 0, "request": "ERROR_KEY"}):
            self.assertIsNone(captcha_solver.solve_hcaptcha("sk", "https://x"))

    def test_poll_timeout_returns_none(self):
        with mock.patch.object(captcha_solver.config, "CAPTCHA_SOLVER_API_KEY", "key123"), \
             mock.patch.object(captcha_solver, "_http_post", return_value={"status": 1, "request": "req-1"}), \
             mock.patch.object(captcha_solver, "_http_get_json", return_value={"status": 0, "request": "CAPCHA_NOT_READY"}), \
             mock.patch.object(captcha_solver, "_INITIAL_WAIT", 0), \
             mock.patch.object(captcha_solver, "_POLL_INTERVAL", 0), \
             mock.patch.object(captcha_solver.time, "time", side_effect=[0, 1000]):
            self.assertIsNone(captcha_solver.solve_hcaptcha("sk", "https://x", timeout=5))


class _TinyFilesSession:
    def __init__(self, page_html, post_status=302, post_location="https://s1.tiny-files.com/d/abc/book.epub", post_body=""):
        self.headers = {}
        self.page_html = page_html
        self.post_status = post_status
        self.post_location = post_location
        self.post_body = post_body
        self.posts = []

    def get(self, url, timeout=None, **kwargs):
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.text = self.page_html
        resp.url = url
        return resp

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=True, **kwargs):
        self.posts.append({"url": url, "data": data, "headers": headers})
        resp = mock.MagicMock()
        resp.status_code = self.post_status
        resp.headers = {"location": self.post_location} if self.post_location else {}
        resp.text = self.post_body
        return resp


class TestEbookHunterSource(unittest.TestCase):
    CARD_HTML = (
        '<article class="index_box">'
        '<div class="index_box_title list_title">'
        '<a href="/deep-learning_abc123/">Deep Learning by Jane Doe</a></div>'
        '<div class="index_box_info list_title">'
        'epub | eng | 2025-03-18 | Author: Jane Doe\nSome description</div>'
        '</article>'
    )

    def test_parse_results(self):
        soup = BeautifulSoup(self.CARD_HTML, "html.parser")
        results = data_fetcher.parse_ebookhunter_results(
            soup, "https://ebook-hunter.org/search/?keyword=x"
        )
        self.assertEqual(len(results), 1)
        book = results[0]
        self.assertEqual(book["title"], "Deep Learning")
        self.assertEqual(book["author"], "Jane Doe")
        self.assertEqual(book["year"], "2025")
        self.assertEqual(book["extension"], "EPUB")
        self.assertEqual(book["source"], "ebookhunter")
        self.assertTrue(book["downloadable"])
        self.assertEqual(book["url"], "https://ebook-hunter.org/deep-learning_abc123/")

    def test_search_and_format_filter(self):
        session = FakeSession(lambda url, params, timeout: FakeResp(200, text=self.CARD_HTML))
        with mock.patch.object(data_fetcher, "_get_direct_session", return_value=session):
            result = data_fetcher.ebookhunter_search_books("deep learning", "PDF")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["results"], [])
        self.assertEqual(result["domain"], "ebook-hunter.org")

    def test_search_protected(self):
        session = FakeSession(
            lambda url, params, timeout: FakeResp(403, text="Just a moment...")
        )
        with mock.patch.object(data_fetcher, "_get_direct_session", return_value=session):
            result = data_fetcher.ebookhunter_search_books("x", None)
        self.assertEqual(result["status"], "protected")

    def test_tiny_files_form_parse(self):
        html = (
            '<form method="POST" action="">'
            '<input type="hidden" name="csrfmiddlewaretoken" value="csrf1">'
            '<input type="hidden" name="op" value="download2">'
            '<input type="hidden" name="id" value="abc">'
            '<input type="hidden" name="rand" value="rand1">'
            '<input type="submit" id="btn_download" value="Download File">'
            '</form><div class="h-captcha" data-sitekey="sitekey-9"></div>'
        )
        parsed = data_fetcher._parse_tiny_files_form(html, "https://tiny-files.com/abc/1/book.epub/")
        self.assertEqual(parsed["action"], "https://tiny-files.com/abc/1/book.epub/")
        self.assertEqual(parsed["data"]["csrfmiddlewaretoken"], "csrf1")
        self.assertEqual(parsed["data"]["rand"], "rand1")
        self.assertEqual(parsed["hcaptcha_sitekey"], "sitekey-9")

    def test_tiny_files_download_uses_solver_token(self):
        page = (
            '<form method="POST" action="">'
            '<input type="hidden" name="op" value="download2">'
            '<input type="hidden" name="id" value="abc">'
            '<input type="hidden" name="rand" value="rand1">'
            '<input name="csrfmiddlewaretoken" type="hidden" value="csrf1">'
            '</form><div class="h-captcha" data-sitekey="sitekey-9"></div>'
        )
        fake_session = _TinyFilesSession(page)
        with mock.patch.object(data_fetcher.requests, "Session", return_value=fake_session), \
             mock.patch.object(captcha_solver, "solve_hcaptcha", return_value="HPTOKEN") as solver, \
             mock.patch.object(data_fetcher, "_stream_download", return_value=("/tmp/f.epub", "f.epub", 10)) as stream:
            result = data_fetcher._download_tiny_files(
                "https://tiny-files.com/abc/1/book.epub/", "/tmp", "key1", "book.epub"
            )
        self.assertEqual(result, ("/tmp/f.epub", "f.epub", 10))
        solver.assert_called_once()
        self.assertEqual(fake_session.posts[0]["data"]["h-captcha-response"], "HPTOKEN")
        self.assertEqual(fake_session.posts[0]["data"]["rand"], "rand1")
        stream.assert_called_once()
        self.assertEqual(stream.call_args.args[1], "https://s1.tiny-files.com/d/abc/book.epub")

    def test_tiny_files_without_solver_raises(self):
        page = (
            '<form method="POST" action="">'
            '<input type="hidden" name="op" value="download2">'
            '<input type="hidden" name="rand" value="rand1">'
            '</form><div class="h-captcha" data-sitekey="sitekey-9"></div>'
        )
        fake_session = _TinyFilesSession(page)
        with mock.patch.object(data_fetcher.requests, "Session", return_value=fake_session), \
             mock.patch.object(captcha_solver, "solve_hcaptcha", return_value=None):
            with self.assertRaises(data_fetcher.DownloadError):
                data_fetcher._download_tiny_files(
                    "https://tiny-files.com/abc/1/book.epub/", "/tmp", "key1", "book.epub"
                )


class TestOceanofpdfSource(unittest.TestCase):
    SEARCH_HTML = (
        '<article class="post">'
        '<header class="entry-header">'
        '<a class="entry-image-link" href="https://oceanofpdf.com/authors/jane-doe/pdf-python-download/"></a>'
        '<h2 class="entry-title"><a class="entry-title-link" '
        'href="https://oceanofpdf.com/authors/jane-doe/pdf-python-download/">Python</a></h2>'
        '<p class="entry-meta"><time class="entry-time">July 5, 2024</time></p>'
        '</header>'
        '<div class="postmetainfo"><strong>Author: </strong>Jane Doe<br/>'
        '<strong>Language: </strong>English<br/><strong>Genre: </strong>Tech</div>'
        '</article>'
    )

    def test_parse_search_results(self):
        soup = BeautifulSoup(self.SEARCH_HTML, "html.parser")
        results = data_fetcher.parse_oceanofpdf_results(soup)
        self.assertEqual(len(results), 1)
        book = results[0]
        self.assertEqual(book["title"], "Python")
        self.assertEqual(book["author"], "Jane Doe")
        self.assertEqual(book["year"], "2024")
        self.assertEqual(book["extension"], "PDF")
        self.assertEqual(book["source"], "oceanofpdf")
        self.assertTrue(book["downloadable"])

    def test_extract_download_url(self):
        html = 'var DOWNLOAD_URL = "https:\\/\\/fs4.oceanofpdf.com\\/OceanofPDF.com\\/Book.pdf?md5=abc\\u0026expires=99";'
        self.assertEqual(
            data_fetcher._extract_oceanofpdf_download_url(html),
            "https://fs4.oceanofpdf.com/OceanofPDF.com/Book.pdf?md5=abc&expires=99",
        )

    def test_parse_download_forms(self):
        html = (
            '<form action="https://oceanofpdf.com/Fetching_Resource.php" method="post">'
            '<input name="id" type="hidden" value="srv3">'
            '<input name="filename" type="hidden" value="Python_Book.pdf">'
            '</form>'
        )
        forms = data_fetcher._parse_oceanofpdf_forms(
            html, "https://oceanofpdf.com/authors/x/pdf-python-download/"
        )
        self.assertEqual(len(forms), 1)
        self.assertEqual(forms[0]["data"], {"id": "srv3", "filename": "Python_Book.pdf"})

    def test_search_protected(self):
        with mock.patch.object(doh_proxy, "proxy_url", return_value=None), \
             mock.patch.object(data_fetcher, "_flare_fetch_html", side_effect=data_fetcher.FlareBlocked("challenge")):
            result = data_fetcher.oceanofpdf_search_books("python", None)
        self.assertEqual(result["status"], "protected")
        self.assertEqual(result["results"], [])

    def test_download_flow(self):
        detail_html = (
            '<form action="https://oceanofpdf.com/Fetching_Resource.php" method="post">'
            '<input name="id" type="hidden" value="srv3">'
            '<input name="filename" type="hidden" value="Python_Book.pdf">'
            '</form>'
        )
        landing_html = 'var DOWNLOAD_URL = "https://fs4.oceanofpdf.com/OceanofPDF.com/Python_Book.pdf?md5=abc\\u0026expires=9";'
        captured = {}

        def fake_flare_get(url, session, proxy_url=None, post_data=None):
            captured["post_url"] = url
            captured["post_data"] = post_data
            captured["session"] = session
            return {"response": landing_html}

        with mock.patch.object(doh_proxy, "proxy_url", return_value="http://127.0.0.1:9999"), \
             mock.patch.object(data_fetcher, "_flare_fetch_html", return_value=detail_html), \
             mock.patch.object(data_fetcher, "_flare_get_solution", side_effect=fake_flare_get), \
             mock.patch.object(data_fetcher, "_stream_download", return_value=("/tmp/Python Book.pdf", "Python Book.pdf", 123)) as stream:
            result = data_fetcher.download_oceanofpdf_book(
                {"title": "Python Book", "url": "https://oceanofpdf.com/authors/x/pdf-python-download/", "extension": "PDF"},
                "/tmp",
            )
        self.assertEqual(result[0], "/tmp/Python Book.pdf")
        self.assertIn("id=srv3", captured["post_data"])
        self.assertIn("filename=Python_Book.pdf", captured["post_data"])
        self.assertEqual(captured["session"], data_fetcher._OCEANOFPDF_SESSION)
        stream.assert_called_once()
        self.assertEqual(
            stream.call_args.args[1],
            "https://fs4.oceanofpdf.com/OceanofPDF.com/Python_Book.pdf?md5=abc&expires=9",
        )


class TestFreemagazinesSource(unittest.TestCase):
    CARD_HTML = (
        '<article class="post"><div class="inside-article">'
        '<header class="entry-header"><h2 class="entry-title">'
        '<a href="https://freemagazines.top/python-book-2026">The Python Book 2026</a>'
        '</h2></header></div></article>'
    )

    def test_parse_results(self):
        soup = BeautifulSoup(self.CARD_HTML, "html.parser")
        results = data_fetcher.parse_freemagazines_results(soup)
        self.assertEqual(len(results), 1)
        book = results[0]
        self.assertEqual(book["title"], "The Python Book 2026")
        self.assertEqual(book["year"], "2026")
        self.assertEqual(book["extension"], "PDF")
        self.assertEqual(book["source"], "freemagazines")
        self.assertTrue(book["downloadable"])

    def test_format_filter_excludes_non_pdf(self):
        soup = BeautifulSoup(self.CARD_HTML, "html.parser")
        self.assertEqual(data_fetcher.parse_freemagazines_results(soup, preferred_format="EPUB"), [])

    def test_easyupload_download_flow(self):
        preview_html = '<html><head><meta name="csrf-token" content="csrf-1"></head></html>'

        class _Session:
            def __init__(self):
                self.headers = {}
                self.posts = []

            def get(self, url, timeout=None, **kwargs):
                resp = mock.MagicMock()
                resp.status_code = 200
                resp.text = preview_html
                return resp

            def post(self, url, data=None, headers=None, timeout=None, **kwargs):
                self.posts.append(url)
                resp = mock.MagicMock()
                resp.json.return_value = {
                    "type": "success",
                    "download_link": "https://easyupload.us/download/abc123/tok/Book.pdf",
                }
                return resp

        session = _Session()
        with mock.patch.object(data_fetcher, "_stream_download", return_value=("/tmp/Book.pdf", "Book.pdf", 10)) as stream:
            result = data_fetcher._resolve_easyupload_download(
                "https://easyupload.us/abc123/preview", session, "/tmp", "k", "Book.pdf"
            )
        self.assertEqual(result[0], "/tmp/Book.pdf")
        self.assertEqual(
            session.posts[0],
            "https://easyupload.us/abc123/download/create",
        )
        stream.assert_called_once()
        self.assertEqual(
            stream.call_args.args[1],
            "https://easyupload.us/download/abc123/tok/Book.pdf",
        )


class TestGetcomicsSource(unittest.TestCase):
    SEARCH_HTML = (
        '<div class="post-list-posts"><article id="post-1" class="post type-post">'
        '<div class="post-header-image"><a href="https://getcomics.org/dc/batman-faces-tpb-1995/"></a></div>'
        '<div class="post-info"><h1 class="post-title">'
        '<a href="https://getcomics.org/dc/batman-faces-tpb-1995/">Batman – Faces (TPB) (1995)</a>'
        '</h1><p class="post-excerpt"><strong>Year : </strong>1995 | <strong>Size :</strong> 91 MB</p>'
        '</div></article></div>'
    )

    def test_parse_results(self):
        soup = BeautifulSoup(self.SEARCH_HTML, "html.parser")
        results = data_fetcher.parse_getcomics_results(soup)
        self.assertEqual(len(results), 1)
        book = results[0]
        self.assertEqual(book["title"], "Batman – Faces (TPB) (1995)")
        self.assertEqual(book["year"], "1995")
        self.assertEqual(book["size"], "91 MB")
        self.assertEqual(book["size_bytes"], 91 * 1024 * 1024)
        self.assertEqual(book["source"], "getcomics")
        self.assertTrue(book["downloadable"])

    def test_download_follows_dls_redirect(self):
        detail_html = '<a href="https://getcomics.org/dls/abc123">DOWNLOAD NOW</a>'

        class _Session:
            def __init__(self):
                self.headers = {}

            def get(self, url, headers=None, timeout=None, allow_redirects=True, **kwargs):
                resp = mock.MagicMock()
                if "/dls/" in url:
                    resp.status_code = 302
                    resp.headers = {"location": "https://fs3.comicfiles.ru/2026/Batman Faces.cbz"}
                    resp.text = ""
                else:
                    resp.status_code = 200
                    resp.headers = {}
                    resp.text = detail_html
                return resp

        fake = _Session()
        with mock.patch.object(data_fetcher.requests, "Session", return_value=fake), \
             mock.patch.object(data_fetcher, "_stream_download", return_value=("/tmp/x.cbz", "x.cbz", 10)) as stream:
            result = data_fetcher.download_getcomics_book(
                {"title": "Batman Faces", "url": "https://getcomics.org/dc/batman-faces-tpb-1995/"},
                "/tmp",
            )
        self.assertEqual(result[0], "/tmp/x.cbz")
        stream.assert_called_once()
        self.assertEqual(stream.call_args.args[1], "https://fs3.comicfiles.ru/2026/Batman Faces.cbz")
        self.assertTrue(stream.call_args.args[4].endswith(".cbz"))


class TestWordpressCaptchaSources(unittest.TestCase):
    CARD_HTML = (
        '<article class="latestPost excerpt">'
        '<header><h2 class="title front-view-title">'
        '<a href="https://scanlibs.com/picking-pico/">Picking the Pico</a></h2>'
        '<div class="post-info"><span class="thetime date updated">December 24, 2026</span></div>'
        '</header>'
        '<div class="front-view-content full-post"><p>English | 2026 | ISBN: 9781806380039 | '
        '334 Pages | PDF, EPUB | 363 MB</p></div></article>'
    )

    def test_scanlibs_search(self):
        with mock.patch.object(data_fetcher, "_flare_fetch_html", return_value=self.CARD_HTML):
            result = data_fetcher.scanlibs_search_books("pico", "ALL")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["results"]), 1)
        book = result["results"][0]
        self.assertEqual(book["source"], "scanlibs")
        self.assertTrue(book["downloadable"])
        self.assertEqual(result["domain"], "scanlibs.com")

    def test_coderprog_search_protected(self):
        with mock.patch.object(
            data_fetcher, "_flare_fetch_html",
            side_effect=data_fetcher.FlareBlocked("challenge"),
        ):
            result = data_fetcher.coderprog_search_books("pico", None)
        self.assertEqual(result["status"], "protected")
        self.assertEqual(result["domain"], "coderprog.com")

    def test_wp_download_solves_hcaptcha(self):
        page_html = (
            '<input type="hidden" name="csrf_token" value="CSRF1">'
            '<input type="hidden" name="token_timestamp" value="12345">'
            "<script>const postId = '77674';</script>"
            '<div class="h-captcha download-links-recaptcha-widget-box" data-sitekey="sitekey-x"></div>'
        )

        class _Session:
            def __init__(self):
                self.headers = {}
                self.posts = []

            def get(self, url, timeout=None, **kwargs):
                resp = mock.MagicMock()
                resp.status_code = 200
                resp.text = page_html
                return resp

            def post(self, url, data=None, headers=None, timeout=None, **kwargs):
                self.posts.append({"url": url, "data": data, "headers": headers})
                resp = mock.MagicMock()
                resp.json.return_value = {
                    "success": True,
                    "html": '<a href="https://scanlibs.com/dl/book.epub">EPUB</a>',
                }
                return resp

        fake = _Session()
        with mock.patch.object(data_fetcher, "_flare_get_solution", return_value={"response": page_html}), \
             mock.patch.object(data_fetcher, "_session_from_solution", return_value=fake), \
             mock.patch.object(captcha_solver, "solve_hcaptcha", return_value="HPTOKEN") as solver, \
             mock.patch.object(data_fetcher, "_stream_download", return_value=("/tmp/x.epub", "x.epub", 10)) as stream:
            result = data_fetcher.download_wp_captcha_book(
                "scanlibs",
                {"title": "Picking Pico", "extension": "EPUB", "url": "https://scanlibs.com/picking-pico/"},
                "/tmp",
            )
        self.assertEqual(result[0], "/tmp/x.epub")
        solver.assert_called_once_with("sitekey-x", "https://scanlibs.com/picking-pico/")
        self.assertEqual(fake.posts[0]["url"], "https://scanlibs.com/wp-admin/admin-ajax.php")
        self.assertEqual(fake.posts[0]["data"]["token"], "HPTOKEN")
        self.assertEqual(fake.posts[0]["data"]["csrf_token"], "CSRF1")
        self.assertEqual(fake.posts[0]["data"]["post_id"], "77674")
        self.assertEqual(stream.call_args.args[1], "https://scanlibs.com/dl/book.epub")

    def test_wp_download_without_solver_raises(self):
        page_html = (
            '<input type="hidden" name="csrf_token" value="CSRF1">'
            '<input type="hidden" name="token_timestamp" value="12345">'
            "<script>const postId = '77674';</script>"
            '<div class="h-captcha" data-sitekey="sitekey-x"></div>'
        )

        class _Session:
            def __init__(self):
                self.headers = {}

            def get(self, url, timeout=None, **kwargs):
                resp = mock.MagicMock()
                resp.status_code = 200
                resp.text = page_html
                return resp

        with mock.patch.object(data_fetcher, "_flare_get_solution", return_value={"response": page_html}), \
             mock.patch.object(data_fetcher, "_session_from_solution", return_value=_Session()), \
             mock.patch.object(captcha_solver, "solve_hcaptcha", return_value=None):
            with self.assertRaises(data_fetcher.DownloadError) as ctx:
                data_fetcher.download_wp_captcha_book(
                    "coderprog",
                    {"title": "Pico", "extension": "EPUB", "url": "https://coderprog.com/pico/"},
                    "/tmp",
                )
        self.assertIn("CAPTCHA_SOLVER_API_KEY", str(ctx.exception))


class TestDownloadBookDispatch(unittest.TestCase):
    def test_dispatches_new_sources(self):
        simple = [
            ("ebookhunter", "download_ebookhunter_book"),
            ("oceanofpdf", "download_oceanofpdf_book"),
            ("freemagazines", "download_freemagazines_book"),
            ("getcomics", "download_getcomics_book"),
        ]
        for source, func_name in simple:
            book = {"title": "X", "source": source}
            with mock.patch.object(
                data_fetcher, func_name, return_value=("p", "f", 1)
            ) as patched:
                self.assertEqual(data_fetcher.download_book(book, "/tmp"), ("p", "f", 1))
                patched.assert_called_once_with(book, "/tmp")
        for source in ("scanlibs", "coderprog"):
            book = {"title": "X", "source": source}
            with mock.patch.object(
                data_fetcher, "download_wp_captcha_book", return_value=("p", "f", 1)
            ) as patched:
                self.assertEqual(data_fetcher.download_book(book, "/tmp"), ("p", "f", 1))
                patched.assert_called_once_with(source, book, "/tmp")


class TestExtraSourceRendering(unittest.TestCase):
    def test_source_labels(self):
        for source, needle in (
            ("ebookhunter", "ebook-hunter"),
            ("oceanofpdf", "OceanofPDF"),
            ("scanlibs", "scanlibs"),
            ("coderprog", "coderprog"),
            ("freemagazines", "Free Magazines"),
            ("getcomics", "GetComics"),
        ):
            self.assertIn(needle, bot._source_label({"source": source}))

    def test_state_note_extra_statuses(self):
        text = bot._state_note({
            "extra_source_status": {
                "oceanofpdf": "protected",
                "getcomics": "unavailable",
                "ebookhunter": "ok",
            }
        }, [])
        self.assertIn("OceanofPDF protected by Cloudflare", text)
        self.assertIn("GetComics unreachable", text)
        self.assertNotIn("ebook-hunter", text)

    def test_status_text_lists_captcha_and_doh(self):
        with mock.patch.object(captcha_solver.config, "CAPTCHA_SOLVER_API_KEY", ""):
            text = bot._build_status_text(
                {"annas": [], "libgen": [], "updated_at": 0.0},
                True,
                catalog_stats={"exists": False, "books": 0, "size_bytes": 0},
            )
        self.assertIn("Captcha solver", text)
        self.assertIn("DoH proxy", text)


class TestBotExtraSourceFlow(unittest.IsolatedAsyncioTestCase):
    async def test_search_merges_downloadable_getcomics_result(self):
        sent = mock.MagicMock()
        sent.edit_text = mock.AsyncMock()
        update = mock.MagicMock()
        update.effective_user.id = 42
        update.effective_chat.id = 42
        update.message.text = "Batman"
        update.message.reply_text = mock.AsyncMock(return_value=sent)
        context = make_context()
        comic = {
            "title": "Batman – Faces", "author": "", "year": "1995",
            "extension": "", "size": "91 MB", "size_bytes": 91 * 1024 * 1024,
            "md5": "", "url": "https://getcomics.org/dc/batman-faces-tpb-1995/",
            "download_url": "", "source": "getcomics", "downloadable": True,
        }
        with mock.patch.object(bot.profile_store, "get_profile", return_value={"format": "ALL", "sort_by": "relevance"}), \
             mock.patch.object(bot.data_fetcher, "libgen_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "annas_search_books", return_value={"results": [], "status": "ok", "search_url": "https://annas-archive.pk/search?q=Batman"}), \
             mock.patch.object(bot.data_fetcher, "gutendex_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "openlibrary_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.local_catalog, "search_local_catalog", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "forcoder_search_books", return_value={"results": [], "status": "ok", "search_url": "https://forcoder.net/?s=Batman"}), \
             mock.patch.object(bot.data_fetcher, "ebookhunter_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "oceanofpdf_search_books", return_value={"results": [], "status": "protected"}), \
             mock.patch.object(bot.data_fetcher, "scanlibs_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "coderprog_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "freemagazines_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch.object(bot.data_fetcher, "getcomics_search_books", return_value={"results": [comic], "status": "ok"}):
            await bot.handle_message(update, context)
        state = next(iter(context.user_data["searches"].values()))
        self.assertEqual(state["primary_results"][0]["source"], "getcomics")
        self.assertEqual(state["extra_source_status"]["oceanofpdf"], "protected")
        edited_text = sent.edit_text.call_args.args[0]
        self.assertIn("GetComics", edited_text)
        edited_kwargs = sent.edit_text.call_args.kwargs
        callback_data = [
            b.callback_data
            for row in edited_kwargs["reply_markup"].inline_keyboard
            for b in row
        ]
        self.assertTrue(any(str(c or "").startswith("dl:") for c in callback_data))


class TestCaptchaFallback(unittest.TestCase):
    def test_fallback_title_tokens_strip_parentheticals_and_stopwords(self):
        tokens = data_fetcher._fallback_title_tokens(
            "AI Systems Performance Engineering (for Raymond Rhine)"
        )
        self.assertEqual(tokens, ["ai", "systems", "performance", "engineering"])
        self.assertEqual(
            data_fetcher._clean_fallback_query(
                "AI Systems Performance Engineering (for Raymond Rhine)"
            ),
            "AI Systems Performance Engineering",
        )

    def test_matches_fallback_title(self):
        wanted = ["ai", "systems", "performance", "engineering"]
        self.assertTrue(data_fetcher._matches_fallback_title(
            "AI Systems Performance Engineering Optimizing Hardware Software "
            "And Algorithms For Efficient Training And Inference",
            wanted,
        ))
        self.assertFalse(data_fetcher._matches_fallback_title(
            "Advancing Smarter and More Secure Industrial Applications Using AI",
            wanted,
        ))

    def test_find_fallback_book_picks_matching_libgen_result(self):
        libgen_result = {
            "results": [
                {"title": "Unrelated Book About AI", "author": "X", "md5": "1" * 32,
                 "source": "libgen", "extension": "EPUB"},
                {"title": "AI Systems Performance Engineering Optimizing Hardware "
                          "Software And Algorithms For Efficient Training And Inference",
                 "author": "Chris Fregly", "md5": "6bf375eeb8860102556c79349ffb85cf",
                 "source": "libgen", "extension": "EPUB"},
            ],
            "status": "ok",
        }
        with mock.patch.object(data_fetcher, "libgen_search_books", return_value=libgen_result) as libgen, \
             mock.patch("local_catalog.search_local_catalog", return_value={"results": [], "status": "empty"}):
            found = data_fetcher._find_fallback_book({
                "title": "AI Systems Performance Engineering (for Raymond Rhine)",
                "extension": "PDF",
            })
        libgen.assert_called_once_with("AI Systems Performance Engineering", None)
        self.assertEqual(found["md5"], "6bf375eeb8860102556c79349ffb85cf")

    def test_find_fallback_book_returns_none_when_nothing_matches(self):
        with mock.patch.object(data_fetcher, "libgen_search_books", return_value={"results": [], "status": "ok"}), \
             mock.patch("local_catalog.search_local_catalog", return_value={"results": [], "status": "empty"}):
            self.assertIsNone(data_fetcher._find_fallback_book({"title": "Nonexistent Widget Book"}))

    def test_captcha_fallback_downloads_from_libgen(self):
        book = {
            "title": "AI Systems Performance Engineering (for Raymond Rhine)",
            "extension": "PDF", "source": "ebookhunter", "url": "https://ebook-hunter.org/x/",
        }
        fallback_book = {
            "title": "AI Systems Performance Engineering Optimizing Hardware",
            "md5": "6bf375eeb8860102556c79349ffb85cf", "source": "libgen",
            "extension": "EPUB",
        }
        downloader = mock.Mock(side_effect=data_fetcher.CaptchaBlockedError("captcha-gated"))
        with mock.patch.object(data_fetcher, "_find_fallback_book", return_value=fallback_book), \
             mock.patch.object(data_fetcher, "download_libgen_book", return_value=("/tmp/x.epub", "x.epub", 17)) as libgen_dl:
            result = data_fetcher._download_captcha_source_with_fallback(book, "/tmp", downloader)
        self.assertEqual(result, ("/tmp/x.epub", "x.epub", 17))
        libgen_dl.assert_called_once_with(fallback_book, "/tmp")
        self.assertEqual(book["fallback_source"], "libgen")
        self.assertEqual(book["fallback_md5"], "6bf375eeb8860102556c79349ffb85cf")
        self.assertIn("LibGen", book["fallback_note"])
        self.assertIn("EPUB", book["fallback_note"])

    def test_captcha_fallback_reraises_when_no_match(self):
        book = {"title": "Obscure Book", "extension": "PDF", "source": "ebookhunter"}
        downloader = mock.Mock(side_effect=data_fetcher.CaptchaBlockedError("captcha-gated"))
        with mock.patch.object(data_fetcher, "_find_fallback_book", return_value=None):
            with self.assertRaises(data_fetcher.CaptchaBlockedError):
                data_fetcher._download_captcha_source_with_fallback(book, "/tmp", downloader)

    def test_captcha_fallback_wraps_libgen_failure(self):
        book = {"title": "Some Book", "extension": "PDF", "source": "scanlibs"}
        fallback_book = {"title": "Some Book", "md5": "a" * 32, "source": "libgen", "extension": "PDF"}
        downloader = mock.Mock(side_effect=data_fetcher.CaptchaBlockedError("captcha-gated"))
        with mock.patch.object(data_fetcher, "_find_fallback_book", return_value=fallback_book), \
             mock.patch.object(data_fetcher, "download_libgen_book", side_effect=data_fetcher.DownloadError("all dead")):
            with self.assertRaises(data_fetcher.DownloadError) as ctx:
                data_fetcher._download_captcha_source_with_fallback(book, "/tmp", downloader)
        self.assertIn("fallback failed", str(ctx.exception))
        self.assertIn("all dead", str(ctx.exception))


class TestLibgenMirrorRetry(unittest.TestCase):
    def test_download_retries_next_mirror_after_cdn_failure(self):
        book = {"title": "Book", "md5": "a" * 32, "extension": "EPUB", "libgen_domain": "libgen.bad"}
        urls = {
            "libgen.bad": "https://libgen.bad/get.php?md5=" + "a" * 32 + "&key=BAD",
            "libgen.good": "https://libgen.good/get.php?md5=" + "a" * 32 + "&key=GOOD",
        }
        with mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.bad", "libgen.good"]), \
             mock.patch.object(data_fetcher, "resolve_libgen_download_url", side_effect=lambda md5, domain: urls.get(domain)), \
             mock.patch.object(data_fetcher, "_stream_download", side_effect=[data_fetcher.DownloadError("500"), ("/tmp/b.epub", "b.epub", 9)]) as stream:
            result = data_fetcher.download_libgen_book(book, "/tmp")
        self.assertEqual(result, ("/tmp/b.epub", "b.epub", 9))
        self.assertEqual(stream.call_count, 2)
        self.assertEqual(stream.call_args.args[1], urls["libgen.good"])
        self.assertEqual(book["resolved_download_url"], urls["libgen.good"])

    def test_download_raises_after_all_mirrors_fail(self):
        book = {"title": "Book", "md5": "b" * 32, "extension": "EPUB"}
        with mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.a", "libgen.b"]), \
             mock.patch.object(data_fetcher, "resolve_libgen_download_url", return_value="https://libgen.a/get.php?md5=bb&key=K"), \
             mock.patch.object(data_fetcher, "_stream_download", side_effect=data_fetcher.DownloadError("502")):
            with self.assertRaises(data_fetcher.DownloadError) as ctx:
                data_fetcher.download_libgen_book(book, "/tmp")
        self.assertIn("All LibGen mirrors failed", str(ctx.exception))

    def test_download_raises_when_no_link_resolves(self):
        book = {"title": "Book", "md5": "c" * 32, "extension": "EPUB"}
        with mock.patch.object(domain_resolver, "get_libgen_domains", return_value=["libgen.a"]), \
             mock.patch.object(data_fetcher, "resolve_libgen_download_url", return_value=None):
            with self.assertRaises(data_fetcher.DownloadError) as ctx:
                data_fetcher.download_libgen_book(book, "/tmp")
        self.assertIn("No direct download link", str(ctx.exception))


class TestBotFallbackCaption(unittest.IsolatedAsyncioTestCase):
    async def test_download_callback_shows_fallback_note(self):
        book = make_book(1, title="AI Systems Performance Engineering", source="ebookhunter")
        state = make_state([book])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ai.epub")
            with open(path, "wb") as fh:
                fh.write(b"payload")

            def fake_download(target, dest_dir=None):
                target["fallback_note"] = "😅 Captcha-gated mirror skipped — downloaded from LibGen (EPUB)"
                return (path, "ai.epub", 7)

            update = make_callback_update("dl:abc123:0")
            context = make_context({"searches": OrderedDict([("abc123", state)])})
            with mock.patch.object(bot.data_fetcher, "download_book", side_effect=fake_download):
                await bot.handle_callback(update, context)
            caption = context.bot.send_document.call_args.kwargs.get("caption", "")
            self.assertIn(path, caption)
            self.assertIn("Captcha-gated mirror skipped", caption)


if __name__ == "__main__":
    unittest.main()
