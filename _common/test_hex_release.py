import copy
from contextlib import nullcontext
import gzip
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import hex_release as release
real_fetch = release.fetch


def tar(entries):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name, data in entries:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mtime = 123456.25
            archive.addfile(member, io.BytesIO(data))
    return output.getvalue()


def package(sbom):
    return tar([("contents.tar.gz", gzip.compress(tar([("priv/fixture.cdx.json", sbom)]), mtime=0))])


@pytest.fixture
def transport(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env = {
        "GITHUB_REPOSITORY": "example/product", "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_SHA": "a" * 40, "RELEASE_SHA": "a" * 40, "ACTIONS_REVISION": "b" * 40,
        "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "SBOM_PACKAGE": "fixture",
        "SBOM_VERSION": "1.0.0", "SBOM_TAG": "v1.0.0", "RELEASE_BASE": "main",
        "GITHUB_WORKFLOW_REF": "example/product/.github/workflows/release.yml@refs/heads/main",
        "GITHUB_WORKFLOW_SHA": "a" * 40, "RUNNER_TEMP": str(tmp_path),
        "EVIDENCE_DIRECTORY": str(tmp_path / "evidence"), "GITHUB_OUTPUT": str(tmp_path / "outputs"),
        "PUBLICATION_TOKEN": "fixture-publish-token",
        "PRIOR_PUBLICATION_STATE": "untracked",
        "GITHUB_ENV": str(tmp_path / "environment"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in list(os.environ):
        if key.startswith("EXPECTED_") or key in ("ATTESTATION_BUNDLE", "TRANSFER_KIND"):
            monkeypatch.delenv(key)
    Path("gleam.toml").write_text('name="fixture"\nversion="1.0.0"\n[dependencies]\nruntime="1"\n')
    Path("manifest.toml").write_text('[[packages]]\nname="runtime"\nversion="1.0.0"\nrequirements=[]\n')
    sbom = json.dumps({
        "bomFormat": "CycloneDX", "specVersion": "1.6",
        "metadata": {"component": {"name": "fixture", "version": "1.0.0"}},
        "components": [{"name": "runtime", "version": "1.0.0", "scope": "required"}],
    }).encode() + b"\n"

    class Transport:
        def __init__(self):
            self.sbom, self.bytes = sbom, package(sbom)
            self.artifacts, self.zips, self.calls, self.proofs = [], {}, [], []
            self.attempted = self.writes = self.signatures = self.tag_creates = self.release_creates = 0
            self.native_outcome, self.native_exit = "matched", 0
            self.tag, self.asset = None, None
            self.deleted_steps = []
            self.history_available = True
            self.next_id = 1
            self.expected_head = env["GITHUB_SHA"]

        def api(self, endpoint):
            if endpoint.endswith("/actions/runs/123"):
                return {"head_sha": self.expected_head, "event": "pull_request",
                        "repository": {"id": 42, "full_name": "example/product", "owner": {"id": 7}},
                        "referenced_workflows": [{"path": f"{release.WORKFLOW}@{'b' * 40}", "sha": "b" * 40}]}
            if "/artifacts/" in endpoint:
                return copy.deepcopy(next(a for a in self.artifacts if str(a["id"]) == endpoint.rsplit("/", 1)[1]))
            if "/attestations/" in endpoint:
                return {"attestations": self.proofs}
            raise AssertionError(endpoint)

        def pages(self, endpoint, key):
            if key == "artifacts":
                return copy.deepcopy(self.artifacts)
            assert key == "jobs"
            return [{"name": f"Release / {name}", "status": "completed", "steps": self.deleted_steps}
                    for name in ("Publish matched Hex content", "Attest verified Hex content")] \
                if self.history_available else []

        def fetch(self, url, limit, *, github=False):
            if github:
                assert url.startswith("https://api.github.com/repos/example/product/actions/artifacts/")
                return self.zips[int(url.split("/")[-2])]
            if "/api/packages/" in url:
                return json.dumps({"package_url": "https://hex.pm/api/packages/fixture",
                                   "url": "https://hex.pm/api/packages/fixture/releases/1.0.0",
                                   "version": "1.0.0", "has_docs": True,
                                   "checksum": release.sha256(self.bytes)}).encode()
            return self.bytes

        def command(self, args, **kwargs):
            self.calls.append(args)
            if args[:2] == ["gh", "api"]:
                return self.zips[int(args[2].split("/")[-2])]
            if args[:3] == ["gh", "attestation", "verify"]:
                if not self.proofs:
                    raise subprocess.CalledProcessError(1, args)
                assert args[args.index("--signer-digest") + 1] == "b" * 40
                assert args[args.index("--source-digest") + 1] == "a" * 40
                assert args[args.index("--predicate-type") + 1] == "https://cyclonedx.org/bom"
                return json.dumps(self.proofs).encode()
            if args[:3] == ["git", "rev-parse", "HEAD"]:
                return ("a" * 40).encode()
            if args[:3] == ["git", "rev-parse", "FETCH_HEAD^{commit}"]:
                return self.tag.encode()
            if args[:2] == ["git", "fetch"] or args[:2] in (
                    ["git", "diff"], ["git", "ls-files"], ["gleam", "deps"]):
                return b""
            if args[:2] == ["git", "ls-remote"]:
                return f"{self.tag}\trefs/tags/v1.0.0\n".encode() if self.tag else b""
            if args[0] == "licence_audit":
                Path(args[-1].removeprefix("--output=")).write_bytes(self.sbom)
                return b""
            if args[:2] == ["gleam", "export"]:
                Path("build").mkdir(exist_ok=True)
                Path("build/fixture-1.0.0.tar").write_bytes(self.bytes)
                return b""
            if args[:2] == ["trellis", "list"]:
                return json.dumps({"schema": "trellis.list/1", "packages": [{
                    "name": "fixture", "version": "1.0.0", "path": ".",
                    "lifecycle": "hex", "releasable": True}]}).encode()
            if args[:3] == ["trellis", "ci", "outputs"]:
                return b'tags=["v1.0.0"]\n'
            if args[:3] == ["trellis", "ci", "tag-package"]:
                return json.dumps({"schema": "trellis.ci_tag_package/1", "name": "fixture",
                                   "path": ".", "version": "1.0.0", "tag_kind": "exact",
                                   "tag_version": "1.0.0"}).encode()
            if args[:2] == ["trellis", "tag"]:
                assert kwargs["env"]["GH_TOKEN"] == "fixture-publish-token"
                assert self.proofs, "No tag before verified signing"
                if self.tag is None:
                    self.tag = "a" * 40
                    self.tag_creates += 1
                    self.release_creates += 1
                return b""
            if args[:3] == ["gh", "release", "view"]:
                return json.dumps({"assets": [{"name": "v1.0.0.cdx.json"}] if self.asset else []}).encode()
            if args[:3] == ["gh", "release", "upload"]:
                assert self.asset is None
                self.asset = Path(args[-1]).read_bytes()
                return b""
            if args[:3] == ["gh", "release", "download"]:
                (Path(args[-1]) / "v1.0.0.cdx.json").write_bytes(self.asset)
                return b""
            raise AssertionError(args)

        def native(self, args, **kwargs):
            assert args[:5] == ["trellis", "publish", "--package", "fixture", "--report"]
            self.attempted += 1
            if self.native_outcome == "matched":
                self.writes += 1
            report = {"schema": "trellis.publish/1", "packages": [{
                "package": "fixture", "version": "1.0.0", "outcome": self.native_outcome,
                **({"sha256": release.sha256(self.bytes)} if self.native_outcome == "matched" else {}),
            }]}
            Path(args[-1]).write_text(json.dumps(report))
            return subprocess.CompletedProcess(args, self.native_exit)

        def invoke(self, action):
            monkeypatch.setattr(sys, "argv", ["hex_release.py", action])
            Path(env["GITHUB_OUTPUT"]).write_text("")
            release.main()
            return dict(line.split("=", 1) for line in Path(env["GITHUB_OUTPUT"]).read_text().splitlines())

        def upload(self, kind):
            directory = Path(env["EVIDENCE_DIRECTORY"]) / kind
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in directory.iterdir():
                    archive.writestr(path.name, path.read_bytes())
            data = output.getvalue()
            artifact = {"id": self.next_id, "name": f"hex-123-{kind}", "expired": False,
                        "size_in_bytes": len(data), "digest": f"sha256:{release.sha256(data)}",
                        "workflow_run": {"id": 123, "head_sha": "a" * 40, "repository_id": 42}}
            assert not any(a["name"] == artifact["name"] for a in self.artifacts)
            self.artifacts.append(artifact)
            self.zips[artifact["id"]] = data
            self.next_id += 1
            return artifact

        def publish(self, stop=None):
            recovered = self.invoke("recover")
            if recovered["matched"] == "true":
                return
            self.invoke("original")
            if recovered["original"] == "false":
                self.upload("original")
            if stop == "after-upload":
                return
            self.invoke("intent")
            self.upload("intent")
            self.invoke("publish")
            if stop != "after-native":
                self.upload("matched")

        def sign(self, stop=None):
            self.invoke("download")
            if self.invoke("probe")["sign"] == "true":
                self.signatures += 1
                self.proofs.append(verified_result(release.identity_from_env(), release.sha256(self.bytes), self.sbom))
            if stop == "after-signing":
                return
            if self.invoke("attested")["upload"] == "true":
                self.upload("attested")

        def finalize(self, stop=None):
            result = self.invoke("finalize")
            if stop != "after-tagging" and result["upload"] == "true":
                self.upload("complete")
                monkeypatch.setenv("RECEIPT_KIND", "complete")
                self.invoke("ack")

        def rerun(self):
            monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(int(os.environ["GITHUB_RUN_ATTEMPT"]) + 1))
            # A new runner has no report or downloaded/reconciled asset directory.
            report = Path(env["EVIDENCE_DIRECTORY"]) / "native-report.json"
            report.unlink(missing_ok=True)
            target = Path(env["EVIDENCE_DIRECTORY"]) / "release-asset/v1.0.0.cdx.json"
            if target.exists():
                target.unlink()
                target.parent.rmdir()

    result = Transport()
    monkeypatch.setattr(release, "api", result.api)
    monkeypatch.setattr(release, "pages", result.pages)
    monkeypatch.setattr(release, "fetch", result.fetch)
    monkeypatch.setattr(release, "command", result.command)
    monkeypatch.setattr(release, "authenticated_env",
                        lambda token: {**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token})
    monkeypatch.setattr(release.subprocess, "run", result.native)
    return result


def verified_result(identity, digest, sbom):
    return {"verificationResult": {"statement": {
        "_type": "https://in-toto.io/Statement/v1", "predicateType": "https://cyclonedx.org/bom",
        "subject": [{"name": "fixture-1.0.0.tar", "digest": {"sha256": digest}}],
        "predicate": json.loads(sbom),
    }, "signature": {"certificate": {
        "buildSignerURI": f"https://github.com/{release.WORKFLOW}@{identity['workflow_sha']}",
        "buildSignerDigest": identity["workflow_sha"], "sourceRepositoryURI": "https://github.com/example/product",
        "sourceRepositoryDigest": identity["source_sha"], "sourceRepositoryIdentifier": "42",
        "sourceRepositoryRef": "refs/heads/main",
        "sourceRepositoryOwnerIdentifier": "7", "buildConfigURI": f"https://github.com/{identity['caller_ref']}",
        "buildConfigDigest": identity["caller_sha"], "buildTrigger": "pull_request",
        "runnerEnvironment": "github-hosted",
        "runInvocationURI": "https://github.com/example/product/actions/runs/123/attempts/1",
    }}}}


@pytest.mark.parametrize("stage", ["after-upload", "after-native", "after-publication", "after-signing", "after-tagging"])
def test_real_helpers_recover_without_second_native_command(transport, stage):
    t = transport
    t.publish(stop=stage)
    if stage not in ("after-upload", "after-native", "after-publication"):
        t.sign(stop=stage)
        if stage == "after-tagging":
            t.finalize(stop=stage)
    t.rerun()
    if stage == "after-native":
        with pytest.raises(ValueError, match="Native write may have run"):
            t.publish()
        assert t.attempted == t.writes == 1
        assert t.signatures == t.tag_creates == 0
        return
    for _ in range(2):
        t.publish()
        t.sign()
        t.finalize()
        t.rerun()
    assert t.attempted == t.writes == t.signatures == t.tag_creates == t.release_creates == 1
    assert t.asset == t.sbom


@pytest.mark.parametrize("outcome,exit_code", [
    ("skipped", 0), ("staged", 1), ("blocked", 1), ("failed", 3), ("unknown", 3), ("matched", 3),
])
def test_real_report_nonmatch_never_signs_or_replays(transport, outcome, exit_code):
    t = transport
    t.native_outcome, t.native_exit = outcome, exit_code
    with pytest.raises(ValueError, match="report|match"):
        t.publish()
    t.rerun()
    with pytest.raises(ValueError, match="Native write may have run"):
        t.publish()
    assert t.attempted == 1
    assert t.signatures == t.tag_creates == 0


@pytest.mark.parametrize("change", ["schema", "second-package", "wrong-package", "wrong-version", "bad-digest"])
def test_native_report_contract(transport, change):
    identity = release.identity_from_env()
    record = {"package": "fixture", "version": "1.0.0", "outcome": "matched", "sha256": "c" * 64}
    report = {"schema": "trellis.publish/1", "packages": [record]}
    if change == "schema":
        report["schema"] = "trellis.publish/2"
    elif change == "second-package":
        report["packages"].append(record.copy())
    else:
        record[{"wrong-package": "package", "wrong-version": "version", "bad-digest": "sha256"}[change]] = "invalid"
    with pytest.raises(ValueError):
        release.matched_digest(report, identity)


@pytest.mark.parametrize("field,value", [
    ("buildSignerDigest", "e" * 40), ("sourceRepositoryDigest", "e" * 40),
    ("sourceRepositoryIdentifier", "999"), ("buildConfigURI", "https://github.com/other/workflow"),
    ("buildConfigDigest", "e" * 40), ("runnerEnvironment", "self-hosted"),
    ("sourceRepositoryRef", "refs/heads/other"), ("sourceRepositoryOwnerIdentifier", "999"),
    ("sourceRepositoryURI", "https://github.com/other/product"), ("buildTrigger", "push"),
    ("buildSignerURI", "https://github.com/other/workflow"),
    ("runInvocationURI", "https://github.com/example/product/actions/runs/999/attempts/1"),
    ("runInvocationURI", "https://github.com/example/product/actions/runs/123/attempts/2"),
])
def test_certificate_claim_mismatch_blocks_finalization(transport, field, value):
    t = transport
    t.publish()
    t.sign()
    t.proofs[0]["verificationResult"]["signature"]["certificate"][field] = value
    with pytest.raises(ValueError, match="No attestation matches"):
        t.finalize()
    assert t.tag_creates == 0


@pytest.mark.parametrize("part", ["subject", "predicate", "predicateType"])
def test_verified_statement_policy(transport, part):
    identity = release.identity_from_env()
    result = verified_result(identity, "c" * 64, transport.sbom)
    statement = result["verificationResult"]["statement"]
    statement[part] = {"subject": [], "predicate": {}, "predicateType": "https://slsa.dev/provenance/v1"}[part]
    with pytest.raises(ValueError, match="No attestation matches"):
        release.verify_result([result], identity, "c" * 64, transport.sbom)


@pytest.mark.parametrize("damage", ["expired", "missing", "zip-digest", "foreign-run", "lost-intent"])
def test_evidence_loss_blocks_recovery(transport, damage):
    t = transport
    t.publish()
    original = t.artifacts[0]
    if damage == "expired":
        original["expired"] = True
    elif damage == "missing":
        t.artifacts.remove(original)
    elif damage == "zip-digest":
        t.zips[original["id"]] += b"modified"
    elif damage == "foreign-run":
        original["workflow_run"]["id"] = 999
    else:
        t.artifacts[:] = [a for a in t.artifacts if not a["name"].endswith("-intent")]
    t.rerun()
    with pytest.raises(ValueError):
        t.publish()
    assert t.attempted == 1


@pytest.mark.parametrize("layer", ["inner", "outer"])
@pytest.mark.parametrize("header", [b"bad", b"x" * 512])
def test_production_parser_rejects_post_member_corruption(transport, layer, header):
    # Strip the first two end blocks and the rest of the tar record padding.
    # PAX timestamp metadata precedes the member in this positive fixture;
    # use a plain integer header to identify the exact corrupt-header boundary.
    entry = tarfile.TarInfo("priv/fixture.cdx.json")
    entry.size = len(transport.sbom)
    inner = entry.tobuf() + transport.sbom + b"\0" * (-len(transport.sbom) % 512)
    if layer == "inner":
        data = tar([("contents.tar.gz", gzip.compress(inner + header))])
    else:
        payload = gzip.compress(inner + b"\0" * 1024)
        entry = tarfile.TarInfo("contents.tar.gz")
        entry.size = len(payload)
        data = entry.tobuf() + payload + b"\0" * (-len(payload) % 512) + header
    with pytest.raises(tarfile.ReadError, match="Invalid or truncated"):
        release.verify_archive(data, "fixture", transport.sbom)


def test_transferred_immutable_id_and_source_are_enforced(transport, monkeypatch):
    t = transport
    t.publish()
    monkeypatch.setenv("EXPECTED_MATCHED_ID", "999")
    with pytest.raises(ValueError, match="Transferred matched"):
        t.invoke("download")
    monkeypatch.delenv("EXPECTED_MATCHED_ID")
    t.expected_head = "e" * 40
    with pytest.raises(ValueError, match="Run source"):
        t.invoke("download")


def test_changed_registry_digest_and_asset_are_not_overwritten(transport):
    t = transport
    t.publish()
    t.bytes = package(t.sbom + b" ")
    with pytest.raises(ValueError, match="Hex digest"):
        t.sign()
    assert t.signatures == 0
    t.bytes = package(t.sbom)
    t.sign()
    t.asset = b"conflicting asset"
    with pytest.raises(ValueError, match="Conflicting release asset"):
        t.finalize()
    assert t.asset == b"conflicting asset"


def test_real_plan_and_bundle_boundary(transport):
    assert transport.invoke("plan") == {"version": "1.0.0", "tag": "v1.0.0"}
    with Path("gleam.toml").open("a") as project:
        project.write('\n[tools.trellis.publish.bundle]\nfixture=["runtime"]\n')
    with pytest.raises(ValueError, match="Source bundles"):
        transport.invoke("plan")
    assert transport.attempted == 0


@pytest.mark.parametrize("state", ["pending", "failure", "success"])
def test_new_run_cannot_replace_existing_release_reservation(transport, monkeypatch, state):
    monkeypatch.setenv("PRIOR_PUBLICATION_STATE", state)
    with pytest.raises(ValueError, match="Another release reservation"):
        transport.publish()
    assert transport.attempted == 0


def test_lost_intent_cannot_hide_a_started_native_step(transport):
    t = transport
    t.publish(stop="after-upload")
    t.deleted_steps = [{"name": "Publish once with Trellis report", "conclusion": "cancelled"}]
    t.rerun()
    with pytest.raises(ValueError, match="prior attempt may have entered native"):
        t.publish()
    assert t.attempted == 0


def test_missing_job_history_is_not_negative_execution_evidence(transport):
    transport.publish(stop="after-upload")
    transport.history_available = False
    transport.rerun()
    with pytest.raises(ValueError, match="Missing or ambiguous completed job history"):
        transport.publish()
    assert transport.attempted == 0


def test_lost_signature_visibility_does_not_authorize_signing_again(transport):
    t = transport
    t.publish()
    t.sign(stop="after-signing")
    t.proofs = []
    t.deleted_steps = [{"name": "Attest the verified Hex subject", "conclusion": "failure"}]
    t.rerun()
    with pytest.raises(ValueError, match="previous signing attempt"):
        t.sign()
    assert t.signatures == 1
    assert t.tag_creates == 0


def test_missing_transfer_output_stops_before_signing(transport, monkeypatch):
    transport.publish()
    monkeypatch.setenv("TRANSFER_KIND", "matched")
    monkeypatch.setenv("EXPECTED_MATCHED_ID", "")
    with pytest.raises(ValueError, match="Missing immutable artifact transfer"):
        transport.sign()
    assert transport.signatures == 0


def test_invalid_attestation_listing_does_not_authorize_signing(transport, monkeypatch):
    transport.publish()
    def api(endpoint):
        return {"attestations": None} if "/attestations/" in endpoint else transport.api(endpoint)
    monkeypatch.setattr(release, "api", api)
    with pytest.raises(ValueError, match="Invalid attestation listing"):
        transport.invoke("probe")
    assert transport.signatures == 0


def test_conflicting_tag_stops_before_native_tag_writes(transport):
    t = transport
    t.publish()
    t.sign()
    t.tag = "e" * 40
    with pytest.raises(ValueError, match="Conflicting remote exact tag"):
        t.finalize()
    assert t.tag_creates == t.release_creates == 0
    assert not any(args[:2] == ["trellis", "tag"] for args in t.calls)


@pytest.mark.parametrize("damage", ["duplicate", "traversal", "symlink", "expanded-limit", "record-identity"])
def test_actual_zip_inventory_and_identity_rejection(transport, monkeypatch, damage):
    t = transport
    t.publish(stop="after-upload")
    metadata = t.artifacts[0]
    with zipfile.ZipFile(io.BytesIO(t.zips[metadata["id"]])) as archive:
        entries = [(info, archive.read(info)) for info in archive.infolist()]
    if damage == "duplicate":
        entries.append(entries[0])
    elif damage == "traversal":
        entries[0][0].filename = "../record.json"
    elif damage == "symlink":
        entries[0][0].external_attr = 0o120777 << 16
    elif damage == "record-identity":
        entries = [(info, data.replace(b"example/product", b"example/foreign"))
                   for info, data in entries]
    output = io.BytesIO()
    warning = pytest.warns(UserWarning, match="Duplicate name") if damage == "duplicate" else nullcontext()
    with warning, zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for info, data in entries:
            archive.writestr(info, data)
    data = output.getvalue()
    if damage == "expanded-limit":
        monkeypatch.setattr(release, "MAX_ARTIFACT", len(data))
        assert sum(len(data) for _, data in entries) > len(data)
    metadata.update(digest=f"sha256:{release.sha256(data)}", size_in_bytes=len(data))
    t.zips[metadata["id"]] = data
    t.rerun()
    with pytest.raises(ValueError, match="ZIP inventory|identity mismatch"):
        t.publish()
    assert t.attempted == 0


def test_missing_report_stops_without_another_native_command(transport, monkeypatch):
    t = transport
    def native_without_report(args, **kwargs):
        t.attempted += 1
        return subprocess.CompletedProcess(args, 3)
    monkeypatch.setattr(release.subprocess, "run", native_without_report)
    with pytest.raises(FileNotFoundError):
        t.publish()
    t.rerun()
    with pytest.raises(ValueError, match="Native write may have run"):
        t.publish()
    assert t.attempted == 1


def test_docs_readiness_has_a_fixed_read_budget(transport, monkeypatch):
    t = transport
    reads = []
    def metadata_without_docs(url, limit, **kwargs):
        reads.append(url)
        metadata = json.loads(t.fetch(url, limit))
        metadata["has_docs"] = False
        return json.dumps(metadata).encode()
    monkeypatch.setattr(release, "fetch", metadata_without_docs)
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    with pytest.raises(ValueError, match="docs unavailable"):
        release.verified_hex(release.identity_from_env(), t.sbom, release.sha256(t.bytes))
    assert len(reads) == 3 and all("/api/packages/" in url for url in reads)


@pytest.mark.parametrize("status", ["403", "404", "500"])
def test_real_attestation_api_absence_requires_negative_execution_evidence(transport, monkeypatch, status):
    t = transport
    t.publish()
    def api(endpoint):
        if "/attestations/" in endpoint:
            raise subprocess.CalledProcessError(1, ["gh", "api"], json.dumps({
                "message": "Not Found" if status == "404" else "Rejected", "status": status}).encode())
        return t.api(endpoint)
    monkeypatch.setattr(release, "api", api)
    if status != "404":
        with pytest.raises(subprocess.CalledProcessError):
            t.invoke("probe")
        return
    assert t.invoke("probe")["sign"] == "true"
    t.deleted_steps = [{"name": "Attest the verified Hex subject", "conclusion": "cancelled"}]
    t.rerun()
    with pytest.raises(ValueError, match="previous signing attempt"):
        t.invoke("probe")


@pytest.mark.parametrize("exit_code", [0, 63, 22])
def test_real_curl_transfer_limits_and_scoped_auth(transport, monkeypatch, exit_code):
    calls = []
    def curl(args, **kwargs):
        calls.append((args, kwargs))
        assert args[1] == "--disable"
        assert args[args.index("--max-filesize") + 1] == "4"
        assert args[args.index("--max-time") + 1] == "30"
        assert "--location-trusted" not in args and "read-token" not in " ".join(args)
        assert kwargs["input"] == b'header = "Authorization: Bearer read-token"\n'
        Path(args[args.index("-o") + 1]).write_bytes(b"data")
        return subprocess.CompletedProcess(args, exit_code)
    monkeypatch.setattr(release.subprocess, "run", curl)
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    monkeypatch.setenv("GH_TOKEN", "read-token")
    if exit_code == 0:
        assert real_fetch("https://api.github.com/fixture", 4, github=True) == b"data"
    else:
        with pytest.raises(ValueError, match="exceeds limit|unavailable after three reads"):
            real_fetch("https://api.github.com/fixture", 4, github=True)
    assert len(calls) == (3 if exit_code == 22 else 1)
