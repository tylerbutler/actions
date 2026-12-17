"""Verify published Hex checksums and retained SBOM bytes without extraction."""

import hashlib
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
from hex_release import MAX_PACKAGE, MAX_SBOM, MIB, read_limited, verify_archive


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
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?", version)
            or os.environ["SBOM_PATH"] != f"priv/{name}.cdx.json"):
        raise ValueError("Invalid selected Hex package, version or SBOM path")

    original = read_limited(Path(os.environ["SBOM_SNAPSHOT"]), MAX_SBOM)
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
        verify_archive(data, name, original)
        write_output("hex_sha256", digest)
        write_output("sbom_sha256", hashlib.sha256(original).hexdigest())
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
