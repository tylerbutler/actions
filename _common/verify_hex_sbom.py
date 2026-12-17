"""Verify published Hex checksums and retained SBOM bytes without extraction."""

import hashlib
import gzip
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from gha import fail, write_output

MIB = 1024 * 1024
MAX_SBOM = MAX_PACKAGE = 16 * MIB
MAX_UNPACKED = 128 * MIB


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_limited(path, limit):
    with Path(path).open("rb") as source:
        data = source.read(limit + 1)
    require(len(data) <= limit, f"Read limit exceeded: {Path(path).name}")
    return data


class StrictTarInfo(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except (tarfile.InvalidHeaderError, tarfile.TruncatedHeaderError) as error:
            raise tarfile.ReadError("Invalid or truncated Hex archive header") from error


class Limited:
    def __init__(self, source):
        self.source, self.count = source, 0

    def read(self, size):
        data = self.source.read(min(size, MAX_UNPACKED - self.count + 1))
        self.count += len(data)
        require(self.count <= MAX_UNPACKED, "Hex decompression limit exceeded")
        return data


def members(source):
    seen = set()
    with tarfile.open(fileobj=source, mode="r|", bufsize=512, tarinfo=StrictTarInfo) as archive:
        for member in archive:
            require(not any(p in ("", ".", "..") for p in member.name.split("/"))
                    and "\\" not in member.name and member.name not in seen,
                    "Duplicate or noncanonical Hex archive path")
            seen.add(member.name)
            require(member.isfile() and not member.issparse() and member.size >= 0,
                    "Non-regular Hex archive member")
            yield archive, member
    while chunk := source.read(64 * 1024):
        require(not chunk.strip(b"\0"), "Unexpected data after Hex tar end marker")


def verify_archive(data, name, sbom):
    require(len(data) <= MAX_PACKAGE and len(sbom) <= MAX_SBOM, "Hex/SBOM read limit exceeded")
    found_contents = found_sbom = False
    for archive, member in members(io.BytesIO(data)):
        if member.name != "contents.tar.gz":
            continue
        found_contents = True
        with gzip.GzipFile(fileobj=archive.extractfile(member)) as compressed:
            for contents, entry in members(Limited(compressed)):
                if entry.name != f"priv/{name}.cdx.json":
                    continue
                found_sbom = True
                require(entry.size <= MAX_SBOM, "Embedded SBOM exceeds read limit")
                require(contents.extractfile(entry).read(MAX_SBOM + 1) == sbom,
                        "Published Hex SBOM differs from retained bytes")
    require(found_contents and found_sbom, "Missing Hex contents or SBOM")


def report_digest(path, name, version):
    report = json.loads(read_limited(path, MIB))
    require(isinstance(report, dict) and report.get("schema") == "trellis.publish/1"
            and isinstance(report.get("packages"), list)
            and all(isinstance(p, dict) for p in report["packages"]), "Invalid Trellis publish report")
    selected = [p for p in report["packages"] if p.get("package") == name]
    require(len(selected) == 1 and selected[0].get("version") == version
            and selected[0].get("outcome") == "matched"
            and isinstance(selected[0].get("sha256"), str)
            and re.fullmatch(r"[a-f0-9]{64}", selected[0]["sha256"]),
            "Trellis did not report an exact public package match")
    return selected[0]["sha256"]


def download(url, target, limit):
    result = subprocess.run([
        "curl", "--disable", "--fail", "--silent", "--show-error", "--proto", "=https",
        "--connect-timeout", "10", "--max-time", "30",
        "--max-filesize", str(limit), url, "-o", str(target),
    ], check=False)
    if result.returncode == 63 or (target.exists() and target.stat().st_size > limit):
        raise ValueError("Hex response exceeds read limit")
    return result.returncode == 0


def main():
    name, version = os.environ["SBOM_PACKAGE"], os.environ["SBOM_VERSION"]
    if (not re.fullmatch(r"[a-z][a-z0-9_]*", name)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
            or os.environ["SBOM_PATH"] != f"priv/{name}.cdx.json"):
        raise ValueError("Invalid selected Hex package, version or SBOM path")

    original = read_limited(Path(os.environ["SBOM_SNAPSHOT"]), MAX_SBOM)
    sbom_digest = hashlib.sha256(original).hexdigest()
    if "EXPECTED_SBOM_SHA256" in os.environ:
        require(sbom_digest == os.environ["EXPECTED_SBOM_SHA256"], "Transferred SBOM digest mismatch")
    native_digest = (report_digest(os.environ["TRELLIS_REPORT"], name, version)
                     if "TRELLIS_REPORT" in os.environ else None)
    package_url = f"https://hex.pm/api/packages/{name}"
    release_url = f"{package_url}/releases/{version}"
    directory = Path(tempfile.mkdtemp(prefix="hex-verified.", dir=os.environ["RUNNER_TEMP"]))
    verified = False
    try:
        metadata_path = directory / "release.json"
        for attempt in range(3):
            if attempt:
                time.sleep(2)
            if not download(release_url, metadata_path, MIB):
                continue
            metadata = json.loads(read_limited(metadata_path, MIB))
            if (not isinstance(metadata, dict) or metadata.get("version") != version
                    or metadata.get("package_url") != package_url or metadata.get("url") != release_url
                    or not isinstance(metadata.get("checksum"), str)
                    or not re.fullmatch(r"[0-9a-fA-F]{64}", metadata["checksum"])
                    or type(metadata.get("has_docs")) is not bool):
                raise ValueError("Invalid Hex release metadata or identity")
            if metadata["has_docs"]:
                break
        else:
            raise ValueError("Hex release metadata/docs unavailable after three reads")

        package = directory / "package.tar"
        for attempt in range(3):
            if attempt:
                time.sleep(2)
            if download(f"https://repo.hex.pm/tarballs/{name}-{version}.tar", package, MAX_PACKAGE):
                break
        else:
            raise ValueError("Hex tarball unavailable after three reads")
        data = read_limited(package, MAX_PACKAGE)
        digest = hashlib.sha256(data).hexdigest()
        if digest != metadata["checksum"].lower():
            raise ValueError("Hex outer checksum mismatch")
        if native_digest is not None:
            require(digest == native_digest, "Hex digest differs from Trellis matched report")
        if "EXPECTED_HEX_SHA256" in os.environ:
            require(digest == os.environ["EXPECTED_HEX_SHA256"], "Transferred Hex digest mismatch")
        verify_archive(data, name, original)
        write_output("hex_sha256", digest)
        write_output("sbom_sha256", sbom_digest)
        write_output("hex_path", str(package))
        verified = True
    finally:
        if not verified:
            shutil.rmtree(directory)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, tarfile.TarError, EOFError) as error:
        fail(str(error))
