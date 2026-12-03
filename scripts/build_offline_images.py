#!/usr/bin/env python3
"""Build source-only updates from installed PR50 images; never pull packages."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ('runtime', 'parser', 'ocr', 'training', 'semantic', 'neural', 'surya',
              'converter', 'nginx', 'postgres')


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    destination = args.output.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    revision = output('git', 'rev-parse', 'HEAD')
    # Validate every seed before starting any build.
    seeds = {}
    for component in COMPONENTS:
        tag = '0.24.0-loopback' if component == 'surya' else 'ubuntu26.04'
        seeds[component] = json.loads(output(
            'docker', 'image', 'inspect', f'mice-security-pr50-{component}:{tag}'))[0]
        seeds[component]['local_reference'] = f'mice-offline-seed/{component}:{seeds[component]["Id"][7:19]}'
        subprocess.run(['docker', 'tag', seeds[component]['Id'],
                        seeds[component]['local_reference']], check=True)
    # git archive excludes .env, local databases, TLS keys and untracked artifacts.
    with tempfile.TemporaryDirectory(prefix='mice-source-') as temporary:
        context = Path(temporary)
        archive = subprocess.check_output(['git', 'archive', revision], cwd=ROOT)
        subprocess.run(['tar', '-xf', '-', '-C', temporary], input=archive, check=True)
        images = []
        for component, seed in seeds.items():
            recipe = {
                'converter': 'Dockerfile.converter-offline',
                'nginx': 'Dockerfile.frontend-offline',
                'postgres': 'Dockerfile.postgres-offline',
            }.get(component, 'Dockerfile.application')
            tag = f'mice-{component}:{revision[:12]}'
            subprocess.run([
                'docker', 'build', '--pull=false', '--network=none',
                '--build-arg', f'BASE_IMAGE={seed["local_reference"]}',
                '--build-arg', f'SOURCE_REVISION={revision}',
                '-f', str(context / recipe), '-t', tag, temporary,
            ], check=True)
            image = json.loads(output('docker', 'image', 'inspect', tag))[0]
            assert image['RootFS']['Layers'][:len(seed['RootFS']['Layers'])] == seed['RootFS']['Layers']
            assert image['Config'].get('User') not in ('', 'root', '0')
            images.append(dict(component=component, tag=tag, id=image['Id'],
                               size=image['Size'], seed=seed['Id']))
        images.append(dict(component='rabbitmq', tag='rabbitmq:4.4.1-management',
                           **{key: value for key, value in zip(
                               ('id', 'size'), (lambda d: (d['Id'], d['Size']))(
                                   json.loads(output('docker', 'image', 'inspect',
                                                     'rabbitmq:4.4.1-management'))[0]))}))
    (destination / 'images.json').write_text(json.dumps(images, indent=2) + '\n')
    (destination / 'source-revision.txt').write_text(revision + '\n')
    # Keep interpolation intact: never export docker compose config with real secrets.
    import yaml
    compose = yaml.safe_load((ROOT / 'compose.yaml').read_text())
    mapping = {f'mice-security-pr50-{i["component"]}:' + (
        '0.24.0-loopback' if i['component'] == 'surya' else 'ubuntu26.04'): i['tag']
        for i in images if i['component'] != 'rabbitmq'}
    for service in compose['services'].values():
        service.pop('build', None)
        service['image'] = mapping.get(service['image'], service['image'])
        service['pull_policy'] = 'never'
    compose.pop('x-worker', None)
    compose['services']['frontend']['volumes'] = ['resources:/mice-metrics']
    (destination / 'compose.yaml').write_text(yaml.safe_dump(compose, sort_keys=False))
    (destination / 'scripts').mkdir(exist_ok=True)
    shutil.copy2(ROOT / 'scripts/native_resource_probe.sh', destination / 'scripts')
    shutil.copy2(ROOT / '.env.example', destination / '.env.example')
    print(destination / 'images.json')


if __name__ == '__main__':
    main()