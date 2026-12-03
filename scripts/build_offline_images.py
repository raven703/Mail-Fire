#!/usr/bin/env python3
"""Build source-only updates from installed PR50 images; never pull packages."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ('runtime', 'parser', 'ocr', 'training', 'semantic', 'neural', 'surya',
              'converter', 'nginx', 'postgres', 'rabbitmq')


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    destination = args.output.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    revision = output('git', 'rev-parse', 'HEAD')
    if output('git', 'status', '--porcelain', '--untracked-files=no'):
        raise SystemExit('Commit tracked source changes before building revision-labelled images')
    # Validate every seed before starting any build.
    seeds = {}
    for component in COMPONENTS:
        tag = '0.24.0-loopback' if component == 'surya' else 'ubuntu26.04'
        reference = 'rabbitmq:4.4.1-management' if component == 'rabbitmq' else f'mice-security-pr50-{component}:{tag}'
        seeds[component] = json.loads(output('docker', 'image', 'inspect', reference))[0]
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
                'rabbitmq': 'Dockerfile.rabbitmq-offline',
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
            if component != 'rabbitmq':
                assert image['Config'].get('User') not in ('', 'root', '0')
            images.append(dict(component=component, tag=tag, id=image['Id'],
                               size=image['Size'], seed=seed['Id']))
    (destination / 'images.json').write_text(json.dumps(images, indent=2) + '\n')
    (destination / 'source-revision.txt').write_text(revision + '\n')
    # The repository compose.yaml is the only live deployment definition.
    # Select this build by setting MICE_IMAGE_REVISION in its private .env.
    print(destination / 'images.json')


if __name__ == '__main__':
    main()