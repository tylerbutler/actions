// OFFLINE PROTOTYPE ONLY. Neither this adapter contract nor this signer design
// is executable production workflow wiring or a supported Trellis interface.
const {createHash, randomUUID} = require("node:crypto");
const {isDeepStrictEqual: equal} = require("node:util");
const digest = value => createHash("sha256").update(value).digest("hex");
const json = value => Buffer.from(JSON.stringify(value));
const schema = "fixture.hex-sbom/1";
const predicateType = "https://cyclonedx.org/bom";
const signerJob = {
  permissions: {contents: "read", actions: "read", "id-token": "write", attestations: "write"},
  secrets: [],
  steps: [
    {operation: "verify-immutable-artifact-origin-and-digests"},
    {
      // ratchet:actions/attest@reviewed-design (not a live workflow reference)
      uses: "actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6",
      with: {"subject-path": "evidence/package.tar", "sbom-path": "original/package.cdx.json",
        "push-to-registry": false, "create-storage-record": false},
    },
    {operation: "verify-cyclonedx-subject-predicate-and-source"},
  ],
};

function requireThat(condition, message) {
  if (!condition) throw new Error(message);
}

// This models an artifact's file-set digest, NOT GitHub's ZIP/artifact digest.
function artifactDigest(files) {
  return digest(json(Object.keys(files).sort().map(name => [name, digest(files[name])])));
}

async function lifecycle(context, adapter, originalBytes) {
  const identity = context.identity;
  const binding = {repository: identity.repository, merge_sha: identity.merge_sha,
    run_id: identity.run_id, package: identity.package, version: identity.version};
  const ref = artifact => ({id: artifact.id, digest: artifact.digest});
  const validateArtifact = artifact => {
    requireThat(artifact && !artifact.expired && artifact.repository === identity.repository
      && artifact.run_id === identity.run_id && artifact.head_sha === identity.merge_sha
      && artifact.workflow_sha === identity.workflows.coordinator.sha
      && Number.isSafeInteger(artifact.attempt) && artifact.attempt > 0
      && artifact.attempt <= context.attempt && artifactDigest(artifact.files) === artifact.digest,
    "Missing, expired, foreign or damaged artifact evidence");
    const record = JSON.parse(artifact.files["record.json"]);
    requireThat(record.schema === schema && equal(record.identity, identity)
      && record.attempt === artifact.attempt, "Receipt identity/revision mismatch");
    return record;
  };
  const load = async reference => {
    const artifact = await adapter.readArtifact(reference.id);
    validateArtifact(artifact);
    requireThat(equal(ref(artifact), reference), "Immutable artifact reference mismatch");
    return artifact;
  };
  const find = async kind => {
    const matches = (await adapter.listArtifacts()).filter(a => a.name === `prototype-${kind}`);
    requireThat(matches.length <= 1, "Duplicate receipt artifacts");
    if (!matches.length) return null;
    return load(ref(matches[0]));
  };
  const put = async (kind, fields, files = {}) => {
    const record = {schema, kind, identity, attempt: context.attempt, ...fields};
    const artifact = await adapter.uploadArtifact(`prototype-${kind}`, {
      ...files, "record.json": json(record),
    }, context);
    requireThat(artifact.id > 0, "Upload did not return an immutable artifact ID");
    validateArtifact(artifact);
    return load(ref(artifact));
  };
  let original;
  const stage = async (kind, previous) => {
    const artifact = await find(kind);
    if (artifact) {
      const record = validateArtifact(artifact);
      requireThat(record.kind === kind && equal(record.original, ref(original))
        && equal(record.previous, ref(previous)), "Broken receipt chain");
    }
    return artifact;
  };
  const receipt = (kind, previous, fields, files) =>
    put(kind, {original: ref(original), previous: ref(previous), ...fields}, files);
  const verifyStatement = (proof, hexDigest, sbom) => {
    // adapter.verifyAttestation models cryptographic/certificate verification.
    // Reading unverified statement JSON must never satisfy this boundary.
    const {statement, signer, source} = proof;
    requireThat(proof.verified === true && statement?._type === "https://in-toto.io/Statement/v1"
      && statement.predicateType === predicateType && equal(statement.predicate, JSON.parse(sbom))
      && equal(statement.subject, [{name: `${identity.package}-${identity.version}.tar`,
        digest: {sha256: hexDigest}}])
      && equal(signer, identity.workflows.signer)
      && equal(source, {repository: identity.repository, sha: identity.merge_sha,
        caller: identity.workflows.caller, coordinator: identity.workflows.coordinator}),
    "Attestation signature, signer, subject, predicate or source mismatch");
  };
  try {
    requireThat(context.event === "trusted-merged-release" && context.mode === "hex"
      && context.root === "." && equal(context.eligiblePackages, [identity.package])
      && context.nativeExecution === "fixture-only"
      && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(identity.repository)
      && Number.isSafeInteger(identity.run_id) && identity.run_id > 0
      && Number.isSafeInteger(context.attempt) && context.attempt > 0
      && /^[a-z][a-z0-9_]*$/.test(identity.package)
      && /^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$/.test(identity.version)
      && /^[0-9a-f]{40}$/.test(identity.merge_sha)
      && Object.keys(identity.workflows).sort().join() === "caller,coordinator,signer"
      && Object.values(identity.workflows).every(w =>
        /^\.github\/workflows\/[a-z0-9_-]+\.yml$/.test(w.path) && /^[0-9a-f]{40}$/.test(w.sha))
      && /^[A-Za-z0-9][A-Za-z0-9._+-]*$/.test(identity.tag),
    "Unsupported or untrusted pilot selection");
    requireThat(context.qualification === "success", "Missing native/SBOM qualification");
    requireThat(equal(await adapter.reservation(), binding), "Untrusted publication reservation");
    // Provisional trusted job-history evidence, NOT absence of a local receipt.
    // No production source for this negative evidence is claimed by this fixture.
    const neverStarted = await adapter.writerNeverStarted(binding);
    original = await find("original");
    if (!original) {
      requireThat(neverStarted, "Lost original artifact after a native attempt");
      requireThat((await adapter.listArtifacts()).length === 0, "Lost original artifact");
      requireThat(Buffer.isBuffer(originalBytes), "Missing retained original SBOM");
      const document = JSON.parse(originalBytes);
      requireThat(document.bomFormat === "CycloneDX" && document.specVersion === "1.6"
        && document.metadata?.component?.name === identity.package
        && document.metadata.component.version === identity.version
        && digest(originalBytes) === identity.sbom_sha256, "Invalid original SBOM binding");
      original = await put("original", {}, {"package.cdx.json": originalBytes});
    }
    const sbom = original.files["package.cdx.json"];
    requireThat(digest(sbom) === identity.sbom_sha256
      && validateArtifact(original).kind === "original", "Original SBOM digest mismatch");
    await adapter.checkpoint("after-upload");

    let intent = await stage("intent", original);
    let publication = intent && await stage("publication", intent);
    if (!publication) {
      // An existing intent with no receipt includes a lost reply after acceptance.
      // Do not infer ownership from registry presence, logs or command exit status.
      if (intent) throw new Error("Uncertain publication; manual reconciliation required");
      requireThat(neverStarted, "Lost intent receipt; manual reconciliation required");
      requireThat(await adapter.versionAbsent(binding), "Pre-existing Hex version has no publication ownership");
      intent = await receipt("intent", original, {invocation: randomUUID()});
      const invocation = {...binding, nonce: validateArtifact(intent).invocation};
      const native = await adapter.publishOnce(invocation);
      publication = await receipt("publication", intent, {native});
    }
    const native = validateArtifact(publication).native;
    const invocation = {...binding, nonce: validateArtifact(intent).invocation};
    requireThat(native?.schema === "fixture.native-publish/1" && equal(native.binding, invocation)
      && native.outcome === "published" && native.acceptance === "confirmed" && native.docs === true,
    "Unconfirmed native write; manual reconciliation required");
    await adapter.checkpoint("after-publication");

    let registry = await stage("registry", publication);
    if (!registry) {
      // Fixture-only adapter for A2's verified download contract. Real nested tar
      // parsing and its limits are exercised by sbomShellTests(), not simulated here.
      const hex = await adapter.verifiedHex(binding);
      requireThat(hex.package === identity.package && hex.version === identity.version && hex.docs === true
        && digest(hex.bytes) === hex.hex_sha256 && equal(hex.embeddedSbom, sbom),
      "Registry checksum, identity or embedded SBOM mismatch");
      registry = await receipt("registry", publication,
        {hex_sha256: hex.hex_sha256, sbom_sha256: digest(sbom)}, {"package.tar": hex.bytes});
    }
    // Re-load by immutable ID and independently recheck bytes at the signer boundary.
    const signerOriginal = await load(ref(original));
    const signerRegistry = await load(ref(registry));
    const evidence = validateArtifact(signerRegistry);
    requireThat(evidence.hex_sha256 === digest(signerRegistry.files["package.tar"])
      && evidence.sbom_sha256 === digest(signerOriginal.files["package.cdx.json"])
      && evidence.sbom_sha256 === identity.sbom_sha256, "Signer input digest mismatch");
    const verify = async proof => verifyStatement(await adapter.verifyAttestation(proof),
      evidence.hex_sha256, signerOriginal.files["package.cdx.json"]);
    let attestation = await stage("attestation", registry);
    if (!attestation) {
      const existing = await adapter.attestations(evidence.hex_sha256);
      requireThat(existing.length <= 1, "Ambiguous existing attestations");
      const proof = existing[0] || await adapter.sign({
        job: structuredClone(signerJob), subject: signerRegistry.files["package.tar"],
        sbom: signerOriginal.files["package.cdx.json"], binding: identity,
      });
      await verify(proof);
      await adapter.checkpoint("after-signing");
      attestation = await receipt("attestation", registry, {hex_sha256: evidence.hex_sha256},
        {"proof.json": json(proof)});
    }
    requireThat(validateArtifact(attestation).hex_sha256 === evidence.hex_sha256, "Attestation receipt digest mismatch");
    await verify(JSON.parse(attestation.files["proof.json"]));
    await adapter.reconcileTag(identity.tag, identity.merge_sha);
    await adapter.checkpoint("after-tagging");
    await adapter.reconcileRelease(identity.tag, `${identity.tag}.cdx.json`, sbom);
    let finished = await stage("finished", attestation);
    if (!finished) finished = await receipt("finished", attestation, {complete: true});
    requireThat(validateArtifact(finished).complete === true, "Incomplete final receipt");
    await adapter.status("success");
    return {complete: true, preparation_eligible: true, original: ref(original), final: ref(finished)};
  } catch (error) {
    await adapter.status("failure");
    throw error;
  }
}

module.exports = {lifecycle, signerJob, digest, artifactDigest};
