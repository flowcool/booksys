"""Release CLI/control-plane boundaries use synthetic responses, never GHCR."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import hashlib
import io
import shutil
import tarfile
from contextlib import redirect_stdout
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
from release_images import publish, release_event, reconcile, registry_manifest, recovery_report
from release_sources import oci_graph, prepare, assemble, fetch, download_sources, main as source_main, verify_plan
from image_validation import identity


def artifact(path, include_attestations=True):
    """Small synthetic OCI index with runtime, SPDX and maximum SLSA v1."""
    blobs = {}

    def blob(document, media):
        content = json.dumps(document).encode()
        sha = hashlib.sha256(content).hexdigest()
        blobs["blobs/sha256/" + sha] = content
        return {"digest": "sha256:" + sha, "size": len(content), "mediaType": media}

    config = blob({"architecture": "amd64", "os": "linux", "config": {"Labels": {
        "org.opencontainers.image.source": "https://github.com/flowcool/booksys",
        "org.opencontainers.image.revision": "a" * 40,
        "org.opencontainers.image.version": "0.1.0"}}}, "application/vnd.oci.image.config.v1+json")
    runtime = blob({"config": config, "layers": []}, "application/vnd.oci.image.manifest.v1+json")
    runtime["platform"] = {"architecture": "amd64", "os": "linux"}
    sbom = blob({"predicateType": "https://spdx.dev/Document", "subject": []}, "application/vnd.in-toto+json")
    provenance = blob({"predicateType": "https://slsa.dev/provenance/v1", "subject": [], "predicate": {"buildDefinition": {
        "internalParameters": {"buildConfig": {"llbDefinition": ["synthetic"]}},
        "externalParameters": {"request": {"args": {"label:" + key: value for key, value in {
            "org.opencontainers.image.source": "https://github.com/flowcool/booksys",
            "org.opencontainers.image.revision": "a" * 40,
            "org.opencontainers.image.version": "0.1.0"}.items()}}}}}}, "application/vnd.in-toto+json")
    attest = blob({"config": config, "layers": [sbom, provenance]}, "application/vnd.oci.image.manifest.v1+json")
    attest["platform"] = {"architecture": "unknown", "os": "unknown"}
    attest["annotations"] = {"vnd.docker.reference.digest": runtime["digest"]}
    root = blob({"manifests": [runtime, attest] if include_attestations else [runtime]}, "application/vnd.oci.image.index.v1+json")
    blobs["index.json"] = json.dumps({"manifests": [root]}).encode()
    with tarfile.open(path, "w") as archive:
        for name, content in blobs.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return blobs["blobs/sha256/" + root["digest"][7:]], config["digest"]

ROOT = Path(__file__).resolve().parents[1]


class ReleaseEventTests(unittest.TestCase):
    def test_first_numeric_prerelease_and_wrong_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "event.json"
            event = {"action": "published", "repository": {"full_name": "flowcool/booksys"},
                     "release": {"tag_name": "v0.1.0", "draft": False, "prerelease": True}}
            path.write_text(json.dumps(event))
            command = [sys.executable, str(ROOT / "ops/release_images.py"), "event", str(path),
                       "--event-name", "release", "--ref", "refs/tags/v0.1.0",
                       "--revision", "a" * 40, "--main", "a" * 40]
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["latest"], False)
            self.assertNotEqual(subprocess.run(command[:-1] + ["b" * 40], capture_output=True).returncode, 0)

    def test_validation_events_and_non_numeric_tags_cannot_publish(self):
        for name in ("push", "pull_request", "schedule", "workflow_dispatch"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                release_event({}, name, "refs/heads/main", "a" * 40, "a" * 40)
        for tag in ("v01.0.0", "v0.1.0-rc1", "0.1.0", "v0.1", "v0.1.0/evil"):
            event = {"action": "published", "repository": {"full_name": "flowcool/booksys"},
                     "release": {"tag_name": tag, "draft": False, "prerelease": True}}
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release_event(event, "release", "refs/tags/" + tag, "a" * 40, "a" * 40)

    def test_entire_existing_set_is_read_before_any_write(self):
        plan = {"images": {image: {"reference": image, "index_digest": "sha256:bad"}
                           for image in ("worker", "library", "byparr")}}
        with tempfile.TemporaryDirectory() as directory, patch("release_images.registry_manifest", side_effect=[None, b"existing", None]) as read, patch("release_images.run") as write:
            with self.assertRaises(ValueError):
                publish(plan, Path(directory) / "journal.json")
            self.assertEqual(read.call_count, 3)
            write.assert_not_called()

    def test_explicit_absence_differs_from_uncertain_reads(self):
        for error in ('reading manifest x in ghcr.io/flowcool/booksys-worker: manifest unknown"\n',
                      'reading manifest x in ghcr.io/flowcool/booksys-worker: name unknown"\n'):
            with self.subTest(error=error), patch("release_images.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", error.encode())):
                self.assertIsNone(registry_manifest("ghcr.io/flowcool/booksys-worker:x"))
        for error in ("unauthorized: authentication required", "timeout", "HTTP 503", "manifest unknown in proxy HTML"):
            with self.subTest(error=error), patch("release_images.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", error.encode())), self.assertRaises(RuntimeError):
                registry_manifest("ghcr.io/flowcool/booksys-worker:x")


class ReleasePublicationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.remote = {}
        self.calls = []
        self.assets = []
        self.failure = None
        self.plan = {"tag": "v0.1.0", "version": "0.1.0", "revision": "a" * 40,
                     "identity": "https://github.com/flowcool/booksys/.github/workflows/release.yml@refs/tags/v0.1.0",
                     "latest": False, "images": {}, "source_assets": [], "asset_digests": {}}
        for image in ("worker", "library", "byparr"):
            path = self.directory / (image + ".oci.tar")
            self.raw, _ = artifact(path)
            graph = oci_graph(path)
            self.plan["images"][image] = {**graph, "archive": str(path),
                "reference": "ghcr.io/flowcool/booksys-" + image + ":0.1.0"}
        self.addCleanup(patch.stopall)
        patch("release_images.registry_manifest", side_effect=lambda reference: self.remote.get(reference)).start()
        patch("release_images.run", side_effect=self.control_plane).start()

    def control_plane(self, *command):
        self.calls.append(command)
        if command[:2] == ("gh", "api"):
            return json.dumps({"tag_name": "v0.1.0", "prerelease": False, "draft": False, "assets": self.assets})
        if command[:3] == ("gh", "release", "upload"):
            path = command[4]
            self.assets.append({"name": Path(path).name, "digest": self.plan["asset_digests"][path]})
        if command[:3] == ("skopeo", "inspect", "--config"):
            return json.dumps({"config": {"Labels": {"org.opencontainers.image.version": "0.0.9"}}})
        if command[:2] == ("skopeo", "copy"):
            source, target = command[-2:]
            if target.startswith("oci-archive:"):
                package = source[9:].split("@")[0]
                image = package.rsplit("-", 1)[1]
                shutil.copyfile(self.plan["images"][image]["archive"], target[12:])
            else:
                self.remote[target[9:]] = self.raw
            if self.failure and self.failure in target:
                raise subprocess.CalledProcessError(1, command, "", "synthetic connection lost after write")
        if command[:2] == ("cosign", "verify"):
            return '[{"critical":{"identity":{"docker-reference":"synthetic"}}}]'
        return ""

    def test_initial_prerelease_publishes_all_exact_graphs_without_latest_or_rebuild(self):
        publish(self.plan, self.directory / "journal.json")
        self.assertEqual(reconcile(self.plan), {"worker": "match", "library": "match", "byparr": "match"})
        self.assertFalse(any(":latest" in argument or "buildx" in argument for command in self.calls for argument in command))
        self.assertEqual(sum(command[:2] == ("cosign", "verify") for command in self.calls), 3)
        self.assertTrue(json.loads((self.directory / "journal.json").read_text())["complete"])

    def test_uncertain_write_stops_without_resend_or_stable_promotion(self):
        self.failure = "booksys-library:"
        with self.assertRaises(subprocess.CalledProcessError):
            publish(self.plan, self.directory / "journal.json")
        self.assertEqual(reconcile(self.plan), {"worker": "match", "library": "match", "byparr": "absent"})
        journal = json.loads((self.directory / "journal.json").read_text())
        self.assertEqual(journal["pending"], "copy:library")
        self.assertEqual(journal["failure"]["stderr"], "synthetic connection lost after write")
        self.assertEqual(sum(command[-1].endswith("booksys-library:0.1.0") for command in self.calls), 1)

    def test_partial_stable_promotion_keeps_verified_versions_and_stops(self):
        self.plan["latest"] = True
        self.failure = "booksys-library:latest"
        with self.assertRaises(subprocess.CalledProcessError):
            publish(self.plan, self.directory / "journal.json")
        self.assertEqual(reconcile(self.plan), {"worker": "match", "library": "match", "byparr": "match"})
        self.assertIn("ghcr.io/flowcool/booksys-worker:latest", self.remote)
        self.assertNotIn("ghcr.io/flowcool/booksys-byparr:latest", self.remote)
        self.assertEqual(json.loads((self.directory / "journal.json").read_text())["pending"], "latest:library")

    def test_duplicate_version_stops_before_assets_signatures_or_aliases(self):
        self.remote[self.plan["images"]["byparr"]["reference"]] = self.raw
        with self.assertRaises(ValueError):
            publish(self.plan, self.directory / "journal.json")
        self.assertEqual(self.calls, [])

    def test_source_assets_are_verified_before_images(self):
        names = [f"corresponding-source.tar.gz.part-{index:03d}" for index in range(3)] + ["manifest.json"]
        for name in names:
            path = self.directory / name
            path.write_bytes(b"retained synthetic source")
            self.plan["source_assets"].append(str(path))
            self.plan["asset_digests"][str(path)] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        publish(self.plan, self.directory / "journal.json")
        uploads = [i for i, command in enumerate(self.calls) if command[:3] == ("gh", "release", "upload")]
        copy = next(i for i, command in enumerate(self.calls) if command[:2] == ("skopeo", "copy"))
        self.assertEqual([self.calls[index][4] for index in uploads], self.plan["source_assets"])
        self.assertLess(max(uploads), copy)
        self.assertEqual(recovery_report(self.plan)["source_assets"], dict.fromkeys(names, "match"))

    def test_approved_recovery_fills_only_absent_versions(self):
        self.remote[self.plan["images"]["worker"]["reference"]] = self.raw
        publish(self.plan, self.directory / "recovery.json", resume=True)
        copies = [command for command in self.calls if command[:2] == ("skopeo", "copy") and command[-1].startswith("docker://")]
        self.assertEqual(len(copies), 2)
        self.assertFalse(any(command[-1].endswith("booksys-worker:0.1.0") for command in copies))

    def test_conflicting_version_blocks_even_approved_recovery(self):
        self.remote[self.plan["images"]["library"]["reference"]] = b"different digest"
        with self.assertRaises(ValueError):
            publish(self.plan, self.directory / "recovery.json", resume=True)
        self.assertEqual(self.calls, [])


class ArtifactQualificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.release = {"tag": "v0.1.0", "version": "0.1.0", "revision": "a" * 40, "latest": False,
                        "identity": "https://github.com/flowcool/booksys/.github/workflows/release.yml@refs/tags/v0.1.0"}
        self.sources = self.directory / "sources"
        self.sources.mkdir()
        (self.directory / "corresponding-source.tar.gz").write_bytes(b"synthetic source bundle")
        manifest = {"revision": "a" * 40, "images": {}}
        for image in ("worker", "library", "byparr"):
            directory = self.directory / image
            directory.mkdir()
            path = directory / "image.oci.tar"
            _, config = artifact(path)
            (directory / "identity.json").write_text(json.dumps(identity(path, "a" * 40)))
            for report in ("vulnerabilities", "secrets"):
                (directory / (report + ".json")).write_text(json.dumps({"Metadata": {"ImageID": config}, "Results": []}))
            manifest["images"][image] = {"index_digest": oci_graph(path)["index_digest"]}
        (self.sources / "manifest.json").write_text(json.dumps(manifest))

    def relocate_source(self, content):
        (self.directory / "corresponding-source.tar.gz").write_bytes(content)
        plan = prepare(self.release, self.directory, self.sources)
        (self.directory / "plan.json").write_text(json.dumps(plan))
        release = self.directory / "release.json"
        release.write_text(json.dumps(self.release))
        artifacts = self.directory / "artifacts"
        artifacts.mkdir()
        for image in ("worker", "library", "byparr"):
            shutil.move(str(self.directory / image), artifacts / image)
        output = io.StringIO()
        with patch.object(sys, "argv", ["release_sources.py", "relocate", str(self.directory), str(release)]), redirect_stdout(output):
            source_main()
        return json.loads(output.getvalue())

    def test_restore_release_handoff_verifies_qualified_bytes(self):
        plan = prepare(self.release, self.directory, self.sources)
        release_path = self.directory / "release.json"
        release_path.write_text(json.dumps(self.release))
        source_bundle = self.directory / "corresponding-source.tar.gz"
        archive = source_bundle.read_bytes()
        handoff = self.directory / "handoff"
        handoff.mkdir()
        metadata = handoff / "release-input-qualified-metadata"
        metadata.mkdir()
        (metadata / "plan.json").write_text(json.dumps(plan))
        shutil.copyfile(self.sources / "manifest.json", metadata / "manifest.json")
        for image in plan["images"]:
            shutil.copytree(self.directory / image, handoff / f"release-input-image-{image}")
        subprocess.run(["split", "--number=4", "--numeric-suffixes", "--suffix-length=1",
                        str(source_bundle), str(handoff / "source-")], check=True)
        for index in range(4):
            part_dir = handoff / f"release-input-qualified-{index}"
            part_dir.mkdir()
            (handoff / f"source-{index}").rename(part_dir / f"source-{index}")

        script = Path(__file__).resolve().parents[1] / "ops/restore_release_handoff.sh"
        for scenario in ("complete", "missing part", "changed part", "changed image"):
            with self.subTest(scenario=scenario):
                download = self.directory / (scenario + "-download")
                shutil.copytree(handoff, download)
                qualified = self.directory / (scenario + "-qualified")
                part = download / "release-input-qualified-2" / "source-2"
                if scenario == "missing part":
                    part.unlink()
                elif scenario == "changed part":
                    part.write_bytes(b"modified")
                elif scenario == "changed image":
                    (download / "release-input-image-worker" / "image.oci.tar").write_bytes(b"modified")
                result = subprocess.run(
                    ["bash", str(script), str(download), str(qualified), str(release_path)],
                    text=True, capture_output=True,
                )
                if scenario == "complete":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    restored = json.loads(result.stdout)
                    verify_plan(restored)
                    self.assertEqual((qualified / source_bundle.name).read_bytes(), archive)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")

    def test_relocate_splits_source_and_binds_original_bytes(self):
        content = b"a" * (2 * 1024**2) + b"b" * (2 * 1024**2) + b"c" * 1024**2
        original_manifest = (self.sources / "manifest.json").read_bytes()
        with patch("release_sources.SOURCE_PART_SIZE", 2 * 1024**2), patch("release_sources.SOURCE_SPLIT_THRESHOLD", 4 * 1024**2):
            plan = self.relocate_source(content)
        paths = [Path(path) for path in plan["source_assets"]]
        self.assertEqual([path.name for path in paths], [
            "corresponding-source.tar.gz.part-000", "corresponding-source.tar.gz.part-001",
            "corresponding-source.tar.gz.part-002", "manifest.json"])
        self.assertNotEqual(paths[-1], self.sources / "manifest.json")
        self.assertEqual((self.sources / "manifest.json").read_bytes(), original_manifest)
        manifest = json.loads(paths[-1].read_text())
        self.assertEqual({key: value for key, value in manifest.items() if key != "source_archive"}, json.loads(original_manifest))
        archive = manifest["source_archive"]
        self.assertEqual(archive["name"], "corresponding-source.tar.gz")
        self.assertEqual(archive["size"], len(content))
        self.assertEqual(archive["sha256"], "sha256:" + hashlib.sha256(content).hexdigest())
        self.assertEqual(b"".join(path.read_bytes() for path in paths[:-1]), content)
        self.assertEqual([part["size"] for part in archive["parts"]], [2 * 1024**2, 2 * 1024**2, 1024**2])
        for part, path in zip(archive["parts"], paths[:-1]):
            self.assertEqual(part["sha256"], "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(part["url"], f"https://github.com/flowcool/booksys/releases/download/{plan['tag']}/{path.name}")
        self.assertEqual(archive["reassemble"], "cat " + " ".join(path.name for path in paths[:-1]) + " > corresponding-source.tar.gz")
        self.assertEqual(plan["asset_digests"], {str(path): "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})
        verify_plan(plan)
        paths[0].write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "corresponding source changed"):
            verify_plan(plan)

    def test_relocate_keeps_small_source_as_one_archive(self):
        plan = self.relocate_source(b"small synthetic archive")
        self.assertEqual([Path(path).name for path in plan["source_assets"]], ["corresponding-source.tar.gz", "manifest.json"])
        self.assertNotIn("source_archive", json.loads((self.sources / "manifest.json").read_text()))
        self.assertEqual(list(self.directory.glob("*.part-*")), [])
        verify_plan(plan)

    def test_exact_scanned_attested_set_qualifies_and_fixable_severe_blocks(self):
        self.assertEqual(set(prepare(self.release, self.directory, self.sources)["images"]), {"worker", "library", "byparr"})
        path = self.directory / "library" / "vulnerabilities.json"
        report = json.loads(path.read_text())
        report["Results"] = [{"Vulnerabilities": [{"Severity": "HIGH", "FixedVersion": "2", "VulnerabilityID": "synthetic-CVE"}]}]
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "security gate"):
            prepare(self.release, self.directory, self.sources)

    def test_mismatched_scan_fails_closed(self):
        path = self.directory / "worker" / "secrets.json"
        path.write_text(json.dumps({"Metadata": {"ImageID": "sha256:wrong"}, "Results": []}))
        with self.assertRaisesRegex(ValueError, "Scanner"):
            prepare(self.release, self.directory, self.sources)

    def test_missing_sbom_and_provenance_refuses_an_otherwise_valid_image(self):
        path = self.directory / "worker" / "image.oci.tar"
        artifact(path, include_attestations=False)
        (path.parent / "identity.json").write_text(json.dumps(identity(path, "a" * 40)))
        with self.assertRaisesRegex(ValueError, "SBOM"):
            prepare(self.release, self.directory, self.sources)

    def test_exact_source_version_labels_are_mandatory(self):
        for key, value in (("revision", "b" * 40), ("version", "0.2.0")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                prepare({**self.release, key: value}, self.directory, self.sources)

    def test_unknown_source_inventory_refuses_before_download(self):
        lock = {"images": {"worker": {"inventory": [], "reviewed_non_package_components": []}}}
        (self.directory / "worker" / "inventory.json").write_text('[{"id":"dpkg:unknown","version":"1"}]')
        with patch("release_sources.urlopen") as download, self.assertRaisesRegex(ValueError, "inventory"):
            assemble(lock, self.directory, self.directory / "assembled", self.release)
        download.assert_not_called()


class SourceReuseTests(unittest.TestCase):
    def test_failed_source_download_reports_the_requested_url_and_status(self):
        url = "https://example.test/source.dsc"
        errors = (
            (HTTPError(url, 404, "Not Found", {}, None), f"{url}: HTTP 404"),
            (URLError("connection refused"), f"{url}: connection refused"),
        )
        with tempfile.TemporaryDirectory() as folder:
            for error, detail in errors:
                with self.subTest(error=error), patch("release_sources.urlopen", side_effect=error):
                    with self.assertRaises(ValueError) as caught:
                        fetch(url, "a" * 64, Path(folder) / "source.dsc")
                    self.assertIn(detail, str(caught.exception))

    def test_parallel_assembly_retains_sources_notices_and_exact_git_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources = {"demo": {"url": "https://example.test/demo.tar.xz",
                                "sha256": hashlib.sha256(b"source bytes").hexdigest()}}
            images = {}
            for image in ("worker", "library", "byparr"):
                target = root / "artifacts" / image
                target.mkdir(parents=True)
                artifact(target / "image.oci.tar")
                (target / "inventory.json").write_text("[]")
                (target / "notices.tar").write_bytes((image + " notices").encode())
                images[image] = {"inventory": [], "reviewed_non_package_components": ["demo"],
                                 "components": [{"id": "demo", "sources": ["demo"]}]}
            revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
            def response(request, timeout):
                self.assertEqual(request.get_header("User-agent"), "Booksys-Source-Qualification/1.0")
                result = io.BytesIO(b"source bytes")
                result.url = request.full_url
                return result
            with patch("release_sources.urlopen", side_effect=response):
                result = assemble({"images": images, "sources": sources}, root / "artifacts", root / "sources",
                                  {"revision": revision}, cache=root / "cache", workers=4)
            with tarfile.open(result["file"]) as archive:
                self.assertEqual(archive.extractfile("corresponding-source/source/demo/demo.tar.xz").read(), b"source bytes")
                manifest = json.load(archive.extractfile("corresponding-source/manifest.json"))
                self.assertEqual(manifest["revision"], revision)
                self.assertEqual(manifest["sources"][0]["files"][0]["sha256"], sources["demo"]["sha256"])
                for image in images:
                    self.assertEqual(archive.extractfile("corresponding-source/" + image + "-notices.tar").read(),
                                     (image + " notices").encode())
                snapshot = io.BytesIO(archive.extractfile("corresponding-source/booksys-source.tar").read())
                with tarfile.open(fileobj=snapshot) as git_archive:
                    self.assertEqual(git_archive.extractfile("README.md").read(),
                                     subprocess.check_output(["git", "show", revision + ":README.md"], cwd=ROOT))
            self.assertEqual(result["sha256"], "sha256:" + hashlib.sha256(Path(result["file"]).read_bytes()).hexdigest())

    def test_parallel_downloads_preserve_lock_order_and_verify_dsc_archives(self):
        from threading import Barrier
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = b"source bytes"
            checksum = hashlib.sha256(data).hexdigest()
            control = ("Source: demo\nVersion: 1\nChecksums-Sha256:\n " + checksum + " 12 demo.tar.xz\n").encode()
            contents = {"demo.dsc": control, "demo.tar.xz": data, "other.tar.xz": b"other"}
            lock = {"sources": {
                "demo": {"url": "https://example.test/demo.dsc", "sha256": hashlib.sha256(control).hexdigest(),
                         "package": "demo", "version": "1"},
                "other": {"url": "https://example.test/other.tar.xz", "sha256": hashlib.sha256(b"other").hexdigest()}}}
            started = Barrier(2)
            def response(request, timeout):
                url = request.full_url
                if url.endswith(("demo.dsc", "other.tar.xz")):
                    started.wait(timeout=5)
                result = io.BytesIO(contents[url.rsplit("/", 1)[1]])
                result.url = url
                return result
            with patch("release_sources.urlopen", side_effect=response):
                records = download_sources(lock, root / "cold", cache=root / "cache", workers=2)
            self.assertEqual([item["id"] for item in records], ["demo", "other"])
            self.assertEqual((root / "cold/demo/demo.tar.xz").read_bytes(), data)
            with patch("release_sources.urlopen", side_effect=AssertionError("network forbidden")):
                warmed = download_sources(lock, root / "warm", cache=root / "cache", workers=2)
            self.assertEqual(records, warmed)
            self.assertEqual((root / "warm/demo/demo.tar.xz").read_bytes(), data)
            with self.assertRaisesRegex(ValueError, "workers"):
                download_sources(lock, root / "invalid", workers=0)

    def test_cached_sources_are_reverified_without_network_and_tampering_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            content = b"reviewed source archive"
            expected = hashlib.sha256(content).hexdigest()
            cache = root / "cache"
            response = io.BytesIO(content)
            response.url = "https://example.test/source.tar.xz"
            with patch("release_sources.urlopen", return_value=response) as network:
                first = fetch(response.url, expected, root / "first", cache=cache)
                self.assertEqual(network.call_count, 1)
            with patch("release_sources.urlopen", side_effect=AssertionError("network forbidden")):
                second = fetch(response.url, expected, root / "second", cache=cache)
                self.assertEqual((root / "second").read_bytes(), content)
                self.assertEqual(first["sha256"], second["sha256"])
                (cache / expected).write_bytes(b"tampered")
                with self.assertRaisesRegex(ValueError, "cache.*differs"):
                    fetch(response.url, expected, root / "third", cache=cache)
            self.assertFalse((root / "third").exists())
            self.assertEqual((cache / expected).read_bytes(), b"tampered")


if __name__ == "__main__":
    unittest.main()
