"""M-Lib home engine.

Runs quietly on the listener's own computer. It connects out to their M-Lib server (no
open ports, works behind any router), receives the songs they ask for on any device, and
downloads them from YouTube over this computer's own internet connection, so the shared
server is not the one YouTube sees. Installed by the setup file from M-Lib Settings; starts
at login, updates itself, and removes its autostart when it is removed in Settings.

    mlib_engine.py --home DIR                      run (what autostart does)
    mlib_engine.py --home DIR --claim CODE --server URL --platform P --name N
    mlib_engine.py --home DIR --wait-online SECONDS
"""
import argparse
import base64
import hashlib
import json
import logging
import logging.handlers
import os
import platform as platform_mod
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import requests

LOCK_PORT = 47831
WORKERS = 3
UPDATE_CHECK_SECONDS = 6 * 60 * 60
CONNECT_TIMEOUT = 10
POLL_READ_TIMEOUT = 60
UPLOAD_READ_TIMEOUT = 300
ENGINE_RELEASE = 2
# Ed25519 public key for signed update manifests (private key is kept off the server).
MANIFEST_PUBLIC_KEY = "f7f812fd41d65337159513c7a967e75deeb8a06e2d16560c143bb6cab0ad5558"
# Pinned WebAuthn ES256 passkey (all empty until enrolled and pinned in a laptop-signed release).
PASSKEY_RP_ID = "mlib-sign.github.io"
PASSKEY_ORIGIN = "https://mlib-sign.github.io"
PASSKEY_CREDENTIAL_ID = "peV9fhZVOBAxG2eusZo6uw"
PASSKEY_PUBLIC_KEY = "3059301306072a8648ce3d020106082a8648ce3d030107034200041a841004e5957dbf6b65233c225303b7a212ff949050b364b6cef9c9aca087cd5f2f5ead277db868c1d8cd01058a818743f7ee02cdc0c0ccf6f24a6904897839"
MANIFEST_FILES = ("app.py", "mlib_engine.py", "music_catalog.py", "requirements.txt")

log = logging.getLogger("mlib-engine")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # pythonw must not flash console windows
LAST_MANIFEST_VERSION = {"value": ""}


def default_home():
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "M-Lib Engine")
    return os.path.join(os.path.expanduser("~"), ".mlib-engine")


def platform_name():
    if os.name == "nt":
        return "windows"
    return "mac" if sys.platform == "darwin" else "linux"


# --- config ------------------------------------------------------------------------------
def config_path(home):
    return os.path.join(home, "config.json")


def load_config(home):
    try:
        # utf-8-sig: Windows PowerShell writes a byte-order mark.
        with open(config_path(home), encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(home, config):
    os.makedirs(home, exist_ok=True)
    tmp = config_path(home) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(config, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, config_path(home))


# --- server API --------------------------------------------------------------------------
class Revoked(Exception):
    """The server no longer knows this engine (removed in Settings or account deleted)."""


class ServerClient:
    def __init__(self, server, token=None, session=None):
        self.server = server.rstrip("/")
        self.token = token
        self._injected_session = session
        self._local = threading.local()
        if session is not None:
            session.headers["User-Agent"] = "M-Lib-Engine"

    @property
    def session(self):
        if self._injected_session is not None:
            return self._injected_session
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers["User-Agent"] = "M-Lib-Engine"
            self._local.session = sess
        return sess

    def _headers(self, extra=None):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        headers.update(extra or {})
        return headers

    def _check(self, resp):
        if resp.status_code == 401 and self.token:
            raise Revoked(resp.text[:200])
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def post(self, path, body, read_timeout=30):
        resp = self.session.post(self.server + path, json=body, headers=self._headers(), timeout=(CONNECT_TIMEOUT, read_timeout))
        return self._check(resp)

    def get(self, path, read_timeout=30):
        return self._check(self.session.get(self.server + path, headers=self._headers(), timeout=(CONNECT_TIMEOUT, read_timeout)))

    def get_bytes(self, path):
        resp = self.session.get(self.server + path, timeout=(CONNECT_TIMEOUT, 120))
        resp.raise_for_status()
        return resp.content

    def upload(self, job_id, path, filename, ext):
        with open(path, "rb") as f:
            resp = self.session.put(
                f"{self.server}/api/engine/agent/jobs/{urllib.parse.quote(job_id)}/file",
                data=f,
                headers=self._headers({
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(os.path.getsize(path)),
                    "X-Mlib-Ext": ext,
                    "X-Mlib-Filename": urllib.parse.quote(filename),
                }),
                timeout=(CONNECT_TIMEOUT, UPLOAD_READ_TIMEOUT),
            )
        return self._check(resp)

    def result(self, job_id, body):
        return self.post(f"/api/engine/agent/jobs/{urllib.parse.quote(job_id)}/result", body)


def claim(home, server, code, platform, name, client_factory=ServerClient):
    """Exchange a one-time setup code for this computer's engine token. Exit code."""
    client = client_factory(server)
    try:
        data = client.post("/api/engine/agent/claim", {"setupCode": code, "name": name, "platform": platform})
    except requests.HTTPError:
        existing = load_config(home)
        if existing.get("token") and existing.get("server") == server.rstrip("/"):
            try:
                client_factory(server, existing["token"]).get("/api/engine/agent/whoami")
                print("This computer is already connected to M-Lib.")
                return 0
            except (Revoked, requests.RequestException):
                pass
        print("This setup file was already used or is more than an hour old. Download a new one from M-Lib Settings.")
        return 3
    except requests.RequestException as exc:
        print(f"Could not reach M-Lib: {exc}")
        return 2
    save_config(home, {"server": server.rstrip("/"), "token": data["token"]})
    print("Connected to your M-Lib account.")
    return 0


def wait_online(client, seconds, sleep=time.sleep):
    deadline = time.monotonic() + seconds
    while True:
        try:
            if client.get("/api/engine/agent/whoami").get("online"):
                return True
        except (Revoked, requests.RequestException):
            pass
        if time.monotonic() >= deadline:
            return False
        sleep(2)


# --- self-update -------------------------------------------------------------------------
def _sha256_file(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


_MAX_RELEASE = 2147483647
_MAX_PASSKEY_BYTES = 4096
_MIN_AUTH_DATA_BYTES = 37
_MAX_AUTH_DATA_BYTES = 512
_MAX_CLIENT_DATA_BYTES = 1024
_MAX_SIG_BYTES = 80
_PASSKEY_REQUIRED_KEYS = frozenset(("v", "alg", "credentialId", "authenticatorData", "clientDataJSON", "signature"))
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFC
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_P256_SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+")
_RP_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?")
_HEX64_LOWER_RE = re.compile(r"[0-9a-f]{64}")
_HEX128_RE = re.compile(r"[0-9a-fA-F]{128}")
_HEX64_RE = re.compile(r"[0-9a-fA-F]{64}")
_HEX182_RE = re.compile(r"[0-9a-fA-F]{182}")
_ENGINE_RELEASE_LINE_RE = re.compile(r"ENGINE_RELEASE[ \t]*=[ \t]*([1-9][0-9]{0,9})[ \t]*")


def _reject_json_constant(token):
    raise ValueError(f"forbidden JSON constant: {token}")


def _decode_strict_base64url(value):
    if not isinstance(value, str) or not value or len(value) % 4 == 1 or not _B64URL_RE.fullmatch(value):
        return None
    try:
        padded = value + "=" * ((-len(value)) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
            return None
        return raw
    except Exception:
        return None


def _loads_json_no_dups(text):
    if not isinstance(text, str) or text.startswith("\ufeff"):
        raise ValueError("invalid JSON text")

    def hook(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError("duplicate key")
            obj[k] = v
        return obj

    obj = json.loads(text, object_pairs_hook=hook, parse_constant=_reject_json_constant)
    if not isinstance(obj, dict):
        raise ValueError("expected JSON object")
    return obj


def _parse_strict_der_ecdsa(sig):
    if not isinstance(sig, (bytes, bytearray)) or len(sig) < 8 or len(sig) > _MAX_SIG_BYTES:
        return None
    if sig[0] != 0x30:
        return None
    seq_len = sig[1]
    if seq_len >= 0x80 or 2 + seq_len != len(sig):
        return None
    pos = 2
    vals = []
    for _ in range(2):
        if pos + 2 > len(sig) or sig[pos] != 0x02:
            return None
        ln = sig[pos + 1]
        if ln == 0 or ln >= 0x80 or pos + 2 + ln > len(sig):
            return None
        raw = sig[pos + 2 : pos + 2 + ln]
        if raw[0] & 0x80:
            return None
        if ln > 1 and raw[0] == 0x00 and not (raw[1] & 0x80):
            return None
        val = int.from_bytes(raw, "big")
        if val < 1 or val >= _P256_N:
            return None
        vals.append(val)
        pos += 2 + ln
    if pos != len(sig):
        return None
    return vals[0], vals[1]


def _validate_p256_spki_hex(hex_str):
    if not isinstance(hex_str, str) or not _HEX182_RE.fullmatch(hex_str):
        return None
    der = bytes.fromhex(hex_str)
    if not der.startswith(_P256_SPKI_PREFIX + b"\x04"):
        return None
    x = int.from_bytes(der[27:59], "big")
    y = int.from_bytes(der[59:91], "big")
    if x < 0 or x >= _P256_P or y < 0 or y >= _P256_P:
        return None
    if (y * y) % _P256_P != (pow(x, 3, _P256_P) + _P256_A * x + _P256_B) % _P256_P:
        return None
    return der


def _validate_passkey_pins(pins):
    if not isinstance(pins, dict):
        return None
    rp_id = pins.get("rpId", "")
    origin = pins.get("origin", "")
    cred_id = pins.get("credentialId", "")
    pub_hex = pins.get("publicKey", "")
    if not all(isinstance(v, str) and v for v in (rp_id, origin, cred_id, pub_hex)):
        return None
    if not _RP_ID_RE.fullmatch(rp_id) or ".." in rp_id:
        return None
    if origin != f"https://{rp_id}":
        return None
    if _decode_strict_base64url(cred_id) is None:
        return None
    spki_der = _validate_p256_spki_hex(pub_hex)
    if spki_der is None:
        return None
    return {"rpId": rp_id, "origin": origin, "credentialId": cred_id, "spkiDer": spki_der}


def extract_engine_release(source):
    if isinstance(source, (bytes, bytearray)):
        try:
            source = source.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(source, str):
        return None
    found = []
    for line in source.replace("\r\n", "\n").split("\n"):
        if re.match(r"^[ \t]*ENGINE_RELEASE\b", line):
            m = _ENGINE_RELEASE_LINE_RE.fullmatch(line)
            if not m:
                return None
            val = int(m.group(1))
            if val < 1 or val > _MAX_RELEASE:
                return None
            found.append(val)
    return found[0] if len(found) == 1 else None


def _canonical_manifest_payload_v2(release, files):
    if type(release) is not int or release < 1 or release > _MAX_RELEASE:
        return None
    if not isinstance(files, list) or len(files) != len(MANIFEST_FILES):
        return None
    pairs = []
    seen = set()
    for f in files:
        if not isinstance(f, dict):
            return None
        name = f.get("name")
        sha = f.get("sha256")
        if not isinstance(name, str) or name not in MANIFEST_FILES or name in seen:
            return None
        if not isinstance(sha, str) or not _HEX64_LOWER_RE.fullmatch(sha):
            return None
        seen.add(name)
        pairs.append((name, sha))
    if seen != set(MANIFEST_FILES):
        return None
    pairs.sort(key=lambda item: item[0])
    lines = ["mlib/engine-manifest-v2", f"release:{release}"] + [f"{n}:{h}" for n, h in pairs]
    return "\n".join(lines).encode("utf-8")


def _verify_ed25519_v2(sig_hex, payload, public_key):
    if not isinstance(public_key, str) or not _HEX64_RE.fullmatch(public_key):
        return False
    if not isinstance(sig_hex, str) or not _HEX128_RE.fullmatch(sig_hex):
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        pub.verify(bytes.fromhex(sig_hex), payload)
        return True
    except Exception:
        return False


def _verify_passkey_v2(passkey_obj, payload, pins):
    try:
        valid_pins = _validate_passkey_pins(pins)
        if not valid_pins:
            return False
        if not isinstance(passkey_obj, dict):
            return False
        raw_serialized = json.dumps(passkey_obj, separators=(",", ":")).encode("utf-8")
        if len(raw_serialized) > _MAX_PASSKEY_BYTES:
            return False
        if set(passkey_obj.keys()) != _PASSKEY_REQUIRED_KEYS:
            return False
        if type(passkey_obj.get("v")) is not int or passkey_obj["v"] != 1:
            return False
        if passkey_obj.get("alg") != "ES256":
            return False

        cred_id = passkey_obj.get("credentialId")
        if _decode_strict_base64url(cred_id) is None or cred_id != valid_pins["credentialId"]:
            return False

        auth_data = _decode_strict_base64url(passkey_obj.get("authenticatorData"))
        if auth_data is None or len(auth_data) < _MIN_AUTH_DATA_BYTES or len(auth_data) > _MAX_AUTH_DATA_BYTES:
            return False
        flags = auth_data[32]
        up = (flags & 0x01) != 0
        uv = (flags & 0x04) != 0
        be = (flags & 0x08) != 0
        bs = (flags & 0x10) != 0
        at = (flags & 0x40) != 0
        ed = (flags & 0x80) != 0
        if not up or not uv or at or ed or (bs and not be):
            return False
        if len(auth_data) != 37:
            return False
        if auth_data[:32] != hashlib.sha256(valid_pins["rpId"].encode("utf-8")).digest():
            return False

        client_data_bytes = _decode_strict_base64url(passkey_obj.get("clientDataJSON"))
        if client_data_bytes is None or len(client_data_bytes) == 0 or len(client_data_bytes) > _MAX_CLIENT_DATA_BYTES:
            return False
        client_data = _loads_json_no_dups(client_data_bytes.decode("utf-8"))
        if client_data.get("type") != "webauthn.get":
            return False
        expected_challenge = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        if client_data.get("challenge") != expected_challenge:
            return False
        if client_data.get("origin") != valid_pins["origin"]:
            return False
        if "crossOrigin" in client_data and client_data["crossOrigin"] is not False:
            return False
        if "topOrigin" in client_data:
            return False

        sig_bytes = _decode_strict_base64url(passkey_obj.get("signature"))
        if sig_bytes is None or len(sig_bytes) == 0 or len(sig_bytes) > _MAX_SIG_BYTES:
            return False
        if _parse_strict_der_ecdsa(sig_bytes) is None:
            return False

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import load_der_public_key

        pub = load_der_public_key(valid_pins["spkiDer"])
        signed_data = auth_data + hashlib.sha256(client_data_bytes).digest()
        pub.verify(sig_bytes, signed_data, ec.ECDSA(hashes.SHA256()))
        return True
    except Exception:
        return False


def verify_manifest_v2(manifest, public_key=MANIFEST_PUBLIC_KEY, passkey_pins=None):
    """Verify a v2 manifest: accepts valid Ed25519 OR valid WebAuthn ES256 passkey."""
    if not isinstance(manifest, dict):
        return False
    if type(manifest.get("format")) is not int or manifest["format"] != 2:
        return False
    payload = _canonical_manifest_payload_v2(manifest.get("release"), manifest.get("files"))
    if payload is None:
        return False
    expected_version = hashlib.sha256(payload).hexdigest()[:24]
    if manifest.get("version") != expected_version:
        return False

    pins = passkey_pins if passkey_pins is not None else {
        "rpId": PASSKEY_RP_ID,
        "origin": PASSKEY_ORIGIN,
        "credentialId": PASSKEY_CREDENTIAL_ID,
        "publicKey": PASSKEY_PUBLIC_KEY,
    }
    ed_ok = "signature" in manifest and _verify_ed25519_v2(manifest.get("signature"), payload, public_key)
    pk_ok = "passkey" in manifest and _verify_passkey_v2(manifest.get("passkey"), payload, pins)
    return bool(ed_ok or pk_ok)


ACCEPTED_RELEASE_FILE = "accepted-release.json"


def _signed_version(release, files):
    """The fingerprint of exactly what was signed: the release number and every file's checksum."""
    payload = _canonical_manifest_payload_v2(release, [{"name": f.get("name"), "sha256": f.get("sha256")} for f in files])
    return hashlib.sha256(payload).hexdigest()[:24] if payload else None


def _read_accepted(app_dir):
    try:
        with open(os.path.join(app_dir, ACCEPTED_RELEASE_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("release"), int) and isinstance(data.get("version"), str):
            return data
    except (OSError, ValueError):
        pass
    return None


def _write_accepted(app_dir, release, version):
    tmp = os.path.join(app_dir, ACCEPTED_RELEASE_FILE + ".new")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"release": release, "version": version}, f)
        os.replace(tmp, os.path.join(app_dir, ACCEPTED_RELEASE_FILE))
    except OSError as exc:
        log.warning("Could not note the accepted release: %s", exc)


def update_files(client, app_dir, public_key=MANIFEST_PUBLIC_KEY, passkey_pins=None, current_release=ENGINE_RELEASE):
    """Bring the engine files in line with the server using manifest v2 only. 'current', 'updated' or 'failed'."""
    try:
        manifest = client.get("/engine/v2/manifest.json")
        if not verify_manifest_v2(manifest, public_key=public_key, passkey_pins=passkey_pins):
            log.warning("Update manifest v2 signature is missing or invalid; refusing to update")
            return "failed"
        manifest_release = manifest["release"]
        disk_release = None
        try:
            with open(os.path.join(app_dir, "mlib_engine.py"), "rb") as ef:
                disk_release = extract_engine_release(ef.read())
        except OSError:
            disk_release = None
        floor_release = max(current_release, disk_release) if disk_release is not None else current_release
        if manifest_release < floor_release:
            log.warning(
                "Refusing engine downgrade: manifest release %s is lower than minimum allowed ENGINE_RELEASE %s (running=%s, disk=%s)",
                manifest_release,
                floor_release,
                current_release,
                disk_release,
            )
            return "failed"
        files = [f for f in manifest.get("files", []) if os.path.basename(f.get("name", "")) == f.get("name")]
        # One release number, one set of files: other files signed under a release this engine already
        # took are refused, so an old signature cannot be replayed as "release 2" a second time.
        # The same files again (a repair of a damaged file) are fine.
        version = _signed_version(manifest_release, manifest.get("files", []))
        accepted = _read_accepted(app_dir)
        if version is None or (accepted and accepted["release"] == manifest_release and accepted["version"] != version):
            log.warning("Refusing different files signed under release %s, which this engine already has", manifest_release)
            return "failed"
        changed = [f for f in files if _sha256_file(os.path.join(app_dir, f["name"])) != f["sha256"]]
        if not changed:
            if disk_release != manifest_release:
                log.warning(
                    "Engine file ENGINE_RELEASE (%s) disagrees with manifest release (%s); refusing",
                    disk_release,
                    manifest_release,
                )
                return "failed"
            LAST_MANIFEST_VERSION["value"] = str(manifest.get("version", ""))[:40]
            if not accepted or accepted["release"] != manifest_release:
                _write_accepted(app_dir, manifest_release, version)
            return "current"
        staged = []
        downloaded_engine_bytes = None
        try:
            for f in changed:
                data = client.get_bytes(f"/engine/v2/files/{urllib.parse.quote(f['name'])}")
                if hashlib.sha256(data).hexdigest() != f["sha256"]:
                    log.warning("Update of %s did not match its checksum; keeping the current files", f["name"])
                    return "failed"
                if f["name"] == "mlib_engine.py":
                    downloaded_engine_bytes = data
                tmp = os.path.join(app_dir, f["name"] + ".new")
                with open(tmp, "wb") as out:
                    out.write(data)
                staged.append((tmp, os.path.join(app_dir, f["name"])))
            if downloaded_engine_bytes is None:
                try:
                    with open(os.path.join(app_dir, "mlib_engine.py"), "rb") as ef:
                        downloaded_engine_bytes = ef.read()
                except OSError:
                    downloaded_engine_bytes = None
            file_release = extract_engine_release(downloaded_engine_bytes)
            if file_release != manifest_release:
                log.warning(
                    "Downloaded mlib_engine.py ENGINE_RELEASE (%s) disagrees with manifest release (%s); refusing to replace any files",
                    file_release,
                    manifest_release,
                )
                return "failed"
            for tmp, final in staged:
                os.replace(tmp, final)
            staged = []
            _write_accepted(app_dir, manifest_release, version)
            LAST_MANIFEST_VERSION["value"] = str(manifest.get("version", ""))[:40]
            return "updated"
        finally:
            for tmp, _ in staged:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    except Exception as exc:  # whatever the server sends, the running engine must survive it
        log.warning("Update check failed: %s", type(exc).__name__ if isinstance(exc, RecursionError) else exc)
        return "failed"


def local_version(app_dir):
    v2 = local_version_v2(app_dir)
    if v2 is not None:
        return v2
    return hashlib.sha256(b"").hexdigest()[:24]


def local_version_v2(app_dir, release=None):
    if not os.path.isdir(app_dir):
        return None
    if release is None:
        try:
            with open(os.path.join(app_dir, "mlib_engine.py"), "rb") as ef:
                release = extract_engine_release(ef.read())
        except OSError:
            return None
    files = []
    for name in sorted(MANIFEST_FILES):
        digest = _sha256_file(os.path.join(app_dir, name))
        if not digest:
            return None
        files.append({"name": name, "sha256": digest})
    payload = _canonical_manifest_payload_v2(release, files)
    if payload is None:
        return None
    return hashlib.sha256(payload).hexdigest()[:24]


def upgrade_packages(home, app_dir):
    """Sync Python packages to the signed, hash-pinned requirements.txt."""
    uv = os.path.join(home, "bin", "uv.exe" if os.name == "nt" else "uv")
    if not os.path.exists(uv):
        return False
    env = dict(os.environ, UV_CACHE_DIR=os.path.join(home, "uv-cache"), UV_NO_PROGRESS="1")
    try:
        before = subprocess.run([uv, "pip", "freeze", "--python", sys.executable], capture_output=True, text=True, env=env, timeout=120, creationflags=NO_WINDOW).stdout
        subprocess.run(
            [uv, "pip", "install", "--python", sys.executable, "--require-hashes", "--quiet", "-r", os.path.join(app_dir, "requirements.txt")],
            capture_output=True, env=env, timeout=900, check=True, creationflags=NO_WINDOW,
        )
        after = subprocess.run([uv, "pip", "freeze", "--python", sys.executable], capture_output=True, text=True, env=env, timeout=120, creationflags=NO_WINDOW).stdout
        return before != after
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Package sync failed: %s", exc)
        return False


# --- local helpers ------------------------------------------------------------------------
def single_instance(port=LOCK_PORT):
    """Hold a loopback port as a lock so a second copy exits. Returns the socket or None."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if os.name == "nt":
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
    try:
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        return sock
    except OSError:
        sock.close()
        return None


class _FileLock:
    def __init__(self, f):
        self._f = f

    def close(self):
        if self._f is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._f.seek(0)
                msvcrt.locking(self._f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._f.close()
        finally:
            self._f = None


def single_instance_lock(home):
    """Hold a per-home lock file so two copies in the same home cannot run together,
    while allowing separate OS user accounts or sandboxed homes on the same machine."""
    os.makedirs(home, exist_ok=True)
    lock_path = os.path.join(home, "engine.lock")
    f = open(lock_path, "a+b")
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            if os.path.getsize(lock_path) == 0:
                f.write(b"0")
                f.flush()
                f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _FileLock(f)
    except OSError:
        f.close()
        return None


def _find_deno():
    from deno import find_deno_bin

    return find_deno_bin()


def pick_js_runtimes(find_deno=_find_deno):
    """yt-dlp needs a JavaScript runtime for YouTube's challenges: the bundled deno first."""
    try:
        path = find_deno()
        if path:
            return f"deno={path},node"
    except Exception:
        pass
    return "node"


def remove_autostart(name=None):
    name = name or platform_name()
    home = os.path.expanduser("~")
    paths = []
    if name == "windows":
        appdata = os.environ.get("APPDATA", "")
        paths.append(os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "M-Lib Engine.lnk"))
    elif name == "mac":
        paths.append(os.path.join(home, "Library", "LaunchAgents", "com.mlib.engine.plist"))
    else:
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "--user", "disable", "mlib-engine.service"], capture_output=True, check=False)
        paths.append(os.path.join(home, ".config", "systemd", "user", "mlib-engine.service"))
        paths.append(os.path.join(home, ".config", "autostart", "mlib-engine.desktop"))
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


# --- the YouTube side: YTm3 run in-process (no local web server, no open port) -------------
class Ytm3Backend:
    def __init__(self, home, app_dir):
        os.environ.setdefault("AUDIO_DIR", os.path.join(home, "cache"))
        os.environ.setdefault("MAX_CACHE_MB", "1024")
        os.environ["YTDLP_JS_RUNTIMES"] = pick_js_runtimes()
        if app_dir not in sys.path:
            sys.path.insert(0, app_dir)
        import app as ytm3  # noqa: E402  (YTm3: yt-dlp, caching, pacing, bot-check pause)

        self.ytm3 = ytm3

    def download(self, video_id, mode):
        # Fresh Flask test_client per call: test_client() is not thread-safe across workers.
        with self.ytm3.app.test_client() as client:
            resp = client.post("/api/download", json={"url": f"https://www.youtube.com/watch?v={video_id}", "mode": mode})
        data = resp.get_json(silent=True) or {}
        if resp.status_code != 200:
            retry = int(resp.headers.get("Retry-After") or 0)
            return ("error", resp.status_code, data.get("error") or "Download failed.", retry)
        with self.ytm3.AUDIO_LOCK:
            entry = dict(self.ytm3.AUDIO_FILES.get(data["file_id"]) or {})
        if not entry.get("path") or not os.path.isfile(entry["path"]):
            return ("error", 500, "The downloaded file disappeared.", 0)
        return ("ok", entry["path"], entry["filename"], entry["ext"])

    def radio(self, video_id):
        with self.ytm3.app.test_client() as client:
            resp = client.get(f"/api/radio/{urllib.parse.quote(video_id)}")
        return resp.status_code, resp.get_json(silent=True) or {}

    def artist_radio(self, query):
        with self.ytm3.app.test_client() as client:
            resp = client.get("/api/music/artist-radio", query_string={"q": query})
        return resp.status_code, resp.get_json(silent=True) or {}


# --- the engine loop ----------------------------------------------------------------------
class Engine:
    def __init__(self, home, client, backend, on_revoked=None, workers=WORKERS, poll_backoff=2.0,
                 app_dir=None, version=""):
        self.home = home
        self.client = client
        self.backend = backend
        self.on_revoked = on_revoked or (lambda: remove_autostart())
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.poll_backoff = poll_backoff
        self.app_dir = app_dir
        self.version = version
        self.stop = threading.Event()
        self.active = 0
        self.active_lock = threading.Lock()
        self.restart_wanted = False

    def _report(self, job_id, body):
        try:
            self.client.result(job_id, body)
        except Revoked:
            self.stop.set()
        except requests.RequestException as exc:
            log.warning("Could not report job %s: %s", job_id, exc)

    def handle(self, job):
        job_id = str(job.get("id", ""))
        kind = job.get("kind")
        try:
            if kind == "download":
                outcome = self.backend.download(job.get("videoId", ""), job.get("mode", "stream"))
                if outcome[0] == "ok":
                    _, path, filename, ext = outcome
                    try:
                        self.client.upload(job_id, path, filename, ext)
                    except requests.HTTPError as exc:
                        log.warning("Upload for %s refused: %s", job_id, exc)
                    return
                _, status, message, retry = outcome
                self._report(job_id, {"ok": False, "status": status, "error": message, "retryAfter": retry})
            elif kind in ("radio", "artist-radio"):
                status, data = self.backend.radio(job.get("videoId", "")) if kind == "radio" else self.backend.artist_radio(job.get("q", ""))
                if status == 200:
                    self._report(job_id, {"ok": True, "data": data})
                else:
                    self._report(job_id, {"ok": False, "status": status, "error": data.get("error", "Lookup failed.")})
            else:
                self._report(job_id, {"ok": False, "status": 400, "error": "This engine does not know that job."})
        except Revoked:
            self.stop.set()
        except Exception as exc:  # never let one song take the engine down
            log.exception("Job %s failed", job_id)
            self._report(job_id, {"ok": False, "status": 500, "error": str(exc)[:200]})

    def _run_job(self, job):
        with self.active_lock:
            self.active += 1
        try:
            self.handle(job)
        finally:
            with self.active_lock:
                self.active -= 1

    def hello(self):
        return self.client.post("/api/engine/agent/hello", {
            "name": socket.gethostname()[:60],
            "version": self.version,
            "platform": platform_name(),
            "os": f"{platform_mod.system()} {platform_mod.release()}",
        })

    def run(self):
        """Poll until stopped. Returns 'revoked', 'restart' or 'stopped'."""
        backoff = self.poll_backoff
        hello_done = False
        try:
            while not self.stop.is_set():
                try:
                    if not hello_done:
                        self.hello()
                        hello_done = True
                    data = self.client.post("/api/engine/agent/poll", {}, read_timeout=POLL_READ_TIMEOUT)
                    backoff = self.poll_backoff
                    for job in data.get("jobs", []):
                        self.pool.submit(self._run_job, job)
                    if self.restart_wanted and self.active == 0:
                        return "restart"
                except Revoked:
                    log.warning("This engine was removed from M-Lib; turning off autostart and exiting.")
                    self.pool.shutdown(wait=True)
                    self.on_revoked()
                    return "revoked"
                except (requests.RequestException, ValueError) as exc:
                    log.info("Server not reachable (%s); retrying in %.0fs", exc, backoff)
                    self.stop.wait(backoff)
                    backoff = min(max(backoff * 2, 0.01), 60)
            return "stopped"
        finally:
            self.pool.shutdown(wait=False)


def _maintenance(engine, home, app_dir):
    """Every few hours: pull signed engine updates and sync pinned packages, then restart when idle."""
    while not engine.stop.wait(UPDATE_CHECK_SECONDS):
        files = update_files(engine.client, app_dir)
        packages = upgrade_packages(home, app_dir)
        if files == "updated" or packages:
            log.info("Update installed (files=%s, packages=%s); restarting when idle", files, packages)
            engine.restart_wanted = True


def _setup_logging(home):
    os.makedirs(home, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(os.path.join(home, "engine.log"), maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def serve(home):
    _setup_logging(home)
    lock = single_instance_lock(home)
    if lock is None:
        log.info("Another M-Lib engine is already running for %s.", home)
        return 0
    config = load_config(home)
    if not config.get("token") or not config.get("server"):
        log.error("Not connected to an M-Lib account. Run the setup file from M-Lib Settings.")
        return 2
    app_dir = os.path.dirname(os.path.abspath(__file__))
    client = ServerClient(config["server"], config["token"])
    # One v2 update at start. Old v1 engines set MLIB_ENGINE_RESTARTED="1" when hopping to
    # frozen release 1; allow one v2 hop after that, then mark "v2" so a broken update never loops.
    if os.environ.get("MLIB_ENGINE_RESTARTED") != "v2" and update_files(client, app_dir) == "updated":
        upgrade_packages(home, app_dir)
        log.info("Engine files updated at start; restarting")
        lock.close()
        _restart()
    version = LAST_MANIFEST_VERSION["value"] or local_version(app_dir)
    engine = Engine(home, client, Ytm3Backend(home, app_dir), app_dir=app_dir, version=version)
    threading.Thread(target=_maintenance, args=(engine, home, app_dir), daemon=True).start()
    log.info("M-Lib engine started (version %s) for %s", engine.version, config["server"])
    outcome = engine.run()
    lock.close()
    if outcome == "restart":
        _restart()
    return 0


def _restart():
    os.environ["MLIB_ENGINE_RESTARTED"] = "v2"
    if os.name == "nt":
        # execv on Windows spawns a child and exits, which is what we want under pythonw.
        subprocess.Popen([sys.executable] + sys.argv, creationflags=NO_WINDOW, close_fds=True)
        os._exit(0)
    os.execv(sys.executable, [sys.executable] + sys.argv)


def main(argv=None):
    parser = argparse.ArgumentParser(description="M-Lib home engine")
    parser.add_argument("--home", default=os.environ.get("MLIB_ENGINE_HOME") or default_home())
    parser.add_argument("--claim")
    parser.add_argument("--server")
    parser.add_argument("--platform", default=platform_name())
    parser.add_argument("--name", default=socket.gethostname())
    parser.add_argument("--wait-online", type=float)
    args = parser.parse_args(argv)

    if args.claim:
        if not args.server:
            parser.error("--claim needs --server")
        return claim(args.home, args.server, args.claim, args.platform.lower(), args.name[:60])
    if args.wait_online is not None:
        config = load_config(args.home)
        if not config.get("token"):
            return 2
        ok = wait_online(ServerClient(config["server"], config["token"]), args.wait_online)
        print("M-Lib can see this computer." if ok else "M-Lib cannot see this computer yet.")
        return 0 if ok else 1
    return serve(args.home)


if __name__ == "__main__":
    sys.exit(main())
