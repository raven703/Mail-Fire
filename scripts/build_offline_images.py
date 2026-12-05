#!/usr/bin/env python3
"""Build source-only updates from installed PR50 images; never pull packages."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ('runtime', 'parser', 'ocr', 'training', 'semantic', 'neural', 'surya',
              'converter', 'nginx', 'postgres', 'rabbitmq')
SOURCE_DIRS = ('app', 'mice', 'identity', 'records', 'pipeline', 'policy_engine',
               'templates', 'static', 'config', 'scripts')


def recipe_for(component):
    return {'converter': 'Dockerfile.converter-offline',
            'nginx': 'Dockerfile.frontend-offline',
            'postgres': 'Dockerfile.postgres-offline',
            'rabbitmq': 'Dockerfile.rabbitmq-offline'}.get(component, 'Dockerfile.application')


def source_digest(context, component):
    """Hash the build recipe and its committed COPY inputs, not local files."""
    if component == 'nginx':
        names = ['static', 'config/nginx.official.conf', 'config/nginx.django.conf',
                 'scripts/native_resource_probe.sh']
    elif component == 'converter':
        names = ['converter/server.py', 'converter/validation.py', 'scripts/native_resource_probe.sh']
    elif component == 'postgres':
        names = ['infrastructure/postgres/entrypoint.sh', 'scripts/native_resource_probe.sh']
    elif component == 'rabbitmq':
        names = ['scripts/native_resource_probe.sh']
    else:
        names = [*SOURCE_DIRS, 'manage.py', 'pyproject.toml',
                 *[p.name for p in context.glob('requirements.*.lock')]]
    files = {context / recipe_for(component)}
    for name in names:
        path = context / name
        files.update(p for p in path.rglob('*') if p.is_file()) if path.is_dir() else files.add(path)
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(context).as_posix().encode() + b'\0' + path.read_bytes() + b'\0')
    return digest.hexdigest()


def parse_bases(values):
    bases = {}
    for value in values:
        component, separator, reference = value.partition('=')
        if not separator or component not in COMPONENTS or not reference:
            raise ValueError('Expected --base COMPONENT=LOCAL_IMAGE')
        bases[component] = reference
    return bases


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--components', nargs='+', choices=COMPONENTS, default=list(COMPONENTS))
    parser.add_argument('--base', action='append', default=[], metavar='COMPONENT=LOCAL_IMAGE',
                        help='Use an already installed image; never pull it')
    args = parser.parse_args()
    destination = args.output.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    revision = output('git', 'rev-parse', 'HEAD')
    dirty = output('git', 'diff', 'HEAD', '--name-only')
    if any(name != 'compose.yaml' for name in dirty.splitlines()):
        raise SystemExit('Commit tracked source changes before building revision-labelled images')
    # Validate every seed before starting any build.
    seeds = {}
    bases = parse_bases(args.base)
    for component in dict.fromkeys(args.components):
        tag = '0.24.0-loopback' if component == 'surya' else 'ubuntu26.04'
        reference = bases.get(component) or ('rabbitmq:4.4.1-management' if component == 'rabbitmq' else f'mice-security-pr50-{component}:{tag}')
        seeds[component] = json.loads(output('docker', 'image', 'inspect', reference))[0]
    # git archive excludes .env, local databases, TLS keys and untracked artifacts.
    with tempfile.TemporaryDirectory(prefix='.mice-source-', dir=destination) as temporary:
        context = Path(temporary)
        archive = subprocess.check_output(['git', 'archive', revision], cwd=ROOT)
        subprocess.run(['tar', '-xf', '-', '-C', temporary], input=archive, check=True)
        images = []
        for component, seed in seeds.items():
            recipe = recipe_for(component)
            digest = source_digest(context, component)
            tag = f'mice-{component}:{revision[:12]}'
            matching = output('docker', 'image', 'ls', '-q', '--filter',
                              f'label=mice.source.sha256={digest}', '--filter',
                              f'label=mice.component={component}')
            if matching:
                # Same recipe, sources and dependency seed: reuse without building.
                for candidate in dict.fromkeys(matching.splitlines()):
                    existing = json.loads(output('docker', 'image', 'inspect', candidate))[0]
                    if existing['Config'].get('Labels', {}).get('mice.seed.id') == seed['Id']:
                        images.append(dict(component=component, tag=existing['RepoTags'][0],
                                           id=existing['Id'], size=existing['Size'],
                                           seed=seed['Id'], source_sha256=digest, reused=True))
                        break
                else:
                    matching = ''
                if matching:
                    print(f'{component}: current, reused {existing["Id"]}', flush=True)
                    continue
            subprocess.run([
                'docker', 'build', '--pull=false', '--network=none',
                '--build-arg', f'BASE_IMAGE={seed["Id"]}',
                '--build-arg', f'SOURCE_REVISION={revision}',
                '--label', f'mice.source.sha256={digest}',
                '--label', f'mice.component={component}',
                '--label', f'mice.seed.id={seed["Id"]}',
                '-f', str(context / recipe), '-t', tag, temporary,
            ], check=True)
            image = json.loads(output('docker', 'image', 'inspect', tag))[0]
            assert image['RootFS']['Layers'][:len(seed['RootFS']['Layers'])] == seed['RootFS']['Layers']
            if component != 'rabbitmq':
                assert image['Config'].get('User') not in ('', 'root', '0')
            images.append(dict(component=component, tag=tag, id=image['Id'],
                               size=image['Size'], seed=seed['Id'], source_sha256=digest, reused=False))
    (destination / 'images.json').write_text(json.dumps(images, indent=2) + '\n')
    (destination / 'source-revision.txt').write_text(revision + '\n')
    # The repository compose.yaml is the only live deployment definition.
    # Select this build by setting MICE_IMAGE_REVISION in its private .env.
    print(destination / 'images.json')


if __name__ == '__main__':
    main()