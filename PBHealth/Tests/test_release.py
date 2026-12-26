"""Test both the release envelope and executable as shipped, from committed Git inputs."""
import hashlib
import http.client
import io
import json
from pathlib import Path
import subprocess
import shutil
import sys
import tarfile
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "packaging/release/build.py"


sys.path.insert(0, str(BUILD.parent))
from verify import members, verify
from build import check_input


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.target = Path(tmp.name)
        self.command = [sys.executable, "-B", str(BUILD), "--version", "0.2.0~dev1",
                        "--revision", "HEAD", "--output", str(self.target), "--phone-build", "10"]

    def test_reject_incomplete_release(self):
        for opts in [["--day-agent", str(self.target / "no-modules")], ["--sample", "--arch", "arm64"], ["--sample", "--version", "../../x"],
                     ["--sample", "--revision", "0000000"]]:
            result = subprocess.run(self.command + opts, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse(list(self.target.iterdir()))

    def test_release_privacy_filter(self):
        for marker in (b"/Users/test/work", b"/home/test/work", b"10.12.13.14", b"test.local",
                       b"-----BEGIN PRIVATE KEY-----", b"Bearer " + b"x" * 32):
            with self.assertRaises(ValueError):
                check_input("synthetic.py", marker)
        for marker in (b"127.0.0.1", b"10.0.0.0/8", b"192.168.0.0/16"):
            check_input("synthetic.py", marker)

    def test_ubuntu_getting_started(self):
        guide = (ROOT / "packaging/ubuntu/START-HERE.md").read_text()
        self.assertLess(len(guide), 1200)
        for name in ("安装", "开始设置", "运行状态", "本地日报", "回退", "合成回放", "127.0.0.1"):
            self.assertIn(name, guide)
        for block in guide.split("```sh\n")[1:]:
            subprocess.run(["sh", "-n"], input=block.partition("```")[0], text=True, check=True)

    def test_single_tree_release_pins_all_three_sources_and_rejects_incomplete_live_support(self):
        # Simulate the integrated tree, with synthetic interfaces for sibling branches.
        repo = self.target / "source"
        app = repo / "PBHealth"
        app.mkdir(parents=True)
        shutil.copytree(ROOT / "packaging", app / "packaging")
        shutil.copyfile(ROOT.parent / "LICENSE", repo / "LICENSE")
        agent = app / "agent"
        agent.mkdir()
        from build import RUNTIME
        for filename in (*RUNTIME, "day_report.py"):
            shutil.copyfile(ROOT / "agent" / filename, agent / filename)
        for name, functions in {
                "daily": ("tick()", "replay()", "water()"), "evidence": ("load()",),
                "insights": ("refresh()", "read()"), "model_provider": ("load()",),
                "model_settings": ("handle()",), "dialogue": ("request(*,live=False)", "poll()", "facts()"),
                "health_memory": ("read()",)}.items():
            (agent / f"{name}.py").write_text("".join("def " + fn + ": pass\n" for fn in functions))

        def git(*args):
            return subprocess.check_output(["git", "-C", repo, "-c", "user.name=Synthetic",
                     "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                     "-c", "core.hooksPath=/dev/null", *args],
                     stderr=subprocess.PIPE).decode().strip()

        git("init")
        git("add", "PBHealth", "LICENSE")
        git("commit", "-m", "synthetic package inputs")
        source = git("rev-parse", "HEAD")
        command = [sys.executable, "-B", "packaging/release/build.py", "--version", "0.2.0~dev1",
                   "--phone-build", "21", "--model-agent", "agent", "--output", str(self.target)]
        subprocess.run(command + ["--revision", source, "--model-revision", source],
                       cwd=app, check=True, capture_output=True)
        package = self.target / "hygionto_0.2.0~dev1_amd64.deb"
        metadata = verify(package, hashlib.sha256(package.read_bytes()).hexdigest(), self.target / "assembled")
        self.assertEqual(metadata["source"], dict(service=source, daily=source, model=source))
        deployed = self.target / "assembled/usr/lib/hygionto"
        self.assertTrue((deployed / "health_memory.py").is_file())
        self.assertEqual((deployed / "day_report.py").read_bytes(), (agent / "day_report.py").read_bytes())
        (agent / "dialogue.py").write_text("def request(): pass\ndef facts(): pass\n")
        git("add", "PBHealth/agent/dialogue.py")
        git("commit", "-m", "synthetic incomplete live support")
        result = subprocess.run(command + ["--revision", "HEAD", "--model-revision", "HEAD",
                                           "--output", str(self.target / "invalid")],
                                cwd=app, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.target / "invalid").exists())

    def test_release_manifest(self):
        subprocess.run(self.command + ["--sample"], check=True, capture_output=True)
        package = self.target / "hygionto_0.2.0~dev1_amd64.deb"
        original = package.read_bytes()
        subprocess.run(self.command + ["--sample"], check=True, capture_output=True)
        self.assertEqual(original, package.read_bytes())
        expected = hashlib.sha256(original).hexdigest()
        self.assertEqual(package.with_suffix(".sha256").read_text(), f"{expected}  {package.name}\n")
        manifest = json.loads(package.with_suffix(".json").read_bytes())
        self.assertEqual(manifest["sha256"], expected)
        with self.assertRaises(ValueError):
            verify(package, "0" * 64, self.target / "tampered")
        self.assertEqual(verify(package, expected, self.target / "verified")["profile"], "sample")
        parts = members(original)
        self.assertEqual(list(parts), ["debian-binary", "control.tar.gz", "data.tar.gz"])
        self.assertEqual(parts["debian-binary"], b"2.0\n")
        with tarfile.open(fileobj=io.BytesIO(parts["control.tar.gz"])) as archive:
            self.assertIn(b"Architecture: amd64", archive.extractfile("./control").read())
            self.assertIn(b"python3", archive.extractfile("./control").read())
            for name in ("postinst", "prerm", "postrm"):
                self.assertEqual(archive.getmember("./" + name).mode, 0o755)
                subprocess.run(["sh", "-n"], input=archive.extractfile("./" + name).read(), check=True)
        with tarfile.open(fileobj=io.BytesIO(parts["data.tar.gz"])) as archive:
            paths = {}
            for item in archive:
                self.assertEqual((item.uid, item.gid), (0, 0))
                if item.isfile():
                    self.assertFalse(item.name.endswith((".token", ".pem", ".sqlite3", ".key")))
                    paths[item.name[2:]] = hashlib.sha256(archive.extractfile(item).read()).hexdigest()
            self.assertEqual(paths, manifest["files"])
            self.assertIn("usr/lib/systemd/system/hygionto.service", paths)
            self.assertIn("usr/lib/hygionto/runtime.py", paths)
            self.assertIn("usr/lib/hygionto/checkins.py", paths)
            archive.extractall(self.target, filter="data")
        runtime = self.target / "usr/lib/hygionto/runtime.py"
        process = subprocess.Popen([sys.executable, "-I", "-B", runtime, "--home",
                                    self.target / "data", "--port", "0", "--drill"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with process:
            try:
                line = process.stdout.readline()
                self.assertIn("0.2.0~dev1 sample", line)
                addr = line.split()[-1]
                for path in ("/healthz", "/readyz", "/workerz"):
                    for _ in range(20):
                        conn = http.client.HTTPConnection(addr, timeout=3)
                        try:
                            conn.request("GET", path)
                            response = conn.getresponse()
                            response.read()
                        finally:
                            conn.close()
                        if response.status == 200:
                            break
                        time.sleep(.05)
                    self.assertEqual(response.status, 200)
            finally:
                process.terminate()
                process.wait(timeout=5)
            self.assertEqual(process.stderr.read(), "")
            self.assertEqual(process.returncode, 0)
