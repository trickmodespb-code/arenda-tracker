"""Carry payment requests through the private repository used by the tracker."""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


REPOSITORY = "trickmodespb-code/arenda-data"
BRANCH = "payments-exchange"
QUEUE = "payments-requests"
FILENAME = re.compile(r"([0-9]{13}-[0-9a-f]{32})\.json")
RETENTION = 3600


def encoded(data):
    return base64.b64encode(data).decode("ascii")


def decoded(value):
    return base64.b64decode(value, validate=True)


def github_token():
    # Use the same account as Git without putting its token on the command line.
    details = subprocess.run(
        ["git", "credential", "fill"],
        input=f"protocol=https\nhost=github.com\npath={REPOSITORY}.git\n\n",
        text=True, capture_output=True, timeout=15,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never"},
    )
    for line in details.stdout.splitlines():
        if line.startswith("password="):
            return line.partition("=")[2]
    raise RuntimeError("Git Credential Manager could not provide access to the private repository.")


class GitHubQueue:
    def __init__(self, queue=QUEUE):
        self.queue = queue
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {github_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self.base = f"https://api.github.com/repos/{REPOSITORY}"
        if self.request("GET", "")["private"] is not True:
            raise RuntimeError("The payment repository must remain private.")

    def request(self, method, path, *, missing=False, **options):
        response = self.session.request(
            method, self.base + path, timeout=20, allow_redirects=False, **options,
        )
        if missing and response.status_code == 404:
            return None
        if not response.ok:
            raise RuntimeError(f"GitHub returned HTTP {response.status_code}.")
        return response.json()

    def prepare_branch(self):
        if self.request("GET", f"/git/ref/heads/{BRANCH}", missing=True) is None:
            default = self.request("GET", "")["default_branch"]
            starting_ref = self.request("GET", f"/git/ref/heads/{default}")
            self.request("POST", "/git/refs", json={
                "ref": f"refs/heads/{BRANCH}", "sha": starting_ref["object"]["sha"],
            })

    def entries(self):
        return self.request("GET", f"/contents/{self.queue}", params={"ref": BRANCH}, missing=True) or []

    def read(self, filename):
        item = self.request("GET", f"/contents/{self.queue}/{filename}", params={"ref": BRANCH}, missing=True)
        if item is None or item["size"] > 160_000:
            return None
        try:
            return item["sha"], json.loads(base64.b64decode(item["content"]))
        except (TypeError, ValueError):
            return None

    def write(self, filename, sha, envelope):
        result = self.request("PUT", f"/contents/{self.queue}/{filename}", json={
            "sha": sha, "branch": BRANCH, "message": "Return encrypted payment status",
            "content": encoded(json.dumps(envelope).encode()),
        })
        return result["content"]["sha"]

    def delete(self, filename, sha):
        self.request("DELETE", f"/contents/{self.queue}/{filename}", json={
            "sha": sha, "branch": BRANCH, "message": "Expire processed payment request",
        })


def cipher_for(private_key, public_bytes):
    remote_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public_bytes)
    shared = private_key.exchange(ec.ECDH(), remote_key)
    return AESGCM(HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"oq-arenda-payments-v1",
    ).derive(shared))


def encrypted_response(cipher, request_id, data, now):
    iv = os.urandom(12)
    ciphertext = cipher.encrypt(
        iv, json.dumps(data, ensure_ascii=False).encode(), f"response:{request_id}".encode(),
    )
    return {"result": True, "at": now, "iv": encoded(iv), "ciphertext": encoded(ciphertext)}


def process_envelope(private_key, request_id, envelope, execute, payment_error, now, failure_message=None):
    if not isinstance(envelope, dict) or envelope.get("result"):
        return None
    try:
        public = decoded(envelope["publicKey"])
        cipher = cipher_for(private_key, public)
        plain = cipher.decrypt(
            decoded(envelope["iv"]), decoded(envelope["ciphertext"]), f"request:{request_id}".encode(),
        )
        job = json.loads(plain)
        if not isinstance(job, dict) or not isinstance(job.get("body"), dict):
            raise ValueError
        expiry = job["expires"]
        action = job["action"]
        max_age = 120 if action == "save" else 900
        if type(expiry) is not int or expiry > now + max_age + 30:
            raise ValueError
    except (InvalidTag, KeyError, TypeError, ValueError):
        return None
    try:
        if now > expiry:
            result = {"error": "Время ожидания истекло. Запустите проверку ещё раз."}
        elif action == "health":
            result = {"ready": True}
        else:
            account = "github:" + hashlib.sha256(public).hexdigest()
            result = execute(action, job["body"], account, wait=False)
    except payment_error as exc:
        result = {"error": str(exc)}
    except (KeyError, TypeError, ValueError):
        result = {"error": "Проверьте период или выбранные оплаты." if not failure_message else failure_message}
    except Exception as exc:
        print(f"Сбой сверки через GitHub: {type(exc).__name__}", flush=True)
        result = {"error": failure_message or "Проверьте связь с 1С и Google Таблицами перед повтором."}
    return encrypted_response(cipher, request_id, result, int(time.time()))


def serve_queue(settings_path, execute, payment_error, *, queue=QUEUE, failure_message=None):
    try:
        config = json.loads(settings_path.read_text(encoding="utf-8"))
        private_key = serialization.load_pem_private_key(config["privateKey"].encode(), password=None)
    except (OSError, TypeError, ValueError, KeyError):
        print("Не удалось открыть настройки очереди GitHub.", flush=True)
        return
    github = None
    pending = {}
    completed = {}
    while True:
        try:
            if github is None:
                github = GitHubQueue(queue)
                print("Очередь проверок GitHub подключена.", flush=True)
            for entry in sorted(github.entries(), key=lambda item: item["name"]):
                filename = entry["name"]
                match = FILENAME.fullmatch(filename)
                if not match or entry.get("type") != "file":
                    continue
                request_id = match[1]
                now = int(time.time())
                if now - int(request_id[:13]) / 1000 > RETENTION:
                    github.delete(filename, entry["sha"])
                    completed.pop(request_id, None)
                    continue
                if completed.get(request_id) == entry["sha"]:
                    continue
                if request_id in pending:
                    original_sha, response = pending[request_id]
                    if entry["sha"] == original_sha:
                        completed[request_id] = github.write(filename, original_sha, response)
                    pending.pop(request_id, None)
                    continue
                item = github.read(filename)
                if item is None:
                    completed[request_id] = entry["sha"]
                    continue
                sha, envelope = item
                response = process_envelope(private_key, request_id, envelope, execute, payment_error,
                                            int(time.time()), failure_message)
                if response:
                    pending[request_id] = (sha, response)
                    completed[request_id] = github.write(filename, sha, response)
                    pending.pop(request_id, None)
                else:
                    completed[request_id] = sha
            now = time.time()
            pending = {key: value for key, value in pending.items() if now - int(key[:13]) / 1000 <= RETENTION}
            completed = {key: value for key, value in completed.items() if now - int(key[:13]) / 1000 <= RETENTION}
            time.sleep(8)
        except Exception as exc:
            print(f"Очередь GitHub временно недоступна: {type(exc).__name__}.", flush=True)
            github = None
            time.sleep(20)


def prepare(settings_path, public_path):
    queue = GitHubQueue()
    queue.prepare_branch()
    if settings_path.is_file():
        config = json.loads(settings_path.read_text(encoding="utf-8"))
        private_key = serialization.load_pem_private_key(config["privateKey"].encode(), password=None)
    else:
        private_key = ec.generate_private_key(ec.SECP256R1())
        pem = private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        )
        with settings_path.open("x", encoding="utf-8") as file:
            json.dump({"privateKey": pem.decode("ascii")}, file)
    public = private_key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
    )
    public_path.write_text(
        json.dumps({"repo": REPOSITORY, "branch": BRANCH, "workerKey": encoded(public)}, indent=2) + "\n",
        encoding="utf-8",
    )
    print("Закрытая очередь GitHub и открытый ключ рабочего стола готовы.", flush=True)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="Подготовка закрытой очереди проверки оплат")
    cli.add_argument("settings_path", type=Path)
    cli.add_argument("public_path", type=Path)
    options = cli.parse_args()
    prepare(options.settings_path, options.public_path)
