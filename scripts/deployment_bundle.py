"""Offline, configuration-only MICE deployment transfer (Python stdlib only)."""
import argparse
import errno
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
import time

HERE = Path(__file__).resolve().parents[1]
CORE_SECRETS = ('DJANGO_SECRET_KEY', 'MICE_DB_PASSWORD', 'MICE_RABBIT_PASSWORD', 'ADMIN_PASSWORD')
LANDLOCK_ENV = 'MICE_LANDLOCK_ALLOW_FALLBACK'
LANDLOCK_SERVICES = ('parser', 'ocr-parser', 'ocr-surya')
# Global deployment switches, not database detector preferences. Keep these
# editable on installed/offline hosts instead of freezing Compose config output.
DETECTOR_ENV = ('MICE_SEMANTIC_INFERENCE_ENABLED', 'MICE_HORIZON_INFERENCE_ENABLED',
                'MICE_ML_INFERENCE_ENABLED', 'MICE_LLM_INFERENCE_ENABLED',
                'MICE_SEMANTIC_AUTO_INDEX')
PRODUCTION_OVERRIDES = ('DJANGO_ALLOWED_HOSTS', 'MICE_COOKIE_SECURE',
                        'MICE_WEB_MEMORY', 'MICE_UNIFIED_ANALYSIS_ENABLED',
                        'MICE_ANALYSIS_CONCURRENCY', 'MICE_PARSER_CONCURRENCY', 'MICE_SANDBOX_ADDRESS_LIMIT_MIB',
                        'MICE_FRONTEND_HOST', 'MICE_FRONTEND_PORT',
                        'MICE_SMTP_PUBLISHED_HOST', 'MICE_SMTP_PUBLISHED_PORT') + DETECTOR_ENV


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
            '--env-file', env or directory / '.env', '-p', project,
            '-f', directory / 'compose.yaml']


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


def validate_asset(source):
    if source.is_dir():
        for entry in source.rglob('*'):
            if entry.is_symlink():
                if os.path.isabs(os.readlink(entry)) or not is_relative_to(entry.resolve(), source):
                    raise ValueError(f'Внешняя или абсолютная ссылка {entry}. Замените её обычным файлом или внутренней относительной ссылкой.')
            elif not entry.is_dir() and not entry.is_file():
                raise ValueError(f'Специальный файл {entry}. Уберите его из экспортируемого каталога.')
    elif not source.is_file():
        raise ValueError(f'Источник {source} не является обычным файлом или каталогом. Проверьте путь.')


def copy_asset(source, target):
    """Keep modes, timestamps, numeric ownership and internal relative symlinks."""
    source = source.resolve()
    validate_asset(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    run(['cp', '-a', '--', source, target])


class RunningImageMismatch(ValueError):
    def __init__(self, services):
        self.services = sorted(services)
        super().__init__('Образы запущенных контейнеров отличаются от Compose. Сервисы: ' + ', '.join(self.services))


# Portable bundles target classic overlay2 as well as newer image stores.
PORTABLE_LAYER_LIMIT = 100
OVERLAY2_SAFE_LAYER_LIMIT = 127


def check_layer_depth(rows, limit, context):
    excessive = sorted((tag, count) for tag, count in rows if count > limit)
    if excessive:
        details = ', '.join(f'{tag}: {count}' for tag, count in excessive)
        raise ValueError(f'{context}: превышен предел слоёв ({limit}): {details}. '
                         'Пересоберите образы из стабильных локальных баз и повторите экспорт.')


def archive_layer_depths(path):
    with tarfile.open(str(path), 'r:') as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        return [(tag, len(entry['Layers'])) for entry in manifest
                for tag in (entry.get('RepoTags') or [entry['Config']])]


def checked_images(config, containers, sizes=None):
    """Use exact local tags and verify they still identify the deployed images."""
    images = {}
    revisions = {}
    depths = []
    for service in config['services'].values():
        tag = service['image']
        if tag in images:
            continue
        try:
            image = inspect('image', tag)
        except subprocess.CalledProcessError:
            raise ValueError(f'Не удалось проверить локальный образ {tag}. Проверьте Docker и наличие образа с этим тегом.') from None
        images[tag] = image['Id']
        revisions[tag] = (image['Config'].get('Labels') or {}).get('org.opencontainers.image.revision', '')
        if sizes is not None:
            sizes[image['Id']] = image['Size']
            depths.append((tag, len(image['RootFS']['Layers'])))
    if sizes is not None:
        check_layer_depth(depths, PORTABLE_LAYER_LIMIT, 'Экспорт переносимого комплекта')
    stale = set()
    for container in containers:
        name = container['Config']['Labels']['com.docker.compose.service']
        if name not in config['services']:
            raise ValueError(f'Работающий сервис {name} отсутствует в Compose. Проверьте файлы проекта и список контейнеров.')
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
    git = ['git', '-c', 'safe.directory=' + str(working), '-C', working]
    head = capture(git + ['rev-parse', 'HEAD']).strip()
    branch = capture(git + ['rev-parse', '--abbrev-ref', 'HEAD']).strip()
    if branch == 'HEAD':
        branch = 'отсоединённый HEAD'
    problems = []
    for service, paths in (
        ('web', ['app', 'mice', 'identity', 'records', 'pipeline', 'policy_engine',
                 'templates', 'static', 'config', 'manage.py', 'pyproject.toml',
                 'scripts/native_resource_probe.sh', 'VERSION']),
        ('frontend', ['static', 'config/nginx.django.conf']),
    ):
        tag = config['services'][service]['image']
        revision = revisions[tag]
        context = f'{service} ({tag}), ревизия образа: {revision or "отсутствует"}, ветка: {branch}, HEAD: {head}'
        if not re.fullmatch(r'[0-9a-f]{40,64}', revision) or subprocess.run(
                [str(x) for x in git + ['cat-file', '-e', revision + '^{commit}']],
                stderr=subprocess.DEVNULL).returncode:
            problems.append(context + '\n  Ревизия образа недоступна в локальном Git. Проверьте метку образа и наличие коммита.')
            continue
        diff = git + ['diff', '--no-renames', '--name-only', '-z']
        committed = capture(diff + [revision, head, '--', *paths])
        staged = capture(diff + ['--cached', head, '--', *paths])
        unstaged = capture(diff + ['--', *paths])
        untracked = capture(git + ['ls-files', '--others', '--exclude-standard', '-z', '--', *paths])
        if not any((committed, staged, unstaged, untracked)):
            continue
        problems.append(context)
        for title, entries in (
            ('Расхождение Git-ревизий (образ и HEAD)', committed),
            ('Незакоммиченные изменения', staged + unstaged + untracked),
        ):
            if entries:
                problems.append('  ' + title)
                problems.extend('    ' + path for path in sorted(set(entries.split('\0')) - {''}))
        if staged or unstaged or untracked:
            problems.append('  Проверьте локальные изменения и приведите рабочее дерево к нужному состоянию.')
        if committed:
            problems.append('  Сверьте коммиты и вручную подготовьте образы для нужной версии исходников.')
    if problems:
        raise ValueError('Исходники не удалось подтвердить для всех образов.\n' + '\n'.join(problems))


def export_step(report, component, action):
    report.update(component=component, action=action)
    print(f'[{component}]', flush=True)


def check_space(directory, required):
    existing = next(path for path in (directory, *directory.parents) if path.exists())
    if not existing.is_dir():
        raise ValueError(f'{existing} не является каталогом. Укажите другой путь через --output.')
    if not os.access(existing, os.W_OK | os.X_OK):
        raise ValueError(f'Нет доступа на запись в {existing}. Проверьте права или укажите другой путь через --output.')
    free = shutil.disk_usage(existing).free
    print(f'  {existing} — свободно {free / 1024**3:.2f} ГиБ, требуется примерно {required / 1024**3:.2f} ГиБ.', flush=True)
    if free < required:
        raise ValueError('Недостаточно свободного места. Освободите место или укажите другой диск через --output.')


def export_size(path):
    return int(capture(['du', '-sb', '--', path]).split('\t', 1)[0])


def check_base_model(path, model):
    if path is None or not (path / 'config.json').is_file() or not any(
        p.is_file() and p.stat().st_size for pattern in ('*.safetensors', '*.bin')
        for p in path.glob(pattern)
    ):
        raise ValueError(f'Неполная локальная модель {model}. Проверьте config.json и файлы весов.')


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


def plan_export_assets(config, active, with_images):
    assets = {}
    planned = {}

    def source_for(relative):
        relative = Path(relative)
        for destination, (source, copy) in reversed(list(planned.items())):
            if copy and is_relative_to(relative, destination):
                return source / relative.relative_to(destination)
        return None

    def asset(source, relative=None):
        path = Path(source).resolve()
        key = str(path)
        if key not in assets:
            # Horizon normally resides inside the neural model directory.
            for parent, destination in assets.items():
                if is_relative_to(path, Path(parent)):
                    return destination + '/' + path.relative_to(parent).as_posix()
            relative = relative or 'assets/mount-' + str(len(assets)).zfill(3)
            destination = Path(relative)
            previous = source_for(destination)
            if (any(is_relative_to(known, destination) for known in planned) or
                    (previous is not None and (previous.exists() or previous.is_symlink()))):
                raise ValueError(f'Разные источники назначены пути {relative}. Проверьте подключения в Compose.')
            validate_asset(path)
            planned[destination] = (path, True)
            assets[key] = './' + relative
        return assets[key]
    for section in ('configs', 'secrets'):
        for name, spec in config.get(section, {}).items():
            if 'file' in spec:
                spec['file'] = asset(spec['file'])
            if spec.get('external') or 'environment' in spec:
                raise ValueError(f'Внешний ресурс {section}/{name}. Подготовьте для него локальный файл в Compose.')
    # Never transfer any named volume (DB, queues, scheduler, metrics, IPC).
    for name, spec in config.get('volumes', {}).items():
        if name in ('beat', 'postgres', 'postgres-locales', 'rabbitmq', 'resources', 'surya-ipc') and spec.get('external') and not spec.get('driver_opts'):
            spec.pop('external')
        if name in ('web-tmp', 'frontend-tmp') and spec.get('driver_opts', {}).get('device') == '/var/tmp/mice/' + name:
            spec['name'] = '${COMPOSE_PROJECT_NAME}_' + name
            continue
        if spec.get('external') or spec.get('driver_opts'):
            raise ValueError(f'Том {name} требует ручной проверки параметров Compose перед экспортом.')
        spec['name'] = '${COMPOSE_PROJECT_NAME}_' + name
    for name, spec in config.get('networks', {}).items():
        if spec.get('external'):
            raise ValueError(f'Внешняя сеть {name} требует явной настройки для целевого развёртывания.')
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
                relative = 'data/import/inbox' if with_images else 'assets/empty-imports'
                planned[Path(relative)] = (source, False)
                mount['source'] = './' + relative
                empty_mounts.append(name + ':' + mount['target'])
            elif source.exists():
                if with_images and mount['target'] not in model_paths and not (
                        name == 'workspace-cache' and mount['target'] == '/run/mice-resource-probe.sh'):
                    raise ValueError(f'Неожиданное подключение {name}:{mount["target"]}. Проверьте назначение в Compose.')
                mount['source'] = asset(source, model_paths.get(mount['target']) if with_images else None)
            elif name not in active and (not with_images or mount['target'] == '/run/mice-smtp-tls'):
                relative = (model_paths.get(mount['target']) if with_images else None) or 'assets/empty-' + name + '-' + str(len(empty_mounts))
                if Path(relative) in planned:
                    raise ValueError(f'Каталог {relative} уже назначен другому подключению. Проверьте Compose.')
                planned[Path(relative)] = (None, False)
                mount['source'] = './' + relative
                empty_mounts.append(name + ':' + mount['target'])
            else:
                raise ValueError(f'Не найден источник {source} для {name}:{mount["target"]}. Проверьте путь в Compose.')
    if with_images:
        # Required base models are data, not a cache to recreate on production.
        for model in ('rubert', 'setfit', 'horizon'):
            check_base_model(source_for(Path('data/base-models') / model), model)
    return planned, empty_mounts


def parameterize_detector_flags(config, normalized, changes):
    """Preserve the resolved source setting once, then use the target dotenv."""
    for key in DETECTOR_ENV:
        names = [name for name, service in config['services'].items()
                 if key in service.get('environment', {})]
        if not names:
            continue
        values = {str(config['services'][name]['environment'][key]).lower() for name in names}
        if len(values) != 1 or not values <= {'true', 'false'}:
            raise ValueError(f'{key}: ожидается одинаковое true/false у всех сервисов. Проверьте Compose.')
        changes[key] = values.pop()
        for name in names:
            normalized['services'][name]['environment'][key] = '${' + key + ':-false}'


INCIDENT_EMAIL_ENV = tuple('MICE_INCIDENT_' + name for name in (
    'SMTP_HOST', 'SMTP_PORT', 'SMTP_TLS', 'SMTP_FROM', 'SMTP_USER', 'BASE_URL',
))
INCIDENT_EMAIL_SECRET_TARGET = '/run/mice-secrets/incident-smtp-password'


def omit_incident_email_secret_mount(config):
    for service in config['services'].values():
        if 'volumes' in service:
            service['volumes'] = [mount for mount in service['volumes']
                                  if not (isinstance(mount, dict)
                                          and mount.get('target') == INCIDENT_EMAIL_SECRET_TARGET)]


def portable_export_config(config, environment, with_images):
    # Compose JSON is standard Compose YAML. Escape literal dollars first,
    # then reintroduce explicit secret/project and approved setting substitutions.
    secret_values = {k: v for k, v in environment.items()
                     if re.search(r'PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY', k) and v}
    for key in CORE_SECRETS:
        if not secret_values.get(key):
            raise ValueError(f'В исходном окружении отсутствует {key}. Проверьте .env.')
    def portable(value):
        if isinstance(value, dict):
            return {k: portable(v) for k, v in value.items()}
        if isinstance(value, list):
            return [portable(v) for v in value]
        if isinstance(value, str):
            # Compose config retains $$ escaping in shell commands already.
            value = value.replace('$$', '$').replace('$', '$$')
            value = value.replace('$${COMPOSE_PROJECT_NAME}', '${COMPOSE_PROJECT_NAME}')
            if not with_images:
                for key, secret in sorted(secret_values.items(), key=lambda item: -len(item[1])):
                    value = value.replace(secret.replace('$', '$$'), '${' + key + '}')
        return value
    config['name'] = '${COMPOSE_PROJECT_NAME}'
    for key in list(config):
        if key.startswith('x-'):
            del config[key]
    normalized = portable(config)
    # AD configuration and the bind password are local to the web host.
    for service in normalized.get('services', {}).values():
        if 'volumes' in service:
            service['volumes'] = [volume for volume in service['volumes']
                                  if not (isinstance(volume, dict) and
                                          (volume.get('target') == '/run/mice-ad' or
                                           str(volume.get('target', '')).startswith('/run/mice-ad/')))]
    env_changes = {}
    if with_images:
        # Only replace known environment values, never substrings in image
        # tags, commands or paths (a short source password could match them).
        env_changes = {
            **secret_values,
            'MICE_NEURAL_MODELS_DIR': './data/base-models',
            'MICE_HORIZON_MODEL_DIR': './data/base-models/horizon',
            'MICE_SMTP_CERT_DIRECTORY': './config/smtp-tls',
            'MICE_IMPORT_DIRECTORY': './data/import/inbox',
        }
        aliases = {'POSTGRES_PASSWORD': 'MICE_DB_PASSWORD',
                   'RABBITMQ_DEFAULT_PASS': 'MICE_RABBIT_PASSWORD'}
        for name, service in normalized['services'].items():
            env_values = service.get('environment', {})
            original = config['services'][name].get('environment', {})
            for key in list(env_values):
                source_key = aliases.get(key, key)
                if source_key in secret_values:
                    if original[key] != secret_values[source_key]:
                        raise ValueError(f'Значение {key} у сервиса {name} расходится с {source_key} в исходном окружении.')
                    env_values[key] = '${' + source_key + ':?required}'
                elif key in PRODUCTION_OVERRIDES and key not in DETECTOR_ENV:
                    env_changes[key] = str(original[key])
                    env_values[key] = '${' + key + '}'
            if 'MICE_BROKER_URL' in original:
                expected = 'amqp://mice:' + secret_values['MICE_RABBIT_PASSWORD'] + '@rabbitmq:5672/mice'
                if original['MICE_BROKER_URL'] != expected:
                    raise ValueError(f'Нестандартный MICE_BROKER_URL у сервиса {name}. Проверьте адрес RabbitMQ в Compose.')
                env_values['MICE_BROKER_URL'] = 'amqp://mice:${MICE_RABBIT_PASSWORD:?required}@rabbitmq:5672/mice'
            if 'ADMIN_PASSWORD' in env_values:
                env_values['ADMIN_USERNAME'] = '${ADMIN_USERNAME:-admin}'
            if name in ('frontend', 'smtp'):
                for port in service.get('ports', []):
                    if not isinstance(port, dict):
                        raise ValueError(f'Неожиданный формат порта у сервиса {name}. Проверьте раздел ports в Compose.')
                    prefix = 'MICE_FRONTEND' if name == 'frontend' else 'MICE_SMTP_PUBLISHED'
                    host_key, port_key = prefix + '_HOST', prefix + '_PORT'
                    env_changes[host_key] = str(port.get('host_ip') or '0.0.0.0')
                    env_changes[port_key] = str(port['published'])
                    port['host_ip'], port['published'] = '${' + host_key + '}', '${' + port_key + '}'
        parameterize_landlock(normalized, env_changes)
    parameterize_detector_flags(config, normalized, env_changes)
    for key in INCIDENT_EMAIL_ENV:
        if key in environment or any(key in service.get('environment', {})
                                     for service in normalized['services'].values()):
            env_changes[key] = ''
        for service in normalized['services'].values():
            if key in service.get('environment', {}):
                service['environment'][key] = '${' + key + ':-}'
    # SMTP trust is specific to the source network, not portable configuration.
    local_trust = 'MICE_MAIL_EXCLUSION_TRUSTED_PEERS'
    if any(local_trust in s.get('environment', {}) for s in normalized['services'].values()):
        env_changes[local_trust] = ''
        for service in normalized['services'].values():
            if local_trust in service.get('environment', {}):
                service['environment'][local_trust] = '${MICE_MAIL_EXCLUSION_TRUSTED_PEERS:-}'
    return normalized, env_changes, secret_values


def export(args, report):
    export_step(report, 'Проверка команд для экспорта', 'Установите требуемые команды или проверьте PATH.')
    binaries = ['docker', 'du', 'cp', 'tar']
    if args.with_images:
        binaries.append('git')
    missing = [name for name in binaries if shutil.which(name) is None]
    if missing:
        raise ValueError('Недоступны команды: ' + ', '.join(missing))
    export_step(report, f'Контейнер {args.container}', 'Проверьте доступ к Docker и имя работающего контейнера (--container).')
    web = inspect('container', args.container)
    if not web['State']['Running']:
        raise ValueError(f'Контейнер {args.container} остановлен. Запустите сервис web.')
    labels = web['Config']['Labels']
    project = labels['com.docker.compose.project']
    working = Path(labels['com.docker.compose.project.working_dir'])
    env = Path(args.env or labels.get('com.docker.compose.project.environment_file') or working / '.env')
    if not env.is_absolute():
        env = working / env
    export_step(report, f'Конфигурация Compose проекта {project}', 'Проверьте файлы Compose, .env и доступность Docker Compose.')
    if not env.is_file():
        raise ValueError(f'Файл {env} не найден. Укажите исходный файл через --env.')
    command = ['docker', 'compose', '--project-directory', working, '--env-file', env, '-p', project]
    for filename in labels['com.docker.compose.project.config_files'].split(','):
        command += ['-f', working / filename]
    config = json.loads(capture(command + ['--profile', '*', 'config', '--format', 'json']))
    omit_incident_email_secret_mount(config)
    # Older source .env files may retain 512m. A portable installation must
    # support package inspection without inheriting that obsolete limit.
    web_memory = config['services']['web'].get('mem_limit', 0)
    if str(web_memory).isdigit() and int(web_memory) < 2 * 1024 ** 3:
        config['services']['web']['mem_limit'] = 2 * 1024 ** 3
    environment = dict(line.split('=', 1) for line in capture(command + ['config', '--environment']).splitlines() if '=' in line)
    profiles = [x for x in environment.get('COMPOSE_PROFILES', '').split(',') if x]
    archive_name = 'MICE-deployment.tar.gz'
    if not args.output and (working / 'VERSION').is_file():
        version = (working / 'VERSION').read_text(encoding='utf-8').strip()
        archive_name = f'MICE-deployment-{version}.tar.gz'
    output = Path(args.output or archive_name).resolve()
    export_step(report, 'Путь для архива', 'Проверьте путь --output и права на запись.')
    if output.exists():
        raise ValueError(f'Архив {output} уже существует. Укажите новый путь через --output.')
    image_action = 'Проверьте доступ к Docker, теги образов и конфигурацию Compose.'
    export_step(report, 'Сверка работающих контейнеров с образами Compose', image_action)
    running = running_containers(project)
    sizes = {} if args.with_images else None
    updated = []
    try:
        images, revisions = checked_images(config, running, sizes)
    except RunningImageMismatch as mismatch:
        if args.check_only:
            raise ValueError(f'{mismatch}\nДля обновления с подтверждением запустите export.sh без --check-only.') from None
        if not args.offer_image_update:
            raise ValueError(f'{mismatch}\nПосле сверки тегов обновите указанные сервисы или запустите export.sh.') from None
        print(mismatch, file=sys.stderr)
        try:
            answer = input('Пересоздать указанные сервисы и продолжить экспорт? [да/НЕТ] ').strip().lower()
        except EOFError:
            answer = ''
        if answer not in ('д', 'да', 'y', 'yes'):
            raise SystemExit('Экспорт отменён. Обновление контейнеров не подтверждено.') from None
        export_step(report, 'Обновление и ожидание healthy — ' + ', '.join(mismatch.services),
                    'Проверьте статус и журналы указанных сервисов через Docker Compose.')
        run(command + ['--profile', '*', 'up', '--no-deps', '--no-build', '--pull', 'never',
                       '--force-recreate', '--wait', '--wait-timeout', '300', *mismatch.services])
        export_step(report, 'Повторная сверка контейнеров и образов', image_action)
        running = running_containers(project)
        if sizes is not None:
            sizes.clear()
        images, revisions = checked_images(config, running, sizes)
        web_name = web['Name']
        web = next((container for container in running if container['Name'] == web_name), None)
        if web is None:
            raise ValueError(f'Контейнер {web_name} не работает после обновления. Проверьте состояние web.')
        updated = mismatch.services
    if args.with_images:
        export_step(report, 'Сверка исходников Git с ревизиями образов web и frontend',
                    'Проверьте доступность Git, рабочее дерево и ревизии локальных образов.')
        check_source(working, config, revisions)
    active = {d['Config']['Labels']['com.docker.compose.service'] for d in running}
    for service in active:
        for profile in config['services'][service].get('profiles', []):
            if profile not in profiles:
                profiles.append(profile)
    export_step(report, 'Проверка файлов, моделей, томов и сетей',
                'Проверьте пути и разрешения источников в Compose.')
    planned, empty_mounts = plan_export_assets(config, active, args.with_images)
    export_step(report, 'Проверка переносимых настроек и секретов',
                'Сверьте имена переменных и настройки сервисов в Compose и .env.')
    normalized, env_changes, secret_values = portable_export_config(config, environment, args.with_images)
    network = next((name for name in web['NetworkSettings']['Networks'] if name.endswith('_default')), None)
    if network is None:
        raise ValueError(f'Контейнер {web["Name"]} не подключён к основной сети Compose. Проверьте подключение web.')
    export_step(report, 'Оценка свободного места для временных файлов и архива',
                'Проверьте место и права на запись на диске назначения.')
    asset_bytes = sum(export_size(source) for source, copy in planned.values() if copy)
    image_bytes = sum(sizes.values()) if sizes is not None else 0
    reserve = 128 * 1024**2
    check_space(output.parent, 2 * (asset_bytes + image_bytes) + reserve)
    print(f'  Проект {project}, работающих контейнеров: {len(running)}, тегов образов: {len(images)}.', flush=True)
    if args.check_only:
        print('Предварительные проверки пройдены. Архив и снимок БД не создавались.')
        return
    export_step(report, 'Подготовка временной папки и копирование файлов',
                'Проверьте доступ к экспортируемым файлам и каталогу назначения.')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.mice-deployment-', dir=output.parent) as temp:
        stage = Path(temp)
        (stage / 'scripts').mkdir()
        for filename in ('deployment_bundle.py', 'deployment_database.py'):
            shutil.copy2(HERE / 'scripts' / filename, stage / 'scripts' / filename)
        if args.with_images:
            shutil.copy2(HERE / 'scripts' / 'threat_release.json', stage / 'scripts' / 'threat_release.json')
            shutil.copy2(HERE / 'scripts' / 'apply_performance.py', stage / 'scripts' / 'apply_performance.py')
            shutil.copy2(HERE / 'apply-performance.sh', stage / 'apply-performance.sh')
            shutil.copy2(HERE / 'scripts' / 'monitor_performance.py', stage / 'scripts' / 'monitor_performance.py')
            shutil.copy2(HERE / 'monitor-performance.sh', stage / 'monitor-performance.sh')
        for filename in ('install-deployment.sh', 'install.sh', 'transfer-install', 'update.sh') if args.with_images else ('install-deployment.sh',):
            shutil.copy2(HERE / filename, stage / filename)
        documentation = 'PRODUCTION-TRANSFER.md' if args.with_images else 'DEPLOYMENT-TRANSFER.md'
        shutil.copy2(HERE / 'docs' / documentation, stage / 'README.md')
        shutil.copyfile(env, stage / '.env')
        (stage / '.env').chmod(0o600)
        for relative, (source, copy) in planned.items():
            target = stage / relative
            if copy:
                if target.exists() or target.is_symlink():
                    raise ValueError(f'Путь {relative} уже занят. Проверьте подключения в Compose.')
                copy_asset(source, target)
            else:
                target.mkdir(parents=True, exist_ok=source is not None)
                if source is not None and source.exists():
                    stat = source.stat()
                    target.chmod(stat.st_mode & 0o7777)
                    if os.geteuid() == 0:
                        os.chown(target, stat.st_uid, stat.st_gid)
        if args.with_images:
            for model in ('rubert', 'setfit', 'horizon'):
                check_base_model(stage / 'data/base-models' / model, model)
            # Never ship source credentials. Installation rotates these again.
            for key in secret_values:
                env_changes[key] = secrets.token_hex(32) if key in CORE_SECRETS else ''
        if env_changes:
            update_env(stage / '.env', env_changes)
        private_json(stage / 'compose.yaml', normalized)
        export_step(report, 'Снимок конфигурации БД',
                    'Сверьте сообщение выше. Для новых ключей определите режим переноса '
                    'в scripts/deployment_database.py. При ошибке подключения проверьте PostgreSQL и сеть проекта.')
        database = stage / 'configuration'
        database.mkdir()
        environment_file = stage / '.snapshot.env'
        values = web['Config']['Env']
        environment_file.write_text('\n'.join(v for v in values if v.split('=', 1)[0].startswith(('MICE_DB_', 'DJANGO_SECRET_KEY', 'ADMIN_USERNAME'))) + '\n')
        environment_file.chmod(0o600)
        run(['docker', 'run', '--rm', '--pull=never', '--network', network,
             '--read-only', '--tmpfs', '/tmp:rw,noexec,nosuid', '--cap-drop', 'ALL',
             '--security-opt', 'no-new-privileges:true', '--user', f'{os.getuid()}:{os.getgid()}',
             '--env-file', environment_file, '-v', f'{stage}:/bundle',
             '--entrypoint', 'python', web['Image'],
             '-c', 'import runpy, sys; sys.tracebacklimit = 0; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name="__main__")',
             '/bundle/scripts/deployment_database.py',
             'export-production' if args.with_images else 'export', '/bundle/configuration'])
        environment_file.unlink()
        export_step(report, 'Запись метаданных комплекта', 'Проверьте права на запись и свободное место.')
        private_json(stage / 'deployment.json', {
            'version': 1, 'source_project': project, 'profiles': profiles,
            'images': images, 'revisions': revisions, 'includes_images': args.with_images,
            'secret_keys': sorted(secret_values),
            'empty_mounts': empty_mounts,
            'excluded': 'mail, attachments, incidents, investigations, logs, audit, jobs, queues, statistics, training corpora, sessions' + ('' if args.with_images else ', source users'),
        })
        if args.with_images:
            export_step(report, f'Сохранение образов Docker ({len(images)} тегов)',
                        'Проверьте Docker, свободное место и доступность всех локальных тегов.')
            check_space(output.parent, export_size(stage) + 2 * image_bytes + reserve)
            run(['docker', 'save', '-o', stage / 'images.tar', *sorted(images)])
            check_layer_depth(archive_layer_depths(stage / 'images.tar'), PORTABLE_LAYER_LIMIT,
                              'Проверка сохранённого images.tar')
            # A mutable tag must not change while docker save is running.
            for tag, expected in images.items():
                if inspect('image', tag)['Id'] != expected:
                    raise ValueError(f'Тег {tag} изменился во время выгрузки. Повторите экспорт после завершения обновлений.')
        export_step(report, 'Расчёт контрольных сумм содержимого', 'Проверьте доступ к файлам во временной папке.')
        manifest = {str(p.relative_to(stage)): digest(p) for p in sorted(stage.rglob('*'))
                    if p.is_file() and not p.is_symlink()}
        private_json(stage / 'checksums.json', manifest)
        export_step(report, 'Упаковка и сжатие архива', 'Проверьте GNU tar, права на запись и свободное место.')
        check_space(output.parent, export_size(stage) + reserve)
        part = output.with_name(output.name + '.part')
        try:
            run(['tar', '--numeric-owner', '--acls', '--xattrs', '-czf', part, '-C', stage, '.'])
            part.chmod(0o600)
            os.replace(part, output)
        finally:
            unlink_if_exists(part)
    export_step(report, 'Контрольная сумма архива', 'Проверьте доступ к архиву и право записи файла .sha256.')
    checksum = output.with_name(output.name + '.sha256')
    checksum.write_text(digest(output) + '  ' + output.name + '\n')
    print(f'Экспорт завершён. Архив содержит секреты: {output} ({output.stat().st_size / 1024**2:.2f} МиБ).')
    print(f'Контрольная сумма: {checksum}')
    print(f'Файлов в манифесте: {len(manifest)}, тегов в архиве: {len(images) if args.with_images else 0}.')
    if updated:
        print('Обновлённые сервисы: ' + ', '.join(updated))


def export_cli(args):
    report = {}
    try:
        export(args, report)
        return
    except subprocess.CalledProcessError as error:
        reason = f'Команда {error.cmd[0]} завершилась с кодом {error.returncode}.'
    except OSError as error:
        if error.errno == errno.ENOSPC:
            reason = 'Закончилось свободное место. Освободите место или укажите другой диск через --output.'
        else:
            path = f' ({error.filename})' if error.filename else ''
            reason = f'Ошибка файловой системы{path}: {error.strerror or error}'
    except KeyError as error:
        reason = f'Отсутствует обязательное поле {error}.'
    except (IndexError, TypeError):
        reason = 'Docker или конфигурация вернули неполные данные.'
    except json.JSONDecodeError:
        reason = 'Не удалось прочитать ответ в формате JSON.'
    except ValueError as error:
        reason = str(error)
    except KeyboardInterrupt:
        raise SystemExit('Экспорт прерван пользователем.') from None
    print(f'Ошибка экспорта [{report["component"]}]. {reason}\nЧто делать: {report["action"]}', file=sys.stderr)
    raise SystemExit(1)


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


def installation_plan(config, profiles):
    """Topological batches; preferred phases never override Compose dependencies."""
    services = {name: spec for name, spec in config['services'].items()
                if name == 'semantic' or not spec.get('profiles') or '*' in profiles
                or set(spec['profiles']) & set(profiles)}
    ranks = {'db': 0, 'rabbitmq': 0, 'migrate': 1,
             'parser': 2, 'ocr-parser': 2, 'ocr-surya': 2,
             'ocr-surya-gateway': 2, 'converter': 2, 'ocr': 2,
             'ml': 2, 'neural': 2, 'semantic': 2,
             'web': 4, 'frontend': 5, 'smtp': 6, 'directory-import': 6}
    pending = set(services)
    batches = []
    while pending:
        ready = []
        for name in sorted(pending):
            dependencies = services[name].get('depends_on', {})
            for dependency, spec in dependencies.items():
                if dependency not in services and spec.get('required', True):
                    raise ValueError('Сервис %s: обязательная зависимость %s выключена' % (name, dependency))
            if not (set(dependencies) & pending):
                ready.append(name)
        if not ready:
            raise ValueError('Циклические зависимости сервисов: ' + ', '.join(sorted(pending)))
        rank = min(ranks.get(name, 3) for name in ready)
        batch = [name for name in ready if ranks.get(name, 3) == rank]
        batches.append(batch)
        pending.difference_update(batch)
    return services, batches


def service_containers(project, service):
    ids = capture(['docker', 'ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project,
                   '--filter', 'label=com.docker.compose.service=' + service]).split()
    containers = [inspect('container', cid) for cid in ids]
    return [container for container in containers
            if (container['Config'].get('Labels') or {}).get('com.docker.compose.oneoff', '').lower() != 'true']


def service_problem(containers, completed=False):
    if not containers:
        return 'отсутствует: контейнер не создан'
    for container in containers:
        state = container['State']
        status = state.get('Status', 'unknown')
        if completed and status == 'exited' and state.get('ExitCode') == 0:
            continue
        health = state.get('Health', {})
        if not completed and status == 'running' and not state.get('Restarting') and health.get('Status', 'healthy') == 'healthy':
            continue
        logs = health.get('Log') or []
        reason = state.get('Error') or (logs[-1].get('Output', '').strip() if logs else '')
        return '%s, health=%s, exit=%s, OOM=%s: %s' % (
            status, health.get('Status', 'нет'), state.get('ExitCode'),
            state.get('OOMKilled', False), reason or 'ожидание готовности / см. журналы сервиса')
    return None


def wait_services(project, names, timeout=300):
    deadline = time.monotonic() + timeout
    while True:
        problems = {name: service_problem(service_containers(project, name), name == 'migrate')
                    for name in names}
        problems = {name: problem for name, problem in problems.items() if problem}
        if not problems:
            return
        failed = any(any(word in problem for word in ('exited', 'dead', 'unhealthy', 'OOM=True'))
                     for problem in problems.values())
        if failed or time.monotonic() >= deadline:
            for name in sorted(problems):
                for container in service_containers(project, name):
                    result = subprocess.run(['docker', 'logs', '--tail', '10', container['Id']],
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                    if result.stdout.strip():
                        print('Последние сообщения сервиса %s:\n%s' % (name, result.stdout.strip()), flush=True)
            raise ValueError('Ошибка готовности сервисов:\n' + '\n'.join(
                '%s: %s' % item for item in sorted(problems.items())))
        time.sleep(2)


def start_services(base, project, names):
    # Astra's Docker audit/scanner can fail concurrent starts with an empty
    # daemon error. Keep installation serial on all platforms.
    for name in names:
        completed = name == 'migrate'
        for attempt in range(1, 4):
            containers = service_containers(project, name)
            if not service_problem(containers, completed):
                break
            if containers and all(c['State'].get('Status') == 'running'
                                  and not c['State'].get('Restarting') for c in containers):
                break  # Already started; wait below, never restart for health.
            if completed and containers and any(
                    c['State'].get('Status') != 'created' for c in containers):
                break  # Never automatically rerun a migration that may have executed.
            print('Запуск сервиса %s (попытка %s/3)' % (name, attempt), flush=True)
            try:
                run(base + ['up', '-d', '--no-deps', '--no-recreate',
                            '--no-build', '--pull', 'never', name])
                break
            except subprocess.CalledProcessError as error:
                containers = service_containers(project, name)
                problem = service_problem(containers, completed) or 'готов'
                print('Ошибка запуска %s (код %s): %s' %
                      (name, error.returncode, problem), flush=True)
                for container in containers:
                    state = container['State']
                    print('Docker state %s: %s' % (container['Id'],
                          json.dumps(state, ensure_ascii=False)), flush=True)
                # Retry only failures before execution, not application crashes.
                if (attempt == 3 or completed or
                        any(c['State'].get('Status') not in ('created', 'running')
                            for c in containers)):
                    raise ValueError('Ошибка запуска %s (код %s): %s' %
                                     (name, error.returncode, problem)) from error
                time.sleep(5)
        wait_services(project, [name])
    print('Готовы: ' + ', '.join(names), flush=True)


def save_install_state(path, state):
    temporary = path.with_suffix('.tmp')
    private_json(temporary, state)
    os.replace(str(temporary), str(path))


def install(args):
    directory = Path(args.directory).resolve()
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]+', args.project):
        raise ValueError('Use a lowercase Compose project name (at least two characters)')
    if args.prepare:
        if (directory / 'production-prepared').exists():
            raise ValueError('Комплект уже подготовлен: используйте --resume, секреты сохранены')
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
    state_path = directory / 'installation-state.json'
    identity = {'project': args.project, 'env': digest(directory / '.env'),
                'compose': digest(directory / 'compose.yaml'),
                'payload': digest(directory / 'checksums.json')}
    if getattr(args, 'resume', False):
        if not state_path.is_file():
            raise ValueError('Нет журнала установки: автоматическое продолжение небезопасно')
        state = json.loads(state_path.read_text())
        if state.get('identity') != identity:
            raise ValueError('Проект, настройки или комплект изменились; продолжение запрещено')
        if state.get('in_progress') == 'migrate':
            containers = service_containers(args.project, 'migrate')
            if not containers or any(c['State'].get('Status') not in ('running', 'exited')
                                     or (c['State'].get('Status') == 'exited' and c['State'].get('ExitCode') != 0)
                                     for c in containers):
                raise ValueError('Сервис migrate: прерванная миграция требует проверки; автоматический повтор запрещён')
            wait_services(args.project, ['migrate'])
            state['done'].append('migrate')
            state.pop('in_progress')
            save_install_state(state_path, state)
        if state.get('in_progress'):
            raise ValueError('Прерван шаг %s: результат неизвестен; требуется проверка, повтор автоматически запрещён'
                             % state['in_progress'])
        print('Продолжение установки: секреты и завершённые шаги сохранены', flush=True)
    else:
        if state_path.exists():
            raise ValueError('Установка уже начата; используйте --resume')
        require_empty_project(args.project, config)
        state = {'identity': identity, 'done': []}
        save_install_state(state_path, state)
    profiles = metadata.get('profiles', [])
    for line in (directory / '.env').read_text().splitlines():
        match = re.match(r'^\s*(?:export\s+)?COMPOSE_PROFILES\s*=\s*(.*?)\s*$', line)
        if match:
            profiles = [value.strip() for value in match[1].strip('\"\'').split(',') if value.strip()]
    if 'COMPOSE_PROFILES' in os.environ:
        profiles = os.environ['COMPOSE_PROFILES'].split(',')
    required = config['services'].get('semantic', {}).get('profiles', [])
    if required and '*' not in profiles and not set(required).intersection(profiles):
        profiles = [*profiles, required[0]]
    services, batches = installation_plan(config, profiles)
    active_base = base + [part for profile in profiles for part in ('--profile', profile)]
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
    for index, batch in enumerate(batches, 1):
        print('Этап %s/%s: %s' % (index, len(batches), ', '.join(batch)), flush=True)
        if 'migrate' in batch and 'migrate' in state['done']:
            problem = service_problem(service_containers(args.project, 'migrate'), completed=True)
            if problem:
                raise ValueError('Сервис migrate: %s; завершённая миграция не будет запущена повторно' % problem)
        if 'migrate' in batch and 'migrate' not in state['done']:
            state['in_progress'] = 'migrate'
            save_install_state(state_path, state)
        start_services(active_base, args.project, batch)
        if 'migrate' in batch and 'migrate' not in state['done']:
            state['done'].append('migrate')
            state.pop('in_progress', None)
            save_install_state(state_path, state)
        if 'migrate' in batch and 'restore' not in state['done']:
            state['in_progress'] = 'restore'
            save_install_state(state_path, state)
            try:
                run(active_base + ['run', '--rm', '--no-deps', '-T', '--user', '0',
                    '-v', str(directory) + ':/bundle:ro', 'migrate', 'python',
                    '/bundle/scripts/deployment_database.py',
                    'restore-production' if metadata.get('includes_images') else 'restore', '/bundle/configuration'])
            except subprocess.CalledProcessError as error:
                raise ValueError('Сервис migrate: ошибка восстановления настроек, код %s; автоматический повтор запрещён'
                                 % error.returncode) from error
            state['done'].append('restore')
            state.pop('in_progress', None)
            save_install_state(state_path, state)
        if 'migrate' in batch and 'smtp-gateways' not in state['done']:
            if metadata.get('includes_images'):
                offer_smtp_gateways(active_base, directory, config, args.project, profiles)
            state['done'].append('smtp-gateways')
            save_install_state(state_path, state)
    wait_services(args.project, sorted(services))
    state['complete'] = True
    save_install_state(state_path, state)
    print('Установка MICE завершена: все включённые сервисы готовы, migrate завершён с кодом 0.')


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


def configure_production_bindings(args):
    """Choose published IPv4 addresses before preparing production .env."""
    overrides = dict(item.split('=', 1) for item in args.set)
    for key, label, port in (
            ('MICE_FRONTEND_HOST', 'Web frontend', '8080'),
            ('MICE_SMTP_PUBLISHED_HOST', 'SMTP', '12525')):
        if key in overrides:
            address = overrides[key]
        elif sys.stdin.isatty():
            if key == 'MICE_SMTP_PUBLISHED_HOST':
                print('SMTP: restrict access to trusted senders at the network firewall.', flush=True)
            address = input('%s bind IPv4 address (port %s; 0.0.0.0 = all interfaces, '
                            'Enter = 127.0.0.1): ' % (label, port)).strip() or '127.0.0.1'
        else:
            continue  # Preserve existing noninteractive behaviour.
        try:
            ipaddress.IPv4Address(address)
        except ValueError:
            raise ValueError('%s: invalid IPv4 bind address: %s' % (key, address))
        if key not in overrides:
            args.set.append(key + '=' + address)


def install_production(args):
    """One invocation; reuse the existing clean configuration-only restore."""
    directory = Path(args.directory).resolve()
    if os.geteuid() != 0:
        raise ValueError('Run installation as root')
    if getattr(args, 'resume', False):
        args.prepare = False
        install(args)
        return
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
    # Check before changing credentials, writing the marker or loading any tags.
    driver = capture(['docker', 'info', '--format', '{{.Driver}}']).strip()
    if driver == 'overlay2':
        check_layer_depth(archive_layer_depths(directory / 'images.tar'),
                          OVERLAY2_SAFE_LAYER_LIMIT, 'Установка на Docker overlay2')
    prepare_temporary_storage()
    configure_production_domain(args)
    configure_production_bindings(args)
    args.prepare = True
    install(args)
    run(['docker', 'load', '-i', directory / 'images.tar'])
    args.prepare = False
    install(args)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    p = commands.add_parser('export', description='Проверка и упаковка переносимого комплекта MICE.')
    p.add_argument('--container', default='mice-web-1', help='Работающий контейнер web (по умолчанию mice-web-1)')
    p.add_argument('--env', help='Путь к исходному .env (по умолчанию определяется по контейнеру)')
    p.add_argument('--output', help='Путь для выходного архива')
    p.add_argument('--with-images', action='store_true', help='Включить образы в архив')
    p.add_argument('--check-only', action='store_true', help='Выполнить предварительные проверки без создания архива и обновления контейнеров')
    p.add_argument('--offer-image-update', action='store_true',
                   help='Предложить пересоздать сервисы с отставшими образами')
    p = commands.add_parser('install')
    p.add_argument('--directory', default=str(HERE))
    p.add_argument('--project', default='mice')
    p.add_argument('--prepare', action='store_true')
    p.add_argument('--resume', action='store_true', help='Безопасно продолжить запуск по журналу установки')
    p.add_argument('--allow-landlock-fallback', action='store_true',
                   help='Explicitly approve reduced isolation if Landlock is unavailable (trusted synthetic tests only)')
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE', help='Dotenv overrides during --prepare')
    p = commands.add_parser('install-production')
    p.add_argument('--directory', default=str(HERE))
    p.add_argument('--project', default='mice')
    p.add_argument('--domain', help='Production DNS hostname without scheme or port')
    p.add_argument('--resume', action='store_true', help='Продолжить подготовленную установку без повторного импорта')
    p.add_argument('--allow-landlock-fallback', action='store_true',
                   help='Explicitly approve reduced isolation if Landlock is unavailable (trusted synthetic tests only)')
    p.add_argument('--set', action='append', default=[], metavar='KEY=VALUE')
    args = parser.parse_args()
    if args.action != 'export':
        # Compose shell variables otherwise take precedence over the approved .env value.
        os.environ.pop(LANDLOCK_ENV, None)
    {'export': export_cli, 'install': install, 'install-production': install_production}[args.action](args)


if __name__ == '__main__':
    main()
