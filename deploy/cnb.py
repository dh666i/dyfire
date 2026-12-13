"""Public CNB distribution endpoints. No local Docker or GitHub credentials."""
import hashlib
import json
import re
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO = 'chichi-ai/dyfire'
SITE = 'https://cnb.cool/' + REPO
HOST = 'docker.cnb.cool'
REGISTRY = 'https://' + HOST + '/v2/' + REPO
IMAGE = HOST + '/' + REPO
GHCR = 'ghcr.io/dh666i/dyfire'
DIGEST = re.compile(r'sha256:[a-f0-9]{64}')
MEDIA = 'application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'
FEED = 'dyfire-releases.json'


def pinned(value):
    repo, _, digest = str(value).partition('@')
    return repo in (GHCR, IMAGE) and bool(DIGEST.fullmatch(digest))


def digest_of(value):
    if not pinned(value):
        raise ValueError('镜像摘要无效')
    return value.split('@')[1]


def anonymous_token():
    endpoint = f'https://{HOST}/service/token?service=cnb-registry&scope=repository:{REPO}:pull'
    with urlopen(endpoint, timeout=6) as response:
        token = json.loads(response.read(32768))['token']
    if not isinstance(token, str) or not token:
        raise ValueError('CNB anonymous registry is unavailable')
    return token


def request(path, token, method='GET'):
    req = Request(REGISTRY + path, method=method, headers={'Accept': MEDIA, 'Accept-Encoding': 'identity'})
    req.add_unredirected_header('Authorization', 'Bearer ' + token)
    return req


def manifest(reference, token=None):
    if not DIGEST.fullmatch(reference) and not re.fullmatch(r'(web|browser)-[0-9]+\.[0-9]+\.[0-9]+', reference):
        raise ValueError('Invalid CNB reference')
    req = request('/manifests/' + reference, token or anonymous_token())
    with urlopen(req, timeout=8) as response:
        raw = response.read(2_000_001)
    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
    if len(raw) > 2_000_000 or (reference.startswith('sha256:') and digest != reference):
        raise ValueError('CNB manifest digest mismatch')
    return digest, json.loads(raw)


def exists(digest, token):
    if not DIGEST.fullmatch(digest):
        raise ValueError('Invalid CNB blob')
    try:
        with urlopen(request('/blobs/' + digest, token, 'HEAD'), timeout=8) as response:
            return response.status == 200 and response.headers.get('Docker-Content-Digest') == digest
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def feed(tag=None):
    if tag and not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', tag):
        raise ValueError('Invalid release tag')
    route = 'download/' + tag if tag else 'latest/download'
    req = Request(f'{SITE}/-/releases/{route}/{FEED}', headers={'Cache-Control': 'no-cache'})
    with urlopen(req, timeout=7) as response:
        raw = response.read(512001)
    if len(raw) > 512000:
        raise ValueError('Oversized update feed')
    value = json.loads(raw)
    rows = value.get('releases') if isinstance(value, dict) and value.get('format') == 1 else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 15:
        raise ValueError('Invalid CNB releases')
    last = None
    for row in rows:
        if (not isinstance(row, dict) or row.get('draft') is not False or row.get('prerelease') is not False
                or not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', str(row.get('tag_name')))
                or not isinstance(row.get('body'), str) or not isinstance(row.get('mirrored'), bool)):
            raise ValueError('Invalid CNB release')
        tag_name = row['tag_name']
        expected_url = (SITE + '/-/releases/tag/' if row['mirrored'] else
                        'https://github.com/dh666i/dyfire/releases/tag/') + tag_name
        version = tuple(map(int, tag_name[1:].split('.')))
        if row.get('html_url') != expected_url or (last is not None and version >= last):
            raise ValueError('Invalid release URL or order')
        last = version
    if not rows[0]['mirrored'] or (tag and rows[0]['tag_name'] != tag):
        raise ValueError('CNB release mismatch')
    return rows
