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
