"""Read a local or explicitly authorized private PB Health snapshot and calculate baselines."""
import argparse
import json
import os
import ssl
import urllib.parse
import urllib.request
from pathlib import Path

from contract import report

LIMIT = 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def load_snapshot(*, file=None, url=None):
    if (file is None) == (url is None):
        raise ValueError("Choose one snapshot source")
    if file is not None:
        stream = file.open("rb")
    else:
        u = urllib.parse.urlsplit(url)
        if (u.scheme != "https" or not u.hostname or u.username is not None or u.password is not None
                or u.path != "/v1/snapshot" or u.query or u.fragment):
            raise ValueError("Use exact HTTPS endpoint /v1/snapshot")
        token = os.environ.get("PB_HEALTH_READ_TOKEN")
        if not token:
            raise ValueError("PB_HEALTH_READ_TOKEN is required")
        context = ssl.create_default_context(cafile=os.environ.get("PB_HEALTH_CA_FILE"))
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                             urllib.request.HTTPSHandler(context=context))
        request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token})
        stream = opener.open(request, timeout=20)
    with stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Snapshot too large")
    return json.loads(raw)


def main():
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path)
    source.add_argument("--url")
    args = parser.parse_args()
    try:
        result = report(load_snapshot(file=args.file, url=args.url))
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
        parser.error(f"Snapshot read failed ({type(exc).__name__})")
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
