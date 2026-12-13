"""Optional encrypted Gitee layer cache. Docker still installs the GHCR digest."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

REPO = "chichiai/dyfire"
TAG = "dyfire-cache-v1"
BASE = f"https://gitee.com/{REPO}/releases/download/{TAG}/"
CHUNK = 32 * 1024**2
OVERHEAD = 32 + 12 + 16
MIN_LAYER = 64 * 1024
MAX_LAYER = 512 * 1024**2
CTR = ["ctr", "--namespace", "moby", "content"]
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
NAME = re.compile(r"dy1-[0-9a-f]{16}-[0-9a-f]{64}-\d{3}\.bin")


def public_bytes(key):
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def pieces(public, digest, size):
    if not DIGEST.fullmatch(digest) or type(size) is not int or not 0 < size <= MAX_LAYER:
        raise ValueError("Invalid cache layer")
    key_id = hashlib.sha256(public_bytes(public)).hexdigest()[:16]
    for index, offset in enumerate(range(0, size, CHUNK)):
        yield f"dy1-{key_id}-{digest[7:]}-{index:03d}.bin", min(CHUNK, size-offset)


def cipher(secret, name):
    # Each piece gets a fresh ephemeral key. Bind the recipient, layer and ordinal.
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=name.encode()).derive(secret)
    return AESGCM(key)


def seal(public, name, data):
    ephemeral = X25519PrivateKey.generate()
    nonce = os.urandom(12)
    encrypted = cipher(ephemeral.exchange(public), name).encrypt(nonce, data, name.encode())
    return public_bytes(ephemeral.public_key()) + nonce + encrypted


def unseal(private, name, data):
    ephemeral = X25519PublicKey.from_public_bytes(data[:32])
    return cipher(private.exchange(ephemeral), name).decrypt(data[32:44], data[44:], name.encode())


class CacheRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if (target.scheme != "https" or target.port not in (None, 443)
                or target.username is not None or target.password is not None
                or target.hostname not in {"gitee.com", "foruda.gitee.com", "raw.giteeusercontent.com"}):
            raise ValueError("Unexpected Gitee download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(name, length, deadline, tick, *, exact=True):
    if not NAME.fullmatch(name):
        raise ValueError("Invalid cache asset")
    req = Request(BASE + name, headers={"User-Agent": "dyfire-updater", "Accept-Encoding": "identity"})
    with build_opener(CacheRedirect()).open(req, timeout=10) as stream:
        advertised = int(stream.headers.get("Content-Length", length))
        if stream.status != 200 or advertised > length or (exact and advertised != length):
            raise ValueError("Unexpected download size")
        data = bytearray()
        while len(data) <= length:
            if time.monotonic() >= deadline:
                raise TimeoutError("Gitee cache deadline reached")
            block = stream.read1(min(256 * 1024, length+1-len(data)))
            if not block:
                break
            data.extend(block)
            tick(len(data))
        if len(data) > length or (exact and len(data) != length):
            raise ValueError("Truncated or oversized cache piece")
        return bytes(data)


def ingest(private, digest, size, deadline, tick):
    hasher = hashlib.sha256()
    with tempfile.TemporaryFile() as layer:
        for name, length in pieces(private.public_key(), digest, size):
            if time.monotonic() >= deadline:
                raise TimeoutError("Gitee cache deadline reached")
            record = fetch(name, length+OVERHEAD, deadline, lambda n: tick(layer.tell()+min(n, length)))
            plain = unseal(private, name, record)
            if len(plain) != length:
                raise ValueError("Incorrect plaintext length")
            hasher.update(plain)
            layer.write(plain)
            del record, plain
        if layer.tell() != size or "sha256:"+hasher.hexdigest() != digest:
            raise ValueError("Gitee layer does not match GHCR")
        layer.seek(0)
        subprocess.run(CTR+["ingest", "--expected-size", str(size), "--expected-digest", digest,
                            "dyfire-"+digest[7:]], stdin=layer, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=45, check=True)


def load_key(key_path):
    if key_path.is_symlink() or key_path.stat().st_mode & 0o077:
        raise ValueError("Unsafe cache key permissions")
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, X25519PrivateKey):
        raise ValueError("Wrong cache key type")
    return key


def manifest(key_path, digest):
    key = load_key(key_path)
    name, _ = next(pieces(key.public_key(), digest, 1))
    data = fetch(name, 2_000_000+OVERHEAD, time.monotonic()+12, lambda _: None, exact=False)
    raw = unseal(key, name, data)
    if "sha256:"+hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Gitee manifest does not match release digest")
    return json.loads(raw)


def warm(layers, publish, key_path, deadline):
    if not layers or not key_path.is_file() or not shutil.which("ctr"):
        return 0
    key = load_key(key_path)
    present = set(subprocess.check_output(CTR+["ls", "-q"], timeout=10, text=True).splitlines())
    missing = [(d, n) for d, n in layers.items() if d not in present and MIN_LAYER <= n <= MAX_LAYER]
    total = sum(layers.values())
    reused = sum(n for d, n in layers.items() if d in present)
    done = 0
    ready = sum(d in present for d in layers)
    start = time.monotonic()
    last = None

    def tick(size, force=False):
        nonlocal last
        now = time.monotonic()
        if not force and last is not None and now-last < 2:
            return
        last = now
        resolved = reused + done + size
        publish({"label": "正在从 Gitee 下载并校验镜像层", "source": "gitee",
                 "total_bytes": total, "resolved_bytes": resolved,
                 "reused_bytes": reused, "downloaded_bytes": done+size,
                 "bytes_per_second": round((done+size)/max(1, now-start)),
                 "layers_ready": ready, "layers_total": len(layers), "attempt": 1,
                 "percent": min(99.9, round(resolved*100/total, 1)), "idle_seconds": 0})

    for digest, size in sorted(missing, key=lambda item: -item[1]):
        tick(0, True)
        ingest(key, digest, size, deadline, tick)
        done += size
        ready += 1
        tick(0, True)
    return done


def prefetch(layers, publish, deadline):
    root = Path(os.environ["DYFIRE_DEPLOY_DIR"])
    return warm(layers, publish, root/"secrets/gitee-cache.pem", min(deadline, time.monotonic()+300))
