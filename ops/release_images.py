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
from typing import Any

IMAGES = ("worker", "library", "byparr")
REPOSITORY = "flowcool/booksys"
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
    return {"tag": tag, "version": tag[1:], "revision": revision}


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


def publish(image: str, archive: Path, proof: Path, revision: str, authfile: str) -> str:
    expected = json.loads(proof.read_text())
    with archive.open("rb") as stream:
        archive_digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    index_digest = expected["index_digest"]
    if (expected["revision"] != revision or expected["archive_sha256"] != archive_digest
            or not re.fullmatch(DIGEST, index_digest)):
        raise ValueError("Validated artifact or source changed after testing")
    target = package(image) + "@" + index_digest
    require_private_seed(image, authfile)
    run("skopeo", "copy", "--authfile", authfile, "--all", "--preserve-digests",
        "--retry-times", "2", "oci-archive:" + str(archive.resolve()), "docker://" + target)
    require_digest(target, authfile, index_digest)
    return index_digest


def require_image_digests(digests: dict[str, str]) -> None:
    if set(digests) != set(IMAGES) or not all(re.fullmatch(DIGEST, value) for value in digests.values()):
        raise ValueError("Expected three verified image digests")


def require_labels(reference: str, authfile: str, version: str, revision: str) -> None:
    config = json.loads(run("skopeo", "inspect", "--authfile", authfile, "--config",
                            "--override-os", "linux", "--override-arch", "amd64", "docker://" + reference))
    labels = config.get("config", {}).get("Labels", {})
    if (labels.get("org.opencontainers.image.version"), labels.get("org.opencontainers.image.revision")) != (version, revision):
        raise ValueError(f"{reference}: version or revision label mismatch")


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
        require_labels(target, authfile, version, release["revision"])
        current = registry_manifest(tagged, authfile)
        if current is None:
            pending.append((target, tagged))
        elif digest(current) != expected:
            raise ValueError(f"{tagged}: existing version differs from the verified digest")

    for target, tagged in pending:
        run("skopeo", "copy", "--authfile", authfile, "--all", "--preserve-digests",
            "docker://" + target, "docker://" + tagged)
    for image in IMAGES:
        reference = f"{package(image)}:{version}"
        require_digest(reference, authfile, digests[image])
        require_labels(reference, authfile, version, release["revision"])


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
        require_labels(prefix, authfile, version, revision)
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
    for argument in ("archive", "proof"):
        push.add_argument(argument, type=Path)
    push.add_argument("revision")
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
        print(publish(args.image, args.archive, args.proof, args.revision, authfile))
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
