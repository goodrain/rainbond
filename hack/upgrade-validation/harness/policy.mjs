export const roles = ['rbd-api', 'rbd-app-ui', 'rbd-chaos', 'rbd-mq', 'rbd-worker'];
export function validateImages(images) {
  if (!images || Object.keys(images).sort().join() !== [...roles].sort().join()) throw Error('exact official five-role upgrade map required');
  for (const ref of Object.values(images)) if (!/^[a-z0-9][a-z0-9./_-]*:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}$/.test(ref)) throw Error('candidate requires exact tag and digest');
  return images;
}
export function expectedVersion(saved, policy, arch, hard = false) {
  if (!Array.isArray(policy.supported_architectures) || !policy.supported_architectures.includes(arch)) return {kind:'unsupported'};
  const available = policy.available_versions;
  if (!Array.isArray(available) || !Array.isArray(policy.allowed_versions)) throw Error('actual availability and allow policy required');
  if (available.includes(saved)) return policy.allowed_versions.includes(saved) ? {kind:'retained', version:saved} : {kind:'blocked', reason:'disabled'};
  if (hard) return {kind:'blocked', reason:'project-constraint'};
  if (policy.runtime_state !== 'verified' || !policy.runtime_identity) return {kind:'blocked', reason:'runtime-unverified'};
  const version = policy.default_version;
  if (!version || !available.includes(version) || !policy.allowed_versions.includes(version)) return {kind:'blocked', reason:'no-allowed-default'};
  return {kind:'fallback', version};
}
