from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Barrier
import unittest
from unittest.mock import MagicMock, patch

from library.primitives import telegram_origin_id
from postgres_fixture import create_catalog


CHANNEL_SCOPES = (
    ("BD_FrBe", 1477882596, False),
    ("BD_Mangas", 1257288346, False),
    ("Hentais_Scans_World", 1645254779, True),
    ("N_art_BD_FR", 1715660604, False),
    ("N_art_BD_FRBE", 1774120183, False),
    ("N_art_Comics", 1886294090, False),
    ("N_art_BDP", 2001072465, False),
    ("N_art_Mangas", 2203574051, False),
    ("BD_Adults", 2379919217, True),
    ("N_art_BD_AAA", 2401179401, True),
)


class ChannelConfigurationTests(unittest.TestCase):
    def test_collection_selection_and_transition(self):
        from library.telegram_pull import TelegramPull
        from library.telegram_paths import SCOPES

        first, second = list(SCOPES)[:2]
        with patch.dict(os.environ, {"BOOKSYS_TELEGRAM_PULL": "1", "BOOKSYS_ADULT_ONLY": "0",
                                     "BOOKSYS_TELEGRAM_STREAMS": ""}):
            os.environ.pop("BOOKSYS_TELEGRAM_SCOPES", None)
            with patch("library.telegram_pull.ENABLED_SCOPES", (first,)):
                self.assertEqual(TelegramPull.configured(MagicMock()).scopes, (first,))
                os.environ["BOOKSYS_TELEGRAM_SCOPES"] = second
                self.assertEqual(TelegramPull.configured(MagicMock()).scopes, (second,))

    def test_strict_channel_file(self):
        from library.telegram_channels import SETTING, load_channels
        from library.primitives import LibraryError

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "channels.yaml"
            with patch.dict(os.environ, {SETTING: str(path)}):
                with self.assertRaises(LibraryError):
                    load_channels()
                row = "- {name: Example, channel: 5, adult: false}"
                for invalid in ("[]", row + "\n" + row.replace("Example", "Another"),
                                row + "\n" + row.replace("5", "6"), row.replace("Example", "../x"),
                                row.replace("5", "true"), row.replace(", adult: false", ""),
                                row.replace("false", '"false"'), row.replace("5", "5, channel: 6")):
                    with self.subTest(invalid=invalid), self.assertRaises(LibraryError):
                        path.write_text(invalid)
                        load_channels()
                path.write_text(row + "\n- {name: Sample, channel: 5, topic: 4, adult: true, enabled: false}")
                self.assertEqual(load_channels(), ({"Example": (5, None), "Sample": (5, 4)},
                                                   ("Sample",), ("Example",)))



@unittest.skipUnless(os.environ.get("BOOKSYS_TEST_PG_DSN_FILE"), "requires disposable PostgreSQL")
class TelegramPullTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"BOOKSYS_WORK_STAGES": "intake,metadata,copies"}))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.feed = self.root / "receipts"
        self.catalog = create_catalog(self, self.root / "state")
        self.now = datetime.now(timezone.utc)

    def head(self, scope, *, stream="initial", ready=1):
        folder = self.feed / scope
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "head.json").write_text(json.dumps({
            "schema": 1, "stream_id": stream, "ready_page": ready,
        }))

    def page(self, scope, page, *rows):
        (self.feed / scope / f"{page:08d}.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows)
        )

    def row(self, scope="BD_X18", message=9100, *, name="Album.cbz", data=b"comics"):
        peer, topic = {"BD_X18": (1235693416, None), "bd_fr": (1219883119, 96714),
                       "webtoons-vf": (1288796629, None),
                       **{name: (peer, None) for name, peer, _ in CHANNEL_SCOPES}}[scope]
        prefix = f"{peer}_{message}" if scope == "webtoons-vf" else str(message)
        return {"schema": 1, "peer": peer, "topic": topic, "message": message,
                "path": f"{scope}/{prefix}_{name}", "original_name": name, "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "completion_proof": "native",
                "completion_ref": f"receipts/{message}.json"}

    def test_startup_ignores_nul_in_raw_webtoon_title_but_checks_identity(self):
        from library.launcher import verify_channels
        from library.primitives import LibraryError
        from library.telegram_pull import TelegramPull

        scope = "webtoons-vf"
        row = self.row(scope, name="Chapter.pdf")
        row["origins"] = [{"anchor": 1, "index": "WEBTOONS_LISTS/1", "title": "Raw\x00title"}]
        self.head(scope)
        self.page(scope, 1, row)
        TelegramPull(self.catalog, (scope,), root=self.feed).poll(now=self.now)
        oid = telegram_origin_id(row["peer"], row["message"])
        verify_channels(self.catalog)
        self.assertEqual(self.catalog.get("origins", oid)["telegram"]["origins"], row["origins"])
        with patch("library.launcher.SCOPES", {scope: (row["peer"], 12)}):
            with self.assertRaisesRegex(LibraryError, "Missing Telegram channel"):
                verify_channels(self.catalog)

    def test_startup_requires_the_receipt_even_when_collection_stops(self):
        from library.launcher import verify_startup
        from library.primitives import LibraryError
        from library.telegram_pull import TelegramPull
        from library.telegram_paths import SCOPES

        scope = "BD_X18"
        self.head(scope)
        self.page(scope, 1, self.row())
        TelegramPull(self.catalog, (scope,), root=self.feed).poll(now=self.now)
        with patch("library.launcher.SCOPES", {scope: SCOPES[scope]}):
            verify_startup(self.root / "state", channels=True)
        with patch("library.launcher.SCOPES", {"Other": (1, None)}):
            with self.assertRaisesRegex(LibraryError, "Missing Telegram channel"):
                verify_startup(self.root / "state", channels=True)

    def test_poll_one_exact_page_and_resume_from_postgresql(self):
        from library.telegram_pull import TelegramPull
        self.head("BD_X18", ready=2)
        self.page("BD_X18", 1, self.row())
        self.page("BD_X18", 2, self.row(message=9101))
        self.head("bd_fr")
        self.page("bd_fr", 1, self.row("bd_fr"))
        pull = TelegramPull(self.catalog, ("BD_X18", "bd_fr"), root=self.feed)
        first = telegram_origin_id(1235693416, 9100)
        second = telegram_origin_id(1235693416, 9101)
        other = telegram_origin_id(1219883119, 9100)
        pull.poll(now=self.now)
        self.assertEqual(self.catalog.get("origins", first)["path"], "telegram-archive/BD_X18/9100_Album.cbz")
        self.assertIsNone(self.catalog.get("origins", second))
        self.assertIsNone(self.catalog.get("origins", other))
        pull.poll(now=self.now)
        self.assertIsNotNone(self.catalog.get("origins", other))
        self.assertIsNone(self.catalog.get("origins", second))
        TelegramPull(self.catalog, ("BD_X18",), root=self.feed).poll(now=self.now)
        self.assertIsNotNone(self.catalog.get("origins", second))
        with self.catalog.backend()._database.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM work_items WHERE stage=\x27intake\x27").fetchone()[0], 3)

    def test_channel_scopes_register_origins_with_the_expected_adult_classification(self):
        from library.reading_adult import adult_origin
        from library.telegram_pull import TelegramPull
        scopes = ("BD_X18", "bd_fr", *(scope for scope, _, _ in CHANNEL_SCOPES))
        with patch.dict(os.environ, {"BOOKSYS_TELEGRAM_PULL": "1",
                                     "BOOKSYS_TELEGRAM_SCOPES": ",".join(scopes)}):
            configured = TelegramPull.configured(self.catalog)
            self.assertIsNotNone(configured)
            self.assertEqual(configured.scopes, scopes)
        for scope, peer, adult in CHANNEL_SCOPES:
            with self.subTest(scope=scope):
                self.head(scope)
                self.page(scope, 1, self.row(scope, message=54513))
                TelegramPull(self.catalog, (scope,), root=self.feed).poll(now=self.now)
                origin_id = telegram_origin_id(peer, 54513)
                origin = self.catalog.get("origins", origin_id)
                self.assertEqual(origin["path"], f"telegram-archive/{scope}/54513_Album.cbz")
                self.assertEqual(adult_origin({origin_id: origin}), adult)

    def test_generic_archives_retry_the_saved_page_and_use_normal_intake(self):
        from io import BytesIO
        from zipfile import ZipFile
        from library.operational_state import CollectorState
        from library.origins import resolve_asset
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull
        from test_library_bundles import comic
        from test_library_readers import image_bytes, rar_bytes

        volume = comic()
        rar = rar_bytes("001.png", image_bytes())
        bundle = BytesIO()
        with ZipFile(bundle, "w") as archive:
            archive.writestr("Volume.cbz", volume)
        bundle_data = bundle.getvalue()
        payloads = (volume, rar, bundle_data, bundle_data)
        archive_root = self.root / "archive"
        rows = []
        for message, (name, data) in enumerate(zip(
                ("Single.ZIP", "Single.rar", "Bundle.zip", "Changed.zip"), payloads), 9100):
            row = self.row(message=message, name=name, data=data)
            source = archive_root / row["path"]
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
            rows.append(row)
        rows[-1]["sha256"] = "f" * 64
        self.head("BD_X18", ready=97)
        self.page("BD_X18", 96, *rows)
        self.page("BD_X18", 97, self.row(message=9104))
        checkpoint = CollectorState(self.catalog.directory, database=self.catalog.backend()._database)
        checkpoint.save_telegram_checkpoint("BD_X18", {
            "stream_id": "initial", "page": 95, "blocked": "Row 1: Unsupported Telegram format",
        })
        pull = TelegramPull(self.catalog, ("BD_X18",), root=self.feed)
        pull.poll(now=self.now)
        self.assertEqual(checkpoint.telegram_checkpoint("BD_X18"), {"stream_id": "initial", "page": 96})

        work = self.root / "work"
        work.mkdir()
        self.enterContext(patch("library.origins.ARCHIVE_ROOT", archive_root))
        self.enterContext(patch("library.stage_runtime.require_nas"))
        self.enterContext(patch("library.decode.WORK_ROOT", str(work)))
        runtime = StageRuntime(self.root, self.root / "downloads", self.root / "collector",
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        actor = runtime.actor("intake")
        self.addCleanup(actor.work.close)
        for _ in rows:
            actor.step(now=self.now)
        state = self.catalog.read()
        zip_id, rar_id, bundle_id, changed_id = [
            telegram_origin_id(1235693416, row["message"]) for row in rows
        ]
        volume_hash, rar_hash = (row["sha256"] for row in rows[:2])
        self.assertEqual(state["origins"][zip_id]["availability"], "validated")
        self.assertEqual(state["assets"][volume_hash]["format"], "cbz")
        self.assertEqual(state["origins"][rar_id]["availability"], "validated")
        self.assertEqual(state["assets"][rar_hash]["format"], "cbr")
        self.assertEqual(state["origins"][bundle_id]["availability"], "bundle")
        child, = [oid for oid, origin in state["origins"].items() if origin.get("parent_origin")]
        self.assertEqual(state["origins"][child]["parent_origin"], bundle_id)
        self.assertEqual(state["origins"][changed_id]["availability"], "pending")
        state["assets"][volume_hash]["origins"] = [child]
        self.assertEqual(resolve_asset(self.catalog, runtime.reception, state, volume_hash).read_bytes(), volume)
        pull.poll(now=self.now)
        self.assertEqual(checkpoint.telegram_checkpoint("BD_X18"), {"stream_id": "initial", "page": 97})

    def test_generic_archive_receipt_keeps_filename_and_webtoon_checks(self):
        from library.primitives import LibraryError
        from library.telegram_pull import receipt_origin

        for row, scope, error in (
            (self.row(name="../Album.zip"), "BD_X18", "Unsafe Telegram filename"),
            (self.row(name="Album.part.rar"), "BD_X18", "Partial Telegram filename"),
            (self.row("webtoons-vf", name="Episode.zip"), "webtoons-vf", "receipt formats differ"),
            ({**self.row(name="Album.rar"), "size": 0}, "BD_X18", "completion proof, size or SHA-256"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(LibraryError, error):
                receipt_origin(row, scope)

    def test_missing_archive_waits_and_disabled_worker_can_read_queued_source(self):
        from io import BytesIO
        from zipfile import ZipFile
        from library.origins import resolve_asset_origin
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull
        from test_library_readers import image_bytes

        buf = BytesIO()
        with ZipFile(buf, "w") as comic:
            comic.writestr("001.png", image_bytes())
        data = buf.getvalue()
        row = self.row(data=data)
        second = self.row(message=9101, data=data)
        self.head("BD_X18")
        self.page("BD_X18", 1, row, second)
        TelegramPull(self.catalog, ("BD_X18",), root=self.feed).poll(now=self.now)

        archive = self.root / "archive"
        originals = self.root / "originals"
        substitute = originals / "telegram-archive" / row["path"]
        substitute.parent.mkdir(parents=True)
        substitute.write_bytes(data)
        (self.root / "work").mkdir()
        self.enterContext(patch("library.origins.ARCHIVE_ROOT", archive))
        self.enterContext(patch("library.intake.EXTERNAL_ROOT", originals))
        self.enterContext(patch("library.stage_runtime.require_nas"))
        self.enterContext(patch("library.decode.WORK_ROOT", str(self.root / "work")))
        self.enterContext(patch.dict(os.environ, {"BOOKSYS_TELEGRAM_PULL": "0"}))

        runtime = StageRuntime(self.root, self.root / "downloads", self.root / "collector",
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        self.assertIsNone(TelegramPull.configured(runtime.catalog))
        actor = runtime.actor("intake")
        self.addCleanup(actor.work.close)
        self.assertEqual(actor.step(now=self.now), "recovery_wait")
        self.assertFalse(self.catalog.read()["assets"])
        self.assertFalse(archive.exists())
        self.assertEqual(substitute.read_bytes(), data)

        actor.clock = None
        for receipt in (row, second):
            source = archive / receipt["path"]
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
        stamp = self.now + timedelta(seconds=35)
        unreadable = archive / row["path"]
        unreadable.chmod(0)
        self.assertEqual(actor.step(now=stamp), "recovery_wait")
        with patch("library.readers.sha256", side_effect=PermissionError(errno.EACCES, "Fixture access loss")):
            self.assertEqual(actor.step(now=stamp), "defer")
        self.assertFalse(self.catalog.read()["assets"])
        unreadable.chmod(0o600)
        stamp += timedelta(seconds=35)
        self.assertEqual(actor.step(now=stamp), "done")
        self.assertEqual(actor.step(now=stamp), "done")
        state = self.catalog.read()
        key, = state["assets"]
        self.assertEqual(key, row["sha256"])
        self.assertEqual(len(state["assets"][key]["origins"]), 2)
        oid, source = resolve_asset_origin(runtime.catalog, runtime.reception, state, key)
        self.assertEqual(source, archive / state["origins"][oid]["path"].removeprefix("telegram-archive/"))
        self.assertEqual(runtime.discover_business(now=stamp), 2)

        self.head("BD_X18", ready=2)
        self.page("BD_X18", 2, row)
        TelegramPull(self.catalog, ("BD_X18",), root=self.feed).poll(now=stamp)
        self.assertEqual(self.catalog.read()["origins"], state["origins"])
        self.assertEqual(actor.work.counts("intake"), {"intake": {"done": 2}})

    def test_webtoon_receipts_reach_review_or_publish_cbz_through_normal_queues(self):
        from PIL import Image
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull

        archive = self.root / "archive"
        scope = "webtoons-vf"
        (archive / scope).mkdir(parents=True)
        (self.root / "work").mkdir()
        rows = []
        refs = [{"title": "Sample Series", "index": "WEBTOONS_LISTS/8", "anchor": 4}]
        for index, evidence in enumerate((
            {"origins": refs, "index_title": "Sample Series", "reposts": [87]},
            {"index_review": "missing-valid-index-evidence"},
            {"origins": [*refs, {"title": "Other Series", "index": "WEBTOONS_LISTS/12", "anchor": 5}],
             "index_review": "conflicting-index-titles"},
        )):
            message = 50 + index
            with tempfile.TemporaryFile() as handle:
                Image.new("RGB", (100 + index, 100), "white").save(handle, format="PDF")
                handle.seek(0)
                data = handle.read()
            row = self.row(scope, message, name=f"Sample Chapitre 0{7 + index}.pdf", data=data)
            (archive / row["path"]).write_bytes(data)
            rows.append({**row, **evidence})
        self.head(scope)
        self.page(scope, 1, *rows)
        TelegramPull(self.catalog, (scope,), root=self.feed).poll(now=self.now)
        providers = MagicMock(events=[])
        providers.bdnex.match.side_effect = AssertionError("Webtoons use index evidence")
        runtime = StageRuntime(self.root, self.root / "downloads", self.root / "collector",
                               providers=providers, client=None, browser=None, isolated=True)
        self.enterContext(patch("library.origins.ARCHIVE_ROOT", archive))
        self.enterContext(patch("library.stage_runtime.require_nas"))
        self.enterContext(patch("library.decode.WORK_ROOT", str(self.root / "work")))
        intake, metadata, copies = (runtime.actor(stage) for stage in ("intake", "metadata", "copies"))
        for actor in (intake, metadata, copies):
            self.addCleanup(actor.work.close)
        for _ in rows:
            self.assertEqual(intake.step(now=self.now), "done")
        self.assertEqual(runtime.discover_business(now=self.now), 3)
        for _ in rows:
            self.assertEqual(metadata.step(now=self.now), "done")
            self.assertEqual(copies.step(now=self.now), "done")
        indexed, missing, conflict = (self.catalog.get("assets", row["sha256"]) for row in rows)
        self.assertEqual(indexed["work_result"]["work"], {"series": "Sample Series", "number": "7"})
        target = indexed["admission"]["target"]
        self.assertTrue(target.startswith("webtoon/Sample Series/7/"))
        self.assertTrue((self.root / "library" / target / "book.cbz").is_file())
        self.assertEqual(indexed["work_result"]["status"], "webtoon")
        self.assertEqual(missing["work_result"]["collection"], "webtoon")
        self.assertEqual(conflict["work_result"]["collection"], "webtoon")
        self.assertEqual(missing["work_result"]["reason_code"], "webtoon_missing_index_title")
        self.assertEqual(conflict["work_result"]["reason_code"], "webtoon_conflicting_series")
        providers.bdnex.match.assert_not_called()

    def test_concurrent_registration_and_conflict_keep_one_origin_and_task(self):
        from library.operational_state import CollectorState
        from library.telegram_pull import TelegramPull, receipt_origin
        from library.work_items import WorkItems

        row = self.row()
        pull = TelegramPull(self.catalog, ("BD_X18",), root=self.feed)
        oid, origin = receipt_origin(row, "BD_X18")
        backend = self.catalog.backend()
        commit = backend.commit
        barrier = Barrier(2)

        def race(*args, **kwargs):
            barrier.wait(timeout=10)
            return commit(*args, **kwargs)

        def register():
            pull.register("BD_X18", 1, oid, origin, now=self.now)

        # Each submitter has already passed its local file lock. Exercise the
        # common PostgreSQL transaction guard as if they used separate hosts.
        with (patch.object(backend, "commit", side_effect=race),
              patch("library.stage_execution.effect_scopes", return_value=nullcontext()),
              ThreadPoolExecutor(max_workers=2) as pool):
            first, second = pool.submit(register), pool.submit(register)
            first.result(timeout=15)
            second.result(timeout=15)
        work = WorkItems(backend._database)
        self.addCleanup(work.close)
        self.assertEqual(work.counts("intake"), {"intake": {"ready": 1}})
        self.assertEqual(dict(self.catalog.records("origins")), {oid: origin})
        self.head("BD_X18")
        self.page("BD_X18", 1, {**row, "sha256": "f" * 64})
        pull.poll(now=self.now)
        state = CollectorState(self.catalog.directory, database=backend._database).telegram_checkpoint("BD_X18")
        self.assertEqual(state["page"], 0)
        self.assertIn("bytes conflict", state["blocked"])
        self.assertEqual(dict(self.catalog.records("origins")), {oid: origin})

    def test_blocked_page_requires_selected_replacement_and_does_not_block_other_scopes(self):
        from booksys_core.errors import LibraryError
        from library.operational_state import CollectorState
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull

        runtime = StageRuntime(self.root, self.root / "downloads", self.root / "collector",
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        with self.assertRaisesRegex(LibraryError, "Native observation unavailable"):
            runtime.native.discover_intake(runtime.tasks, now=self.now)
        self.head("BD_X18", ready=2)
        self.head("bd_fr")
        self.page("bd_fr", 1, self.row("bd_fr"))
        pull = TelegramPull(self.catalog, ("BD_X18", "bd_fr"), root=self.feed)
        state = CollectorState(self.catalog.directory, database=self.catalog.backend()._database)
        self.page("BD_X18", 2, self.row(message=9101))
        with patch("library.telegram_pull.emit") as activity:
            pull.poll(now=self.now)
            self.assertIn("BD_X18 page 1", activity.call_args.kwargs["detail"])
            self.assertEqual(activity.call_args.kwargs["code"], "waiting")
            pull.poll(now=self.now)
            self.assertEqual(state.telegram_checkpoint("bd_fr")["page"], 1)
            self.assertEqual(state.telegram_checkpoint("BD_X18")["page"], 0)
            self.page("BD_X18", 1, *[self.row(message=msg) for msg in range(1, 34)])
            pull.poll(now=self.now)
            self.assertIn("blocked", state.telegram_checkpoint("BD_X18"))
            self.assertIn("BD_X18 page 1", activity.call_args.kwargs["detail"])
            self.head("BD_X18", stream="replacement")
            self.page("BD_X18", 1, self.row())
            TelegramPull(self.catalog, ("BD_X18",), root=self.feed).poll(now=self.now)
            self.assertIn("blocked", state.telegram_checkpoint("BD_X18"))
            TelegramPull(self.catalog, ("BD_X18",), root=self.feed,
                         streams={"BD_X18": "replacement"}).poll(now=self.now)
        self.assertEqual(state.telegram_checkpoint("BD_X18"), {"stream_id": "replacement", "page": 1})
        self.assertIsNone(self.catalog.get("origins", telegram_origin_id(1235693416, 9101)))

    def test_bad_receipts_cannot_register_a_partial_page(self):
        from library.operational_state import CollectorState
        from library.telegram_pull import TelegramPull

        state = CollectorState(self.catalog.directory, database=self.catalog.backend()._database)
        invalid_rows = (
            {"extra": "X" * 65536},
            {"extra": float("nan")},
            {"topic": 96714},
            {"path": "BD_X18/../9100_Album.cbz"},
            {"size": 2**63},
        )
        for index, invalid in enumerate(invalid_rows):
            with self.subTest(invalid=list(invalid)):
                stream = f"replacement-{index}"
                self.head("BD_X18", stream=stream)
                self.page("BD_X18", 1, self.row(message=9101), {**self.row(), **invalid})
                TelegramPull(self.catalog, ("BD_X18",), root=self.feed,
                             streams={"BD_X18": stream}).poll(now=self.now)
                self.assertEqual(state.telegram_checkpoint("BD_X18")["page"], 0)
                self.assertIn("blocked", state.telegram_checkpoint("BD_X18"))
        self.assertFalse(self.catalog.read()["origins"])

    def test_nonregular_page_blocks_only_its_scope(self):
        from library.operational_state import CollectorState
        from library.telegram_pull import TelegramPull

        self.head("BD_X18")
        (self.feed / "BD_X18" / "00000001.jsonl").mkdir()
        self.head("bd_fr")
        self.page("bd_fr", 1, self.row("bd_fr"))
        pull = TelegramPull(self.catalog, ("BD_X18", "bd_fr"), root=self.feed)
        pull.poll(now=self.now)
        pull.poll(now=self.now)
        state = CollectorState(self.catalog.directory, database=self.catalog.backend()._database)
        self.assertIn("regular file", state.telegram_checkpoint("BD_X18")["blocked"])
        self.assertEqual(state.telegram_checkpoint("bd_fr")["page"], 1)

    def test_oversize_archive_is_retained_and_refused_by_intake(self):
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull

        archive = self.root / "archive"
        row = {**self.row(), "size": 2_147_483_649}
        source = archive / row["path"]
        source.parent.mkdir(parents=True)
        with source.open("wb") as stream:
            stream.truncate(row["size"])
        self.head("BD_X18")
        self.page("BD_X18", 1, row)
        TelegramPull(self.catalog, ("BD_X18",), root=self.feed).poll(now=self.now)
        runtime = StageRuntime(self.root, self.root / "downloads", self.root / "collector",
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        self.enterContext(patch("library.origins.ARCHIVE_ROOT", archive))
        self.enterContext(patch("library.stage_runtime.require_nas"))
        self.enterContext(patch("library.intake.sha256", side_effect=AssertionError("Oversize file hashed")))
        self.enterContext(patch("library.readers.sha256", side_effect=AssertionError("Oversize file hashed")))
        actor = runtime.actor("intake")
        self.addCleanup(actor.work.close)
        self.assertEqual(actor.step(now=self.now), "done")
        origin = self.catalog.get("origins", telegram_origin_id(1235693416, 9100))
        self.assertEqual(origin["availability"], "rejected")
        self.assertIn("File size limit", origin["reason"])
        self.assertEqual(source.stat().st_size, row["size"])
        self.assertFalse(self.catalog.read()["assets"])

    def test_reader_policy_retries_telegram_size_refusal_without_replaying_feed(self):
        from library.readers import READER_POLICY
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull
        from test_library_readers import image_bytes
        from zipfile import ZipFile

        archive = self.root / "archive"
        row = {**self.row(), "size": 1_073_741_825}
        source = archive / row["path"]
        source.parent.mkdir(parents=True)
        with ZipFile(source, "w") as comic:
            comic.writestr("1.png", image_bytes())
        zip_size = source.stat().st_size
        with source.open("r+b") as stream:
            stream.seek(row["size"] - zip_size)
            with ZipFile(stream, "w") as comic:
                comic.writestr("1.png", image_bytes())
        with source.open("rb") as stream:
            row["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()

        self.head("BD_X18")
        self.page("BD_X18", 1, row)
        runtime = StageRuntime(self.root, self.root / "downloads", self.root / "collector",
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        (self.root / "work").mkdir()
        self.enterContext(patch("library.origins.ARCHIVE_ROOT", archive))
        self.enterContext(patch("library.intake.EXTERNAL_ROOT", self.root / "missing-originals"))
        self.enterContext(patch("library.decode.WORK_ROOT", str(self.root / "work")))
        self.enterContext(patch("library.stage_runtime.require_nas"))
        actor = runtime.actor("intake")
        self.addCleanup(actor.work.close)
        oid = telegram_origin_id(1235693416, 9100)

        with (patch("library.telegram_intake.READER_POLICY", "single-comic-3"),
              patch("library.intake.READER_POLICY", "single-comic-3"),
              patch("library.readers.READER_POLICY", "single-comic-3"),
              patch("library.readers.MAX_FILE", 1_073_741_824),
              patch("library.intake.MAX_FILE", 1_073_741_824)):
            TelegramPull(self.catalog, ("BD_X18",), root=self.feed).poll(now=self.now)
            self.assertEqual(actor.step(now=self.now), "done")
        origin = self.catalog.get("origins", oid)
        self.assertEqual(origin["availability"], "rejected")
        self.assertEqual(origin["reason"], "File size limit or empty file")
        self.assertEqual(origin["reader_policy"], "single-comic-3")

        retry_at = self.now + timedelta(seconds=30)
        with patch("library.native_stages.RuntimeObservation.intake_queue", return_value=[]):
            self.assertEqual(runtime.native.discover_intake(runtime.tasks, now=retry_at), 1)
            self.assertEqual(runtime.native.discover_intake(runtime.tasks, now=retry_at), 0)
        actor.clock = None
        self.assertEqual(actor.step(now=retry_at), "done")
        origin = self.catalog.get("origins", oid)
        self.assertEqual(origin["availability"], "validated", origin)
        self.assertEqual(origin["reader_policy"], READER_POLICY)
        self.assertEqual(origin["sha256"], row["sha256"])
        self.assertEqual(set(self.catalog.read()["assets"]), {row["sha256"]})

    def test_discovery_reopens_only_stale_external_refusals_in_bounded_batches(self):
        from io import BytesIO
        from zipfile import ZipFile
        from library.readers import READER_POLICY
        from library.stage_runtime import StageRuntime
        from library.telegram_pull import TelegramPull
        from test_library_readers import image_bytes

        comic = BytesIO()
        with ZipFile(comic, 'w') as archive:
            archive.writestr('001.png', image_bytes())
        source_root = self.root / 'archive'
        rows = [self.row(message=message, data=comic.getvalue()) for message in range(9100, 9105)]
        for row in rows:
            source = source_root / row['path']
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(comic.getvalue())
        self.head('BD_X18')
        self.page('BD_X18', 1, *rows)
        TelegramPull(self.catalog, ('BD_X18',), root=self.feed).poll(now=self.now)
        legacy, decoder, rejected, current, untried = [telegram_origin_id(row['peer'], row['message']) for row in rows]
        state = self.catalog.read()
        for oid in (legacy, decoder, rejected, current):
            state['origins'][oid].update(reason='Multipart ZIP', reader_policy='old-reader')
        state['origins'][decoder].update(validation_policy=READER_POLICY, decoder_readiness='tools-missing')
        state['origins'][rejected]['availability'] = 'rejected'
        state['origins'][current].update(validation_policy=READER_POLICY, decoder_readiness='tools-ready')
        self.catalog.save(state, expected=state['revision'])
        backend = self.catalog.backend()
        with backend._database.connection(write=True) as db:
            db.execute("DELETE FROM work_items WHERE stage='intake' AND item=%s", ('external-' + legacy,))
            db.execute("UPDATE work_items SET state='done' WHERE stage='intake'")

        runtime = StageRuntime(self.root, self.root / 'downloads', self.root / 'collector',
                               providers=MagicMock(), client=None, browser=None, isolated=True)
        (self.root / 'work').mkdir()
        with (patch('library.origins.ARCHIVE_ROOT', source_root),
              patch('library.intake.EXTERNAL_ROOT', self.root / 'missing-originals'),
              patch('library.intake.decoder_readiness', return_value='tools-ready'),
              patch('library.decode.WORK_ROOT', str(self.root / 'work')),
              patch('library.stage_runtime.require_nas'),
              patch('library.native_stages.RuntimeObservation.intake_queue', return_value=[]),
              patch('library.native_stages.EXTERNAL_POLICY_REOPEN_BATCH', 2)):
            self.assertEqual(runtime.native.discover_intake(runtime.tasks, now=self.now), 2)
            self.assertEqual(runtime.native.discover_intake(runtime.tasks, now=self.now), 1)
            self.assertEqual(runtime.native.discover_intake(runtime.tasks, now=self.now), 0)
            actor = runtime.actor('intake')
            self.addCleanup(actor.work.close)
            for _ in range(3):
                actor.clock = None
                self.assertEqual(actor.step(now=self.now), 'done')
            self.assertEqual(runtime.native.discover_intake(runtime.tasks, now=self.now), 0)

        state = self.catalog.read()
        for oid in (legacy, decoder, rejected):
            self.assertEqual(state['origins'][oid]['availability'], 'validated')
            self.assertEqual(state['origins'][oid]['validation_policy'], READER_POLICY)
            self.assertEqual(state['origins'][oid]['decoder_readiness'], 'tools-ready')
        self.assertEqual(state['origins'][current]['reason'], 'Multipart ZIP')
        self.assertNotIn('validation_policy', state['origins'][untried])

    def test_reconciles_commit_readback_and_resumes_partial_page(self):
        from library.operational_state import CollectorState
        from library.postgres import CommitUnknown
        from library.telegram_pull import TelegramPull
        from library.work_items import WorkItems

        self.head("BD_X18")
        first, second = self.row(), self.row(message=9101)
        self.page("BD_X18", 1, first, second)
        pull = TelegramPull(self.catalog, ("BD_X18",), root=self.feed)
        backend = self.catalog.backend()
        commit = backend.commit
        state = CollectorState(self.catalog.directory, database=backend._database)
        live_work = WorkItems(backend._database)
        self.addCleanup(live_work.close)
        calls = 0

        def lose_commit_ack(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                commit(*args, **kwargs)
            raise CommitUnknown("commit_unresolved")

        with patch.object(backend, "commit", side_effect=lose_commit_ack):
            pull.poll(now=self.now)
        self.assertEqual(calls, 2)
        self.assertEqual(live_work.counts("intake"), {"intake": {"ready": 1}})
        self.assertEqual(state.telegram_checkpoint("BD_X18")["page"], 0)
        pull.poll(now=self.now)
        self.assertEqual(state.telegram_checkpoint("BD_X18")["page"], 1)
        self.assertEqual(live_work.counts("intake"), {"intake": {"ready": 2}})

    def test_preserves_historical_trial_with_exact_path_and_hash(self):
        from library.primitives import digest
        from library.telegram_pull import TelegramPull

        scope, message = "BD_X18", 5321
        name = "Historical trial.cbz"
        path = f"telegram/1235693416_{message}/{name}"
        size, checksum = 678, "a" * 64
        proof = digest({"path": path, "size": size, "sha256": checksum})
        oid = digest({"external": path, "size": size, "mtime_ns": 1234})
        record = {"source": "external:" + path, "path": path, "size": size, "mtime_ns": 1234,
                  "pid": None, "fid": None, "sha256": checksum, "availability": "validated"}
        state = self.catalog.result_set("retire", {"origins": [oid]}, media=False)
        state["origins"][oid] = record
        self.catalog.save(state, expected=state["revision"])
        self.head(scope)
        row = {**self.row(scope, message, name=name), "size": size, "sha256": checksum}
        self.page(scope, 1, row)
        with patch.dict("library.telegram_pull.TRIALS", {(1235693416, message): proof}):
            TelegramPull(self.catalog, (scope,), root=self.feed).poll(now=self.now)
        self.assertEqual(dict(self.catalog.records("origins")), {oid: record})
