#!/usr/bin/env python3
"""Recover a local application dependency filesystem with its Docker config."""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile

try:
    from . import build_offline_images as build
except ImportError:
    import build_offline_images as build


def sha256(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def archived_config(source, tag, image_id):
    with tarfile.open(str(source), 'r:') as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        configs = [entry['Config'] for entry in manifest if tag in (entry.get('RepoTags') or ())]
        if len(configs) != 1:
            raise ValueError(f'Expected exactly one {tag} in the original Docker image archive')
        raw = archive.extractfile(configs[0]).read()
        config_id = sha256(raw)
        if image_id != config_id:
            # Classic Docker reports the config digest. The containerd image
            # store reports a manifest digest for a single-platform image.
            path = 'blobs/' + image_id.replace(':', '/')
            try:
                descriptor = archive.extractfile(path).read()
            except KeyError:
                raise ValueError(f'Original archive has no manifest for {image_id}') from None
            if sha256(descriptor) != image_id or json.loads(descriptor)['config']['digest'] != config_id:
                raise ValueError(f'Archived config for {tag} does not match local image {image_id}')
    return json.loads(raw)


def recoverable_components():
    return tuple(c for c in build.COMPONENTS
                 if c == 'nginx' or build.recipe_for(c) == 'Dockerfile.application')


def seed_config(component, original, config, tag=None):
    image_id = original['Id']
    if build.layers(original) != config['rootfs']['diff_ids']:
        raise ValueError('Archived config and local image have different filesystem layers')
    runtime = config['config']
    labels = runtime.get('Labels') or {}
    revision = labels.get(build.REVISION_LABEL, '')
    # Older frontend releases predate mice.component labels. Accept only the
    # explicitly selected, revision-tagged local Nginx release from the trusted
    # Docker archive, with the expected frontend runtime user. Never accept a
    # conflicting component label or an arbitrary unlabelled image.
    legacy_nginx = (component == 'nginx' and 'mice.component' not in labels
                    and tag == f'mice-nginx:{revision[:12]}'
                    and tag in (original.get('RepoTags') or ())
                    and runtime.get('User') == '101:101')
    if (component not in recoverable_components() or not build.GIT_REVISION.fullmatch(revision)
            or (labels.get('mice.component') != component and not legacy_nginx)):
        raise ValueError(f'{image_id} has no matching component and source revision')
    if runtime.get('Volumes'):
        raise ValueError('Recovery requires an image without declared volumes')
    changes = {key: value for key, value in labels.items()
               if key not in (*build.RELEASE_LABELS, build.REVISION_LABEL)}
    changes.update({'mice.dependency.component': component,
                    'mice.dependency.source': image_id,
                    'mice.dependency.revision': revision})
    runtime['Labels'] = changes
    # Keep runtime config, OS, architecture and variant from docker save.
    for key in ('parent', 'container', 'container_config', 'docker_version'):
        config.pop(key, None)
    config['history'] = [{'created_by': 'Recovered local dependency filesystem from ' + image_id}]
    return config


def write_seed(output, layer, config, tag):
    compressed = layer.with_suffix('.tar.gz')
    checksum = hashlib.sha256()
    with layer.open('rb') as source, compressed.open('wb') as destination:
        with gzip.GzipFile(filename='', fileobj=destination, mode='wb', compresslevel=1, mtime=0) as stream:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                checksum.update(block)
                stream.write(block)
    checksum = checksum.hexdigest()
    config['rootfs'] = {'type': 'layers', 'diff_ids': ['sha256:' + checksum]}
    raw = json.dumps(config, separators=(',', ':'), sort_keys=True).encode()
    config_name = sha256(raw).split(':')[1] + '.json'
    layer_name = checksum + '/layer.tar.gz'
    manifest = json.dumps([{'Config': config_name, 'RepoTags': [tag], 'Layers': [layer_name]}]).encode()
    with tarfile.open(str(output), 'x') as archive:
        for name, content in ((config_name, raw), ('manifest.json', manifest)):
            entry = tarfile.TarInfo(name)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
        archive.add(str(compressed), arcname=layer_name)


def recover(component, tag, original_archive, output):
    original = build.inspect_image(tag)
    image_id = original['Id']
    config = seed_config(component, original, archived_config(original_archive, tag, image_id), tag=tag)
    seed_tag = f'mice-offline-seed/{component}:recovered-{image_id[7:19]}'
    with tempfile.TemporaryDirectory(prefix='.mice-dependency-', dir=str(output.parent)) as temporary:
        stage = Path(temporary)
        layer = stage / 'layer.tar'
        # A new stopped container gives a merged image filesystem and has no
        # deployment mounts, writable application data or runtime secrets.
        cid = build.output('docker', 'create', '--pull=never', '--network=none', image_id)
        try:
            subprocess.run(['docker', 'export', '-o', str(layer), cid], check=True)
        finally:
            subprocess.run(['docker', 'rm', cid], check=True, stdout=subprocess.DEVNULL)
        prepared = stage / 'seed.tar'
        write_seed(prepared, layer, config, seed_tag)
        os.link(str(prepared), str(output))
    return seed_tag


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('component', choices=recoverable_components())
    parser.add_argument('image_tag', help='Exact existing application tag in the original docker save archive')
    parser.add_argument('original_archive', type=Path, help='Trusted original images.tar')
    parser.add_argument('--output', type=Path, required=True, help='New local seed archive')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Choose an output path that does not exist')
    try:
        tag = recover(args.component, args.image_tag, args.original_archive, args.output)
    except (ValueError, KeyError) as error:
        parser.exit(1, f'Seed recovery failed: {error}\n')
    print(f'{args.output}: {tag}. Load and validate this seed before using its local image ID.')


if __name__ == '__main__':
    main()
