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

class ReleaseEventTests(unittest.TestCase):
    def test_only_published_numeric_tag_on_main_can_publish(self):
        event = {"action": "published", "repository": {"full_name": "flowcool/booksys"},
                 "release": {"tag_name": "v0.1.0", "draft": False, "prerelease": False}}
        revision = "a" * 40
        result = release_event(event, "release", "refs/tags/v0.1.0", revision, revision)
        self.assertEqual(result["version"], "0.1.0")
        self.assertTrue(result["identity"].endswith("release.yml@refs/tags/v0.1.0"))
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
        self.release = {"version": "0.1.0", "revision": "a" * 40, "identity": "synthetic-identity"}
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
                publish("worker", self.archive, self.proof, self.release, self.auth)
            self.assertIn("--no-creds", inspect.call_args.args[0])
            self.assertEqual(inspect.call_args.args[0][-1], "docker://" + package("worker") + ":bootstrap")
            write.assert_not_called()

    def test_pushes_digest_before_signing_without_writing_a_version_tag(self):
        with patch("release_images.require_private_seed"), patch("release_images.run", return_value="[{}]") as run, patch(
            "release_images.registry_manifest", side_effect=[self.raw, None, self.raw]
        ) as read:
            self.assertEqual(publish("worker", self.archive, self.proof, self.release, self.auth), digest(self.raw))
        push, sign, verify = [call.args for call in run.call_args_list]
        self.assertEqual(push[-1], "docker://" + self.target)
        self.assertIn("--preserve-digests", push)
        retry_flag = push.index("--retry-times")
        self.assertEqual(push[retry_flag + 1], "2")
        self.assertEqual(sign, ("cosign", "sign", "--yes", self.target))
        self.assertEqual(verify[-1], self.target)
        self.assertEqual([call.args for call in read.call_args_list],
                         [(self.target, self.auth), (self.tagged, self.auth)])

    def test_mismatch_and_uncertain_reads_block_version_writes(self):
        for reads in ([b"wrong digest"], [self.raw, b"existing version"], [RuntimeError("unauthorized")]):
            with self.subTest(reads=reads), patch("release_images.require_private_seed"), patch("release_images.run") as run, patch(
                "release_images.registry_manifest", side_effect=reads
            ), self.assertRaises((ValueError, RuntimeError)):
                publish("worker", self.archive, self.proof, self.release, self.auth)
            self.assertEqual([call.args[-1] for call in run.call_args_list], ["docker://" + self.target])

    def test_missing_attestations_stop_before_registry_access(self):
        artifact(self.archive, include_attestations=False)
        self.proof.write_text(json.dumps(identity(self.archive, self.release["revision"])))
        with patch("release_images.run") as run, self.assertRaisesRegex(ValueError, "SBOM"):
            publish("worker", self.archive, self.proof, self.release, self.auth)
        run.assert_not_called()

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
        self.assertEqual(read.call_count, 6)
        self.assertTrue(all(call.args[1] == self.auth for call in read.call_args_list))


class ReleaseTagTests(unittest.TestCase):
    def setUp(self):
        self.release = {"version": "0.1.0", "identity": "synthetic-identity"}
        self.auth = "/synthetic/auth.json"
        self.raw = {image: f"index:{image}".encode() for image in IMAGES}
        self.digests = {image: digest(self.raw[image]) for image in IMAGES}
        self.sources = {image: f"{package(image)}@{self.digests[image]}" for image in IMAGES}
        self.tags = {image: f"{package(image)}:0.1.0" for image in IMAGES}
        self.registry = {self.sources[image]: self.raw[image] for image in IMAGES}
        self.read = self.enterContext(patch("release_images.registry_manifest", side_effect=self.read_manifest))
        self.enterContext(patch("release_images.require_anonymous_denial"))
        self.run = self.enterContext(patch("release_images.run", return_value="[{}]"))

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
        self.assertTrue(all(call.args[:2] == ("cosign", "verify") for call in self.run.call_args_list))

    def test_conflicting_last_tag_blocks_every_write(self):
        self.registry[self.tags["byparr"]] = b"different index"
        with self.assertRaisesRegex(ValueError, "byparr.*existing version differs"):
            tag(self.release, self.digests, self.auth)
        self.assertTrue(all(call.args[:2] == ("cosign", "verify") for call in self.run.call_args_list))

    def test_missing_last_signature_blocks_every_write(self):
        self.run.side_effect = ["[{}]", "[{}]", "[]"]
        with self.assertRaisesRegex(ValueError, "byparr.*no verified signature"):
            tag(self.release, self.digests, self.auth)
        self.assertTrue(all(call.args[:2] == ("cosign", "verify") for call in self.run.call_args_list))

    def test_rerun_accepts_matching_tags_and_only_copies_missing_tags(self):
        for image in ("worker", "library"):
            self.registry[self.tags[image]] = self.raw[image]

        def registry_command(*command):
            if command[:2] == ("cosign", "verify"):
                return "[{}]"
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
