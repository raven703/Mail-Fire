#!/usr/bin/env python3
"""Build source-only updates from verified local dependency seeds."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

try:
    from .deployment_bundle import PORTABLE_LAYER_LIMIT
except ImportError:
    from deployment_bundle import PORTABLE_LAYER_LIMIT

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ('runtime', 'parser', 'ocr', 'training', 'semantic', 'neural', 'surya',
              'converter', 'nginx', 'postgres', 'rabbitmq')
SOURCE_DIRS = ('app', 'mice', 'identity', 'records', 'pipeline', 'policy_engine',
               'templates', 'static', 'config', 'scripts')
STAGING_TREE = '.mice-source'
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
GIT_REVISION = re.compile(r'[0-9a-f]{40,64}')
REVISION_LABEL = 'org.opencontainers.image.revision'
RELEASE_LABELS = ('mice.component', 'mice.seed.id', 'mice.source.sha256',
                  'mice.deployment.strategy')
PR50_LOCK_REVISION = '2823579f5293dbbd4091054ee041ff7d0eb0b767'
RUNTIME_LOCKS = ('runtime/requirements.ubuntu.lock', 'requirements.django.lock')
PARSER_LOCKS = ('parser/requirements.ubuntu.lock', 'requirements.parser.lock')
COMPONENT_LOCKS = {
    'runtime': RUNTIME_LOCKS,
    'parser': PARSER_LOCKS,
    'ocr': PARSER_LOCKS + ('requirements.ocr.lock',),
    'training': RUNTIME_LOCKS + ('training/requirements.ubuntu.lock', 'requirements.training.lock'),
    'semantic': RUNTIME_LOCKS + ('semantic/requirements.ubuntu.lock', 'requirements.semantic.lock'),
    'neural': RUNTIME_LOCKS + ('neural/requirements.ubuntu.lock', 'requirements.neural.lock'),
    'surya': RUNTIME_LOCKS + ('surya/requirements.ubuntu.lock', 'surya/requirements.lock',
                             'surya/requirements.document.lock'),
}
# Conservative upper bound on the filesystem instructions in each recipe.
RECIPE_LAYERS = {'Dockerfile.application': 3, 'Dockerfile.frontend-offline': 5,
                 'Dockerfile.converter-offline': 2, 'Dockerfile.postgres-offline': 2,
                 'Dockerfile.rabbitmq-offline': 1}


def recipe_for(component):
    return {'converter': 'Dockerfile.converter-offline',
            'nginx': 'Dockerfile.frontend-offline',
            'postgres': 'Dockerfile.postgres-offline',
            'rabbitmq': 'Dockerfile.rabbitmq-offline'}.get(component, 'Dockerfile.application')


def application_inputs(context):
    return [*SOURCE_DIRS, 'manage.py', 'pyproject.toml', 'VERSION',
            *sorted(p.name for p in context.glob('requirements.*.lock'))]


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
        names = application_inputs(context)
    files = {context / recipe_for(component)}
    for name in names:
        path = context / name
        if path.is_dir():
            files.update(p for p in path.rglob('*') if p.is_file() or p.is_symlink())
        else:
            files.add(path)
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(context).as_posix().encode() + b'\0')
        digest.update(str(path.lstat().st_mode).encode() + b'\0')
        contents = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        digest.update(hashlib.sha256(contents).digest())
    return digest.hexdigest()


def stage_application(context, revision):
    stage = context / STAGING_TREE
    app = stage / 'app'
    app.mkdir(parents=True)
    for name in application_inputs(context):
        source = context / name
        if source.is_dir():
            shutil.copytree(source, app / name, symlinks=True)
        else:
            shutil.copy2(source, app / name, follow_symlinks=False)
    marker = app / '.mice-build-revision'
    marker.write_text(revision + '\n')
    marker.chmod(0o444)


def parse_bases(values):
    bases = {}
    for value in values:
        component, separator, reference = value.partition('=')
        if not separator or component not in COMPONENTS or not IMAGE_ID.fullmatch(reference):
            raise ValueError('Expected --base COMPONENT=sha256:<full local dependency seed ID>')
        if component in bases:
            raise ValueError(f'{component}: specify one dependency seed')
        bases[component] = reference
    return bases


def output(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def inspect_image(reference):
    return json.loads(output('docker', 'image', 'inspect', reference))[0]


def labels(image):
    return image['Config'].get('Labels') or {}


def layers(image):
    return image['RootFS'].get('Layers') or []


def pr50_seed(component, catalog):
    suffix = '0.24.0-loopback' if component == 'surya' else 'ubuntu26.04'
    tag = ('rabbitmq:4.4.1-management' if component == 'rabbitmq'
           else f'mice-security-pr50-{component}:{suffix}')
    return catalog[tag]


def validate_seed(component, seed, pr50_id, revision):
    info = labels(seed)
    seed_id = seed['Id']
    if any(key in info for key in RELEASE_LABELS):
        raise ValueError(f'{component}: {seed_id} is an application image. '
                         'Use the stable dependency seed ID from the build manifest.')
    if not IMAGE_ID.fullmatch(seed_id):
        raise ValueError(f'{component}: Docker did not resolve an immutable seed ID')
    if seed_id == pr50_id:
        seed_revision = PR50_LOCK_REVISION
    else:
        seed_revision = info.get('mice.dependency.revision', '')
        if info.get('mice.dependency.component') != component or not GIT_REVISION.fullmatch(seed_revision):
            raise ValueError(f'{component}: {seed_id} has no verified dependency seed provenance '
                             '(expected the documented PR50 ID or matching mice.dependency labels).')
    depth = len(layers(seed))
    added = RECIPE_LAYERS[recipe_for(component)]
    if depth + added > PORTABLE_LAYER_LIMIT:
        raise ValueError(f'{component}: dependency seed {seed_id} has {depth} layers; '
                         f'{added} more may exceed the {PORTABLE_LAYER_LIMIT}-layer budget.')
    locks = COMPONENT_LOCKS.get(component, ())
    if locks:
        try:
            changed = output('git', 'diff', '--name-only', seed_revision, revision, '--', *locks)
        except subprocess.CalledProcessError:
            raise ValueError(f'{component}: dependency seed revision {seed_revision} is unavailable. '
                             'Restore the verified seed and its Git provenance.') from None
        if changed:
            raise ValueError(f'{component}: dependency locks changed since {seed_revision}: '
                             f'{", ".join(changed.splitlines())}. Prepare a compatible seed offline.')


def validate_result(component, image, seed, source_sha, revision):
    info = labels(image)
    if any(info.get(key) != value for key, value in {
        'mice.component': component, 'mice.seed.id': seed['Id'],
        'mice.source.sha256': source_sha, REVISION_LABEL: revision,
    }.items()):
        raise ValueError(f'{component}: unexpected image provenance for {image["Id"]}')
    chain = layers(image)
    base = layers(seed)
    if len(chain) <= len(base) or chain[:len(base)] != base:
        raise ValueError(f'{component}: {image["Id"]} does not extend the verified seed {seed["Id"]}')
    if len(chain) > PORTABLE_LAYER_LIMIT:
        raise ValueError(f'{component}: {image["Id"]} has {len(chain)} layers; limit is {PORTABLE_LAYER_LIMIT}')
    if len(chain) - len(base) > RECIPE_LAYERS[recipe_for(component)]:
        raise ValueError(f'{component}: {image["Id"]} adds more layers than its source-only recipe')
    user = image['Config'].get('User') or ''
    if component != 'rabbitmq' and user.partition(':')[0] in ('', 'root', '0'):
        raise ValueError(f'{component}: {image["Id"]} runs as root')


def reusable_image(component, seed, source_sha):
    candidates = output('docker', 'image', 'ls', '-q', '--no-trunc', '--filter',
                        f'label=mice.source.sha256={source_sha}', '--filter',
                        f'label=mice.component={component}')
    for candidate in dict.fromkeys(candidates.splitlines()):
        try:
            image = inspect_image(candidate)
        except subprocess.CalledProcessError:
            continue
        revision = labels(image).get(REVISION_LABEL, '')
        tag = f'mice-{component}:{revision[:12]}'
        if not GIT_REVISION.fullmatch(revision) or tag not in (image.get('RepoTags') or ()):
            continue
        try:
            validate_result(component, image, seed, source_sha, revision)
        except ValueError as error:
            print(f'Skipping reuse: {error}', flush=True)
            continue
        return image, tag
    return None, None


def build_image(component, seed, recipe, revision, digest, context):
    seed_id = seed['Id']
    # BuildKit resolves a local tag on the containerd store. Create a private
    # alias from the validated ID so shared dependency tags can move safely.
    # Classic Docker resolves a bare ID directly with the local builder.
    use_buildkit = bool(seed.get('Descriptor'))
    options = ['--provenance=false'] if use_buildkit else []
    env = dict(os.environ, DOCKER_BUILDKIT='1' if use_buildkit else '0')
    suffix = context.name.lstrip('.')
    temporary_tag = f'mice-offline-build/{component}:{suffix}'
    alias = f'localhost/mice-offline-seed/{component}:{suffix}' if use_buildkit else None
    if alias:
        subprocess.run(['docker', 'image', 'tag', seed_id, alias], check=True)
    try:
        subprocess.run([
            'docker', 'build', '--pull=false', '--network=none', *options,
            '--build-arg', f'BASE_IMAGE={alias or seed_id}',
            '--build-arg', f'SOURCE_REVISION={revision}',
            '--label', f'mice.source.sha256={digest}',
            '--label', f'mice.component={component}',
            '--label', f'mice.seed.id={seed_id}',
            '-f', str(context / recipe), '-t', temporary_tag, str(context),
        ], check=True, env=env)
        image = inspect_image(temporary_tag)
        validate_result(component, image, seed, digest, revision)
        tag = f'mice-{component}:{revision[:12]}'
        subprocess.run(['docker', 'image', 'tag', image['Id'], tag], check=True)
        return image, tag
    finally:
        tags = [temporary_tag, alias] if alias else [temporary_tag]
        subprocess.run(['docker', 'image', 'rm', *tags], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--components', nargs='+', choices=COMPONENTS, default=list(COMPONENTS))
    parser.add_argument('--base', action='append', default=[], metavar='COMPONENT=SEED_ID',
                        help='Full sha256 ID of a verified local dependency seed')
    args = parser.parse_args()
    try:
        build(args, parse_bases(args.base))
    except ValueError as error:
        parser.exit(1, f'{error}\n')


def blocking_source_changes(dirty):
    # Local deployment settings and agent instructions are not COPY inputs.
    return [name for name in dirty.splitlines() if name not in ('compose.yaml', 'AGENTS.md')]


def build(args, bases):
    destination = args.output.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if output('git', 'rev-parse', '--abbrev-ref', 'HEAD') != 'main':
        raise SystemExit('Release builds require main')
    output('git', 'fetch', 'origin', 'main')
    revision = output('git', 'rev-parse', 'HEAD')
    if revision != output('git', 'rev-parse', 'FETCH_HEAD'):
        raise SystemExit('Release builds require current GitHub main')
    dirty = output('git', 'diff', 'HEAD', '--name-only')
    if blocking_source_changes(dirty):
        raise SystemExit('Commit tracked source changes before building revision-labelled images')
    # Validate every seed before starting any build.
    seeds = {}
    catalog = {row['image']: row['id'] for row in
               json.loads((ROOT / 'docs/security-ubuntu26-images.json').read_text())}
    for component in dict.fromkeys(args.components):
        pr50_id = pr50_seed(component, catalog)
        reference = bases.get(component, pr50_id)
        try:
            seed = inspect_image(reference)
        except subprocess.CalledProcessError:
            raise ValueError(f'{component}: local dependency seed {reference} is unavailable. '
                             'Restore the seed offline or pass an approved seed ID with --base.') from None
        validate_seed(component, seed, pr50_id, revision)
        if seed['Id'] != reference:
            raise ValueError(f'{component}: Docker resolved seed {reference} to {seed["Id"]}; use the local ID.')
        seeds[component] = seed
    # git archive excludes .env, local databases, TLS keys and untracked artifacts.
    with tempfile.TemporaryDirectory(prefix='.mice-source-', dir=destination) as temporary:
        context = Path(temporary)
        archive = subprocess.check_output(['git', 'archive', revision], cwd=ROOT)
        subprocess.run(['tar', '-xf', '-', '-C', temporary], input=archive, check=True)
        images = []
        if any(recipe_for(component) == 'Dockerfile.application' for component in seeds):
            stage_application(context, revision)
        for component, seed in seeds.items():
            recipe = recipe_for(component)
            digest = source_digest(context, component)
            image, tag = reusable_image(component, seed, digest)
            reused = image is not None
            if reused:
                print(f'{component}: current, reused {tag} ({image["Id"]})', flush=True)
            else:
                image, tag = build_image(component, seed, recipe, revision, digest, context)
            images.append(dict(component=component, tag=tag, id=image['Id'],
                               size=image['Size'], layers=len(layers(image)), seed=seed['Id'],
                               source_revision=labels(image)[REVISION_LABEL],
                               source_sha256=digest, reused=reused))
    (destination / 'images.json').write_text(json.dumps(images, indent=2) + '\n')
    (destination / 'source-revision.txt').write_text(revision + '\n')
    # The repository compose.yaml is the only live deployment definition.
    # Select this build by setting MICE_IMAGE_REVISION in its private .env.
    print(destination / 'images.json')


if __name__ == '__main__':
    main()
