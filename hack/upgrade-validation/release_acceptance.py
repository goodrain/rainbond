#!/usr/bin/env python3
"""Execute a bound release acceptance; incomplete execution never emits a green child."""
import sys
sys.dont_write_bytecode = True
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / 'cnb-release'))
sys.path.insert(0, str(ROOT.parent / 'release'))

CHECKS = ('network_isolated', 'cold_cache', 'install_passed', 'upgrade_passed',
          'source_build_push_pull_http_passed', 'rollback_passed', 'negative_cases_passed',
          'active_environment_persisted', 'frozen_requests_preserved', 'environment_switch_verified')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate_host(environment, architecture, system, machine):
    require(environment.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and environment.get('GITHUB_REPOSITORY') == 'goodrain/rainbond'
            and environment.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
            and environment.get('GITHUB_REF') == 'refs/heads/main',
            'only the dedicated official main hosted dispatch is supported')
    require(system == 'Linux' and architecture in ('amd64', 'arm64')
            and {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(machine) == architecture,
            'a native Linux runner for the requested architecture is required')


def validate_resources(cpu, memory, disk):
    require(cpu >= 4 and memory >= 12 * 1024**3 and disk >= 35 * 1024**3,
            'at least 4 CPU, 12 GiB memory and 35 GiB free disk are required')


def validate_measurements(value):
    require(isinstance(value, dict) and value.get('ready') is True
            and value.get('platform_deployed') is True
            and all(value.get(key) is True for key in CHECKS),
            'all real deployment, business, recovery and environment checks must pass')
    require(all(value.get(key, False) is False for key in
                ('test_only', 'fixture_only', 'execution_test_only')),
            'test consumer evidence cannot authorize deployment')


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def fresh_output(value):
    output = Path(value).absolute()
    require(not any(p.is_symlink() for p in (output, *output.parents)), 'symlink output rejected')
    require(not output.exists(), 'refusing pre-existing acceptance output')
    output.mkdir(mode=0o700, parents=True)
    return output


def verify_continuation(value, descriptor_ref, expected, reader):
    import continuation_contract as contract
    consumers = value.get('native_consumers')
    require(isinstance(consumers, dict) and set(consumers) == {'amd64', 'arm64'},
            'both original native package consumers required')
    for architecture, consumer in consumers.items():
        producer = consumer.get('producer')
        contract.validate_identity(producer)
        require(producer['repository'] == 'goodrain/rainbond'
                and producer['workflow_path'] == '.github/workflows/cnb-offline-continuation.yml'
                and producer['source_sha'] == expected['source_commits']['rainbond'],
                'package continuation workflow or source differs')
        records = reader.records(producer)
        require(records['run'].get('head_branch') == 'main'
                and records['run'].get('event') == 'workflow_dispatch', 'original continuation must be a main dispatch')
        contract.validate_jobs(records, producer, {architecture: consumer.get('job_id')}, final_parent=True)
        jobs = [row for row in records['jobs'] if row.get('id') == consumer['job_id']]
        require(len(jobs) == 1 and jobs[0].get('name') == 'offline-consume (' + architecture + ')',
                'actual native package consumer job differs')
        raw_ref = consumer.get('receipt')
        contract.validate_ref(raw_ref)
        raw = json.loads(reader.read(raw_ref))
        # These original consumers are tool/input verification only. Validate
        # their source without promoting them into actual deployment evidence.
        require(raw.get('kind') == 'rainbond-offline-native-consumer'
                and raw.get('architecture') == architecture and raw.get('fixture_only', False) is False
                and raw.get('platform_deployed') is False and raw.get('execution_test_only') is True
                and raw.get('offline_continuation_sha256') == descriptor_ref['sha256']
                and raw.get('original_online_manifest_sha256') == expected['cnb_manifest_sha256']
                and raw.get('original_lock_sha256') == expected['lock_sha256']
                and raw.get('platform_provenance_sha256') == expected['producer_file_sha256'],
                'original package consumer bytes or candidate binding differs')


def resolve_descriptor(encoded, reader, reference, expected):
    import acceptance_receipt
    import continuation_contract as contract
    import offline_wire
    origin = offline_wire.decode_ref(encoded)
    contract.validate_ref(origin)
    require(origin['kind'] == 'https' or origin.get('repository') == 'goodrain/rainbond',
            'original official package metadata required')
    value = json.loads(reader.read(origin))
    acceptance_receipt._not_fixture(value)
    require(value.get('schema_version') == 2
            and value.get('kind') == 'rainbond-offline-continuation-result'
            and value.get('state') == 'verified' and value.get('ready') is True,
            'verified original offline continuation result required')
    provenance = reference.get('offline_inputs', {}).get('platform', {}).get('provenance')
    require(value.get('original_platform_provenance') == provenance
            and value.get('original_platform_producer') == expected['candidate_producer'],
            'offline package producer differs from the candidate')
    descriptor_ref = value.get('offline_descriptor')
    contract.validate_ref(descriptor_ref)
    require(descriptor_ref['kind'] == 'https', 'original public offline descriptor required')
    descriptor = json.loads(reader.read(descriptor_ref))
    acceptance_receipt._not_fixture(descriptor)
    require(descriptor.get('kind') == 'rainbond-offline-continuation'
            and descriptor.get('mode') == 'production'
            and descriptor.get('roi_assets_test_only') is False
            and descriptor.get('release') == expected['version']
            and descriptor.get('original_online_manifest_sha256') == expected['cnb_manifest_sha256']
            and descriptor.get('original_lock_sha256') == expected['lock_sha256']
            and descriptor.get('platform_provenance_sha256') == expected['producer_file_sha256']
            and descriptor.get('original_platform_provenance') == provenance,
            'production package, CNB lock or original platform identity differs')
    verify_continuation(value, descriptor_ref, expected, reader)
    return origin, descriptor_ref, descriptor, value.get('acceptance_inputs_ref')


def load_assets(encoded, fallback, reader, args, folder, output, expected, environment):
    import continuation_contract as contract
    import offline_wire
    association_ref = offline_wire.decode_ref(encoded) if encoded else fallback
    contract.validate_ref(association_ref)
    require(association_ref['kind'] == 'https' or association_ref.get('repository') == 'goodrain/rainbond',
            'original reviewed acceptance asset association required')
    raw = reader.read(association_ref)
    association = output / 'acceptance-inputs.json'
    association.write_bytes(raw)
    asset_script = ROOT.parent / 'offline-acceptance-assets' / 'assets.py'
    require(asset_script.is_file() and not asset_script.is_symlink(),
            'reviewed local acceptance asset implementation is required')
    destination = output / 'assets'
    done = subprocess.run([sys.executable, str(asset_script), 'verify', '--producer-ref-ap', args.producer_ref_ap,
                           '--offline-set-ref-ap', args.offline_set_ref_ap, '--inputs', str(association),
                           '--architecture', args.architecture, '--current-folder', str(folder), '--output', str(destination)],
                          env=environment, capture_output=True, timeout=18000)
    require(done.returncode == 0, 'original asset closure did not verify; raw diagnostics withheld')
    path = destination / 'assets.json'
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 4 * 1024**2,
            'bounded original asset closure required')
    value = json.loads(path.read_bytes())
    require(value.get('complete') is True and value.get('platform_deployed') is False
            and value.get('candidate_producer') == expected['candidate_producer']
            and value.get('cnb_manifest_sha256') == expected['cnb_manifest_sha256']
            and value.get('lock_sha256') == expected['lock_sha256'], 'asset closure candidate binding differs')
    require(isinstance(value.get('materialized'), dict), 'materialized verified assets required')
    return value


def load_negative_inputs(encoded, reader, args, output, expected, environment):
    if not encoded:
        return None
    import continuation_contract as contract
    import offline_wire
    reference = offline_wire.decode_ref(encoded)
    contract.validate_ref(reference)
    require(reference['kind'] == 'https' or reference.get('repository') == 'goodrain/rainbond',
            'original reviewed supplemental asset association required')
    source = output / 'negative-inputs.json'
    source.write_bytes(reader.read(reference))
    script = ROOT.parent / 'offline-acceptance-assets' / 'negative_assets.py'
    require(script.is_file() and not script.is_symlink(), 'reviewed supplemental verifier source required')
    destination = output / 'negative-assets'
    done = subprocess.run([sys.executable, str(script), 'verify', '--producer-ref-ap', args.producer_ref_ap,
                           '--inputs', str(source), '--architecture', args.architecture, '--output', str(destination)],
                          env=environment, capture_output=True, timeout=18000)
    require(done.returncode == 0, 'supplemental input closure failed; raw details withheld')
    path = destination / 'negative-assets.json'
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 4*1024**2,
            'bounded original supplemental metadata required')
    value = json.loads(path.read_bytes())
    require(value.get('kind') == 'rainbond-offline-negative-inputs' and value.get('closure_only') is True
            and value.get('platform_deployed') is False and value.get('architecture') == args.architecture
            and all(value.get(key) == item for key, item in expected.items()), 'supplemental inputs use another candidate')
    return value


def validate_observation_files(paths, directory):
    require(isinstance(paths, list) and 0 < len(paths) <= 63, 'bounded actual runtime observations required')
    base = directory.absolute()
    seen = set()
    for value in paths:
        path = Path(value).absolute()
        require(base in path.parents and path.suffix == '.json' and str(path) not in seen
                and not any(p.is_symlink() for p in (path, *path.parents))
                and path.is_file() and 0 < path.stat().st_size <= 4 * 1024**2,
                'original runtime JSON must stay inside the evidence directory')
        require(isinstance(json.loads(path.read_bytes()), dict), 'runtime JSON object required')
        seen.add(str(path))
    require(str(base / 'runtime-result.json') in seen, 'actual original runtime result required')
    return json.loads((base / 'runtime-result.json').read_bytes())


def run_prepared_runtime(args, expected, assets, entrypoints, folder, output, environment):
    """Keep all authenticated preparation outside the platform network namespace."""
    import business_scenarios as business
    import isolated_container as container
    prepared = business.prepare_business(args.architecture, expected, assets['materialized'],
                                          output / 'evidence' / 'business', environment=environment)
    try:
        context = container.prepare_container(args.architecture, expected, output / 'container-tools', environment=environment)
        payload = {'folder': str(folder), 'architecture': args.architecture, 'expected': expected,
                   'output': str(output / 'evidence'), 'assets': assets, 'entrypoints': entrypoints,
                   'business_context': prepared}
        return container.run_in_container(context, payload)
    finally:
        business.cleanup_business(prepared, environment=environment)


def execute(args, *, environment=None):
    environment = dict(os.environ) if environment is None else environment
    validate_host(environment, args.architecture, platform.system(), platform.machine())
    memory = int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                      if line.startswith('MemTotal:'))) * 1024
    validate_resources(os.cpu_count() or 0, memory, shutil.disk_usage(Path(args.output).parent).free)
    output = fresh_output(args.output)
    stage = 'candidate-metadata'
    try:
        import isolated_container
        isolated_container.validate_source(ROOT.parents[1], environment.get('GITHUB_SHA'))
        import acceptance_receipt
        import offline_consumer
        import offline_inputs
        reader = offline_inputs.Resolver(output / 'metadata', environment)
        reference, proof, expected = acceptance_receipt.load_candidate(args.producer_ref_ap, reader)
        identity = acceptance_receipt.identity(environment)
        require(expected['version'] == args.version
                and identity['source_sha'] == expected['source_commits']['rainbond'],
                'dispatch source and version must equal the exact candidate')
        acceptance_receipt._run(identity, reader)
        stage = 'original-candidate-entrypoints'
        import release_entrypoints
        entrypoint_directory = output / 'entrypoints'
        entrypoint_manifest = release_entrypoints.fetch_from_verified(reference, proof, reader, entrypoint_directory)
        entrypoint_hash = hashlib.sha256((entrypoint_directory / 'entrypoints.json').read_bytes()).hexdigest()
        require(entrypoint_hash == expected['entrypoints_sha256'], 'original candidate entrypoint bytes changed')
        entrypoints = {'directory': str(entrypoint_directory), 'manifest': entrypoint_manifest, 'sha256': entrypoint_hash}
        stage = 'package-metadata'
        origin, descriptor_ref, descriptor, assets_ref = resolve_descriptor(args.offline_set_ref_ap, reader, reference, expected)
        stage = 'materialize-original-packages'
        # This helper verifies/downloads the complete folder. Its tool-only
        # receipt is never promoted to an actual deployment result.
        offline_consumer.consume(descriptor_ref, args.architecture, output / 'materials', resolver=reader)
        folder = output / 'materials' / 'native' / 'folder' / (descriptor['platform_tag'] + '-' + args.architecture)
        require(folder.is_dir() and not folder.is_symlink(), 'verified complete package folder absent')
        stage = 'acceptance-asset-closure'
        assets = load_assets(args.acceptance_inputs_ref_ap, assets_ref, reader, args, folder, output, expected, environment)
        negative = load_negative_inputs(args.negative_inputs_ref_ap, reader, args, output, expected, environment)
        if negative is not None:
            assets['negative_inputs'] = negative
        stage = 'actual-disconnected-runtime'
        measurements = run_prepared_runtime(args, {**expected, 'platform_images': proof['images']},
                                            assets, entrypoints, folder, output, environment)
        write_json(output / 'runtime-result.json', measurements)
        validate_measurements(measurements)
        original_runtime = validate_observation_files(measurements.get('evidence_paths'), output / 'evidence')
        acceptance_receipt._runtime(original_runtime, {**measurements, 'producer': identity}, expected, args.architecture)
        stage = 'unsealed-receipt'
        package = {'schema_version': 1, 'kind': 'rainbond-release-package-set',
                   **expected, 'producer': identity, 'architecture': args.architecture,
                   'offline_result_ref': origin, 'offline_descriptor_ref': descriptor_ref,
                   'packages': measurements.get('packages', [])}
        require(package['packages'], 'actual imported package inventory required')
        write_json(output / 'package-set.json', package)
        child = {'schema_version': 1, 'kind': 'rainbond-disconnected-release-acceptance',
                 **expected, 'producer': identity, 'architecture': args.architecture,
                 'platform_deployed': True, 'ready': True, 'test_only': False,
                 **{key: measurements[key] for key in CHECKS}}
        # seal resolves original uploaded package/evidence artifact IDs; no
        # synthetic file_ref or self-referencing artifact is constructed here.
        write_json(output / 'child-draft.json', child)
        return output
    except Exception:
        write_json(output / 'failure.json', {'schema_version': 1, 'kind': 'rainbond-release-acceptance-failure',
                                            'ready': False, 'stage': stage, 'architecture': args.architecture,
                                            'error': 'acceptance incomplete; raw logs and connection details withheld'})
        raise


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('assemble', 'seal', 'bind'):
        import acceptance_receipt
        return acceptance_receipt.main(argv)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['run'])
    parser.add_argument('--version', required=True)
    parser.add_argument('--producer-ref-ap', required=True)
    parser.add_argument('--offline-set-ref-ap', required=True,
                        help='Immutable typed ref to original verified continuation-result.json')
    parser.add_argument('--acceptance-inputs-ref-ap', default='',
                        help='Original immutable asset association; otherwise use result.acceptance_inputs_ref')
    parser.add_argument('--negative-inputs-ref-ap', default='', help='Optional original signed negative-case input association')
    parser.add_argument('--architecture', choices=['amd64', 'arm64'], required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    execute(args)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print('Release acceptance failed closed; inspect structured failure evidence.', file=sys.stderr)
        raise SystemExit(1) from None
