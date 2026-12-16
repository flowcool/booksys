"""Publish and read back private Booksys releases by OCI digest."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from typing import Any

from image_validation import identity

IMAGES = ("worker", "library", "byparr")
REPOSITORY = "flowcool/booksys"
ISSUER = "https://token.actions.githubusercontent.com"
VERSION = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
DIGEST = r"sha256:[0-9a-f]{64}"
NOTES_START = "<!-- booksys-private-images -->"
NOTES_END = "<!-- /booksys-private-images -->"
BOOTSTRAP_TAG = "bootstrap"


def release_event(event: dict[str, Any], name: str, ref: str, revision: str, main: str) -> dict[str, Any]:
    release = event.get("release", {})
    tag = release.get("tag_name", "")
    if (name != "release" or event.get("action") != "published"
            or event.get("repository", {}).get("full_name") != REPOSITORY
            or not re.fullmatch("v" + VERSION, tag)
            or ref != "refs/tags/" + tag or release.get("draft") is not False
            or type(release.get("prerelease")) is not bool
            or not re.fullmatch(r"[0-9a-f]{40}", revision) or revision != main):
        raise ValueError("Release must be published, numeric vX.Y.Z and resolve to an approved main ancestor")
    return {"tag": tag, "version": tag[1:], "revision": revision,
            "identity": f"https://github.com/{REPOSITORY}/.github/workflows/release.yml@refs/tags/{tag}"}


def run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def registry_manifest(reference: str, authfile: str) -> bytes | None:
    """Only an explicit registry MANIFEST_UNKNOWN means absent; auth/transport fail shut."""
    result = subprocess.run(["skopeo", "inspect", "--authfile", authfile, "--raw", "docker://" + reference], capture_output=True)
    if result.returncode == 0:
        return result.stdout
    error = result.stderr.decode(errors="replace")
    if re.search(r"reading manifest [^\n]+: (manifest unknown|name unknown(?:: repository name not known to registry)?)\"?\s*$", error) and not any(word in error.lower() for word in ("unauthorized", "denied", "timeout")):
        return None
    raise RuntimeError("Registry read is uncertain: " + error[:400])


def oci_graph(path: Path) -> dict[str, Any]:
    """Hash all referenced bytes, including layers and in-index attestations."""
    blobs: dict[str, int] = {}
    statements: list[dict[str, Any]] = []
    with tarfile.open(path) as archive:
        def read(name: str) -> bytes:
            member = archive.getmember(name)
            if not member.isfile():
                raise ValueError("OCI member is not a regular file")
            stream = archive.extractfile(member)
            assert stream is not None
            return stream.read()

        def walk(descriptor: dict[str, Any], depth: int = 0, runtime: str = "") -> None:
            if depth > 8 or not re.fullmatch(r"sha256:[0-9a-f]{64}", descriptor["digest"]):
                raise ValueError("Invalid OCI graph")
            expected = descriptor["digest"]
            if expected in blobs:
                return
            member = archive.getmember("blobs/sha256/" + expected[7:])
            if not member.isfile() or member.size != descriptor["size"]:
                raise ValueError("OCI blob size/type mismatch")
            stream = archive.extractfile(member)
            assert stream is not None
            hasher = hashlib.sha256()
            while chunk := stream.read(1024 * 1024):
                hasher.update(chunk)
            if "sha256:" + hasher.hexdigest() != expected:
                raise ValueError("OCI blob hash mismatch")
            blobs[expected] = member.size
            media = descriptor["mediaType"]
            runtime = descriptor.get("annotations", {}).get("vnd.docker.reference.digest", runtime)
            if "index" in media or "manifest" in media:
                document = json.loads(read(member.name))
                for child in document.get("manifests", []) + document.get("layers", []):
                    walk(child, depth + 1, runtime)
                if "config" in document:
                    walk(document["config"], depth + 1)
            elif media == "application/vnd.in-toto+json":
                statements.append({"statement": json.loads(read(member.name)), "runtime_digest": runtime})

        index = json.loads(read("index.json"))
        # BuildKit wraps the release image index in one OCI-layout descriptor.
        if len(index["manifests"]) != 1:
            raise ValueError("Expected one named OCI release root index")
        root = index["manifests"][0]
        walk(root)
    return {"index_digest": root["digest"], "blobs": blobs, "statements": statements}


def check_candidate(archive: Path, expected: dict[str, str], release: dict[str, Any]) -> None:
    if identity(archive, release["revision"]) != expected:
        raise ValueError("Validated artifact changed after testing")
    graph = oci_graph(archive)
    with tarfile.open(archive) as tar:
        stream = tar.extractfile("blobs/sha256/" + expected["config_digest"][7:])
        assert stream is not None
        labels = json.load(stream)["config"]["Labels"]
    if labels.get("org.opencontainers.image.version") != release["version"]:
        raise ValueError("Release version label mismatch")
    types = set()
    for attestation in graph.pop("statements"):
        statement = attestation["statement"]
        subjects = statement.get("subject", [])
        if attestation["runtime_digest"] != expected["manifest_digest"] or (subjects and not any(subject.get("digest", {}).get("sha256") == expected["manifest_digest"][7:] for subject in subjects)):
            raise ValueError("Attestation does not bind the tested runtime manifest")
        if statement.get("predicateType") == "https://slsa.dev/provenance/v1" and not statement.get("predicate", {}).get("buildDefinition", {}).get("internalParameters", {}).get("buildConfig"):
            raise ValueError("Maximum provenance build configuration missing")
        if statement.get("predicateType") == "https://slsa.dev/provenance/v1":
            args = statement["predicate"]["buildDefinition"]["externalParameters"]["request"]["args"]
            for label in ("source", "revision", "version"):
                key = "org.opencontainers.image." + label
                if args.get("label:" + key) != labels[key]:
                    raise ValueError("Provenance source/version request differs from the runtime config")
        types.add(statement.get("predicateType"))
    if not {"https://spdx.dev/Document", "https://slsa.dev/provenance/v1"} <= types:
        raise ValueError("SPDX SBOM and SLSA provenance are required")
    if graph["index_digest"] != expected["index_digest"]:
        raise ValueError("OCI graph differs from the tested artifact")


def package(image: str) -> str:
    return f"ghcr.io/flowcool/booksys-private-{image}"


def require_anonymous_denial(reference: str) -> None:
    probe = subprocess.run(["skopeo", "inspect", "--no-creds", "--raw", "docker://" + reference],
                           capture_output=True, timeout=30)
    if probe.returncode == 0:
        raise ValueError(f"{reference}: image is readable anonymously")
    if not re.search(rb"unable to retrieve auth token: invalid username/password: unauthorized\b", probe.stderr):
        raise RuntimeError(f"{reference}: anonymous visibility check is uncertain")


def require_private_seed(image: str, authfile: str) -> None:
    reference = f"{package(image)}:{BOOTSTRAP_TAG}"
    if registry_manifest(reference, authfile) is None:
        raise ValueError(f"{reference}: missing private bootstrap image")
    require_anonymous_denial(reference)


def verify_registry(authfile: str) -> None:
    for image in IMAGES:
        name = package(image).rsplit("/", 1)[1]
        metadata = json.loads(run("gh", "api", f"users/flowcool/packages/container/{name}"))
        if (metadata.get("name"), metadata.get("visibility")) != (name, "private"):
            raise ValueError(f"{name}: GitHub does not report a private package")
        require_private_seed(image, authfile)
        print(f"{package(image)}: private package and authenticated bootstrap read verified")


def require_digest(reference: str, authfile: str, expected: str) -> None:
    raw = registry_manifest(reference, authfile)
    if raw is None or digest(raw) != expected:
        raise ValueError(f"{reference}: registry index differs from {expected}")


def verify_signature(target: str, release: dict[str, Any]) -> None:
    signatures = json.loads(run("cosign", "verify", "--certificate-identity", release["identity"],
                               "--certificate-oidc-issuer", ISSUER, target))
    if not isinstance(signatures, list) or not signatures:
        raise ValueError(f"{target}: signature verification returned no verified signature")


def publish(image: str, archive: Path, proof: Path, release: dict[str, Any], authfile: str) -> str:
    expected = json.loads(proof.read_text())
    check_candidate(archive, expected, release)
    index_digest = expected["index_digest"]
    target = package(image) + "@" + index_digest
    tagged = package(image) + ":" + release["version"]
    copy = ("skopeo", "copy", "--authfile", authfile, "--all", "--preserve-digests")

    require_private_seed(image, authfile)
    run(*copy, "--retry-times", "2", "oci-archive:" + str(archive.resolve()), "docker://" + target)
    require_digest(target, authfile, index_digest)
    current = registry_manifest(tagged, authfile)
    if current is not None and digest(current) != index_digest:
        raise ValueError(f"{tagged}: existing version differs from the tested artifact")

    run("cosign", "sign", "--yes", target)
    verify_signature(target, release)
    return index_digest


def require_image_digests(digests: dict[str, str]) -> None:
    if set(digests) != set(IMAGES) or not all(re.fullmatch(DIGEST, value) for value in digests.values()):
        raise ValueError("Expected three verified image digests")


def tag(release: dict[str, Any], digests: dict[str, str], authfile: str) -> None:
    require_image_digests(digests)
    version = release["version"]
    if not re.fullmatch(VERSION, version):
        raise ValueError("Expected a numeric X.Y.Z version")

    pending = []
    for image in IMAGES:
        expected = digests[image]
        target = f"{package(image)}@{expected}"
        tagged = f"{package(image)}:{version}"
        require_digest(target, authfile, expected)
        require_anonymous_denial(target)
        verify_signature(target, release)
        current = registry_manifest(tagged, authfile)
        if current is None:
            pending.append((target, tagged))
        elif digest(current) != expected:
            raise ValueError(f"{tagged}: existing version differs from the verified digest")

    for target, tagged in pending:
        run("skopeo", "copy", "--authfile", authfile, "--all", "--preserve-digests",
            "docker://" + target, "docker://" + tagged)
    for image in IMAGES:
        require_digest(f"{package(image)}:{version}", authfile, digests[image])


def notes(body: str, version: str, digests: dict[str, str]) -> str:
    require_image_digests(digests)
    references = "\n".join(f"{package(image)}:{version}@{digests[image]}" for image in IMAGES)
    block = f"{NOTES_START}\n\n## Private GHCR images\n\n```text\n{references}\n```\n\n{NOTES_END}"
    if NOTES_START not in body and NOTES_END not in body:
        return body.rstrip() + "\n\n" + block + "\n"
    if body.count(NOTES_START) == body.count(NOTES_END) == 1 and block in body:
        return body
    raise ValueError("Existing private image notes differ from verified digests")


def readback(body: str, version: str, revision: str, authfile: str) -> None:
    _, start, rest = body.partition(NOTES_START)
    block, end, _ = rest.partition(NOTES_END)
    if not start or not end:
        raise ValueError("Release notes are missing the private image digests")
    for image in IMAGES:
        prefix = package(image) + ":" + version
        matches = re.findall(r"^" + re.escape(prefix) + "@(" + DIGEST + r")$", block, re.MULTILINE)
        if len(matches) != 1:
            raise ValueError(f"{prefix}: expected one digest in release notes")
        index_digest = matches[0]
        require_digest(prefix, authfile, index_digest)
        require_anonymous_denial(prefix)
        target = package(image) + "@" + index_digest
        require_digest(target, authfile, index_digest)
        config = json.loads(run("skopeo", "inspect", "--authfile", authfile, "--config",
                                "--override-os", "linux", "--override-arch", "amd64", "docker://" + target))
        labels = config.get("config", {}).get("Labels", {})
        if (labels.get("org.opencontainers.image.version"), labels.get("org.opencontainers.image.revision")) != (version, revision):
            raise ValueError(f"{target}: version or revision label mismatch")
        print(target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    event = sub.add_parser("event")
    event.add_argument("event", type=Path)
    for argument in ("event-name", "ref", "revision", "main"):
        event.add_argument("--" + argument, required=True)
    push = sub.add_parser("publish")
    push.add_argument("image", choices=IMAGES)
    for argument in ("archive", "proof", "release"):
        push.add_argument(argument, type=Path)
    tags = sub.add_parser("tag")
    tags.add_argument("release", type=Path)
    tags.add_argument("digests", nargs=len(IMAGES), metavar="DIGEST")
    manifest = sub.add_parser("notes")
    manifest.add_argument("version")
    manifest.add_argument("digests", nargs=len(IMAGES))
    verify = sub.add_parser("readback")
    verify.add_argument("version")
    verify.add_argument("revision")
    sub.add_parser("preflight")
    args = parser.parse_args()
    if args.command == "event":
        print(json.dumps(release_event(json.loads(args.event.read_text()), args.event_name, args.ref, args.revision, args.main)))
        return
    if args.command in ("notes", "readback") and not re.fullmatch(VERSION, args.version):
        raise ValueError("Expected a numeric X.Y.Z version")
    if args.command == "notes":
        sys.stdout.write(notes(sys.stdin.read(), args.version, dict(zip(IMAGES, args.digests))))
        return
    authfile = os.environ.get("REGISTRY_AUTH_FILE", "")
    if not Path(authfile).is_file():
        raise ValueError("Set REGISTRY_AUTH_FILE to an auth file with a GHCR login")
    run("skopeo", "login", "--get-login", "--authfile", authfile, "ghcr.io")
    if args.command == "preflight":
        verify_registry(authfile)
    elif args.command == "publish":
        release = json.loads(args.release.read_text())
        print(publish(args.image, args.archive, args.proof, release, authfile))
    elif args.command == "tag":
        release = json.loads(args.release.read_text())
        tag(release, dict(zip(IMAGES, args.digests)), authfile)
    else:
        readback(sys.stdin.read(), args.version, args.revision, authfile)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError) and error.stderr:
            print(error.stderr.rstrip(), file=sys.stderr)
        raise SystemExit(1) from error
