"""Apply a verified, service-scoped offline import update to an existing MICE."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime

from deployment_bundle import prepare_temporary_storage, update_env


def run(args):
    subprocess.run([str(x) for x in args], check=True,
                   env={**os.environ, 'COMPOSE_PARALLEL_LIMIT': '1'})


def revision_changes(services):
    names = {'mice-runtime': 'RUNTIME', 'mice-nginx': 'NGINX', 'mice-neural': 'NEURAL',
             'mice-parser': 'PARSER', 'mice-ocr': 'OCR', 'mice-surya': 'SURYA',
             'mice-semantic': 'SEMANTIC', 'mice-training': 'TRAINING'}
    return {'MICE_' + names[image.rsplit(':', 1)[0]] + '_REVISION': image.rsplit(':', 1)[1]
            for image in services.values()}


def verify_running(base, expected, revision):
    ids = subprocess.check_output(base + ['ps', '-q'], text=True).split()
    if not ids:
        raise ValueError('No running containers after update')
    containers = json.loads(subprocess.check_output(['docker', 'inspect'] + ids))
    for service, tag in expected.items():
        rows = [c for c in containers if c['Config']['Labels'].get('com.docker.compose.service') == service]
        if not rows:
            raise ValueError('Missing running service: ' + service)
        for row in rows:
            labels = row['Config']['Labels']
            if (row['Config']['Image'] != tag or labels.get('org.opencontainers.image.revision') != revision
                    or not row['State']['Running']
                    or row['State'].get('Health', {}).get('Status', 'healthy') != 'healthy'):
                raise ValueError('Running container verification failed: ' + service)
        print(service + ': verified ' + tag, flush=True)


def verify_images(metadata):
    for tag in metadata['services'].values():
        image = json.loads(subprocess.check_output(['docker', 'image', 'inspect', tag]))[0]
        revision = image.get('Config', {}).get('Labels', {}) or {}
        if revision.get('org.opencontainers.image.revision') != metadata['revision']:
            raise ValueError('Wrong image revision: ' + tag)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--web-container', default='mice-web-1')
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('Run as root')
    os.umask(0o077)
    bundle = Path(__file__).resolve().parents[1]
    checksums = json.loads((bundle / 'checksums.json').read_text())
    for name, expected in checksums.items():
        path = bundle / name
        if path.is_symlink() or not path.is_file() or '..' in Path(name).parts or Path(name).is_absolute():
            raise ValueError('Unsafe/missing update file: ' + name)
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise ValueError('Checksum mismatch: ' + name)
    metadata = json.loads((bundle / 'update.json').read_text())
    print('SHA-256 verified; target revision: ' + metadata['revision'], flush=True)
    web = json.loads(subprocess.check_output(['docker', 'inspect', args.web_container]))[0]
    labels = web['Config']['Labels']
    directory = Path(labels['com.docker.compose.project.working_dir'])
    project = labels['com.docker.compose.project']
    files = [Path(p) for p in labels['com.docker.compose.project.config_files'].split(',')]
    files = [p if p.is_absolute() else directory / p for p in files]
    env = Path(labels.get('com.docker.compose.project.environment_file') or directory / '.env')
    if not env.is_absolute():
        env = directory / env
    base = ['docker', 'compose', '--project-directory', str(directory), '--env-file', str(env), '-p', project]
    for path in files:
        base += ['-f', str(path)]
    config = json.loads(subprocess.check_output(base + ['--profile', '*', 'config', '--format', 'json']))
    # A revision variable is shared by all services using the same repository.
    # Pin inactive services to their existing image so a later normal Compose
    # command cannot silently update optional profiles outside this operation.
    images_by_repo = {image.rsplit(':', 1)[0]: image for image in metadata['services'].values()}
    ids = subprocess.check_output(['docker', 'ps', '-q', '--filter',
        'label=com.docker.compose.project=' + project], text=True).split()
    containers = json.loads(subprocess.check_output(['docker', 'inspect'] + ids))
    active = {c['Config']['Labels']['com.docker.compose.service'] for c in containers}
    for c in containers:
        service = c['Config']['Labels']['com.docker.compose.service']
        if service in metadata['services']:
            print(service + ': ' + c['Config']['Image'] + ' -> ' + metadata['services'][service], flush=True)
    if not {'web', 'neural', 'frontend'} <= active:
        raise ValueError('Expected existing running web, neural and frontend; no profiles will be started')
    # Keep production volumes, paths, secrets and published ports unchanged.
    overlay = {'services': {}, 'volumes': {}}
    for service, spec in config['services'].items():
        image = spec.get('image', '')
        if image.rsplit(':', 1)[0] in images_by_repo:
            overlay['services'][service] = {'image': image}
    for service, image in metadata['services'].items():
        overlay['services'][service] = {'image': image}
    overlay['services']['web']['mem_limit'] = max(2 * 1024 ** 3, int(config['services']['web']['mem_limit']))
    recreate = list(metadata['services'])
    for service, volume in (('web', 'web-tmp'), ('frontend', 'frontend-tmp')):
        mounts = config['services'][service].get('volumes', [])
        current = next((m for m in mounts if m['target'] == '/tmp'), None)
        if current:
            spec = config.get('volumes', {}).get(current.get('source'), {})
            if spec.get('driver_opts', {}).get('device') != '/var/tmp/mice/' + volume:
                raise ValueError('Nonstandard /tmp mount; review manually: ' + service)
        else:
            overlay['services'].setdefault(service, {})['volumes'] = [
                {'type': 'volume', 'source': volume, 'target': '/tmp', 'volume': {'nocopy': True}}]
            overlay['volumes'][volume] = {'driver': 'local', 'driver_opts': {
                'type': 'none', 'device': '/var/tmp/mice/' + volume, 'o': 'bind,noexec,nosuid,nodev'}}
            if service == 'frontend' and service not in recreate:
                recreate.append(service)
        # A previous RAM-backed /tmp cannot coexist with the new volume.
        if any(str(t).startswith('/tmp:') or t == '/tmp' for t in config['services'][service].get('tmpfs', [])):
            raise ValueError('Existing tmpfs /tmp requires removing that entry from original Compose first: ' + service)
    print('Validated payload; affected services:', ', '.join(recreate))
    override = directory / ('compose.import-' + metadata['revision'][:12] + '.json')
    if override.exists():
        raise ValueError('Update already prepared; inspect existing override before retry')
    if args.check_only:
        return
    backup = directory / ('backup-import-update-' + datetime.now().strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(mode=0o700)
    for index, path in enumerate([env] + files):
        (backup / (str(index) + '-' + path.name)).write_bytes(path.read_bytes())
    (backup / 'deployment.json').write_text(json.dumps({'files': [str(p) for p in files],
        'env': str(env), 'images': {s: config['services'][s]['image'] for s in recreate}}, indent=2))
    print('Configuration backup: ' + str(backup), flush=True)
    prepare_temporary_storage()
    print('Loading images...', flush=True)
    run(['docker', 'load', '-i', bundle / 'images.tar'])
    verify_images(metadata)
    override.write_text(json.dumps(overlay, indent=2) + '\n')
    command = base + ['-f', str(override)]
    run(command + ['config', '--quiet'])
    update_env(env, {**revision_changes(metadata['services']),
                     'COMPOSE_FILE': ':'.join(str(p) for p in files + [override]),
                     'MICE_WEB_MEMORY': str(overlay['services']['web']['mem_limit'])})
    for service in recreate:
        print('Updating service: ' + service, flush=True)
        run(command + ['up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                       '--wait', '--wait-timeout', '180', service])
    verify_running(command, metadata['services'], metadata['revision'])
    print('Update complete. Configuration backup:', backup)
    print('No models imported, no migrations, no data restore. Existing DEAD jobs require explicit retry.')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit('UPDATE FAILED: ' + str(exc))