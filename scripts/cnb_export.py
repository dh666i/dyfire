"""GitHub Actions only. Export the exact release manifests and new OCI blobs."""
import base64
import hashlib
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen
from zipfile import ZipFile

from deploy import cnb
from scripts.cnb_release import published
from scripts.release_candidate import REPO


def ghcr_token():
    auth = base64.b64encode((os.environ['GITHUB_ACTOR'] + ':' + os.environ['GH_TOKEN']).encode())
    req = Request(f'https://ghcr.io/token?service=ghcr.io&scope=repository:{REPO}:pull')
    req.add_unredirected_header('Authorization', 'Basic ' + auth.decode())
    with urlopen(req, timeout=30) as response:
        return json.load(response)['token']


def source(kind, digest, token):
    if not cnb.DIGEST.fullmatch(digest):
        raise ValueError('Invalid OCI descriptor')
    req = Request(f'https://ghcr.io/v2/{REPO}/{kind}/{digest}',
                  headers={'Accept': cnb.MEDIA if kind == 'manifests' else 'application/octet-stream',
                           'Accept-Encoding': 'identity'})
    req.add_unredirected_header('Authorization', 'Bearer ' + token)
    return urlopen(req, timeout=120)


def export(manifest, destination):
    github = ghcr_token()
    anonymous = cnb.anonymous_token()
    layers = {}
    configs = set()
    reused = 0
    with ZipFile(destination, 'x') as archive:
        for name, item in manifest['components'].items():
            digest = cnb.digest_of(item['image'])
            with source('manifests', digest, github) as response:
                raw = response.read(2_000_001)
            if len(raw) > 2_000_000 or 'sha256:' + hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError('Invalid GHCR manifest')
            archive.writestr(name + '.json', raw)
            content = json.loads(raw)
            # Skopeo reads the runtime configuration from its local dir: source
            # even when the destination already has every filesystem layer.
            configs.add(content['config']['digest'])
            for part in [content['config'], *content['layers']]:
                if layers.setdefault(part['digest'], part['size']) != part['size']:
                    raise ValueError('Inconsistent layer size')
        for digest, size in layers.items():
            if digest not in configs and cnb.exists(digest, anonymous):
                reused += size
                continue
            with source('blobs', digest, github) as response, archive.open(digest[7:], 'w') as target:
                checksum = hashlib.sha256()
                count = 0
                while block := response.read(1024 * 1024):
                    count += len(block)
                    if count > size:
                        raise ValueError('Oversized OCI blob')
                    target.write(block)
                    checksum.update(block)
                if count != size or 'sha256:' + checksum.hexdigest() != digest:
                    raise ValueError('OCI blob digest mismatch')
    print(f'Verified {len(layers)} distinct blobs, reused {reused} bytes, exported {sum(layers.values())-reused} bytes')


if __name__ == '__main__':
    record, _ = published(os.environ['RELEASE_TAG'])
    output = Path('.artifacts/cnb-export.zip')
    output.parent.mkdir(parents=True, exist_ok=True)
    export(record, output)
