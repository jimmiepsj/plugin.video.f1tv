#!/usr/bin/env python3
"""Build a Kodi repository site in the layout Kodi actually requests:

    addons.xml
    addons.xml.md5
    <addon.id>/<addon.id>-<version>.zip
    <addon.id>/<addon.id>-<version>.zip.md5
    <addon.id>/icon.png
    <addon.id>/changelog-<version>.txt

Root-level copies of the zips are also written so the repository bootstrap
zip can be picked from Kodi's file manager / a browser.
"""

import argparse
import hashlib
from pathlib import Path
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile


ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ADDON = ROOT / 'repository.jimmiepsj'
REPOSITORY_ID = 'repository.jimmiepsj'

# Allowlist: only these paths ship inside the add-on zip. Anything else in
# the working tree (notes, captures, session files, build output) stays out.
PACKAGE_FILES = ('addon.xml', 'main.py', 'service.py', 'tv.py', 'changelog.txt', 'LICENSE', 'README.md')
PACKAGE_DIRS = ('resources',)
EXCLUDED_PARTS = {'__pycache__', '.pytest_cache'}
ALLOWED_SUFFIXES = {'.py', '.xml', '.po', '.png'}


def _read_addon_identity(manifest_path):
    root = ET.parse(manifest_path).getroot()
    addon_id = root.attrib.get('id')
    version = root.attrib.get('version')
    if not addon_id or not version:
        raise ValueError('Add-on manifest must define id and version.')
    return addon_id, version


def _package_paths(addon_root):
    for name in PACKAGE_FILES:
        path = addon_root / name
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(
                'Required package file missing: {}'.format(path))
        yield path
    for name in PACKAGE_DIRS:
        base = addon_root / name
        if not base.is_dir():
            raise FileNotFoundError(
                'Required package directory missing: {}'.format(base))
        for path in sorted(base.rglob('*')):
            if not path.is_file() or path.is_symlink():
                continue
            if any(part in EXCLUDED_PARTS for part in path.parts):
                continue
            if path.suffix.lower() not in ALLOWED_SUFFIXES:
                raise ValueError(
                    'Resource file would be silently dropped from the '
                    'package: {}'.format(path))
            yield path


def _write_zip_md5(zip_path):
    digest = hashlib.md5(zip_path.read_bytes()).hexdigest()
    zip_path.with_suffix(zip_path.suffix + '.md5').write_text(
        digest, encoding='ascii'
    )
    return digest


def _publish_zip(output_path, addon_id, version, build_zip):
    """Write the zip into datadir/<addon.id>/ plus a root-level copy."""
    addon_dir = output_path / addon_id
    addon_dir.mkdir(parents=True, exist_ok=True)
    zip_path = addon_dir / '{}-{}.zip'.format(addon_id, version)
    build_zip(zip_path)
    _write_zip_md5(zip_path)
    shutil.copy2(zip_path, output_path / zip_path.name)
    return zip_path


def _add_addon_zip(output_path, addon_id, addon_root):
    _, version = _read_addon_identity(addon_root / 'addon.xml')

    def build_zip(zip_path):
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as archive:
            for path in _package_paths(addon_root):
                archive.write(path, Path(addon_id) / path.relative_to(addon_root))

    zip_path = _publish_zip(output_path, addon_id, version, build_zip)
    addon_dir = output_path / addon_id
    icon = addon_root / 'resources' / 'F1TV_Logo.png'
    if not icon.is_file():
        raise FileNotFoundError('Required package file missing: {}'.format(icon))
    shutil.copy2(icon, addon_dir / 'icon.png')
    changelog = addon_root / 'changelog.txt'
    if not changelog.is_file():
        raise FileNotFoundError(
            'Required package file missing: {}'.format(changelog))
    shutil.copy2(changelog, addon_dir / 'changelog-{}.txt'.format(version))
    return zip_path


def _add_repository_zip(output_path, icon_path):
    _, version = _read_addon_identity(REPOSITORY_ADDON / 'addon.xml')

    def build_zip(zip_path):
        with tempfile.TemporaryDirectory() as temporary_directory:
            staging = Path(temporary_directory) / REPOSITORY_ID
            staging.mkdir()
            shutil.copy2(REPOSITORY_ADDON / 'addon.xml', staging / 'addon.xml')
            shutil.copy2(icon_path, staging / 'icon.png')
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(staging.rglob('*')):
                    if path.is_file():
                        archive.write(path, path.relative_to(staging.parent))

    zip_path = _publish_zip(output_path, REPOSITORY_ID, version, build_zip)
    shutil.copy2(icon_path, output_path / REPOSITORY_ID / 'icon.png')
    return zip_path


def _write_repository_index(output_path, addon_manifests):
    addons_root = ET.Element('addons')
    for manifest_path in addon_manifests:
        addons_root.append(ET.parse(manifest_path).getroot())
    xml_bytes = ET.tostring(addons_root, encoding='utf-8', xml_declaration=True)
    (output_path / 'addons.xml').write_bytes(xml_bytes)
    checksum = hashlib.md5(xml_bytes).hexdigest()
    (output_path / 'addons.xml.md5').write_text(checksum, encoding='ascii')


def _write_download_index(output_path, addon_version, repository_version):
    # Kodi's HTTP directory parser lists links by their text, so the
    # link text must be the file name itself or no .zip shows up in
    # the file manager.
    links = (
        'repository.jimmiepsj-{}.zip'.format(repository_version),
        'plugin.video.f1tv-{}.zip'.format(addon_version),
        'addons.xml',
        'addons.xml.md5',
    )
    link_items = '\n'.join(
        '        <li><a href="{0}">{0}</a></li>'.format(filename)
        for filename in links
    )
    page = """<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>jimmiepsj Kodi Repository</title>
</head>
<body>
    <h1>jimmiepsj Kodi Repository</h1>
    <p>Use this source in Kodi's file manager to install the repository ZIP.</p>
    <ul>
{}
    </ul>
</body>
</html>
""".format(link_items)
    (output_path / 'index.html').write_text(page, encoding='utf-8')


def build(output_path):
    output_path = Path(output_path)
    if output_path.resolve() == ROOT.resolve():
        raise ValueError('Output directory must not be the repository root.')
    output_path.mkdir(parents=True, exist_ok=True)
    addon_manifest = ROOT / 'addon.xml'
    addon_id, addon_version = _read_addon_identity(addon_manifest)
    icon_path = ROOT / 'resources' / 'F1TV_Logo.png'
    repository_manifest = REPOSITORY_ADDON / 'addon.xml'
    _, repository_version = _read_addon_identity(repository_manifest)

    _add_addon_zip(output_path, addon_id, ROOT)
    repository_zip = _add_repository_zip(output_path, icon_path)
    _write_repository_index(output_path, [addon_manifest, repository_manifest])
    _write_download_index(output_path, addon_version, repository_version)
    return output_path / repository_zip.name


def main():
    parser = argparse.ArgumentParser(
        description='Build distributable Kodi add-on and repository files.'
    )
    parser.add_argument('--output', type=Path, required=True,
                        help='Directory where the repository site files will be written.')
    args = parser.parse_args()
    repository_zip = build(args.output)
    print('Built Kodi repository bootstrap ZIP: {}'.format(repository_zip))


if __name__ == '__main__':
    main()
