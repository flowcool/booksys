"""Exercise the private publication path with synthetic OCI data and registry responses."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
from image_validation import identity
from release_images import IMAGES, digest, notes, package, publish, readback, registry_manifest, release_event, tag


def artifact(path):
    """Small synthetic OCI index with one runtime manifest."""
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
    root = blob({"manifests": [runtime]}, "application/vnd.oci.image.index.v1+json")
    blobs["index.json"] = json.dumps({"manifests": [root]}).encode()
    with tarfile.open(path, "w") as archive:
        for name, content in blobs.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return blobs["blobs/sha256/" + root["digest"][7:]], config["digest"]

class ReleaseEventTests(unittest.TestCase):
    def test_only_published_numeric_tag_on_main_can_publish(self):
        event = {"action": "published", "repository": {"full_name": "flowcool/booksys"},
                 "release": {"tag_name": "v0.1.0", "draft": False, "prerelease": False}}
        revision = "a" * 40
        result = release_event(event, "release", "refs/tags/v0.1.0", revision, revision)
        self.assertEqual(result["version"], "0.1.0")
        for name, ref, main in (("push", "refs/tags/v0.1.0", revision),
                                ("release", "refs/tags/latest", revision),
                                ("release", "refs/tags/v0.1.0", "b" * 40)):
            with self.subTest(ref=ref, name=name, main=main), self.assertRaises(ValueError):
                release_event(event, name, ref, revision, main)

    def test_absence_differs_from_an_uncertain_authenticated_read(self):
        for error in ('reading manifest x in ghcr.io/flowcool/booksys-lab-worker: manifest unknown"\n',
                      'reading manifest x in ghcr.io/flowcool/booksys-lab-worker: name unknown"\n'):
            with self.subTest(error=error), patch("release_images.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", error.encode())) as run:
                self.assertIsNone(registry_manifest("ghcr.io/flowcool/booksys-lab-worker:x", "/synthetic/auth.json"))
                self.assertIn("/synthetic/auth.json", run.call_args.args[0])
        for error in (b"unauthorized", b"timeout", b"unexpected 404"):
            with self.subTest(error=error), patch("release_images.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", error)), self.assertRaises(RuntimeError):
                registry_manifest("ghcr.io/flowcool/booksys-lab-worker:x", "/synthetic/auth.json")


class ReleasePublicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.archive = Path(directory.name) / "image.oci.tar"
        self.proof = Path(directory.name) / "identity.json"
        self.raw, _ = artifact(self.archive)
        self.release = {"version": "0.1.0", "revision": "a" * 40}
        self.proof.write_text(json.dumps(identity(self.archive, self.release["revision"])))
        self.auth = "/synthetic/auth.json"
        self.target = package("worker") + "@" + digest(self.raw)
        self.tagged = package("worker") + ":0.1.0"

    def test_public_or_uncertain_seed_blocks_every_registry_write(self):
        for result in (subprocess.CompletedProcess([], 0, self.raw, b""),
                       subprocess.CompletedProcess([], 1, b"", b"registry timed out")):
            with (self.subTest(result=result), patch("release_images.registry_manifest", return_value=self.raw),
                  patch("release_images.subprocess.run", return_value=result) as inspect,
                  patch("release_images.run") as write, self.assertRaises((ValueError, RuntimeError))):
                publish("worker", self.archive, self.proof, self.release["revision"], self.auth)
            self.assertIn("--no-creds", inspect.call_args.args[0])
            self.assertEqual(inspect.call_args.args[0][-1], "docker://" + package("worker") + ":bootstrap")
            write.assert_not_called()

    def test_pushes_the_tested_digest_and_reads_it_back(self):
        for result in (self.raw, b"wrong digest", RuntimeError("unauthorized")):
            reads = {"side_effect": result} if isinstance(result, RuntimeError) else {"return_value": result}
            with (self.subTest(result=result), patch("release_images.require_private_seed"),
                  patch("release_images.run") as run, patch("release_images.registry_manifest", **reads) as read):
                if result == self.raw:
                    self.assertEqual(publish("worker", self.archive, self.proof, self.release["revision"], self.auth),
                                     digest(self.raw))
                else:
                    with self.assertRaises((ValueError, RuntimeError)):
                        publish("worker", self.archive, self.proof, self.release["revision"], self.auth)
                self.assertEqual(run.call_args.args[-1], "docker://" + self.target)
                self.assertIn("--preserve-digests", run.call_args.args)
                read.assert_called_once_with(self.target, self.auth)

    def test_changed_candidate_stops_before_registry_access(self):
        with self.archive.open("ab") as archive:
            archive.write(b"changed")
        with patch("release_images.require_private_seed") as seed, self.assertRaisesRegex(ValueError, "changed"):
            publish("worker", self.archive, self.proof, self.release["revision"], self.auth)
        seed.assert_not_called()

    def test_release_notes_bind_authenticated_readback_to_all_three_digests(self):
        digests = dict.fromkeys(IMAGES, digest(self.raw))
        body = notes("Original changelog", "0.1.0", digests)
        self.assertTrue(body.startswith("Original changelog"))
        self.assertEqual(notes(body, "0.1.0", digests), body)
        with self.assertRaisesRegex(ValueError, "three verified"):
            notes("", "0.1.0", {"worker": digest(self.raw)})
        config = {"config": {"Labels": {"org.opencontainers.image.version": "0.1.0",
                                       "org.opencontainers.image.revision": "a" * 40}}}
        with patch("release_images.registry_manifest", return_value=self.raw) as read, patch(
            "release_images.run", return_value=json.dumps(config)
        ), patch("release_images.require_anonymous_denial"), patch("builtins.print"):
            readback(body, "0.1.0", "a" * 40, self.auth)
        self.assertEqual(read.call_count, 3)
        self.assertTrue(all(call.args[1] == self.auth for call in read.call_args_list))


class ReleaseTagTests(unittest.TestCase):
    def setUp(self):
        self.release = {"version": "0.1.0", "revision": "a" * 40}
        self.auth = "/synthetic/auth.json"
        self.raw = {image: f"index:{image}".encode() for image in IMAGES}
        self.digests = {image: digest(self.raw[image]) for image in IMAGES}
        self.sources = {image: f"{package(image)}@{self.digests[image]}" for image in IMAGES}
        self.tags = {image: f"{package(image)}:0.1.0" for image in IMAGES}
        self.registry = {self.sources[image]: self.raw[image] for image in IMAGES}
        self.read = self.enterContext(patch("release_images.registry_manifest", side_effect=self.read_manifest))
        self.enterContext(patch("release_images.require_anonymous_denial"))
        self.labels = self.enterContext(patch("release_images.require_labels"))
        self.run = self.enterContext(patch("release_images.run"))

    def read_manifest(self, reference, authfile):
        self.assertEqual(authfile, self.auth)
        return self.registry.get(reference)

    def test_missing_digest_input_or_registry_manifest_blocks_every_tag(self):
        missing = dict(self.digests)
        del missing["byparr"]
        with self.assertRaisesRegex(ValueError, "three verified image digests"):
            tag(self.release, missing, self.auth)
        self.read.assert_not_called()

        del self.registry[self.sources["byparr"]]
        with self.assertRaisesRegex(ValueError, "byparr.*registry index differs"):
            tag(self.release, self.digests, self.auth)
        self.run.assert_not_called()

    def test_conflicting_last_tag_blocks_every_write(self):
        self.registry[self.tags["byparr"]] = b"different index"
        with self.assertRaisesRegex(ValueError, "byparr.*existing version differs"):
            tag(self.release, self.digests, self.auth)
        self.run.assert_not_called()

    def test_last_revision_mismatch_blocks_every_tag(self):
        self.labels.side_effect = [None, None, ValueError("byparr: revision label mismatch")]
        with self.assertRaisesRegex(ValueError, "byparr.*revision label mismatch"):
            tag(self.release, self.digests, self.auth)
        self.run.assert_not_called()

    def test_rerun_accepts_matching_tags_and_only_copies_missing_tags(self):
        for image in ("worker", "library"):
            self.registry[self.tags[image]] = self.raw[image]

        def registry_command(*command):
            self.assertEqual(command[:6], ("skopeo", "copy", "--authfile", self.auth, "--all", "--preserve-digests"))
            source, destination = (reference.removeprefix("docker://") for reference in command[6:])
            self.assertNotIn(destination, self.registry)
            self.registry[destination] = self.registry[source]
            return ""

        self.run.side_effect = registry_command
        for _ in range(2):
            tag(self.release, self.digests, self.auth)
            self.assertEqual({name: self.registry[self.tags[name]] for name in IMAGES}, self.raw)

        writes = [call.args[-2:] for call in self.run.call_args_list if call.args[:2] == ("skopeo", "copy")]
        self.assertEqual(writes, [("docker://" + self.sources["byparr"], "docker://" + self.tags["byparr"])])
