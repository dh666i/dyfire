"""Sync a published GitHub release and encrypted OCI cache to chichiai/dyfire."""
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

from deploy import gitee_cache as cache
from scripts.release_candidate import REPO, gh_json, immutable, trusted_run

TARGET = f"https://gitee.com/{cache.REPO}.git"
API = f"https://gitee.com/api/v5/repos/{cache.REPO}"
REGISTRY = f"https://ghcr.io/v2/{REPO}"
MARK = "<!-- dyfire:encrypted-cache:v1 -->"
MAX_CACHE = 920_000_000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api(path, *, data=None, asset=None, missing=False, delete=False):
    token = os.environ["GITEE_TOKEN"]
    headers = {"Accept": "application/json", "User-Agent": "dyfire-release-mirror"}
    headers["Authorization"] = "token " + token
    payload = None
    if data is not None:
        payload = json.dumps(dict(data, access_token=token)).encode()
        headers["Content-Type"] = "application/json"
    if asset:
        name, content = asset
        if not cache.NAME.fullmatch(name) or len(content) > cache.CHUNK + cache.OVERHEAD:
            raise ValueError("Invalid attachment")
        boundary = uuid.uuid4().hex
        headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        payload = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n'
            f'{token}\r\n--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
        ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    req = Request(API+path, data=payload, headers=headers, method="DELETE" if delete else None)
    try:
        with build_opener(NoRedirect()).open(req, timeout=150) as response:
            result = response.read(2_000_001)
    except HTTPError as exc:
        if missing and exc.code == 404:
            return None
        raise RuntimeError(f"Gitee HTTP {exc.code} at {path}") from None
    if len(result) > 2_000_000:
        raise ValueError("Oversized response")
    return json.loads(result) if result and not delete else None


def published(tag):
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Expected a stable release tag")
    release = gh_json("api", f"repos/{REPO}/releases/latest")
    if release["tag_name"] != tag or release["draft"] or release["prerelease"]:
        raise ValueError("Only the current stable release can replace the cache")
    found = re.search(r"<!-- dyfire-manifest (.*?) -->", release["body"], re.S)
    if not found:
        raise ValueError("Missing release manifest")
    record = json.loads(found.group(1))
    commit = subprocess.check_output(["git", "rev-parse", tag+"^{commit}"], text=True).strip()
    if (record["version"] != tag[1:] or record["commit"] != commit or record["manifest_version"] != 2
            or set(record["components"]) != {"web", "browser"}):
        raise ValueError("Release does not match the published tag")
    subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], check=True)
    run = gh_json("api", f"repos/{REPO}/actions/runs/{int(record['build_run_id'])}")
    if not trusted_run(run, commit) or run.get("conclusion") != "success":
        raise ValueError("No matching successful main build")
    return record, release["body"][:found.start()].strip()


def sync_code(tag):
    # Prevent a GitHub checkout header or token appearing on the Gitee remote.
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1")
    helper = """!f() { if test "$1" = get; then printf '%s\\n' 'username=chichiai' "password=$GITEE_TOKEN"; fi; }; f"""
    git = ["git", "-c", "credential.helper=", "-c", "credential.helper="+helper,
           "-c", "http.followRedirects=false"]
    # Only public main and this release tag, never force-push over remote work.
    subprocess.run(git + ["push", TARGET, "HEAD:refs/heads/main", f"refs/tags/{tag}:refs/tags/{tag}"],
                   env=env, timeout=240, check=True)
    tip = subprocess.check_output(git+["ls-remote", TARGET, "refs/heads/main"], env=env,
                                  text=True, timeout=45).split()
    if not tip or tip[0] != subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip():
        raise RuntimeError("Gitee main did not match checkout")


def registry_auth():
    auth = base64.b64encode((os.environ["GITHUB_ACTOR"]+":"+os.environ["GH_TOKEN"]).encode()).decode()
    req = Request(f"https://ghcr.io/token?service=ghcr.io&scope=repository:{REPO}:pull")
    req.add_unredirected_header("Authorization", "Basic "+auth)
    with urlopen(req, timeout=30) as response:
        return json.load(response)["token"]


def read_registry(kind, digest, token, length=None):
    if kind not in ("manifests", "blobs") or not cache.DIGEST.fullmatch(digest):
        raise ValueError("Invalid registry object")
    req = Request(f"{REGISTRY}/{kind}/{digest}", headers={
        "Accept": "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
        if kind == "manifests" else "application/octet-stream", "Accept-Encoding": "identity"})
    req.add_unredirected_header("Authorization", "Bearer "+token)
    with urlopen(req, timeout=90) as response:
        data = response.read((length or 2_000_000)+1)
    if (length is not None and len(data) != length) or "sha256:"+hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Registry object failed digest verification")
    return data


def cache_plan(record, token):
    layers = {}
    manifests = {}
    for item in record["components"].values():
        digest = immutable(item["image"]).split("@")[1]
        data = read_registry("manifests", digest, token)
        manifests[digest] = data
        layers[digest] = len(data)
        for layer in json.loads(data)["layers"]:
            size, key = layer["size"], layer["digest"]
            if not cache.DIGEST.fullmatch(key) or type(size) is not int or size < 0:
                raise ValueError("Invalid OCI layer")
            if cache.MIN_LAYER <= size <= cache.MAX_LAYER:
                if layers.setdefault(key, size) != size:
                    raise ValueError("Conflicting OCI layer descriptors")
    return layers, manifests


def attachments(release_id):
    files = {}
    for page in range(1, 31):
        rows = api(f"/releases/{int(release_id)}/attach_files?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("Invalid Gitee attachment response")
        for entry in rows:
            name = entry["name"]
            if name in files:
                raise ValueError("Duplicate Gitee attachment")
            files[name] = entry
        if len(rows) < 100:
            return files
    raise ValueError("Too many attachments")


def cache_release(commit):
    release = api("/releases/tags/"+cache.TAG, missing=True)
    if not release:
        release = api("/releases", data={
            "tag_name": cache.TAG, "name": "Dyfire · 国内部署缓存",
            "target_commitish": commit, "prerelease": True,
            "body": "供服务器更新器按摘要复用的加密分块。使用说明见 deploy/README.md。\n\n"+MARK})
    if release["tag_name"] != cache.TAG or MARK not in release.get("body", ""):
        raise ValueError("Refusing to modify an unrelated Gitee release")
    return int(release["id"])


def upload(release_id, name, payload):
    # Reconcile ambiguous responses before any retry.
    for attempt in range(3):
        try:
            api(f"/releases/{release_id}/attach_files", asset=(name, payload))
            return
        except (OSError, RuntimeError):
            time.sleep(2**attempt)
            remote = attachments(release_id).get(name)
            if remote:
                if remote["size"] == len(payload):
                    return
                raise ValueError("Existing attachment has a different size")
            if attempt == 2:
                raise


def sync_cache(record, public):
    token = registry_auth()
    layers, manifests = cache_plan(record, token)
    expected = {name: n+cache.OVERHEAD for digest, size in layers.items()
                for name, n in cache.pieces(public, digest, size)}
    if sum(expected.values()) > MAX_CACHE:
        raise ValueError("Release exceeds the cache budget")
    release_id = cache_release(record["commit"])
    files = attachments(release_id)
    if any(files[name]["size"] != expected[name] for name in expected.keys() & files.keys()):
        raise ValueError("Conflicting Gitee cache attachment")
    pending = set(expected) - set(files)
    # A single managed rolling cache. Only evict stale, reproducible chunks
    # from this release if the incoming cache would exceed the budget.
    occupied = sum(int(row["size"]) for row in files.values()) + sum(expected[k] for k in pending)
    for name, entry in sorted(files.items(), key=lambda row: -int(row[1]["size"])):
        if occupied <= MAX_CACHE:
            break
        if cache.NAME.fullmatch(name) and name not in expected:
            api(f"/releases/{release_id}/attach_files/{int(entry['id'])}", delete=True)
            occupied -= int(entry["size"])
    if occupied > MAX_CACHE:
        raise ValueError("Insufficient space for Gitee cache")
    print(f"Reusing {len(expected)-len(pending)} pieces, uploading {len(pending)}.", flush=True)
    for digest, size in sorted(layers.items(), key=lambda row: -row[1]):
        parts = list(cache.pieces(public, digest, size))
        if not any(name in pending for name, _ in parts):
            continue
        raw = manifests.get(digest) or read_registry("blobs", digest, registry_auth(), size)
        offset = 0
        for name, n in parts:
            if name in pending:
                upload(release_id, name, cache.seal(public, name, raw[offset:offset+n]))
                print("Uploaded", name, n, flush=True)
            offset += n
        del raw
    files = attachments(release_id)
    if any(files.get(name, {}).get("size") != size for name, size in expected.items()):
        raise ValueError("Incomplete Gitee mirror")
    print("Cache inventory verified", len(expected), sum(expected.values()))


def main(tag):
    if not os.environ.get("GITEE_TOKEN"):
        raise ValueError("Configure GITEE_TOKEN as a repository Actions secret")
    record, notes = published(tag)
    sync_code(tag)
    if os.environ.get("DYFIRE_GITEE_PUBLIC_KEY"):
        key = base64.b64decode(os.environ["DYFIRE_GITEE_PUBLIC_KEY"], validate=True)
        sync_cache(record, cache.X25519PublicKey.from_public_bytes(key))
    if not api("/releases/tags/"+quote(tag), missing=True):
        api("/releases", data={"tag_name": tag, "target_commitish": record["commit"],
                               "name": "Dyfire "+tag, "body": notes, "prerelease": False})
    print("Gitee release", tag, "complete")


if __name__ == "__main__":
    main(sys.argv[1])
