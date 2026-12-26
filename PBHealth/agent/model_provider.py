"""Instance-local Chat Completions client. No ambient credentials or automatic fallbacks."""
import argparse
import base64
import contextlib
import getpass
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import tempfile
from urllib.parse import urlsplit
import warnings
import wave


class ModelError(Exception):
    """Only stable, non-sensitive reason codes reach the caller."""


TASKS = ("text", "vision", "voice")
LIMIT = 1024 * 1024
MODEL_TIMEOUT = 90


def _endpoint(mode, base):
    if not isinstance(base, str) or len(base) > 512 or not re.fullmatch(r"[A-Za-z0-9:/._\[\]-]+", base):
        raise ModelError("invalid_configuration")
    try:
        url = urlsplit(base)
        host, port = url.hostname, url.port
    except ValueError:
        raise ModelError("invalid_configuration") from None
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if (mode not in ("local", "gateway") or not host or port == 0
            or not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?", url.netloc)
            or (mode == "local" and not loopback)
            or not (url.scheme == "https" or (loopback and url.scheme == "http"))
            or any(p in (".", "..") for p in url.path.split("/"))):
        raise ModelError("invalid_configuration")
    # Never resolve localhost through DNS for cleartext requests.
    if host == "localhost" and url.scheme == "http":
        host = "127.0.0.1"
    return url.scheme, host, port, url.path.rstrip("/") + "/chat/completions"


def _validate(config):
    if not isinstance(config, dict) or set(config) != {"mode", "endpoint", "model", "capabilities", "key"}:
        raise ModelError("invalid_configuration")
    _endpoint(config["mode"], config["endpoint"])
    model, caps, key = config["model"], config["capabilities"], config["key"]
    if (not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,128}", model)
            or not isinstance(caps, list) or not 1 <= len(caps) <= len(TASKS)
            or any(item not in TASKS for item in caps) or len(set(caps)) != len(caps)
            or not isinstance(key, str) or not re.fullmatch(r"[!-~]{0,4096}", key)):
        raise ModelError("invalid_configuration")
    return config


def _payload(task, data, model):
    media = {"vision": "image", "voice": "audio"}.get(task)
    fields = {"text", "version"} | ({media, "format"} if media else set())
    if not isinstance(data, dict) or set(data) != fields:
        raise ModelError("invalid_input")
    text, version = data["text"], data["version"]
    if (not isinstance(text, str) or not text.strip() or len(text) > 32000
            or type(version) is not int or version < 1):
        raise ModelError("invalid_input")
    content = [{"type": "text", "text": f"task={task} version={version}\n{text}"}]
    if media:
        raw, fmt = data[media], data["format"]
        formats = ("png", "jpeg") if media == "image" else ("wav", "mp3")
        if fmt not in formats or not isinstance(raw, bytes) or not 0 < len(raw) <= 8 * LIMIT:
            raise ModelError("invalid_input")
        encoded = base64.b64encode(raw).decode("ascii")
        if media == "image":
            content.append({"type": "image_url", "image_url": {"url": f"data:image/{fmt};base64,{encoded}"}})
        else:
            content.append({"type": "input_audio", "input_audio": {"format": fmt, "data": encoded}})
    return json.dumps({"model": model, "messages": [{"role": "user", "content": content}]}).encode()


def _request(config, body):
    scheme, host, port, path = _endpoint(config["mode"], config["endpoint"])
    headers = {"Content-Type": "application/json"}
    key = config["key"]
    if key:
        headers["Authorization"] = "Bearer " + key
    # Direct connection, default HTTPS trust and hostname checks. No proxy env, redirects or retries.
    try:
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        options = {}
        if scheme == "https" and "ca" in config:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=config["ca"])
            options["context"] = context
        conn = cls(host, port, timeout=MODEL_TIMEOUT, **options)
        try:
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            if 300 <= status < 400:
                raise ModelError("redirect")
            if status in (401, 403, 429):
                raise ModelError({401: "authentication", 403: "forbidden", 429: "rate_limit"}[status])
            if status >= 500:
                raise ModelError("unavailable")
            raw = response.read(LIMIT + 1)
        finally:
            conn.close()
    except TimeoutError:
        raise ModelError("timeout") from None
    except ssl.SSLError:
        raise ModelError("tls") from None
    except (OSError, http.client.HTTPException):
        raise ModelError("network") from None
    if len(raw) > LIMIT:
        raise ModelError("invalid_response")
    try:
        result = json.loads(raw)
        if status != 200:
            code = result.get("error", {}).get("code")
            if code in ("unsupported_modality", "unsupported_image", "unsupported_audio"):
                raise ModelError("capability")
            raise ModelError("request_rejected")
        answer = result["choices"][0]["message"]["content"]
        model = result["model"]
        if (not isinstance(answer, str) or not answer.strip() or not isinstance(model, str)
                or not model or (key and (key in answer or key in model))):
            raise ModelError("invalid_response")
        return model, answer
    except (LookupError, ValueError, TypeError, AttributeError, RecursionError):
        raise ModelError("invalid_response") from None


class ModelProvider:
    def __init__(self, home):
        self.file = Path(home) / "model-private.json"

    def _check(self, create=False):
        home = self.file.parent
        if os.name != "posix":
            raise ModelError("private_storage")
        if create:
            home.mkdir(mode=0o700, exist_ok=True)
        for path, kind, mode in ((home, stat.S_ISDIR, 0o700), (self.file, stat.S_ISREG, 0o600)):
            try:
                info = path.lstat()
            except FileNotFoundError:
                return False
            if (not kind(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode
                    or (path == self.file and (info.st_nlink != 1 or info.st_size > 16384))):
                raise ModelError("private_storage")
        return True

    def _read(self):
        try:
            if not self._check():
                return None
            with os.fdopen(os.open(self.file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                return _validate(json.load(f))
        except (OSError, ValueError, RecursionError):
            raise ModelError("private_storage") from None

    def status(self):
        config = self._read()
        if config is None:
            return {"mode": "local_rules", "capabilities": []}
        return {"mode": config["mode"], "capabilities": config["capabilities"]}

    @contextlib.contextmanager
    def editing(self):
        """Never let a web key rotation race an administrator selecting a different host."""
        try:
            self._check(create=True)
            import fcntl
            fd = os.open(self.file.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise ModelError("private_storage") from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ModelError("configuration_busy") from None
            except OSError:
                raise ModelError("private_storage") from None
            yield
        finally:
            os.close(fd)

    def configure(self, provider, key=""):
        if not isinstance(provider, dict) or "key" in provider:
            raise ModelError("invalid_configuration")
        config = _validate(dict(provider, key=key))
        with self.editing():
            return self._save(config)

    def _save(self, config):
        try:
            with tempfile.NamedTemporaryFile(dir=self.file.parent, delete=False) as f:
                try:
                    f.write(json.dumps(config).encode())
                    f.flush()
                    os.fsync(f.fileno())
                    os.replace(f.name, self.file)
                finally:
                    Path(f.name).unlink(missing_ok=True)
        except OSError:
            raise ModelError("private_storage") from None
        return self.status()

    def rotate(self, key):
        with self.editing():
            config = self._read()
            if config is None:
                raise ModelError("unconfigured")
            return self._save(_validate(dict(config, key=key)))

    def remove(self):
        try:
            if self._check():
                with self.editing():
                    self.file.unlink()
        except OSError:
            raise ModelError("private_storage") from None
        return self.status()

    def _target(self):
        config = self._read()
        if config is None:
            raise ModelError("unconfigured")
        if urlsplit(config["endpoint"]).scheme == "https":
            path = self.file.with_name("model-ca.pem")
            try:
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                        or not 1 <= info.st_size <= 256 * 1024):
                    raise ModelError("private_storage")
                with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                    config["ca"] = f.read().decode("ascii")
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                raise ModelError("private_storage") from None
        return config

    @staticmethod
    def _binding(config):
        # Consent follows the chosen destination, model and trust anchors, never a key.
        public = {k: v for k, v in config.items() if k != "key"}
        return hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()

    def text_binding(self):
        config = self._target()
        if "text" not in config["capabilities"]:
            raise ModelError("capability")
        return self._binding(config)

    def invoke(self, task, data, *, binding=None, max_tokens=None):
        config = self._target()
        if binding is not None and self._binding(config) != binding:
            raise ModelError("configuration_changed")
        if task not in config["capabilities"]:
            raise ModelError("capability")
        body = _payload(task, data, config["model"])
        if max_tokens is not None:
            if type(max_tokens) is not int or not 1 <= max_tokens <= 1536:
                raise ModelError("invalid_input")
            body = json.dumps(dict(json.loads(body), max_tokens=max_tokens)).encode()
        if config["key"] and config["key"].encode() in body:
            raise ModelError("invalid_input")
        model, content = _request(config, body)
        return {"mode": config["mode"], "model": model, "task": task,
                "version": data["version"], "content": content}

    def chat(self, messages, *, binding, live=False):
        """Single non-streaming, explicitly requested dialogue. No tools or fallback."""
        config = self._target()
        if binding != self._binding(config) or "text" not in config["capabilities"]:
            raise ModelError("configuration_changed")
        if (not isinstance(messages, list) or len(messages) not in (2, 4, 6, 8)
                or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                       or not isinstance(m["content"], str) or not 0 < len(m["content"]) <= 6000
                       for m in messages)
                or [m["role"] for m in messages] != ["system"] + ["user", "assistant"] * ((len(messages)-2)//2) + ["user"]):
            raise ModelError("invalid_input")
        payload = dict(model=config["model"], messages=messages, max_tokens=640 if live else 1280)
        body = json.dumps(payload, ensure_ascii=False).encode()
        if config["key"] and config["key"].encode() in body:
            raise ModelError("invalid_input")
        return _request(config, body)[1]

    def probe(self):
        # Report transport acceptance only. No actual user records or microphone input.
        image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        audio = io.BytesIO()
        with wave.open(audio, "wb") as output:
            output.setparams((1, 2, 16000, 0, "NONE", "NONE"))
            output.writeframes(bytes(32000))
        samples = {"text": {}, "vision": {"image": image, "format": "png"},
                   "voice": {"audio": audio.getvalue(), "format": "wav"}}
        report = {}
        for task, extra in samples.items():
            try:
                self.invoke(task, {"version": 1, "text": "Synthetic connection check. Reply OK.", **extra})
                report[task] = "ok"
            except ModelError as error:
                report[task] = str(error)
        return report


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "invalid arguments\n")


def _secret():
    # Refuse getpass's echoing fallback when no controlling terminal exists.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass("接口密钥（无需认证时留空） ")


def main():
    parser = _Parser(allow_abbrev=False)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("action", choices=("status", "configure", "rotate", "remove", "probe"))
    args = parser.parse_args()
    client = ModelProvider(args.home)
    try:
        if args.action in ("configure", "rotate") and not sys.stdin.isatty():
            raise ModelError("private_input_required")
        if args.action == "configure":
            provider = {"mode": input("运行方式 local 或 gateway ").strip(),
                        "endpoint": input("接口根地址（含 /v1） ").strip(),
                        "model": input("模型名称 ").strip(),
                        "capabilities": input("能力（空格分隔 text vision voice） ").split()}
            result = client.configure(provider, _secret())
        elif args.action == "rotate":
            result = client.rotate(_secret())
        else:
            result = getattr(client, args.action)()
        print(json.dumps(result))
        if args.action == "probe":
            caps = client.status()["capabilities"]
            return int(not caps or any(result[t] != "ok" for t in caps))
        return 0
    except ModelError as error:
        print(json.dumps({"error": str(error)}))
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning, OSError):
        print('{"error":"private_input_required"}')
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
