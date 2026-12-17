// These tests simulate a proposed lifecycle. Only the production gate tests in
// trellis_release_workflow_test.js execute real extracted workflow scripts.
const assert = require("node:assert/strict");
const {lifecycle, signerJob, digest, artifactDigest} = require("./fixtures/trellis_sbom_prototype.js");
const clone = value => structuredClone(value);
const original = Buffer.from(JSON.stringify({bomFormat: "CycloneDX", specVersion: "1.6",
  metadata: {component: {name: "fixture", version: "1.0.0"}}, components: []}) + "\n");
const context = () => ({
  identity: {repository: "example/fixture", merge_sha: "a".repeat(40),
    package: "fixture", version: "1.0.0", tag: "v1.0.0", run_id: 123,
    sbom_sha256: digest(original), workflows: {
      caller: {path: ".github/workflows/release.yml", sha: "b".repeat(40)},
      coordinator: {path: ".github/workflows/trellis-release.yml", sha: "c".repeat(40)},
      signer: {path: ".github/workflows/trellis-release.yml", sha: "c".repeat(40)},
    }},
  attempt: 1, event: "trusted-merged-release", mode: "hex", root: ".",
  eligiblePackages: ["fixture"], qualification: "success", nativeExecution: "fixture-only",
});
const binding = c => ({repository: c.identity.repository, merge_sha: c.identity.merge_sha,
  run_id: c.identity.run_id, package: c.identity.package, version: c.identity.version});

class FixtureAdapter {
  constructor(c) {
    this.context = c;
    this.artifacts = new Map();
    this.nextArtifactId = 1;
    this.invocations = [];
    this.proofs = [];
    this.statuses = [];
    this.signerInputs = [];
    this.tags = new Map();
    this.releases = new Map();
    this.writes = this.signatures = this.tagCreates = this.releaseCreates = this.assetUploads = 0;
    this.bytes = Buffer.from("synthetic registry archive; NOT a real Hex package");
    this.present = false;
    this.nativeOutcome = "published";
  }
  async reservation() { return binding(this.context); }
  async writerNeverStarted() { return this.invocations.length === 0; }
  async listArtifacts() { return [...this.artifacts.values()]; }
  async readArtifact(id) { return this.artifacts.get(id); }
  async uploadArtifact(name, files, c) {
    assert(![...this.artifacts.values()].some(a => a.name === name), "Immutable names are never overwritten");
    const artifact = {id: this.nextArtifactId++, name, files,
      repository: c.identity.repository, run_id: c.identity.run_id, attempt: c.attempt,
      workflow_sha: c.identity.workflows.coordinator.sha, head_sha: c.identity.merge_sha,
      expired: false, digest: artifactDigest(files)};
    this.artifacts.set(artifact.id, artifact);
    return artifact;
  }
  async checkpoint(stage) {
    if (this.interrupt === stage) {
      this.interrupt = null;
      throw new Error(`Interrupted ${stage}`);
    }
  }
  async versionAbsent() { return !this.present; }
  async publishOnce(invocation) {
    this.invocations.push(clone(invocation));
    if (!["skipped", "noop", "unknown-before"].includes(this.nativeOutcome)) {
      this.writes++;
      this.present = true;
    }
    if (this.nativeOutcome === "lost-reply") throw new Error("Lost native response");
    if (this.nativeOutcome === "missing-report") return null;
    const outcome = this.nativeOutcome.startsWith("unknown") || this.nativeOutcome === "docs-failed"
      ? "unknown" : this.nativeOutcome === "skipped" ? "skipped" : "published";
    return {schema: "fixture.native-publish/1", binding: clone(invocation), outcome,
      acceptance: this.nativeOutcome === "noop" ? "unconfirmed" : "confirmed",
      docs: this.nativeOutcome !== "docs-failed"};
  }
  async verifiedHex() {
    return {package: "fixture", version: "1.0.0", docs: true, bytes: this.bytes,
      hex_sha256: digest(this.bytes), embeddedSbom: original, ...this.hexOverride};
  }
  async attestations() { return this.proofs; }
  async sign(input) {
    this.signatures++;
    this.signerInputs.push(input);
    assert.deepEqual(Object.keys(input).sort(), ["binding", "job", "sbom", "subject"]);
    assert.equal(digest(input.sbom), input.binding.sbom_sha256);
    const i = input.binding;
    const proof = {verified: true,
      statement: {_type: "https://in-toto.io/Statement/v1", predicateType: "https://cyclonedx.org/bom",
        subject: [{name: `${i.package}-${i.version}.tar`, digest: {sha256: digest(input.subject)}}],
        predicate: JSON.parse(input.sbom)},
      signer: clone(i.workflows.signer),
      source: {repository: i.repository, sha: i.merge_sha,
        caller: clone(i.workflows.caller), coordinator: clone(i.workflows.coordinator)}};
    this.mutateProof?.(proof);
    this.proofs.push(proof);
    return proof;
  }
  async verifyAttestation(proof) {
    if (this.verificationUnavailable) throw new Error("Verification unavailable");
    return proof; // Explicit fake trust adapter. No real signature verification.
  }
  async reconcileTag(tag, sha) {
    if (this.tags.has(tag)) assert.equal(this.tags.get(tag), sha, "Conflicting remote tag");
    else { this.tags.set(tag, sha); this.tagCreates++; }
  }
  async reconcileRelease(tag, asset, bytes) {
    if (!this.releases.has(tag)) { this.releases.set(tag, []); this.releaseCreates++; }
    const assets = this.releases.get(tag);
    if (!assets.length) { assets.push({name: asset, bytes: Buffer.from(bytes)}); this.assetUploads++; }
    assert.equal(assets.length, 1, "Duplicate assets");
    assert.equal(assets[0].name, asset);
    assert.deepEqual(assets[0].bytes, bytes, "Conflicting asset; no clobber");
  }
  async status(state) { this.statuses.push(state); }
  artifact(kind) { return [...this.artifacts.values()].find(a => a.name === `prototype-${kind}`); }
}

module.exports = async function prototypeTests() {
  const fresh = () => { const c = context(); return [c, new FixtureAdapter(c)]; };
  const run = (c, a) => lifecycle(c, a, original);
  const blocked = async (c, a, pattern = /./) => {
    await assert.rejects(run(c, a), pattern);
    assert.equal(a.statuses.at(-1), "failure");
    assert.equal(a.releaseCreates, 0, "Failed prerequisites cannot create a release");
  };
  assert.deepEqual(signerJob.permissions,
    {contents: "read", actions: "read", "id-token": "write", attestations: "write"});
  assert.deepEqual(signerJob.secrets, []);
  assert(!JSON.stringify(signerJob).includes("checkout"));
  const action = signerJob.steps.find(s => s.uses);
  assert.match(action.uses, /^actions\/attest@[0-9a-f]{40}$/);
  assert.deepEqual(action.with, {"subject-path": "evidence/package.tar",
    "sbom-path": "original/package.cdx.json", "push-to-registry": false, "create-storage-record": false});

  for (const stage of ["after-upload", "after-publication", "after-signing", "after-tagging"]) {
    const [c, a] = fresh();
    a.interrupt = stage;
    await blocked(c, a, /Interrupted/);
    c.attempt++;
    const result = await lifecycle(c, a);
    assert.equal(result.complete, true);
    assert.equal(result.preparation_eligible, true);
    c.attempt++;
    assert.deepEqual(await run(c, a), result, "Retry reuses the same immutable final receipt");
    assert.equal(a.invocations.length, 1);
    assert.equal(a.writes, 1);
    assert.equal(a.signatures, 1);
    assert.equal(a.tagCreates, 1);
    assert.equal(a.releaseCreates, 1);
    assert.equal(a.assetUploads, 1);
    assert.deepEqual(a.artifact("original").files["package.cdx.json"], original);
    assert(a.artifact("original").id < a.artifact("intent").id);
  }
  for (const nativeOutcome of ["skipped", "noop", "unknown-before", "unknown-after",
    "docs-failed", "lost-reply", "missing-report"]) {
    const [c, a] = fresh();
    a.nativeOutcome = nativeOutcome;
    await blocked(c, a, /Unconfirmed|Lost native/);
    for (let retry = 0; retry < 2; retry++) { c.attempt++; await blocked(c, a, /Unconfirmed|Uncertain/); }
    assert.equal(a.invocations.length, 1, "Never repeat even an unknown native attempt");
    assert.equal(a.signatures, 0);
    assert.equal(a.writes, ["skipped", "noop", "unknown-before"].includes(nativeOutcome) ? 0 : 1);
  }
  for (const mutate of [
    c => c.event = "unrelated-pr", c => c.identity.merge_sha = "not-a-sha",
    c => c.eligiblePackages.push("second"), c => c.mode = "git_only",
    c => c.mode = "mixed", c => c.root = "packages/fixture",
    c => c.nativeExecution = "custom", c => c.qualification = "skipped",
  ]) {
    const [c, a] = fresh(); mutate(c);
    await blocked(c, a);
    assert.equal(a.invocations.length, 0);
  }
  for (const mutate of [
    p => p.verified = false,
    p => p.statement.predicateType = "https://slsa.dev/provenance/v1",
    p => p.statement.subject[0].digest.sha256 = digest(original),
    p => p.statement.subject[0].name = "other.tar",
    p => p.statement.predicate.components.push({name: "tampered"}),
    p => p.signer.sha = "d".repeat(40),
    p => p.signer.path = ".github/workflows/other.yml",
    p => p.source.sha = "d".repeat(40),
    p => p.source.repository = "other/repo",
    p => p.source.caller.sha = "d".repeat(40),
    p => p.source.coordinator.sha = "d".repeat(40),
  ]) {
    const [c, a] = fresh(); a.mutateProof = mutate;
    await blocked(c, a, /Attestation/);
    assert.equal(a.tagCreates, 0);
  }
  for (const hexOverride of [{hex_sha256: "0".repeat(64)}, {package: "other"},
    {version: "2.0.0"}, {docs: false}, {embeddedSbom: Buffer.from("changed")}]) {
    const [c, a] = fresh(); a.hexOverride = hexOverride;
    await blocked(c, a, /Registry/); assert.equal(a.signatures, 0);
  }
  for (const damage of [
    a => a.artifact("original").expired = true,
    a => a.artifacts.delete(a.artifact("original").id),
    a => a.artifacts.delete(a.artifact("intent").id),
    a => a.artifacts.delete(a.artifact("publication").id),
    a => a.artifact("original").files["package.cdx.json"] = Buffer.from("changed"),
    a => a.artifact("original").run_id++,
    a => a.artifact("original").head_sha = "e".repeat(40),
    a => a.artifact("original").workflow_sha = "e".repeat(40),
    a => a.artifact("original").attempt = 999,
    a => a.artifacts.set(999, {...a.artifact("original"), id: 999}),
  ]) {
    const [c, a] = fresh(); a.interrupt = "after-publication";
    await blocked(c, a); damage(a); c.attempt++;
    await blocked(c, a);
    assert.equal(a.invocations.length, 1);
    assert.equal(a.signatures, 0);
  }
  for (const mutate of [c => c.identity.workflows.signer.sha = "e".repeat(40),
    c => c.identity.workflows.caller.sha = "e".repeat(40),
    c => c.identity.run_id++, c => c.identity.merge_sha = "e".repeat(40)]) {
    const [c, a] = fresh(); a.interrupt = "after-publication";
    await blocked(c, a); mutate(c); c.attempt++;
    await blocked(c, a); assert.equal(a.invocations.length, 1);
  }
  {
    const [c, a] = fresh();
    await assert.rejects(lifecycle(c, a), /Missing retained original/);
    assert.equal(a.invocations.length, 0);
    assert.equal(a.signatures, 0);
  }
  {
    const [c, a] = fresh(); a.nativeOutcome = "unknown-before";
    await blocked(c, a, /Unconfirmed/);
    a.artifacts.clear(); c.attempt++;
    await blocked(c, a, /Lost original/);
    assert.equal(a.invocations.length, 1, "Missing receipts and an absent version cannot prove no write attempt");
  }
  {
    const [c, a] = fresh(); a.present = true;
    await blocked(c, a, /Pre-existing/); assert.equal(a.invocations.length, 0);
  }
  {
    const [c, a] = fresh(); a.reservation = async () => ({...binding(c), merge_sha: "f".repeat(40)});
    await blocked(c, a, /reservation/); assert.equal(a.invocations.length, 0);
  }
  for (const conflict of ["tag", "different-asset", "duplicate-asset"]) {
    const [c, a] = fresh();
    if (conflict === "tag") a.tags.set(c.identity.tag, "f".repeat(40));
    else a.releases.set(c.identity.tag, conflict === "different-asset"
      ? [{name: "v1.0.0.cdx.json", bytes: Buffer.from("different")}]
      : [{name: "v1.0.0.cdx.json", bytes: original}, {name: "v1.0.0.cdx.json", bytes: original}]);
    await blocked(c, a, /Conflicting|Duplicate/);
    assert.equal(a.assetUploads, 0, "Conflicting assets must not be overwritten");
  }
  {
    const [c, a] = fresh(); a.verificationUnavailable = true;
    await blocked(c, a, /Verification unavailable/); assert.equal(a.tagCreates, 0);
  }
  {
    const [c, a] = fresh();
    a.uploadArtifact = async () => ({id: 0});
    await blocked(c, a, /immutable artifact ID/);
    assert.equal(a.invocations.length, 0, "Original evidence must be durably acknowledged before writes");
  }
  {
    const [c, a] = fresh();
    const publish = a.publishOnce.bind(a);
    a.publishOnce = async invocation => {
      const report = await publish(invocation);
      report.binding.nonce = "another invocation";
      return report;
    };
    await blocked(c, a, /Unconfirmed/);
    assert.equal(a.signatures, 0, "A different invocation cannot authorize signing");
  }
  for (const damage of [
    a => a.artifact("registry").files["package.tar"] = Buffer.from("changed"),
    a => {
      const artifact = a.artifact("registry");
      artifact.files["package.tar"] = Buffer.from("changed");
      artifact.digest = artifactDigest(artifact.files);
    },
    a => {
      const artifact = a.artifact("registry");
      const record = JSON.parse(artifact.files["record.json"]);
      record.previous.id = 999;
      artifact.files["record.json"] = Buffer.from(JSON.stringify(record));
      artifact.digest = artifactDigest(artifact.files);
    },
  ]) {
    const [c, a] = fresh(); a.interrupt = "after-signing";
    await blocked(c, a, /Interrupted/);
    damage(a); c.attempt++;
    await blocked(c, a, /evidence|digest|chain/);
    assert.equal(a.signatures, 1);
    assert.equal(a.tagCreates, 0);
  }
  {
    const [c, a] = fresh();
    await run(c, a);
    a.artifact("original").expired = true; c.attempt++;
    await assert.rejects(run(c, a), /evidence/);
    assert.equal(a.statuses.at(-1), "failure", "A prior success status cannot replace lost evidence");
    assert.equal(a.writes, 1);
    assert.equal(a.releaseCreates, 1);
  }
  console.log("OFFLINE prototype: provisional receipts, fake signer and simulated recovery passed (not production wiring)");
};
