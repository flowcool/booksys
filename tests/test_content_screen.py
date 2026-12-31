from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from library.admission import AdmissionPublisher
from library.business_stages import BusinessStages
from library.content_screen import contains_indicator, exclude, matches
from library.metadata import prepare_enrichment
from library.primitives import LibraryError, empty, telegram_origin_folder, telegram_origin_id
from library.stage_model import Task
from library.reading import select_candidate
from ops.library_screen import PUBLISHED, QUERY, measure
from tests.postgres_fixture import create_catalog


class NoProviders:
    events = ()

    def __getattr__(self, name):
        raise AssertionError(f"Unexpected provider access: {name}")


class ContentScreenTests(unittest.TestCase):
    def test_compatibility_letters_are_compared_as_ordinary_letters(self):
        with patch("library.content_screen.LATIN", re.compile(r"\bsample marker\b")):
            for text in ("Sample Marker", "𝗦𝗮𝗺𝗽𝗹𝗲 𝗠𝗮𝗿𝗸𝗲𝗿", "ＳＡＭＰＬＥ ＭＡＲＫＥＲ"):
                self.assertTrue(contains_indicator([text]), text)

    def test_existing_adult_issue_is_excluded_before_copy_or_identification(self):
        key = "a" * 64
        oid = telegram_origin_id(1235693416, 1)
        path = str(telegram_origin_folder(1235693416, 1) / "sample.cbz")
        state = empty()
        state["origins"][oid] = {
            "source": "external:" + path, "path": path, "sha256": key,
            "pid": None, "fid": None, "availability": "validated", "size": 1,
            "telegram": {"channel": 1235693416, "topic": None, "message": 1, "original_name": "sample.cbz", "sha256": key, "caption": "Notice\nSample_marker"},
        }
        state["assets"][key] = {
            "sha256": key, "status": "validated", "size": 1, "format": "cbz", "origins": [oid],
            "disposition": "pending", "embedded": {"Series": "BD Penthouse Comix", "Number": "15"},
        }
        stamp = datetime(2026, 12, 7, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = create_catalog(self, root / "state", state)
            with patch("library.content_screen.LATIN", re.compile(r"\bsample marker\b")):
                current = catalog.working_set("identify", {"assets": [key]}, media=False)
                obligations = BusinessStages.obligations(current, key, now=stamp)
                self.assertEqual([item.stage for item in obligations], ["metadata"])
                with self.assertRaisesRegex(LibraryError, "minor_sexual_content"):
                    select_candidate(catalog, root / "library", key, {})
                publisher = AdmissionPublisher(catalog, root / "reception", root / "library", isolated=True)
                with self.assertRaisesRegex(LibraryError, "minor_sexual_content"):
                    publisher.publish_asset(key)
                task = Task(obligations[0].key, "metadata", key, obligations[0].input_revision,
                            obligations[0].method, None, stamp.isoformat())
                result = BusinessStages(catalog, root / "reception", root / "library", NoProviders()).execute(task, now=stamp)
                self.assertEqual(result.successors, [])
                self.assertIsNotNone(result.prepared)
                prepared = result.prepared
                asset = prepared.change.upserts["assets"][key]
                self.assertEqual(asset["disposition"], "exclude")
                self.assertEqual(asset["disposition_reason"], "minor_sexual_content")
                self.assertNotIn("work_result", asset)
                catalog.backend().commit(prepared.change, expected_revision=prepared.revision,
                                         conflict=prepared.conflict)
                with catalog.backend()._database.connection(write=True) as db:
                    db.execute("""INSERT INTO reading_publications(issue,asset,sha256,target,pending)
                               VALUES (%s,%s,%s,'adult/Sample/Issue.cbz',false)""", (key + ':' + key, key, key))
                    db.execute("UPDATE reading_publications SET location='hentai/Sample/Issue.cbz'")
                with catalog.backend()._database.connection() as db:
                    published = json.loads(db.execute(PUBLISHED).fetchone()[0])
                    self.assertEqual(published, {key: 'hentai/Sample/Issue.cbz'})
                    db.execute("SET LOCAL booksys.screen_first = 'a'")
                    db.execute("SET LOCAL booksys.screen_last = 'b'")
                    ids, output = measure((row[0] for row in db.execute(QUERY.read_text())),
                                          {**published, "f" * 64: "hentai/Series/Sample marker.cbz"})
                report = output["sources"]
                self.assertEqual(ids, {key, 'f' * 64})
                self.assertEqual(output['published_without_catalogue']['count'], 1)
                self.assertEqual(report["BD_X18"]["counts"], {"held": 0, "queued": 0, "published": 1})
                self.assertEqual(report["BD_X18"]["ids"]["published"], [key])

            # A change in the recorded text and an explicit retry leave the exclusion in place.
            current = catalog.working_set("identify", {"assets": [key]}, media=False)
            current["origins"][oid]["telegram"]["caption"] = "Notice"
            catalog.save(current, expected=current["revision"])
            reopened = prepare_enrichment(catalog, key, NoProviders(), [("example", "sample")])
            self.assertEqual(reopened["assets"][key]["disposition"], "exclude")
            self.assertEqual(BusinessStages.obligations(reopened, key, now=stamp), [])
            edited = deepcopy(reopened["assets"][key])
            reopened["assets"][key]["disposition"] = "pending"
            with self.assertRaisesRegex(LibraryError, "exclusion is permanent"):
                catalog.save(reopened, expected=reopened["revision"])
            self.assertEqual(catalog.backend().get("assets", key, media=False), edited)

            # The operator can clear an exact file, but not while the text screen still names it.
            from library.identification_limit import manual_reason
            from library.operator_names import clear_content_block

            def clear(label="decision-1", *, apply_changes=True):
                return clear_content_block(catalog, [key], label=label, reason="Adult characters",
                                           apply_changes=apply_changes)["counts"]

            with patch("library.content_screen.LATIN", re.compile(r"\b(?:sample marker|penthouse)\b")):
                self.assertEqual(clear(), {"content_screen": 1})
            self.assertEqual(clear(apply_changes=False), {"cleared": 1})
            self.assertEqual(catalog.backend().get("assets", key, media=False), edited)
            with self.assertRaisesRegex(LibraryError, "label and a reason"):
                clear(" ")
            def revisions():
                current = catalog.working_set("identify", {"assets": [key]}, media=False)
                current["assets"][key].update(disposition="pending", disposition_reason="")
                return [item.input_revision for item in BusinessStages.obligations(current, key, now=stamp)
                        if item.stage == "metadata"]

            stopped = catalog.working_set("identify", {"assets": [key]}, media=False)
            stopped["assets"][key].update(work_result={"status": "review"},
                                          identification_failures={"count": 3, "manual": "three_failed_searches"})
            catalog.save(stopped, expected=stopped["revision"])
            settled = revisions()
            self.assertEqual(clear(), {"cleared": 1})
            self.assertEqual(manual_reason(catalog.backend().get("assets", key, media=False)), "")
            self.assertTrue(revisions())
            self.assertNotEqual(revisions(), settled)
            record = catalog.backend().get("assets", key, media=False)
            self.assertNotIn("disposition_reason", record)
            self.assertEqual(record["content_clearance"]["previous"]["disposition_reason"], "minor_sexual_content")
            self.assertEqual(clear(), {"not_blocked": 1})

            # A later exclusion is permanent again. The old clearance does not remove it.
            state = catalog.working_set("identify", {"assets": [key]}, media=False)
            exclude(state["assets"][key])
            catalog.save(state, expected=state["revision"])
            state = catalog.working_set("identify", {"assets": [key]}, media=False)
            state["assets"][key]["disposition"] = "pending"
            with self.assertRaisesRegex(LibraryError, "exclusion is permanent"):
                catalog.save(state, expected=state["revision"])


    def test_retained_text_requires_an_adult_source_or_flag(self):
        marker = "SAＭPLE__MÁRKER"
        cases = (
            ({"filename": marker}, {}),
            ({}, {"a": {"member": marker}}),
            ({"captured_hints": {"a": {"title": marker}}}, {}),
            ({"embedded": {"Summary": marker}}, {}),
            ({"printed": {"pages": [{"text": marker}]}}, {}),
            ({"file_evidence": {"readings": [{"fields": {"title": marker}}]}}, {}),
            ({"work_result": {"candidates": [{"title": marker}]}}, {}),
            ({"work_result": {"work": {"genres": [marker]}}}, {}),
        )
        with patch("library.content_screen.LATIN", re.compile(r"\bsample marker\b")):
            for index, (asset, origins) in enumerate(cases):
                with self.subTest(field=index):
                    self.assertFalse(matches(asset, origins))
                    self.assertTrue(matches({**asset, "adult": True}, origins))
            self.assertFalse(matches({"adult": True, "filename": "Sample markers"}, {}))
