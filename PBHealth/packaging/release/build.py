"""Build one Debian binary package on macOS/Linux, using committed files only."""
import argparse
import ast
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile

ROOT = Path(__file__).resolve().parents[2]
APP = "usr/lib/hygionto/"
DOC = "usr/share/doc/hygionto/"
RUNTIME = ("runtime.py", "probes.py", "operations.py", "receipts.py", "contract.py", "history_store.py", "receiver.py",
           "pb_health_agent.py", "verify_pilot.py", "checkins.py", "voice_store.py")
DAILY = ("daily.py", "evidence.py")
MODEL = ("model_provider.py", "insights.py", "model_settings.py", "dialogue.py", "health_memory.py")
DEPS = "python3 (>= 3.12), python3 (<< 3.13), tzdata, adduser, init-system-helpers, systemd"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], stderr=subprocess.DEVNULL)


def check_input(name, blob):
    if not blob or len(blob) > 1_000_000 or b"\0" in blob:
        raise ValueError("Invalid release input " + name)
    forbidden = (rb"-----BEGIN [A-Z ]*(PRIVATE KEY|CERTIFICATE)-----|Bearer [a-zA-Z0-9_=-]{24,}"
                 rb"|/Users/|/home/|[a-zA-Z0-9-]+\.local\b|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")
    if re.search(forbidden, blob, re.IGNORECASE):
        raise ValueError("Possible private content in " + name)
    networks = {b"127.0.0.1", b"127.0.0.0/8", b"10.0.0.0/8", b"172.16.0.0/12", b"192.168.0.0/16"}
    for address in re.findall(rb"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:/[0-9]{1,2})?\b", blob):
        if address not in networks:
            raise ValueError("Host identifier in " + name)


class Revision:
    def __init__(self, agent, ref):
        if not re.fullmatch(r"HEAD|[0-9a-f]{7,40}", ref):
            raise ValueError("Choose HEAD or a commit hash")
        self.path = agent.resolve(strict=True).parent.parent
        if agent.resolve() != self.path / "PBHealth/agent":
            raise ValueError("Expected checkout/PBHealth/agent")
        self.commit = git(self.path, "rev-parse", "--verify", ref + "^{commit}").decode().strip()

    def read(self, name):
        blob = git(self.path, "show", self.commit + ":" + name)
        if name != "PBHealth/packaging/release/build.py":
            check_input(name, blob)
        return blob

    def module(self, name):
        blob = self.read("PBHealth/agent/" + name)
        tree = ast.parse(blob, filename=name, feature_version=(3, 12))
        names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
        if name == "day_report.py" and "web_report" not in names:
            raise ValueError("Missing web report interface")
        if name == "dialogue.py":
            request = next((fn for fn in tree.body if isinstance(fn, ast.FunctionDef)
                            and fn.name == "request"), None)
            if (not {"poll", "facts"} <= names or not request
                    or "live" not in {arg.arg for arg in request.args.kwonlyargs}):
                raise ValueError("Missing live dialogue interface")
        if name == "model_settings.py" and "handle" not in names:
            raise ValueError("Missing owner settings handler")
        if name == "insights.py" and not {"refresh", "read"} <= names:
            raise ValueError("Missing analysis interface")
        if name == "daily.py":
            if not {"tick", "replay", "water"} <= names:
                raise ValueError("Missing daily interface")
        return blob


def tar(files, executable, epoch):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        folders = {p for name in files for p in Path(name).parents}
        for path in sorted(folders):
            label = "./" if path == Path(".") else "./" + str(path) + "/"
            entry = tarfile.TarInfo(label)
            entry.type = tarfile.DIRTYPE
            entry.mtime = epoch
            entry.mode = 0o755
            archive.addfile(entry)
        for name, data in sorted(files.items()):
            entry = tarfile.TarInfo("./" + name)
            entry.size = len(data)
            entry.mode = 0o755 if name in executable else 0o644
            entry.mtime = epoch
            archive.addfile(entry, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(stream.getvalue())
    return out.getvalue()


def ar(name, data, epoch):
    # System V ar has fixed-width headers; an odd-size member receives one pad byte.
    header = f"{name+'/':16}{epoch:<12}{0:<6}{0:<6}{'100644':8}{len(data):<10}`\n".encode()
    if len(header) != 60:
        raise ValueError("Invalid ar member")
    return header + data + (b"\n" if len(data) % 2 else b"")


def encoded(data):
    return (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()


def package(args):
    if not re.fullmatch(r"[0-9][0-9a-z.~+]{0,47}", args.version):
        raise ValueError("Invalid package version")
    if args.sample and ("~dev" not in args.version or args.day_agent or args.model_agent):
        raise ValueError("Use a ~dev version and no optional sources for --sample")
    if args.phone_build < 1:
        raise ValueError("Invalid companion build number")
    base = Revision(ROOT / "agent", args.revision)
    if base.read("PBHealth/packaging/release/build.py") != Path(__file__).read_bytes():
        raise ValueError("Check out the matching release builder before building this revision")
    epoch = int(git(base.path, "show", "-s", "--format=%ct", base.commit))
    sources = {"service": base.commit}
    files = {APP + name: base.module(name) for name in RUNTIME}
    features = ["receipts", "checkins", "voice_audio"]
    if not args.sample:
        files[APP + "day_report.py"] = base.module("day_report.py")
        features.extend(("day_report", "quick_start_zh", "water_report", "owner_web"))
        for label, folder, ref, modules in (
            ("daily", args.day_agent, args.day_revision, DAILY),
            ("model", args.model_agent, args.model_revision, MODEL),
        ):
            if label == "model" and not folder:
                continue
            source = Revision(folder, ref) if folder else base
            sources[label] = source.commit
            if label == "model":
                features.extend(("insights", "model_settings", "dialogue", "live", "health_memory"))
            for name in modules:
                files[APP + name] = source.module(name)
    manifest = dict(package="hygionto", version=args.version, architecture=args.arch, target="ubuntu-24.04",
                    source=sources, epoch=epoch, dependencies=DEPS, companionBuild=args.phone_build,
                    features=features,
                    builderSha256=digest(Path(__file__).read_bytes()), stage="experimental",
                    profile="sample" if args.sample else "daily")
    files[APP + "release.json"] = encoded(manifest)
    files["usr/lib/systemd/system/hygionto.service"] = base.read("PBHealth/packaging/ubuntu/hygionto.service")
    files[DOC + "README.md"] = base.read("PBHealth/packaging/ubuntu/README.md")
    files[DOC + "probes.md"] = base.read("PBHealth/packaging/monitoring/probes.md")
    files[DOC + "copyright"] = base.read("LICENSE")
    basename = f"hygionto_{args.version}_{args.arch}"
    if not args.sample:
        guide = base.read("PBHealth/packaging/ubuntu/START-HERE.md")
        files[DOC + "START-HERE.md"] = guide.replace(b"@BASENAME@", basename.encode())
    control = {
        name: base.read("PBHealth/packaging/ubuntu/" + name)
        for name in ("postinst", "prerm", "postrm")
    }
    control["control"] = (
        f"Package: hygionto\nVersion: {args.version}\nArchitecture: {args.arch}\n"
        f"Section: misc\nPriority: optional\nDepends: {DEPS}\n"
        "Maintainer: HygiOnto maintainers <maintainers@hygionto.invalid>\n"
        f"Installed-Size: {sum((len(v) + 1023) // 1024 for v in files.values())}\n"
        f"Description: HygiOnto single-owner service ({manifest['profile']})\n"
        " Private data service and loopback worker monitoring for Ubuntu.\n"
    ).encode()
    artifact = (b"!<arch>\n" + ar("debian-binary", b"2.0\n", epoch)
                + ar("control.tar.gz", tar(control, {"postinst", "prerm", "postrm"}, epoch), epoch)
                + ar("data.tar.gz", tar(files, set(), epoch), epoch))
    manifest["files"] = {k: digest(v) for k, v in files.items()}
    manifest["control"] = {k: digest(v) for k, v in control.items()}
    manifest["sha256"] = digest(artifact)
    args.output.mkdir(parents=True, exist_ok=True)
    path = args.output / (basename + ".deb")
    for target, body in ((path, artifact), (path.with_suffix(".json"), encoded(manifest)),
                         (path.with_suffix(".sha256"), f"{digest(artifact)}  {path.name}\n".encode())):
        if target.exists():
            if target.read_bytes() != body:
                raise ValueError("Refusing to replace a different release")
        else:
            with target.open("xb") as output:
                output.write(body)
    print(path)
    print(digest(artifact))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", required=True)
    p.add_argument("--arch", choices=["amd64"], default="amd64")
    p.add_argument("--revision", required=True)
    p.add_argument("--phone-build", type=int, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--sample", action="store_true")
    for label in ("day", "model"):
        p.add_argument("--" + label + "-agent", type=Path)
        p.add_argument("--" + label + "-revision", default="HEAD")
    try:
        package(p.parse_args())
    except (OSError, ValueError, SyntaxError, subprocess.CalledProcessError) as exc:
        sys.exit("Release failed: " + str(exc))


if __name__ == "__main__":
    main()
