"""L4-09. Check the public app name and the legacy upgrade identity without signing."""
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

IOS = Path(__file__).resolve().parents[1] / "ios"
PROJECT = Path("PBHealth.xcodeproj/project.pbxproj")


class UpgradeTests(unittest.TestCase):
    def test_upgrade_identity(self):
        info = plistlib.loads((IOS / "PBHealth/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleDisplayName"], "三康")
        self.assertEqual(info["CFBundleIdentifier"], "$(PRODUCT_BUNDLE_IDENTIFIER)")
        self.assertEqual(info["CFBundleVersion"], "$(CURRENT_PROJECT_VERSION)")
        self.assertEqual(info["BGTaskSchedulerPermittedIdentifiers"], ["org.pbhealth.personal.retry", "org.pbhealth.personal.cache-upload"])
        self.assertEqual(set(info["UIBackgroundModes"]), {"fetch", "processing"})
        rights = plistlib.loads((IOS / "PBHealth/PBHealth.entitlements").read_bytes())
        self.assertTrue(rights["com.apple.developer.healthkit"])
        self.assertTrue(rights["com.apple.developer.healthkit.background-delivery"])
        project = (IOS / PROJECT).read_text()
        self.assertEqual(project.count("PRODUCT_BUNDLE_IDENTIFIER = org.pbhealth.personal;"), 2)
        builds = re.findall(r"CURRENT_PROJECT_VERSION = (\d+);", project)
        self.assertEqual(len(builds), 2)
        self.assertEqual(builds[0], builds[1])
        self.assertGreater(int(builds[0]), 20)

    def test_no_escaped_interpolation_in_app_labels(self):
        for source in (IOS / "PBHealth").glob("*.swift"):
            self.assertNotIn(r"\\(", source.read_text(), source.name)

    def test_voice_is_optional(self):
        info = plistlib.loads((IOS / "PBHealth/Info.plist").read_bytes())
        for key in ["NSMicrophoneUsageDescription", "NSSpeechRecognitionUsageDescription"]:
            self.assertIn("本机", info[key])
        self.assertIn("三康 Hub", info["NSMicrophoneUsageDescription"])
        self.assertIn("实时对话", info["NSMicrophoneUsageDescription"])
        self.assertIn("自动发送", info["NSMicrophoneUsageDescription"])
        self.assertIn("Magpie", info["NSSpeechRecognitionUsageDescription"])
        self.assertNotIn("audio", info["UIBackgroundModes"])

    def test_project_is_reproducible(self):
        with tempfile.TemporaryDirectory() as folder:
            generator = shutil.copy(IOS / "generate_project.py", folder)
            subprocess.run([sys.executable, generator], check=True, capture_output=True)
            self.assertEqual((Path(folder) / PROJECT).read_bytes(), (IOS / PROJECT).read_bytes())
