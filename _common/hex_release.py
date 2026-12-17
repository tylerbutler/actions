"""Trusted implementation for the opt-in attested Hex release workflow."""

import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
import zipfile

from gha import fail, write_output
from trellis import authenticated_env

MIB = 1024 * 1024
MAX_SBOM = MAX_PACKAGE = 16 * MIB
MAX_UNPACKED = 128 * MIB
MAX_ARTIFACT = 64 * MIB
WORKFLOW = "tylerbutler/actions/.github/workflows/trellis-release-attested.yml"
KINDS = ("original", "intent", "matched", "attested", "complete")
SCHEMA = "actions.hex_release/1"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def command(args, **kwargs):
    kwargs.setdefault("timeout", 300)
    return subprocess.check_output(args, **kwargs)


def api(endpoint):
    return json.loads(command(["gh", "api", endpoint]))


def pages(endpoint, key):
    result, page = [], 1
    while True:
        data = api(f"{endpoint}?per_page=100&page={page}")[key]
        result.extend(data)
        if len(data) < 100:
            return result
        page += 1
        require(page <= 100, "Excessive API pagination")


def read_limited(path, limit):
    with Path(path).open("rb") as source:
        data = source.read(limit + 1)
    require(len(data) <= limit, f"Read limit exceeded: {Path(path).name}")
    return data


def fetch(url, limit, *, github=False):
    # curl enforces the cap during transfer (including chunked responses).
    target = Path(os.environ["RUNNER_TEMP"]) / "hex-response"
    for attempt in range(3):
        if attempt:
            time.sleep(2)
        target.unlink(missing_ok=True)
        args = [
            "curl", "--disable", "--fail", "--silent", "--show-error",
            "--proto", "=https", "--connect-timeout", "10", "--max-time", "30",
            "--max-filesize", str(limit), url, "-o", str(target),
        ]
        config = None
        if github:
            token = os.environ["GH_TOKEN"]
            require(token and not any(c.isspace() or c in '"\\' for c in token), "Invalid GitHub read token")
            args += ["--location", "--proto-redir", "=https", "--config", "-"]
            config = f'header = "Authorization: Bearer {token}"\n'.encode()
        result = subprocess.run(args, input=config, check=False)
        require(result.returncode != 63, "Remote response exceeds limit")
        if result.returncode == 0:
            return read_limited(target, limit)
    raise ValueError("Remote object unavailable after three reads")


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


def verified_hex(identity, sbom, native_digest):
    package_url = f"https://hex.pm/api/packages/{identity['package']}"
    release_url = f"{package_url}/releases/{identity['version']}"
    for attempt in range(3):
        if attempt:
            time.sleep(2)
        metadata = json.loads(fetch(release_url, MIB))
        require(isinstance(metadata, dict) and metadata.get("version") == identity["version"]
                and metadata.get("package_url") == package_url and metadata.get("url") == release_url
                and isinstance(metadata.get("checksum"), str)
                and re.fullmatch(r"[a-fA-F0-9]{64}", metadata["checksum"])
                and type(metadata.get("has_docs")) is bool, "Invalid Hex release metadata")
        if metadata["has_docs"]:
            break
    else:
        raise ValueError("Hex docs unavailable after three reads")
    data = fetch(f"https://repo.hex.pm/tarballs/{identity['package']}-{identity['version']}.tar", MAX_PACKAGE)
    require(sha256(data) == metadata["checksum"].lower() == native_digest,
            "Hex digest differs from registry metadata or native matched report")
    verify_archive(data, identity["package"], sbom)
    return data


def matched_digest(report, identity, exit_code=0):
    require(exit_code == 0 and isinstance(report, dict) and report.get("schema") == "trellis.publish/1"
            and isinstance(report.get("packages"), list) and len(report["packages"]) == 1,
            "Require a successful single-package trellis.publish/1 report")
    package = report["packages"][0]
    require(isinstance(package, dict) and package.get("package") == identity["package"]
            and package.get("version") == identity["version"] and package.get("outcome") == "matched"
            and isinstance(package.get("sha256"), str) and re.fullmatch(r"[a-f0-9]{64}", package["sha256"]),
            "Native report is not an exact public content match; reconcile manually")
    return package["sha256"]


def validate_sbom(sbom, project, manifest):
    require(len(sbom) <= MAX_SBOM, "SBOM exceeds attestation limit")
    doc = json.loads(sbom)
    require(doc.get("bomFormat") == "CycloneDX" and doc.get("specVersion") == "1.6"
            and doc.get("metadata", {}).get("component", {}).get("name") == project["name"]
            and doc["metadata"]["component"].get("version") == project["version"], "Invalid SBOM identity")
    locked = {p["name"]: p for p in manifest["packages"]}
    components = doc.get("components", [])
    require(len(locked) == len(manifest["packages"]) == len(components)
            and {p["name"] for p in components} == set(locked), "Invalid complete locked inventory")
    required, pending = set(), list(project.get("dependencies", {}))
    while pending:
        dependency = pending.pop()
        if dependency not in required:
            required.add(dependency)
            pending.extend(locked[dependency].get("requirements", []))
    for component in components:
        require(component.get("version") == locked[component["name"]]["version"]
                and component.get("scope") == ("required" if component["name"] in required else "optional"),
                "SBOM locked version or scope mismatch")


def read_zip(data, metadata, identity, kind):
    require(metadata.get("expired") is False
            and metadata.get("workflow_run", {}).get("id") == identity["run_id"]
            and metadata["workflow_run"].get("head_sha") == identity["source_sha"]
            and metadata["workflow_run"].get("repository_id") == identity["repository_id"]
            and metadata.get("digest") == f"sha256:{sha256(data)}"
            and len(data) <= MAX_ARTIFACT, "Untrusted artifact metadata or ZIP digest")
    expected = {"record.json"}
    expected |= {"sbom.json"} if kind == "original" else set()
    expected |= {"report.json"} if kind == "matched" else set()
    expected |= {"verification.json"} if kind == "attested" else set()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        infos = archive.infolist()
        require(len(infos) == len(expected) and {i.filename for i in infos} == expected
                and sum(i.file_size for i in infos) <= MAX_ARTIFACT
                and all(not i.is_dir() and not i.flag_bits & 1
                        and stat.S_IFMT(i.external_attr >> 16) in (0, stat.S_IFREG) for i in infos),
                "Unsafe or unexpected artifact ZIP inventory")
        files = {i.filename: archive.read(i) for i in infos}
    require(len(files["record.json"]) <= MIB, "Oversized artifact record")
    record = json.loads(files["record.json"])
    require(record.get("schema") == SCHEMA and record.get("kind") == kind
            and record.get("identity") == identity
            and type(record.get("attempt")) is int and 0 < record["attempt"] <= int(os.environ["GITHUB_RUN_ATTEMPT"]),
            "Artifact release, workflow or attempt identity mismatch")
    if kind == "original":
        require(len(files["sbom.json"]) <= MAX_SBOM and sha256(files["sbom.json"]) == record.get("sbom_sha256"),
                "Original SBOM digest mismatch")
    if kind == "matched":
        require(len(files["report.json"]) <= MIB, "Native report exceeds read limit")
    return record, files


class Evidence:
    def __init__(self, identity):
        self.identity = identity
        self.endpoint = f"repos/{identity['repository']}/actions"
        self.artifacts = pages(f"{self.endpoint}/runs/{identity['run_id']}/artifacts", "artifacts")
        self.loaded = {}

    def name(self, kind):
        return f"hex-{self.identity['run_id']}-{kind}"

    def get(self, kind, required=False):
        if kind in self.loaded:
            return self.loaded[kind]
        matches = [a for a in self.artifacts if a["name"] == self.name(kind)]
        require(len(matches) <= 1, "Duplicate release evidence artifacts")
        if not matches:
            require(not required, f"Missing {kind} release evidence; reconcile manually")
            return None
        metadata = api(f"{self.endpoint}/artifacts/{matches[0]['id']}")
        require(metadata.get("id") == matches[0]["id"] and metadata.get("name") == self.name(kind),
                "Artifact API identity changed")
        require(metadata.get("size_in_bytes", MAX_ARTIFACT + 1) <= MAX_ARTIFACT,
                "Artifact exceeds compressed limit")
        # Authenticate only to GitHub; curl strips Authorization on the signed
        # cross-origin redirect and enforces the cap during the transfer.
        data = fetch(f"https://api.github.com/{self.endpoint}/artifacts/{metadata['id']}/zip",
                     MAX_ARTIFACT, github=True)
        record, files = read_zip(data, metadata, self.identity, kind)
        reference = {"id": metadata["id"], "digest": metadata["digest"]}
        self.loaded[kind] = (reference, record, files)
        return self.loaded[kind]

    def chain(self):
        previous = original = None
        for kind in KINDS:
            artifact = self.get(kind)
            if artifact is None:
                require(not any(self.get(later) for later in KINDS[KINDS.index(kind) + 1:]),
                        "Missing predecessor in release receipt chain")
                break
            reference, record, _ = artifact
            if kind == "original":
                original = reference
            else:
                require(record.get("original") == original and record.get("previous") == previous,
                        "Broken immutable release receipt chain")
            previous = reference
        return self.loaded


def prior_step_started(evidence, step_name):
    job_name = {"Publish once with Trellis report": "Publish matched Hex content",
                "Attest the verified Hex subject": "Attest verified Hex content"}[step_name]
    for attempt in range(1, int(os.environ["GITHUB_RUN_ATTEMPT"])):
        jobs = pages(f"{evidence.endpoint}/runs/{evidence.identity['run_id']}/attempts/{attempt}/jobs", "jobs")
        matches = [job for job in jobs if job["name"] == job_name or job["name"].endswith(f" / {job_name}")]
        require(len(matches) == 1 and matches[0].get("status") == "completed"
                and isinstance(matches[0].get("steps"), list),
                "Missing or ambiguous completed job history; reconcile manually")
        if any(step["name"] == step_name and step.get("conclusion") != "skipped"
               for step in matches[0]["steps"]):
            return True
    return False


def identity_from_env():
    repository = os.environ["GITHUB_REPOSITORY"]
    source_sha = os.environ["RELEASE_SHA"]
    revision = os.environ["ACTIONS_REVISION"]
    require(os.environ["GITHUB_SERVER_URL"] == "https://github.com"
            and re.fullmatch(r"[a-f0-9]{40}", source_sha)
            and re.fullmatch(r"[a-f0-9]{40}", revision)
            and re.fullmatch(r"[a-z][a-z0-9_]*", os.environ["SBOM_PACKAGE"]),
            "Unsupported host, revision or package")
    run = api(f"repos/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    require(run["head_sha"] == source_sha == os.environ["GITHUB_SHA"]
            and run["event"] == "pull_request"
            and run["repository"]["full_name"] == repository
            and any(w["path"] == f"{WORKFLOW}@{revision}" and w["sha"] == revision
                    for w in run.get("referenced_workflows", [])),
            "Run source or pinned reusable workflow identity mismatch")
    return {
        "repository": repository, "repository_id": run["repository"]["id"],
        "owner_id": run["repository"]["owner"]["id"], "source_sha": source_sha,
        "run_id": int(os.environ["GITHUB_RUN_ID"]), "workflow_sha": revision,
        "caller_ref": os.environ["GITHUB_WORKFLOW_REF"], "caller_sha": os.environ["GITHUB_WORKFLOW_SHA"],
        "package": os.environ["SBOM_PACKAGE"], "version": os.environ["SBOM_VERSION"],
        "tag": os.environ["SBOM_TAG"], "base": os.environ["RELEASE_BASE"],
    }


def save_record(directory, identity, kind, evidence, **fields):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    index = KINDS.index(kind)
    if index:
        fields.update(original=evidence.get("original", True)[0],
                      previous=evidence.get(KINDS[index - 1], True)[0])
    record = {"schema": SCHEMA, "kind": kind, "identity": identity,
              "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]), **fields}
    (directory / "record.json").write_text(json.dumps(record))


def verify_result(results, identity, digest, sbom):
    require(isinstance(results, list) and results, "No verified attestations")
    accepted = []
    for result in results:
        verified = result["verificationResult"]
        statement = verified["statement"]
        certificate = verified["signature"]["certificate"]
        # Certificate claims are signed OIDC identity, not user-controlled predicate fields.
        expected = {
            "buildSignerURI": f"https://github.com/{WORKFLOW}@{identity['workflow_sha']}",
            "buildSignerDigest": identity["workflow_sha"],
            "sourceRepositoryURI": f"https://github.com/{identity['repository']}",
            "sourceRepositoryDigest": identity["source_sha"],
            "sourceRepositoryRef": f"refs/heads/{identity['base']}",
            "sourceRepositoryIdentifier": str(identity["repository_id"]),
            "sourceRepositoryOwnerIdentifier": str(identity["owner_id"]),
            "buildConfigURI": f"https://github.com/{identity['caller_ref']}",
            "buildConfigDigest": identity["caller_sha"],
            "buildTrigger": "pull_request", "runnerEnvironment": "github-hosted",
        }
        invocation = certificate.get("runInvocationURI", "")
        prefix = f"https://github.com/{identity['repository']}/actions/runs/{identity['run_id']}/attempts/"
        if (all(certificate.get(key) == value for key, value in expected.items())
                and invocation.startswith(prefix)
                and invocation[len(prefix):].isdigit()
                and 0 < int(invocation[len(prefix):]) <= int(os.environ["GITHUB_RUN_ATTEMPT"])
                and statement.get("_type") == "https://in-toto.io/Statement/v1"
                and statement.get("predicateType") == "https://cyclonedx.org/bom"
                and len(statement.get("subject", [])) == 1
                and statement["subject"][0].get("name") == f"{identity['package']}-{identity['version']}.tar"
                and statement["subject"][0].get("digest") == {"sha256": digest}
                and statement.get("predicate") == json.loads(sbom)):
            accepted.append(result)
    require(accepted, "No attestation matches the original run, signer, caller, subject and predicate")
    return accepted


def verify_attestation(identity, package, sbom, digest, bundle=None):
    args = ["gh", "attestation", "verify", str(package), "--repo", identity["repository"],
            "--signer-workflow", WORKFLOW, "--signer-digest", identity["workflow_sha"],
            "--source-digest", identity["source_sha"], "--predicate-type", "https://cyclonedx.org/bom",
            "--source-ref", f"refs/heads/{identity['base']}",
            "--deny-self-hosted-runners", "--format", "json"]
    if bundle:
        args += ["--bundle", str(bundle)]
    results = json.loads(command(args))
    return verify_result(results, identity, digest, sbom)


def visible_attestations(identity, digest):
    try:
        response = api(f"repos/{identity['repository']}/attestations/sha256:{digest}")
        require(isinstance(response, dict) and isinstance(response.get("attestations"), list),
                "Invalid attestation listing")
        return response["attestations"]
    except subprocess.CalledProcessError as error:
        response = json.loads(error.output)
        if response.get("status") != "404" or response.get("message") != "Not Found":
            raise
        # GitHub returns 404 for an unseen digest. This alone cannot authorize
        # signing: probe also requires no receipt and no earlier signing step.
        return []


def main():
    action = sys.argv[1]
    root = Path(os.environ.get("EVIDENCE_DIRECTORY", str(Path(os.environ["RUNNER_TEMP"]) / "hex-evidence")))
    root.mkdir(parents=True, exist_ok=True)
    if action == "plan":
        project = tomllib.loads(Path("gleam.toml").read_text())
        configuration = project.get("tools", {}).get("trellis", {})
        require(not Path("trellis.toml").exists(), "Attested root Gleam releases use gleam.toml configuration")
        require(not configuration.get("publish", {}).get("bundle"), "Source bundles require separate qualification")
        packages = json.loads(command(["trellis", "list", "--releasable", "--json"]))
        require(packages.get("schema") == "trellis.list/1" and len(packages.get("packages", [])) == 1,
                "Attested pilot requires exactly one releasable root Hex package")
        package = packages["packages"][0]
        require(package.get("path") == "." and package.get("lifecycle") == "hex"
                and package.get("name") == os.environ["SBOM_PACKAGE"] == project["name"]
                and package.get("version") == project["version"] and package.get("releasable") is True
                and re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", project["version"]),
                "Unsupported package selection")
        facts = command(["trellis", "ci", "outputs"]).decode().splitlines()
        tags = [json.loads(line[5:]) for line in facts if line.startswith("tags=")]
        require(len(tags) == 1 and isinstance(tags[0], list) and len(tags[0]) == 1
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", tags[0][0]), "Require one safe exact tag")
        tag = tags[0][0]
        resolved = json.loads(command(["trellis", "ci", "tag-package", tag, "--json"]))
        require(resolved.get("schema") == "trellis.ci_tag_package/1" and resolved.get("tag_kind") == "exact"
                and resolved.get("name") == project["name"] and resolved.get("path") == "."
                and resolved.get("tag_version") == resolved.get("version") == project["version"],
                "Tag does not resolve to the root package")
        require(command(["git", "rev-parse", "HEAD"]).decode().strip() == os.environ["RELEASE_SHA"],
                "Checkout changed")
        write_output("version", project["version"])
        write_output("tag", tag)
        with open(os.environ["GITHUB_ENV"], "a") as environment:
            environment.write(f"SBOM_VERSION={project['version']}\nSBOM_TAG={tag}\n")
        return
    identity = identity_from_env()
    evidence = Evidence(identity)
    evidence.chain()
    transfer_kind = os.environ.get("TRANSFER_KIND")
    if transfer_kind:
        require(transfer_kind in KINDS
                and re.fullmatch(r"[1-9][0-9]*", os.environ.get(f"EXPECTED_{transfer_kind.upper()}_ID", "")),
                "Missing immutable artifact transfer acknowledgment")
    for kind in KINDS:
        expected_id = os.environ.get(f"EXPECTED_{kind.upper()}_ID")
        expected_digest = os.environ.get(f"EXPECTED_{kind.upper()}_DIGEST")
        if expected_id:
            reference = evidence.get(kind, True)[0]
            require(str(reference["id"]) == expected_id
                    and (not expected_digest or reference["digest"].removeprefix("sha256:") == expected_digest),
                    f"Transferred {kind} artifact ID/digest mismatch")
    original = evidence.get("original")
    if original:
        (root / "sbom.json").write_bytes(original[2]["sbom.json"])
    if action == "recover":
        if not original:
            require(int(os.environ["GITHUB_RUN_ATTEMPT"]) == 1,
                    "Missing original evidence on rerun; reconcile manually")
            require(os.environ["PRIOR_PUBLICATION_STATE"] == "untracked",
                    "Another release reservation exists without this run's evidence; reconcile its original run")
        elif not evidence.get("matched"):
            require(not evidence.get("intent"), "Native write may have run; reconcile manually")
            # Missing intent cannot authorize replay if an upload was deleted.
            require(not prior_step_started(evidence, "Publish once with Trellis report"),
                    "A prior attempt may have entered native publication")
        write_output("original", "true" if original else "false")
        if original:
            write_output("original_id", str(original[0]["id"]))
        write_output("matched", "true" if evidence.get("matched") else "false")
        if evidence.get("matched"):
            write_output("matched_id", str(evidence.get("matched")[0]["id"]))
        return
    if action == "ack":
        kind = os.environ["RECEIPT_KIND"]
        require(kind in KINDS, "Invalid receipt kind")
        write_output("id", str(evidence.get(kind, True)[0]["id"]))
        return
    if action == "original":
        command(["git", "ls-files", "--error-unmatch", "gleam.toml", "manifest.toml"])
        command(["git", "diff", "--exit-code", "HEAD"])
        command(["gleam", "deps", "download"])
        command(["git", "diff", "--exit-code", "HEAD"])
        target = Path(f"priv/{identity['package']}.cdx.json")
        target.parent.mkdir(exist_ok=True)
        if original:
            target.write_bytes(original[2]["sbom.json"])
        else:
            command(["licence_audit", "sbom", "--reproducible", f"--output={target}"],
                    env={**os.environ, "SOURCE_DATE_EPOCH": "0"})
        sbom = read_limited(target, MAX_SBOM)
        validate_sbom(sbom, tomllib.loads(Path("gleam.toml").read_text()),
                      tomllib.loads(Path("manifest.toml").read_text()))
        command(["gleam", "export", "hex-tarball"])
        verify_archive(read_limited(Path("build") / f"{identity['package']}-{identity['version']}.tar",
                                    MAX_PACKAGE), identity["package"], sbom)
        require(command(["git", "rev-parse", "HEAD"]).decode().strip() == identity["source_sha"],
                "Checkout changed during SBOM generation")
        command(["git", "diff", "--exit-code", "HEAD"])
        if not original:
            directory = root / "original"
            save_record(directory, identity, "original", evidence, sbom_sha256=sha256(sbom))
            (directory / "sbom.json").write_bytes(sbom)
        return
    require(original, "Missing original evidence")
    if action == "intent":
        require(not evidence.get("intent"), "Refuse to replace an existing publication intent")
        save_record(root / "intent", identity, "intent", evidence)
    elif action == "publish":
        require(evidence.get("intent") and not evidence.get("matched"), "Invalid publication state")
        report_path = root / "native-report.json"
        require(not report_path.exists(), "Native report path must be fresh")
        # Trellis owns bounded confirmed-non-write retries. Never retry this command here.
        result = subprocess.run(["trellis", "publish", "--package", identity["package"],
                                 "--report", str(report_path)], check=False)
        report_bytes = read_limited(report_path, MIB)
        digest = matched_digest(json.loads(report_bytes), identity, result.returncode)
        save_record(root / "matched", identity, "matched", evidence, hex_sha256=digest)
        (root / "matched" / "report.json").write_bytes(report_bytes)
    elif action in ("download", "probe", "attested", "finalize"):
        matched = evidence.get("matched", True)
        digest = matched_digest(json.loads(matched[2]["report.json"]), identity)
        require(digest == matched[1].get("hex_sha256"), "Matched receipt digest mismatch")
        data = verified_hex(identity, original[2]["sbom.json"], digest)
        package = root / f"{identity['package']}-{identity['version']}.tar"
        package.write_bytes(data)
        if action == "download":
            write_output("package", str(package))
            write_output("sbom", str(root / "sbom.json"))
            return
        if action == "probe":
            attestations = visible_attestations(identity, digest)
            if attestations:
                verify_attestation(identity, package, original[2]["sbom.json"], digest)
                write_output("sign", "false")
            else:
                require(not evidence.get("attested"), "Signed receipt exists but attestation is missing")
                require(not prior_step_started(evidence, "Attest the verified Hex subject"),
                        "A previous signing attempt may exist but is not visible; reconcile manually")
                write_output("sign", "true")
            return
        bundle = os.environ.get("ATTESTATION_BUNDLE") if action == "attested" else None
        verified = verify_attestation(identity, package, original[2]["sbom.json"], digest, bundle)
        if action == "attested":
            if not evidence.get("attested"):
                save_record(root / "attested", identity, "attested", evidence, hex_sha256=digest)
                (root / "attested" / "verification.json").write_text(json.dumps(verified))
            write_output("upload", "false" if evidence.get("attested") else "true")
        else:
            require(evidence.get("attested", True)[1].get("hex_sha256") == digest, "Missing signed receipt")
            require(command(["git", "rev-parse", "HEAD"]).decode().strip() == identity["source_sha"],
                    "Finalizer checkout changed")
            publication_env = authenticated_env(os.environ["PUBLICATION_TOKEN"])
            remote = command(["git", "ls-remote", "--tags", "origin", f"refs/tags/{identity['tag']}",
                              f"refs/tags/{identity['tag']}^{{}}"], env=publication_env).decode().splitlines()
            refs = dict(line.split()[::-1] for line in remote)
            require(len(refs) == len(remote) <= 2
                    and all(ref in (f"refs/tags/{identity['tag']}", f"refs/tags/{identity['tag']}^{{}}")
                            for ref in refs), "Unexpected remote exact-tag response")
            if refs:
                require(refs.get(f"refs/tags/{identity['tag']}^{{}}", refs.get(f"refs/tags/{identity['tag']}"))
                        == identity["source_sha"], "Conflicting remote exact tag; no tag writes")
            command(["trellis", "tag", "create", "--push", "--github-release"], env=publication_env)
            command(["git", "fetch", "--no-tags", "origin", f"refs/tags/{identity['tag']}"], env=publication_env)
            require(command(["git", "rev-parse", "FETCH_HEAD^{commit}"]).decode().strip() == identity["source_sha"],
                    "Remote exact tag points at another commit")
            assets = json.loads(command(["gh", "release", "view", identity["tag"], "--json", "assets"]))["assets"]
            asset = f"{identity['tag']}.cdx.json"
            matches = [a for a in assets if a["name"] == asset]
            require(len(matches) <= 1, "Duplicate SBOM release assets")
            if not matches:
                snapshot = root / asset
                snapshot.write_bytes(original[2]["sbom.json"])
                command(["gh", "release", "upload", identity["tag"], str(snapshot)], env=publication_env)
            target = root / "release-asset"
            target.mkdir()
            command(["gh", "release", "download", identity["tag"], "--pattern", asset, "--dir", str(target)])
            require(read_limited(target / asset, MAX_SBOM) == original[2]["sbom.json"],
                    "Conflicting release asset; no overwrite")
            if not evidence.get("complete"):
                save_record(root / "complete", identity, "complete", evidence, hex_sha256=digest)
            write_output("upload", "false" if evidence.get("complete") else "true")
    else:
        raise ValueError(f"Unknown action: {action}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError, tarfile.TarError,
            zipfile.BadZipFile, EOFError) as error:
        fail(str(error))
