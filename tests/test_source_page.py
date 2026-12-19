"""Preserve source page metadata for an existing submission."""
import tempfile
import unittest
from pathlib import Path

from postgres_fixture import create_store
from library.primitives import empty
from library.operational_state import CollectorState

SOURCE = "https://www7.bookys-ebooks.com/bandes-dessinees/42-example"
HTML = """<h1>Example</h1><div itemprop="mainEntity">
<img id="item-cover" src="/storage/items/example.jpg">
<ul><li><b>Catégorie</b>: <a>Comics</a></li><li><b>Date d'ajout</b>: 08/11/2026</li></ul>
<p itemprop="abstract">A description.<br>Second paragraph &lt;script&gt;.</p></div>"""

class SourcePageTests(unittest.TestCase):
    def test_retained_submission_gets_page_metadata_and_export(self):
        from unittest.mock import Mock, patch
        import yaml
        from pipeline import main, run_once
        from booksys_core.browser_outcomes import BrowserOutcome, Outcome
        from booksys_core.scheduler import Deferred

        package = {"folder": "example", "pid": 8, "links": [{"fid": 9, "name": "example.cbz"}]}
        attempt = {**package, "pid": 10, "folder": "fallback", "mirror_source": SOURCE}

        def native(method, **kwargs):
            self.assertFalse(kwargs)
            return {"status_server": {"pause": False, "download": True},
                    "get_queue_data": [package, attempt], "get_collector_data": []}[method]

        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            create_store(self, state, empty())
            store = CollectorState(state)
            store.capture(SOURCE, {"title": "<untrusted>",
                          "downloads": {"target": {"hoster": "Host", "urls": ["https://files.example/a"]}}})
            store.submission(SOURCE, {"status": "queued", "package_id": 8})
            downloader = Mock()
            downloader.call.side_effect = native
            fetch = Mock(spec=lambda url: HTML, side_effect=[
                BrowserOutcome(Outcome('browser_busy', 'local')), HTML, HTML,
            ])
            stamp = 1_800_000_000
            with patch("booksys_core.collection.CRAWL_PAGES", 1), \
                    patch("booksys_core.collection.catalogue", return_value=([], None)):
                with self.assertRaises(Deferred):
                    run_once(state, fetch, downloader, clock=lambda: stamp)
                run_once(state, fetch, downloader, clock=lambda: stamp + 60)
            self.assertEqual([call.args for call in fetch.call_args_list[:2]], [(SOURCE,), (SOURCE,)])
            page = store.captured()["items"][SOURCE]["page"]
            self.assertEqual(page["details"]["Catégorie"], "Comics")
            self.assertIn("Second paragraph", page["description"])
            self.assertEqual(page["cover_url"], "https://www7.bookys-ebooks.com/storage/items/example.jpg")

            credentials = state / "credentials.json"
            credentials.write_text('{"api_key":"fixture"}')
            with patch.dict("os.environ", BOOKSYS_COLLECTION_DIR=str(state)), \
                    patch("sys.argv", ["pipeline.py", "--directory", str(state), "--credentials",
                                       str(credentials), "--export"]), \
                    patch("pipeline.Pyload", return_value=downloader):
                self.assertEqual(main(), 0)
            catalog = yaml.safe_load((state / "catalogue.yaml").read_text())
            self.assertTrue(catalog["source_text_is_untrusted"])
            item = catalog["items"][SOURCE]
            self.assertEqual(item["title"], "<untrusted>")
            self.assertEqual(item["metadata"], page)
            self.assertEqual(item["attempt_packages"], [{"pid": 10, "folder": "fallback", "dest": None}])
            self.assertEqual((state / "all-links.txt").read_text(), "https://files.example/a\n")

    def test_a_source_that_keeps_failing_does_not_stop_the_catalogue(self):
        from unittest.mock import Mock, patch
        from booksys_core.browser_outcomes import BrowserOutcome, Outcome
        from pipeline import run_once

        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            create_store(self, state, empty())
            store = CollectorState(state)
            store.capture(SOURCE, {"title": "Gone", "downloads": {}})
            store.submission(SOURCE, {"status": "queued", "package_id": 8})
            downloader = Mock()
            downloader.call.return_value = {"pause": False, "download": True}
            read = []

            def fetch(url):
                read.append(url)
                if url == SOURCE:
                    raise BrowserOutcome(Outcome("unknown_browser_failure", "unknown"))
                return HTML

            stamp = 1_800_000_000
            with patch("booksys_core.collection.CRAWL_PAGES", 1), \
                    patch("booksys_core.collection.export_completed_pass"), \
                    patch("booksys_core.collection.catalogue", return_value=([], None)):
                for cycle in range(2):
                    with self.assertRaises(BrowserOutcome):
                        run_once(state, fetch, downloader, clock=lambda: stamp + cycle * 86400)
                    counts = run_once(state, fetch, downloader, clock=lambda: stamp + cycle * 86400 + 900)
                    self.assertEqual(counts["pages"], 1)
            self.assertEqual([url == SOURCE for url in read], [True, False, True, False])
