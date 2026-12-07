"""Read-only inventory and delta planning for offline MICE updates."""
import argparse
import json
import re
from pathlib import Path

from deployment_bundle import (HERE, compose, capture, inspect, digest,
                               running_containers, checked_images,
                               check_layer_depth, PORTABLE_LAYER_LIMIT)

REVISION = re.compile(r'^MICE_[A-Z0-9_]+_REVISION$')
MANAGED = ('compose.yaml', 'install.sh', 'update.sh', 'export-update.sh',
           'scripts/deployment_bundle.py', 'scripts/deployment_database.py',
           'scripts/deployment_update.py')


def inventory(directory, project):
    directory = Path(directory).resolve()
    base = compose(directory, project)
    config = json.loads(capture(base + ['--profile', '*', 'config', '--format', 'json']))
    running = running_containers(project)
    checked_images(config, running)
    images = {}
    services = {}
    for name, spec in sorted(config['services'].items()):
        tag = spec['image']
        services[name] = tag
        if tag in images:
            continue
        row = inspect('image', tag)
        labels = row['Config'].get('Labels') or {}
        images[tag] = {'id': row['Id'], 'layers': row['RootFS']['Layers'],
                       'source': labels.get('mice.source.sha256', ''),
                       'revision': labels.get('org.opencontainers.image.revision', ''),
                       'platform': [row.get('Os'), row.get('Architecture')]}
    files = {}
    for relative in MANAGED:
        path = directory / relative
        if path.is_file() and not path.is_symlink():
            files[relative] = digest(path)
    # Never export resolved Compose, container environment or dotenv contents.
    return {'version': 1, 'services': services, 'images': images,
            'files': files, 'running': sorted(set(
                c['Config']['Labels']['com.docker.compose.service'] for c in running))}


def same_image(left, right):
    # Fail closed when identity is ambiguous across image stores.
    return all(left.get(key) == right.get(key) for key in
               ('id', 'layers', 'source', 'platform'))


def plan(baseline, target):
    if baseline.get('version') != 1 or target.get('version') != 1:
        raise ValueError('Неподдерживаемая версия манифеста')
    images = sorted(tag for tag, row in target['images'].items()
                    if tag not in baseline['images'] or
                    not same_image(baseline['images'][tag], row))
    check_layer_depth([(tag, len(target['images'][tag]['layers'])) for tag in images],
                      PORTABLE_LAYER_LIMIT, 'Пакет обновления')
    files = sorted(path for path in set(baseline['files']) | set(target['files'])
                   if baseline['files'].get(path) != target['files'].get(path))
    if not set(files).issubset(MANAGED):
        raise ValueError('Неизвестный управляемый файл')
    services = sorted(name for name, tag in target['services'].items()
                      if baseline['services'].get(name) != tag or tag in images)
    return {'images': images, 'files': files, 'services': services,
            'removed_services': sorted(set(baseline['services']) - set(target['services']))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', default=str(HERE))
    parser.add_argument('--project', default='mice')
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('inventory')
    p = commands.add_parser('plan')
    p.add_argument('baseline', type=Path)
    args = parser.parse_args()
    try:
        current = inventory(args.directory, args.project)
        result = current if args.action == 'inventory' else plan(
            json.loads(args.baseline.read_text()), current)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, 'Ошибка подготовки обновления: %s\n' % exc)


if __name__ == '__main__':
    main()
