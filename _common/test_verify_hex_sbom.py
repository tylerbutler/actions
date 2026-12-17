import hashlib
import json

import pytest

import verify_hex_sbom as verify


def report(path, **package):
    value = {"package": "fixture", "version": "1.0.0", "outcome": "matched", "sha256": "a" * 64}
    path.write_text(json.dumps({"schema": "trellis.publish/1", "packages": [{**value, **package}]}))
    return path


def test_native_matched_digest(tmp_path):
    path = report(tmp_path / "report.json")
    assert verify.report_digest(path, "fixture", "1.0.0") == "a" * 64
    value = json.loads(path.read_text())
    value["packages"].append({"package": "another", "outcome": "matched", "sha256": "b" * 64})
    path.write_text(json.dumps(value))
    assert verify.report_digest(path, "fixture", "1.0.0") == "a" * 64


@pytest.mark.parametrize("change", [
    {"package": "another"}, {"version": "2.0.0"}, {"sha256": "invalid"}, {"sha256": None},
    *({"outcome": outcome} for outcome in ["skipped", "staged", "blocked", "failed", "unknown", None]),
])
def test_nonmatch_cannot_authorize_verification(tmp_path, change):
    with pytest.raises(ValueError, match="exact public package match"):
        verify.report_digest(report(tmp_path / "report.json", **change), "fixture", "1.0.0")


@pytest.mark.parametrize("value", [
    {}, [], {"schema": "trellis.publish/2", "packages": []},
    {"schema": "trellis.publish/1", "packages": []},
    {"schema": "trellis.publish/1", "packages": [None]},
])
def test_invalid_report(tmp_path, value):
    path = tmp_path / "report.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        verify.report_digest(path, "fixture", "1.0.0")


def test_duplicate_report_package(tmp_path):
    path = report(tmp_path / "report.json")
    value = json.loads(path.read_text())
    value["packages"] *= 2
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="exact public package match"):
        verify.report_digest(path, "fixture", "1.0.0")


@pytest.mark.parametrize("extra", [0, 1])
def test_native_report_read_limit(tmp_path, extra):
    path = report(tmp_path / "report.json")
    path.write_text(path.read_text().ljust(verify.MIB + extra))
    if extra:
        with pytest.raises(ValueError, match="Read limit exceeded"):
            verify.report_digest(path, "fixture", "1.0.0")
    else:
        assert verify.report_digest(path, "fixture", "1.0.0") == "a" * 64


@pytest.mark.parametrize("expected", ["", "a" * 64])
def test_transferred_sbom_must_match_before_download(tmp_path, monkeypatch, expected):
    path = tmp_path / "sbom.json"
    path.write_text("{}")
    assert hashlib.sha256(path.read_bytes()).hexdigest() != expected
    for key, value in {
        "SBOM_PACKAGE": "fixture", "SBOM_VERSION": "1.0.0", "SBOM_PATH": "priv/fixture.cdx.json",
        "SBOM_SNAPSHOT": str(path), "EXPECTED_SBOM_SHA256": expected,
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match="Transferred SBOM digest mismatch"):
        verify.main()
