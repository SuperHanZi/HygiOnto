"""Verify a trusted local .deb and optionally exercise its isolated loopback service."""
import argparse
import contextlib
import datetime as dt
import hashlib
import http.client
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time


def require(condition, message):
    if not condition:
        raise ValueError(message)


def members(blob):
    parts = {}
    require(blob[:8] == b"!<arch>\n", "Not an ar archive")
    offset = 8
    while offset < len(blob):
        header = blob[offset:offset + 60]
        require(header[58:] == b"`\n", "Invalid ar header")
        name = header[:16].decode().strip().rstrip("/")
        size = int(header[48:58])
        offset += 60
        require(name not in parts and 0 < size <= len(blob) - offset, "Invalid ar member")
        parts[name] = blob[offset:offset + size]
        offset += size + size % 2
    require(list(parts) == ["debian-binary", "control.tar.gz", "data.tar.gz"] and
            parts["debian-binary"] == b"2.0\n", "Unexpected Debian package structure")
    return parts


def verify(package, expected, destination):
    data = package.read_bytes()
    require(hashlib.sha256(data).hexdigest() == expected, "Mismatched package checksum")
    manifest = json.loads(package.with_suffix(".json").read_bytes())
    require(manifest["sha256"] == expected, "Mismatched manifest")
    parts = members(data)
    for section, label in (("control.tar.gz", "control"), ("data.tar.gz", "files")):
        with tarfile.open(fileobj=io.BytesIO(parts[section]), mode="r:gz") as tar:
            hashes = {}
            for item in tar:
                require(item.uid == item.gid == 0, "Unexpected package ownership")
                if item.isdir():
                    continue
                name = item.name.removeprefix("./")
                require(item.isfile() and name not in hashes and item.size <= 1_000_000,
                        "Unexpected archive member")
                require(not name.endswith((".db", ".sqlite3", ".token", ".key", ".pem", ".p12")),
                        "Unexpected private file")
                hashes[name] = hashlib.sha256(tar.extractfile(item).read()).hexdigest()
            require(hashes == manifest[label], "Manifest does not match archive content")
            if label == "control":
                control = tar.extractfile("./control").read().decode().splitlines()
                require("Package: hygionto" in control and "Architecture: amd64" in control
                        and "Version: " + manifest["version"] in control
                        and "Depends: " + manifest["dependencies"] in control, "Invalid control")
                for script in ("postinst", "prerm", "postrm"):
                    require(tar.getmember("./" + script).mode == 0o755, "Missing executable bit")
            else:
                tar.extractall(path=destination, filter="data")
    app = destination / "usr/lib/hygionto"
    embedded = json.loads((app / "release.json").read_bytes())
    require(embedded == {k: v for k, v in manifest.items() if k not in ("sha256", "control", "files")},
            "Embedded version information differs")
    require(embedded["architecture"] == "amd64" and embedded["target"] == "ubuntu-24.04",
            "Wrong platform")
    require(embedded["profile"] in ("sample", "daily"), "Unknown package profile")
    modules = {"runtime", "operations", "probes", "contract", "receiver", "history_store",
               "pb_health_agent", "verify_pilot"}
    if embedded["profile"] == "daily":
        modules.update(("daily", "evidence"))
    if "receipts" in embedded.get("features", []):
        modules.add("receipts")
    if "checkins" in embedded.get("features", []):
        modules.add("checkins")
    if "voice_audio" in embedded.get("features", []):
        require("checkins" in modules, "Missing report store")
        modules.add("voice_store")
    if "day_report" in embedded.get("features", []):
        modules.add("day_report")
    if "model" in embedded["source"]:
        modules.add("model_provider")
    if "insights" in embedded.get("features", []):
        require({"checkins", "model_provider", "day_report"} <= modules, "Missing analysis dependencies")
        modules.add("insights")
    if "model_settings" in embedded.get("features", []):
        require("insights" in modules, "Missing settings dependencies")
        modules.add("model_settings")
    if "dialogue" in embedded.get("features", []):
        require("model_settings" in modules, "Missing dialogue dependencies")
        modules.add("dialogue")
    if "live" in embedded.get("features", []) or "health_memory" in embedded.get("features", []):
        require("dialogue" in modules and {"live", "health_memory"} <= set(embedded["features"]),
                "Missing live conversation dependencies")
        modules.add("health_memory")
    expected_files = {"usr/lib/hygionto/" + name + ".py" for name in modules}
    expected_files.update({"usr/lib/hygionto/release.json", "usr/lib/systemd/system/hygionto.service",
                           "usr/share/doc/hygionto/README.md", "usr/share/doc/hygionto/probes.md",
                           "usr/share/doc/hygionto/copyright"})
    if "quick_start_zh" in embedded.get("features", []):
        guide = "usr/share/doc/hygionto/START-HERE.md"
        expected_files.add(guide)
        instructions = (destination / guide).read_text(encoding="utf-8")
        base = "hygionto_" + embedded["version"] + "_amd64"
        require(base + ".deb" in instructions and base + ".sha256" in instructions
                and "@BASENAME@" not in instructions, "Guide must name the actual files")
    require(expected_files == set(manifest["files"]), "Unexpected installed files")
    return embedded


def water_snapshot(app, home):
    home.mkdir(mode=0o700)
    (home / "synthetic-only").touch(mode=0o600)
    day = "2026-01-03"
    now = day + "T13:00:00Z"
    metric = dict(state="observed", value=255, unit="ml", method="healthkit_daily_sum")
    packet = dict(schemaVersion="0.1", source="HealthKit", timeZone="UTC", generatedAt=now,
                  days=[dict(date=day, partial=True, metrics=dict(dietary_water=metric))])
    snapshot = home / "snapshot.json"
    snapshot.touch(mode=0o600)
    snapshot.write_text(json.dumps(packet))
    base = [sys.executable, "-I", "-B"]
    tick = base + [app / "daily.py", "tick", "--home", home, "--now", now]
    report = base + [app / "day_report.py", "--home", home, "--day", day]
    subprocess.check_output(tick, timeout=20)
    page = subprocess.check_output(report, timeout=20).decode()
    require(all(word in page for word in ("合成回放", "饮水", "255 毫升", "已核量未知", "不相加")),
            "Water snapshot check failed")
    # Exercise the shipped history schema in a clean process, without a real HealthKit connection.
    instant = dt.datetime.fromisoformat(now).timestamp() - 3600
    row = dict(id="0"*32, start=instant, end=instant, source="synthetic", device="Unknown",
               value=255, unit="ml", zone="UTC")
    sample = dict(kind="dietary_water", samples=[row], deleted=[], complete=True)
    ingest = ("import sys, json, pathlib\n"
              "sys.path.insert(0, sys.argv[1])\n"
              "from history_store import accept\n"
              "accept(pathlib.Path(sys.argv[2]), json.load(sys.stdin))")
    for _ in range(2):
        subprocess.run(base + ["-c", ingest, app, home], input=json.dumps(sample).encode(),
                       check=True, timeout=20)
        subprocess.check_output(tick, timeout=20)
        page = subprocess.check_output(report, timeout=20).decode()
        require("明细与汇总相符" in page and "510 毫升" not in page and "已核量未知" in page,
                "Water history mismatch or duplicate")


def verify_web(app, work, day, settings):
    # Load solely from the verified package in a separate interpreter. No network connection.
    code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from day_report import web_report
page = web_report(Path(sys.argv[2]), sys.argv[3])
sys.stdout.buffer.write(page.encode("utf-8"))
"""
    page = subprocess.check_output([sys.executable, "-I", "-B", "-c", code, app, work, day],
                                   timeout=30).decode()
    require(all(label in page for label in ("合成回放", "取消散步提醒", "/day?date=")), "Web content mismatch")
    require("<script" not in page.lower() and "://" not in page, "External link or script on private page")
    if settings:
        require('href="/settings/model"' in page and "模型设置" in page, "Missing owner settings link")


def verify_checkins(app, home, analysis):
    """Exercise only shipped modules in an empty, temporary home. Block sockets."""
    code = """
import datetime as dt
from pathlib import Path
import sys
import uuid

def offline(event, args):
    if event.startswith("socket."):
        raise RuntimeError("Unexpected network access")

sys.addaudithook(offline)
sys.path.insert(0, sys.argv[1])
import checkins
from day_report import web_report

home = Path(sys.argv[2])
home.mkdir(mode=0o700)
(home / "synthetic-only").touch(mode=0o600)
day = "2026-01-03"
now = dt.datetime.fromisoformat(day + "T09:00:00Z")
item = dict(id=str(uuid.uuid4()).upper(), revision=1, recordedAt=day + "T04:20:00Z",
            timeZone="Asia/Shanghai", source="voice", text="午饭吃了半碗饭。合成原文不得公开。")
if checkins.store(home, item) != checkins.store(home, item) or len(checkins.current(home, day)) != 1:
    raise ValueError("Duplicate report")
if sys.argv[3] == "yes":
    import insights
    insights.refresh(home, now)
page = web_report(home, day)
if "12:20" not in page or "口述" not in page or "合成原文" in page or item["id"].lower() in page:
    raise ValueError("Owner page disclosure or missing report")
if sys.argv[3] == "yes":
    if "饮食<strong>有饮食自述" not in page or "本地分析" not in page or "最近分析" not in page:
        raise ValueError("Missing diet or analysis")
    checkins.store(home, dict(item, revision=2, source="text", text="改为合成内容。"))
    if insights.read(home, day) or "有饮食自述" in web_report(home, day):
        raise ValueError("Stale analysis after correction")
    insights.refresh(home, now)
    if "第 2 版" not in web_report(home, day):
        raise ValueError("Missing latest version")
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", code, app, home, "yes" if analysis else "no"],
                   check=True, timeout=30)


def verify_settings(app, home, chat=False, audio=False, live=False):
    """Test the authenticated model route without a network, credentials or a configured provider."""
    code = r"""
import base64
from io import BytesIO
from pathlib import Path
import sys

def offline(event, args):
    if event.startswith("socket."):
        raise RuntimeError("Unexpected network access")

sys.addaudithook(offline)
sys.path.insert(0, sys.argv[1])
from operations import paired_handler
from receiver import atomic_save
home = Path(sys.argv[2])
home.mkdir(mode=0o700)
web = "b" * 64
atomic_save(home / "web.token", web.encode())
owner = "Basic " + base64.b64encode(("owner:" + web).encode()).decode()
handler = paired_handler(home, "127.0.0.1", 8443, "w"*64, "r"*64, "e"*64, web)

class Request:
    def __init__(self, method, auth, path="/settings/model", body=None):
        mime = "application/json" if body is not None else "application/x-www-form-urlencoded"
        if body is None:
            body = "action=enable&csrf=invalid" if method == "POST" else ""
        self.request = BytesIO((f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8443\r\n"
               f"Authorization: {auth}\r\nOrigin: https://127.0.0.1:8443\r\n"
               f"Content-Type: {mime}\r\n"
               f"Content-Length: {len(body)}\r\n\r\n{body}").encode())
        self.response = BytesIO()

    def settimeout(self, *_): pass
    def makefile(self, *_): return self.request
    def sendall(self, data): self.response.write(data)

for method, auth, expected in (("GET", "", 401), ("GET", owner, 200), ("POST", owner, 403)):
    request = Request(method, auth)
    handler(request, ("127.0.0.1", 50000), object())
    content = request.response.getvalue().decode()
    if int(content.split()[1]) != expected or owner in content or web in content or "no-store" not in content:
        raise ValueError("Owner settings isolation failed")
    if expected == 200 and ("form-action 'self'" not in content or "script-src 'none'" not in content):
        raise ValueError("Unexpected model settings security policy")

if sys.argv[3] == "yes":
    import checkins, dialogue, json, uuid
    atomic_save(home / "events.token", b"e"*64)
    ref = dict(id=str(uuid.uuid4()), revision=1)
    checkins.store(home, dict(ref, source="voice", timeZone="Asia/Shanghai",
                              recordedAt="2026-01-03T04:20:00Z", text="合成提问"))
    req = Request("POST", "Bearer " + "e"*64, "/v1/dialogue", json.dumps(ref))
    handler(req, ("127.0.0.1", 50000), object())
    head, _, body = req.response.getvalue().partition(b"\r\n\r\n")
    if int(head.split()[1]) != 200 or json.loads(body) != dict(ref, status="disabled"):
        raise ValueError("Unexpected result for unconfigured dialogue")
    if sys.argv[5] == "yes":
        import health_memory
        for role, status in (("w", 401), ("e", 200)):
            req = Request("POST", "Bearer " + role*64, "/v1/live", json.dumps(ref))
            handler(req, ("127.0.0.1", 50000), object())
            head, _, body = req.response.getvalue().partition(b"\r\n\r\n")
            if (int(head.split()[1]) != status or
                    (json.loads(body) != dict(ref, status="disabled") if status == 200 else bool(body))):
                raise ValueError("Unexpected live dialogue grant")
    if sys.argv[4] == "yes":
        from day_report import web_report
        page = web_report(home, "2026-01-03")
        if "三康 Hub" not in page or "原声未收" not in page or "合成提问" in page or ".m4a" in page:
            raise ValueError("Missing or unsafe audio status")
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", code, app, home, "yes" if chat else "no",
                    "yes" if audio else "no", "yes" if live else "no"], check=True, timeout=30)


def exercise(folder, metadata, stall, offline=False):
    app = folder / "usr/lib/hygionto"
    work = folder / "synthetic"
    base = [sys.executable, "-I", "-B"]

    def run(script, *arguments):
        command = base + [app / script, "--home", work, *arguments]
        return json.loads(subprocess.check_output(command, timeout=20))

    result = {}
    if metadata["profile"] == "daily":
        replay = run("daily.py", "replay")
        require(replay.get("passed") and replay.get("synthetic") and replay["sent"] == 0
                and all(replay["checks"].values()), "Daily replay failed")
        result["replayChecks"] = len(replay["checks"])
        before = run("daily.py", "query", "--day", replay["day"])
    if "day_report" in metadata.get("features", []):
        page = subprocess.check_output(base + [app / "day_report.py", "--home", work,
                                               "--day", replay["day"]], timeout=20).decode()
        required = ("<html", replay["day"], "合成回放", "茶量未知", "取消散步提醒", "是否按计划散步未知", "主动联系 0 次")
        require(all(label in page for label in required), "Incomplete synthetic day report")
        result["dayReport"] = True
        if "water_report" in metadata["features"]:
            require("饮水记录未知" in page, "Missing water evidence must remain unknown")
            water_snapshot(app, folder / "synthetic-water")
            result["waterReport"] = True
        if "owner_web" in metadata["features"]:
            settings = "model_settings" in metadata["features"]
            verify_web(app, work, replay["day"], settings)
            if settings:
                chat = "dialogue" in metadata["features"]
                audio = "voice_audio" in metadata["features"]
                live = "live" in metadata["features"]
                verify_settings(app, folder / "synthetic-settings", chat, audio, live)
                if live:
                    result["liveRoute"] = True
                if chat and audio:
                    result["voiceStatus"] = True
                if chat:
                    result["dialogue"] = True
                result["modelSettings"] = True
            result["ownerWeb"] = True
            if "checkins" in metadata["features"]:
                analysis = "insights" in metadata["features"]
                verify_checkins(app, folder / "synthetic-checkins", analysis)
                result.update(checkins=True, insights=analysis)
    if "model" in metadata["source"]:
        local = run("model_provider.py", "status")
        require(local["mode"] == "local_rules", "Unexpected model configuration")
        result["model"] = local["mode"]

    if offline:
        return result

    command = base + [app / "runtime.py", "--home", work, "--port", "0", "--drill"]
    for attempt in range(2):
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with process:
            try:
                banner = process.stdout.readline()
                require(metadata["version"] in banner and "127.0.0.1:" in banner, "Startup failed")
                port = int(banner.rsplit(":", 1)[1])

                def get(path):
                    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                        conn.request("GET", path)
                        response = conn.getresponse()
                        payload = response.read()
                        require(payload in (b"ok\n", b"unavailable\n"), "Unexpected probe payload")
                        return response.status

                def wait_for(codes):
                    for _ in range(60):
                        if [get(route) for route in ("/healthz", "/readyz", "/workerz")] == codes:
                            return
                        time.sleep(.1)
                    raise ValueError("Probe state mismatch")

                wait_for([200, 200, 200])
                if not attempt:
                    run("runtime.py", "--action", "pause")
                    time.sleep(1.5)
                    require(run("runtime.py", "--action", "status")["mode"] == "paused", "Pause failed")
                    wait_for([200, 200, 200])
                else:
                    require(run("runtime.py", "--action", "status")["mode"] == "paused", "Pause lost")
                    run("runtime.py", "--action", "resume")
                    time.sleep(1.5)
                    require(run("runtime.py", "--action", "status")["mode"] == "running", "Resume failed")
                    if stall:
                        flag = work / "drill.stall"
                        flag.touch(mode=0o600)
                        time.sleep(92)
                        wait_for([200, 200, 503])
                        flag.rename(work / "drill.done")
                        wait_for([200, 200, 200])
                        result["stallRecovery"] = True
            finally:
                process.terminate()
                process.wait(timeout=10)
            require(process.returncode == 0 and not process.stderr.read(), "Shutdown failure")
    result["pauseRestartResume"] = True
    if metadata["profile"] == "daily":
        after = run("daily.py", "query", "--day", replay["day"])
        require(before == after, "Synthetic day changed after service restart")
        result["preservedDay"] = True
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("package", type=Path)
    p.add_argument("--expect", required=True, help="Trusted independent SHA-256")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="Run synthetic checks without binding any socket")
    mode.add_argument("--exercise", action="store_true")
    mode.add_argument("--stall", action="store_true", help="Include a 92-second worker stall")
    args = p.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        destination = Path(tmp)
        metadata = verify(args.package, args.expect, destination)
        report = dict(version=metadata["version"], sha256=args.expect, verified=True)
        if args.exercise or args.stall or args.offline:
            report.update(exercise(destination, metadata, args.stall, args.offline))
        print(json.dumps(report, sort_keys=True))
