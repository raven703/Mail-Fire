"""Offline, configuration-only MICE deployment transfer (Python stdlib only)."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import sys

HERE = Path(__file__).resolve().parents[1]
CORE_SECRETS = ('DJANGO_SECRET_KEY', 'MICE_DB_PASSWORD', 'MICE_RABBIT_PASSWORD', 'ADMIN_PASSWORD')
LANDLOCK_ENV = 'MICE_LANDLOCK_ALLOW_FALLBACK'
LANDLOCK_SERVICES = ('parser', 'ocr-parser', 'ocr-surya')
PRODUCTION_OVERRIDES = ('DJANGO_ALLOWED_HOSTS', 'MICE_COOKIE_SECURE',
                        'MICE_WEB_MEMORY',
                        'MICE_FRONTEND_HOST', 'MICE_FRONTEND_PORT',
                        'MICE_SMTP_PUBLISHED_HOST', 'MICE_SMTP_PUBLISHED_PORT')


def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def capture(args):
    return subprocess.check_output([str(x) for x in args], text=True)


def inspect(kind, name):
    return json.loads(capture(['docker', kind, 'inspect', name]))[0]


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(block)
    return value.hexdigest()


def private_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    path.chmod(0o600)


def compose(directory, project, env=None):
    return ['docker', 'compose', '--ansi', 'never', '--project-directory', directory,
            '--env-file', env or directory / '.env', '-p', project, '-f', directory / 'compose.yaml']


def is_relative_to(path, parent):
    """Path containment without requiring Python 3.9 (Astra Linux 3.7)."""
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def unlink_if_exists(path):
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def copy_asset(source, target):
    """Keep modes, timestamps, numeric ownership and internal relative symlinks."""
    source = source.resolve()
    if source.is_dir():
        for entry in source.rglob('*'):
            if entry.is_symlink():
                if os.path.isabs(os.readlink(entry)) or not is_relative_to(entry.resolve(), source):
                    raise ValueError('Materialize external/absolute symlink before export: ' + str(entry))
            elif not entry.is_dir() and not entry.is_file():
                raise ValueError('Special file in asset: ' + str(entry))
    elif not source.is_file():
        raise ValueError('Not a regular asset: ' + str(source))
    target.parent.mkdir(parents=True, exist_ok=True)
    run(['cp', '-a', '--', source, target])


class RunningImageMismatch(ValueError):
    def __init__(self, services):
        self.services = sorted(services)
        super().__init__('Running image differs from Compose tag: ' + ', '.join(self.services))


def checked_images(config, containers):
    """Use exact local tags and verify they still identify the deployed images."""
    images = {}
    revisions = {}
    for service in config['services'].values():
        tag = service['image']
        if tag in images:
            continue
        image = inspect('image', tag)
        images[tag] = image['Id']
        revisions[tag] = (image['Config'].get('Labels') or {}).get('org.opencontainers.image.revision', '')
    stale = set()
    for container in containers:
        name = container['Config']['Labels']['com.docker.compose.service']
        if name not in config['services']:
            raise ValueError('Unrecognized running service: ' + name)
        tag = config['services'][name]['image']
        if container['Image'] != images[tag]:
            stale.add(name)
    if stale:
        raise RunningImageMismatch(stale)
    return images, revisions


def running_containers(project):
    ids = capture(['docker', 'ps', '-q', '--filter',
                   'label=com.docker.compose.project=' + project]).split()
    if not ids:
        return []
    return [container for container in json.loads(capture(['docker', 'inspect', *ids]))
            if container['State']['Running']]


def check_source(working, config, revisions):
    """Host-only changes need no rebuild; web and static code must be current."""
    for service, paths in (
        ('web', ['app', 'mice', 'identity', 'records', 'pipeline', 'policy_engine',
                 'templates', 'static', 'config', 'manage.py', 'pyproject.toml',
                 'scripts/native_resource_probe.sh']),
        ('frontend', ['static', 'config/nginx.django.conf']),
    ):
        revision = revisions[config['services'][service]['image']]
        if not re.fullmatch(r'[0-9a-f]{40,64}', revision):
            raise ValueError('Missing source revision: ' + service)
        run(['git', '-c', 'safe.directory=' + str(working), '-C', working,
             'diff', '--quiet', revision, '--', *paths])


def parameterize_landlock(config, changes):
    """Never carry source approval of reduced isolation to a new server."""
    changes[LANDLOCK_ENV] = 'false'
    for name in LANDLOCK_SERVICES:
        if name in config['services']:
            config['services'][name].setdefault('environment', {})[LANDLOCK_ENV] = (
                '${MICE_LANDLOCK_ALLOW_FALLBACK:-false}')


def choose_landlock_policy(args):
    """Explicit destination administrator decision; default to full isolation."""
    if any(item.split('=', 1)[0].strip() == LANDLOCK_ENV for item in args.set):
        raise ValueError('Use --allow-landlock-fallback instead of --set ' + LANDLOCK_ENV)
    warning = ('WARNING: reduced filesystem isolation if Landlock is unavailable. '
               'For trusted synthetic tests only; production mail requires separate security approval.')
    if getattr(args, 'allow_landlock_fallback', False):
        print(warning, file=sys.stderr)
        return 'true'
    if not sys.stdin.isatty():
        return 'false'
    print(warning, file=sys.stderr)
    while True:
        answer = input('Allow Astra Linux compatibility mode (Landlock fallback)? [yes/NO]: ').strip().lower()
        if answer == 'yes':
            return 'true'
        if answer in ('', 'n', 'no'):
            return 'false'
        print('Enter yes to explicitly approve, or no to keep full isolation.')


def export(args):
    web = inspect('container', args.container)
    labels = web['Config']['Labels']
    project = labels['com.docker.compose.project']
    working = Path(labels['com.docker.compose.project.working_dir'])
    env = Path(args.env or labels.get('com.docker.compose.project.environment_file') or working / '.env')
    if not env.is_absolute():
        env = working / env
    if not env.is_file():
        raise ValueError('Source .env not found; specify --env')
    command = ['docker', 'compose', '--project-directory', working, '--env-file', env, '-p', project]
    for filename in labels['com.docker.compose.project.config_files'].split(','):
        command += ['-f', working / filename]
    config = json.loads(capture(command + ['--profile', '*', 'config', '--format', 'json']))
    # Older source .env files may retain 512m. A portable installation must
    # support package inspection without inheriting that obsolete limit.
    web_memory = config['services']['web'].get('mem_limit', 0)
    if str(web_memory).isdigit() and int(web_memory) < 2 * 1024 ** 3:
        config['services']['web']['mem_limit'] = 2 * 1024 ** 3
    environment = dict(line.split('=', 1) for line in capture(command + ['config', '--environment']).splitlines() if '=' in line)
    profiles = [x for x in environment.get('COMPOSE_PROFILES', '').split(',') if x]
    if not web['State']['Running']:
        raise ValueError('Source web container must be running')
    output = Path(args.output).resolve()
    if output.exists():
        raise ValueError('Refusing to overwrite archive: ' + str(output))
    running = running_containers(project)
    try:
        images, revisions = checked_images(config, running)
    except RunningImageMismatch as mismatch:
        if not args.offer_image_update:
            raise
        print(mismatch, file=sys.stderr)
        try:
            answer = input('Recreate the listed services and continue export? [yes/NO] ').strip().lower()
        except EOFError:
            answer = ''
        if answer not in ('y', 'yes'):
            raise SystemExit('Export cancelled.') from None
        run(command + ['--profile', '*', 'up', '--no-deps', '--no-build', '--pull', 'never',
                       '--force-recreate', '--wait', '--wait-timeout', '300', *mismatch.services])
        running = running_containers(project)
        images, revisions = checked_images(config, running)
        web_name = web['Name']
        web = next((container for container in running if container['Name'] == web_name), None)
        if web is None:
            raise ValueError('Source web container must be running')
    if args.with_images:
        check_source(working, config, revisions)
    active = {d['Config']['Labels']['com.docker.compose.service'] for d in running}
    for service in active:
        for profile in config['services'][service].get('profiles', []):
            if profile not in profiles:
                profiles.append(profile)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.mice-deployment-', dir=output.parent) as temp:
        stage = Path(temp)
        (stage / 'scripts').mkdir()
        for filename in ('deployment_bundle.py', 'deployment_database.py'):
            shutil.copy2(HERE / 'scripts' / filename, stage / 'scripts' / filename)
        for filename in ('install-deployment.sh', 'install.sh', 'transfer-install') if args.with_images else ('install-deployment.sh',):
            shutil.copy2(HERE / filename, stage / filename)
        documentation = 'PRODUCTION-TRANSFER.md' if args.with_images else 'DEPLOYMENT-TRANSFER.md'
        shutil.copy2(HERE / 'docs' / documentation, stage / 'README.md')
        shutil.copyfile(env, stage / '.env')
        (stage / '.env').chmod(0o600)
        assets = {}
        def asset(source, relative=None):
            path = Path(source).resolve()
            key = str(path)
            if key not in assets:
                # Horizon normally resides inside the neural model directory.
                for parent, destination in assets.items():
                    if is_relative_to(path, Path(parent)):
                        return destination + '/' + path.relative_to(parent).as_posix()
                relative = relative or 'assets/mount-' + str(len(assets)).zfill(3)
                if (stage / relative).exists():
                    raise ValueError('Two different bind sources map to: ' + relative)
                copy_asset(path, stage / relative)
                assets[key] = './' + relative
            return assets[key]
        for section in ('configs', 'secrets'):
            for spec in config.get(section, {}).values():
                if 'file' in spec:
                    spec['file'] = asset(spec['file'])
                if spec.get('external') or 'environment' in spec:
                    raise ValueError('External config/secret must be materialized before export')
        # Never transfer any named volume (DB, queues, scheduler, metrics, IPC).
        for name, spec in config.get('volumes', {}).items():
            if name in ('beat', 'postgres', 'postgres-locales', 'rabbitmq', 'resources', 'surya-ipc') and spec.get('external') and not spec.get('driver_opts'):
                spec.pop('external')
            if name in ('web-tmp', 'frontend-tmp') and spec.get('driver_opts', {}).get('device') == '/var/tmp/mice/' + name:
                spec['name'] = '${COMPOSE_PROJECT_NAME}_' + name
                continue
            if spec.get('external') or spec.get('driver_opts'):
                raise ValueError('Review nonstandard volume before export: ' + name)
            spec['name'] = '${COMPOSE_PROJECT_NAME}_' + name
        for name, spec in config.get('networks', {}).items():
            if spec.get('external'):
                raise ValueError('External network requires explicit production provisioning: ' + name)
            spec['name'] = '${COMPOSE_PROJECT_NAME}_' + name
        empty_mounts = []
        model_paths = {'/opt/neural-models': 'data/base-models',
                       '/opt/horizon': 'data/base-models/horizon',
                       '/run/mice-smtp-tls': 'config/smtp-tls'}
        for name, service in config['services'].items():
            service.pop('build', None)
            service.pop('container_name', None)
            service['pull_policy'] = 'never'
            for mount in service.get('volumes', []):
                if mount['type'] != 'bind':
                    continue
                source = Path(mount['source'])
                # Intake directories can contain mail: create an EMPTY replacement.
                if mount['target'] == '/imports':
                    relative = 'data/import/inbox' if args.with_images else 'assets/empty-imports'
                    (stage / relative).mkdir(parents=True, exist_ok=True)
                    if source.exists():
                        (stage / relative).chmod(source.stat().st_mode & 0o7777)
                        if os.geteuid() == 0:
                            os.chown(stage / relative, source.stat().st_uid, source.stat().st_gid)
                    mount['source'] = './' + relative
                    empty_mounts.append(name + ':' + mount['target'])
                elif source.exists():
                    if args.with_images and mount['target'] not in model_paths:
                        raise ValueError('Review unexpected bind mount: ' + mount['target'])
                    mount['source'] = asset(source, model_paths.get(mount['target']) if args.with_images else None)
                elif name not in active and (not args.with_images or mount['target'] == '/run/mice-smtp-tls'):
                    relative = (model_paths.get(mount['target']) if args.with_images else None) or 'assets/empty-' + name + '-' + str(len(empty_mounts))
                    (stage / relative).mkdir(parents=True)
                    mount['source'] = './' + relative
                    empty_mounts.append(name + ':' + mount['target'])
                else:
                    raise ValueError('Missing active bind source: ' + str(source))
        if args.with_images:
            # Required base models are data, not a cache to recreate on production.
            for model in ('rubert', 'setfit', 'horizon'):
                path = stage / 'data/base-models' / model
                if not (path / 'config.json').is_file() or not any(
                    p.is_file() and p.stat().st_size for pattern in ('*.safetensors', '*.bin')
                    for p in path.glob(pattern)
                ):
                    raise ValueError('Missing local base model: ' + model)
            update_env(stage / '.env', {
                'MICE_NEURAL_MODELS_DIR': './data/base-models',
                'MICE_HORIZON_MODEL_DIR': './data/base-models/horizon',
                'MICE_SMTP_CERT_DIRECTORY': './config/smtp-tls',
                'MICE_IMPORT_DIRECTORY': './data/import/inbox',
            })
        # Compose JSON is standard Compose YAML. Escape literal dollars first,
        # then reintroduce ONLY explicit secret/project substitutions.
        secret_values = {k: v for k, v in environment.items()
                         if re.search(r'PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY', k) and v}
        for key in CORE_SECRETS:
            if not secret_values.get(key):
                raise ValueError('Missing source secret: ' + key)
        def portable(value):
            if isinstance(value, dict):
                return {k: portable(v) for k, v in value.items()}
            if isinstance(value, list):
                return [portable(v) for v in value]
            if isinstance(value, str):
                # Compose config retains $$ escaping in shell commands already.
                value = value.replace('$$', '$').replace('$', '$$')
                value = value.replace('$${COMPOSE_PROJECT_NAME}', '${COMPOSE_PROJECT_NAME}')
                if not args.with_images:
                    for key, secret in sorted(secret_values.items(), key=lambda item: -len(item[1])):
                        value = value.replace(secret.replace('$', '$$'), '${' + key + '}')
            return value
        config['name'] = '${COMPOSE_PROJECT_NAME}'
        for key in list(config):
            if key.startswith('x-'):
                del config[key]
        normalized = portable(config)
        if args.with_images:
            # Only replace known environment values, never substrings in image
            # tags, commands or paths (a short source password could match them).
            env_changes = dict(secret_values)
            aliases = {'POSTGRES_PASSWORD': 'MICE_DB_PASSWORD',
                       'RABBITMQ_DEFAULT_PASS': 'MICE_RABBIT_PASSWORD'}
            for name, service in normalized['services'].items():
                env_values = service.get('environment', {})
                original = config['services'][name].get('environment', {})
                for key in list(env_values):
                    source_key = aliases.get(key, key)
                    if source_key in secret_values:
                        if original[key] != secret_values[source_key]:
                            raise ValueError('Service secret differs from source dotenv: ' + name + ':' + key)
                        env_values[key] = '${' + source_key + ':?required}'
                    elif key in PRODUCTION_OVERRIDES:
                        env_changes[key] = str(original[key])
                        env_values[key] = '${' + key + '}'
                if 'MICE_BROKER_URL' in original:
                    expected = 'amqp://mice:' + secret_values['MICE_RABBIT_PASSWORD'] + '@rabbitmq:5672/mice'
                    if original['MICE_BROKER_URL'] != expected:
                        raise ValueError('Review nonstandard broker URL')
                    env_values['MICE_BROKER_URL'] = 'amqp://mice:${MICE_RABBIT_PASSWORD:?required}@rabbitmq:5672/mice'
                if 'ADMIN_PASSWORD' in env_values:
                    env_values['ADMIN_USERNAME'] = '${ADMIN_USERNAME:-admin}'
                if name in ('frontend', 'smtp'):
                    for port in service.get('ports', []):
                        if not isinstance(port, dict):
                            raise ValueError('Unexpected published port format')
                        prefix = 'MICE_FRONTEND' if name == 'frontend' else 'MICE_SMTP_PUBLISHED'
                        host_key, port_key = prefix + '_HOST', prefix + '_PORT'
                        env_changes[host_key] = str(port.get('host_ip') or '0.0.0.0')
                        env_changes[port_key] = str(port['published'])
                        port['host_ip'], port['published'] = '${' + host_key + '}', '${' + port_key + '}'
            parameterize_landlock(normalized, env_changes)
            # Never ship source credentials. Installation rotates these again.
            for key in secret_values:
                env_changes[key] = secrets.token_hex(32) if key in CORE_SECRETS else ''
            update_env(stage / '.env', env_changes)
        private_json(stage / 'compose.yaml', normalized)
        database = stage / 'configuration'
        database.mkdir()
        environment_file = stage / '.snapshot.env'
        values = web['Config']['Env']
        environment_file.write_text('\n'.join(v for v in values if v.split('=', 1)[0].startswith(('MICE_DB_', 'DJANGO_SECRET_KEY', 'ADMIN_USERNAME'))) + '\n')
        environment_file.chmod(0o600)
        network = next(n for n in web['NetworkSettings']['Networks'] if n.endswith('_default'))
        run(['docker', 'run', '--rm', '--pull=never', '--network', network,
             '--read-only', '--tmpfs', '/tmp:rw,noexec,nosuid', '--cap-drop', 'ALL',
             '--security-opt', 'no-new-privileges:true', '--user', f'{os.getuid()}:{os.getgid()}',
             '--env-file', environment_file, '-v', f'{stage}:/bundle',
             '--entrypoint', 'python', web['Image'],
             '/bundle/scripts/deployment_database.py',
             'export-production' if args.with_images else 'export', '/bundle/configuration'])
        environment_file.unlink()
        private_json(stage / 'deployment.json', {
            'version': 1, 'source_project': project, 'profiles': profiles,
            'images': images, 'revisions': revisions, 'includes_images': args.with_images,
            'secret_keys': sorted(secret_values),
            'empty_mounts': empty_mounts,
            'excluded': 'mail, attachments, incidents, investigations, logs, audit, jobs, queues, statistics, training corpora, sessions' + ('' if args.with_images else ', source users'),
        })
        if args.with_images:
            run(['docker', 'save', '-o', stage / 'images.tar', *sorted(images)])
            # A mutable tag must not change while docker save is running.
            for tag, expected in images.items():
                if inspect('image', tag)['Id'] != expected:
                    raise ValueError('Image tag changed during export: ' + tag)
        manifest = {str(p.relative_to(stage)): digest(p) for p in sorted(stage.rglob('*'))
                    if p.is_file() and not p.is_symlink()}
        private_json(stage / 'checksums.json', manifest)
        part = output.with_name(output.name + '.part')
        try:
            run(['tar', '--numeric-owner', '--acls', '--xattrs', '-czf', part, '-C', stage, '.'])
            part.chmod(0o600)
            os.replace(part, output)
        finally:
            unlink_if_exists(part)
    output.with_name(output.name + '.sha256').write_text(digest(output) + '  ' + output.name + '\n')
    print('Archive (contains secrets):', output)


def verify(directory):
    for name, expected in json.loads((directory / 'checksums.json').read_text()).items():
        p = directory / name
        if Path(name).is_absolute() or '..' in Path(name).parts or not is_relative_to(p.resolve(), directory.resolve()):
            raise ValueError('Unsafe manifest path')
        if digest(p) != expected:
            raise ValueError('Checksum mismatch: ' + name)


def verify_payload(directory, allow_env_change=False):
    manifest = json.loads((directory / 'checksums.json').read_text())
    for name, expected in manifest.items():
        path = directory / name
        if Path(name).is_absolute() or '..' in Path(name).parts or not is_relative_to(path.resolve(), directory.resolve()):
            raise ValueError('Unsafe manifest path')
        if allow_env_change and name == '.env':
            continue
        if digest(path) != expected:
            raise ValueError('Payload changed: ' + name)


def update_env(path, changes):
    lines = path.read_text().splitlines()
    # Do not source shell code. Compose reads this dotenv file directly.
    result = []
    for line in lines:
        match = re.match(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=', line)
        if match and match[1] in changes:
            continue
        result.append(line)
    for key, value in changes.items():
        if '\n' in value or '\r' in value or "'" in value:
            raise ValueError('Override contains unsupported newline/quote: ' + key)
        result.append(key + "='" + value + "'")
    path.write_text('\n'.join(result) + '\n')
    path.chmod(0o600)


def archive_image_ids(directory):
    """Read config digests from the verified docker-save payload (classic Docker IDs)."""
    result = {}
    with tarfile.open(str(directory / 'images.tar'), 'r:') as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        for entry in manifest:
            config = archive.extractfile(entry['Config']).read()
            config_id = 'sha256:' + hashlib.sha256(config).hexdigest()
            for tag in entry.get('RepoTags') or []:
                if tag.startswith('docker.io/library/'):
                    tag = tag[len('docker.io/library/'):]
                elif tag.startswith('docker.io/'):
                    tag = tag[len('docker.io/'):]
                result.setdefault(tag, set()).add(config_id)
    return result


def require_empty_project(project, config):
    if capture(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project]).strip():
        raise ValueError('Project already has containers; refusing to alter existing installation')
    if capture(['docker', 'volume', 'ls', '-q', '--filter', 'label=com.docker.compose.project=' + project]).strip():
        raise ValueError('Project already has volumes')
    existing_volumes = set(capture(['docker', 'volume', 'ls', '-q']).splitlines())
    for spec in config.get('volumes', {}).values():
        if spec['name'] in existing_volumes:
            raise ValueError('Destination volume already exists: ' + spec['name'])
    existing_networks = set(capture(['docker', 'network', 'ls', '--format', '{{.Name}}']).splitlines())
    for spec in config.get('networks', {}).values():
        if spec['name'] in existing_networks:
            raise ValueError('Destination network already exists: ' + spec['name'])


def validate_production_secrets(config):
    """Check resolved service environments; Compose 2.27 needs no config --environment."""
    services = config['services']
    migrate = services['migrate'].get('environment', {})
    environment = {
        'DJANGO_SECRET_KEY': migrate.get('DJANGO_SECRET_KEY'),
        'MICE_DB_PASSWORD': services['db'].get('environment', {}).get('POSTGRES_PASSWORD'),
        'MICE_RABBIT_PASSWORD': services['rabbitmq'].get('environment', {}).get('RABBITMQ_DEFAULT_PASS'),
        'ADMIN_PASSWORD': migrate.get('ADMIN_PASSWORD'),
    }
    for key in CORE_SECRETS:
        value = environment.get(key)
        if not isinstance(value, str) or len(value) < 16:
            raise ValueError('Production secret is missing/too short: ' + key)
    if migrate.get('MICE_DB_PASSWORD') != environment['MICE_DB_PASSWORD']:
        raise ValueError('Database and migrate service passwords differ')


def smtp_bridge_gateways(config, project, profiles):
    """Inspect only this project's published SMTP service's bridge networks."""
    service = config.get('services', {}).get('smtp')
    if not service or not service.get('ports'):
        return []
    required = service.get('profiles', [])
    if required and not (set(required) & set(profiles) or '*' in profiles):
        return []
    gateways = []
    for key in service.get('networks') or ['default']:
        name = config.get('networks', {}).get(key, {}).get('name')
        if not name:
            continue
        network = inspect('network', name)
        if (network.get('Driver') != 'bridge' or network.get('Internal')
                or (network.get('Labels') or {}).get('com.docker.compose.project') != project):
            continue
        for item in (network.get('IPAM') or {}).get('Config') or []:
            if not item.get('Gateway') or not item.get('Subnet'):
                continue
            address = ipaddress.ip_address(item['Gateway'])
            subnet = ipaddress.ip_network(item['Subnet'], strict=False)
            if address not in subnet or address.is_unspecified or address.is_multicast:
                continue
            cidr = str(ipaddress.ip_network(str(address)))
            if cidr not in [entry[2] for entry in gateways]:
                gateways.append((name, str(subnet), cidr))
    return gateways


def offer_smtp_gateways(base, directory, config, project, profiles):
    """After restore, before SMTP starts: explicit opt-in, append exact hosts only."""
    if not sys.stdin.isatty():
        return
    gateways = smtp_bridge_gateways(config, project, profiles)
    if not gateways:
        return
    if config['services']['smtp'].get('pull_policy') != 'never':
        raise ValueError('SMTP helper must have pull_policy: never')
    print('SMTP: Docker NAT may present the gateway instead of the original sender IP.')
    print('WARNING: trusting a gateway also trusts other connections translated to that IP.')
    print('Only approve if upstream firewall/access controls restrict SMTP to trusted senders.')
    approved = []
    for name, subnet, cidr in gateways:
        print('SMTP network: %s, subnet: %s, gateway: %s' % (name, subnet, cidr))
        answer = input('Add this exact Docker gateway to SMTP trusted sources? [yes/NO]: ')
        if answer.strip().lower() == 'yes':
            approved.append(cidr)
    if approved:
        # UID 0 still cannot read private bundle files with cap_drop: ALL.
        # Stream the helper instead of exposing the bundle (including secrets).
        helper = (directory / 'scripts' / 'deployment_database.py').read_bytes()
        run(base + ['run', '--rm', '--no-deps', '-T', '--user', '0',
                    '--entrypoint', 'python', 'smtp', '-',
                    'smtp-add-gateways', json.dumps(approved)], input=helper)
    else:
        print('SMTP trusted sources unchanged.')


def prepare_temporary_storage(root=Path('/var/tmp/mice')):
    """Prepare private mount sources; never follow substituted directory symlinks."""
    if os.geteuid() != 0:
        raise ValueError('Run temporary storage preparation as root')
    paths = ((root, 0o755), (root / 'web-tmp', 0o1777),
             (root / 'frontend-tmp', 0o1777))
    for path, mode in paths:
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise ValueError('Temporary storage path must not contain symlinks: ' + str(path))
        path.mkdir(mode=mode, exist_ok=True)
        if not path.is_dir():
            raise ValueError('Temporary storage path is not a directory: ' + str(path))
        os.chown(str(path), 0, 0)
        path.chmod(mode)
    for path, _ in paths:
        if shutil.disk_usage(str(path)).free < 6 * 1024 ** 3:
            raise ValueError('Temporary storage requires at least 6 GiB free: ' + str(path))


def install(args):
    directory = Path(args.directory).resolve()
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]+', args.project):
        raise ValueError('Use a lowercase Compose project name (at least two characters)')
    if args.prepare:
        verify(directory)
        metadata = json.loads((directory / 'deployment.json').read_text())
        changes = {key: secrets.token_hex(32) for key in CORE_SECRETS}
        changes.update(COMPOSE_PROJECT_NAME=args.project,
                       COMPOSE_PROFILES=','.join(metadata['profiles']),
                       MICE_WEB_MEMORY='2g')
        overrides = dict(item.split('=', 1) for item in args.set)
        if metadata.get('includes_images'):
            username = json.loads((directory / 'configuration/administrator.json').read_text())['username']
            changes['ADMIN_USERNAME'] = username
            changes[LANDLOCK_ENV] = choose_landlock_policy(args)
            allowed = set(CORE_SECRETS) | set(PRODUCTION_OVERRIDES) | set(metadata['secret_keys'])
            if set(overrides) - allowed:
                raise ValueError('Unsupported production override: ' + ', '.join(sorted(set(overrides) - allowed)))
        changes.update(overrides)
        update_env(directory / '.env', changes)
        (directory / 'production-prepared').write_text(args.project + '\n')
        print('Production .env prepared. Review endpoints, hosts, TLS and external API secrets; then run install without --prepare.')
        return
    if not (directory / 'production-prepared').is_file():
        raise ValueError('First run --prepare to rotate production secrets')
    if (directory / 'production-prepared').read_text().strip() != args.project:
        raise ValueError('Project differs from prepared project')
    # .env intentionally changes during preparation; all other payload is immutable.
    verify_payload(directory, allow_env_change=True)
    if os.geteuid() != 0:
        raise ValueError('Run installation as root to preserve numeric asset ownership and modes')
    base = compose(directory, args.project)
    config = json.loads(capture(base + ['--profile', '*', 'config', '--format', 'json']))
    metadata = json.loads((directory / 'deployment.json').read_text())
    for image in metadata['images']:
        actual = inspect('image', image)
        expected_revision = metadata.get('revisions', {}).get(image)
        if expected_revision and (actual['Config'].get('Labels') or {}).get('org.opencontainers.image.revision') != expected_revision:
            raise ValueError('Wrong image revision: ' + image)
    require_empty_project(args.project, config)
    validate_production_secrets(config)
    if config['services']['migrate'].get('pull_policy') != 'never':
        raise ValueError('Migration service must have pull_policy: never')
    prepare_temporary_storage()
    # New empty metrics volume must permit non-root PostgreSQL initialization.
    metrics = config['volumes']['resources']['name']
    run(['docker', 'volume', 'create', '--label', 'com.docker.compose.project=' + args.project,
         '--label', 'com.docker.compose.volume=resources', metrics], stdout=subprocess.DEVNULL)
    run(['docker', 'run', '--rm', '--pull=never', '--network', 'none', '--user', '0',
         '-v', metrics + ':/mice-metrics', '--entrypoint', 'sh', config['services']['db']['image'],
         '-c', 'mkdir -p /mice-metrics/samples && chmod 1777 /mice-metrics/samples'])
    run(base + ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '180', 'db'])
    run(base + ['run', '--rm', '--no-deps', '-T',
                'migrate', 'python', 'manage.py', 'migrate', '--noinput'])
    run(base + ['run', '--rm', '--no-deps', '-T',
                '--user', '0', '-v', str(directory) + ':/bundle:ro',
                'migrate', 'python', '/bundle/scripts/deployment_database.py',
                'restore-production' if metadata.get('includes_images') else 'restore', '/bundle/configuration'])
    if metadata.get('includes_images'):
        offer_smtp_gateways(base, directory, config, args.project, metadata.get('profiles', []))
    run(base + ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '300'])
    print('MICE restored. Administrator password is in the protected production .env.')


def production_allowed_hosts(domain):
    """Allow a specific DNS name without removing local healthcheck hosts."""
    domain = domain.strip().rstrip('.').lower()
    if not domain or len(domain) > 253:
        raise ValueError('Enter a DNS hostname without scheme, path or port')
    labels = domain.split('.')
    if any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
           for label in labels):
        raise ValueError('Enter a DNS hostname without scheme, path or port')
    return ','.join(dict.fromkeys(('localhost', '127.0.0.1', domain)))


def configure_production_domain(args):
    # Explicit overrides take priority; automation never waits for input.
    domain = getattr(args, 'domain', None)
    if any(item.startswith('DJANGO_ALLOWED_HOSTS=') for item in args.set):
        if domain is not None:
            raise ValueError('Use either --domain or --set DJANGO_ALLOWED_HOSTS, not both')
        return
    if domain is None and sys.stdin.isatty():
        domain = input('Server DNS name (e.g. mice.example.internal; Enter = keep existing hosts): ').strip()
    if domain:
        args.set.append('DJANGO_ALLOWED_HOSTS=' + production_allowed_hosts(domain))


def install_production(args):
    """One invocation; reuse the existing clean configuration-only restore."""
    directory = Path(args.directory).resolve()
    if os.geteuid() != 0:
        raise ValueError('Run installation as root')
    verify(directory)
    metadata = json.loads((directory / 'deployment.json').read_text())
    if not metadata.get('includes_images'):
        raise ValueError('Not a self-contained production bundle')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]+', args.project):
        raise ValueError('Invalid Compose project name')
    # Refuse before loading tags or modifying local credentials.
    base = compose(directory, args.project)
    config = json.loads(capture(base + ['--profile', '*', 'config', '--format', 'json']))
    require_empty_project(args.project, config)
    if (directory / 'production-prepared').exists():
        raise ValueError('Bundle already prepared; do not overwrite a partial installation')
    prepare_temporary_storage()
    configure_production_domain(args)
    args.prepare = True
    install(args)
    run(['docker', 'load', '-i', directory / 'images.tar'])
    args.prepare = False
    install(args)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    p = commands.add_parser('export')
    p.add_argument('--container', default='mice-web-1')
    p.add_argument('--env', help='Source dotenv override (otherwise discovered from container labels)')
    p.add_argument('--output', default='MICE-deployment.tar.gz')
    p.add_argument('--with-images', action='store_true')
    p.add_argument('--offer-image-update', action='store_true',
                   help='Ask before recreating running services whose images differ from Compose')
    p = commands.add_parser('install')
    p.add_argument('--directory', default=str(HERE))
    p.add_argument('--project', default='mice')
    p.add_argument('--prepare', action='store_true')
    p.add_argument('--allow-landlock-fallback', action='store_true',
                   help='Explicitly approve reduced isolation if Landlock is unavailable (trusted synthetic tests only)')
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE', help='Dotenv overrides during --prepare')
    p = commands.add_parser('install-production')
    p.add_argument('--directory', default=str(HERE))
    p.add_argument('--project', default='mice')
    p.add_argument('--domain', help='Production DNS hostname without scheme or port')
    p.add_argument('--allow-landlock-fallback', action='store_true',
                   help='Explicitly approve reduced isolation if Landlock is unavailable (trusted synthetic tests only)')
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    args = parser.parse_args()
    if args.action != 'export':
        # Compose shell variables otherwise take precedence over the approved .env value.
        os.environ.pop(LANDLOCK_ENV, None)
    {'export': export, 'install': install, 'install-production': install_production}[args.action](args)


if __name__ == '__main__':
    main()
