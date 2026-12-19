import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("release_assets", ROOT / "tools" / "release-assets.py")
ra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ra)


class TestReleaseAssets(unittest.TestCase):
    def test_check_complete_accepts_valid_scootiemap_set(self):
        digest = "sha256:" + "a" * 64
        assets = [
            {"name": "bremen.scootiemap", "size": 12345, "state": "uploaded", "digest": digest, "browser_download_url": "https://example/bremen.scootiemap"},
            {"name": "bremen.scootiemap.sha256", "size": 90, "state": "uploaded", "digest": digest},
        ]
        ra.check_complete(assets, ["bremen"])
        manifest = ra.build_regions_manifest("maps-20261201T000000Z", assets, ["bremen"])
        self.assertEqual(manifest["regions"][0]["file"], "bremen.scootiemap")
        self.assertEqual(manifest["regions"][0]["sha256"], "a" * 64)
        self.assertEqual(
            manifest["regions"][0]["url"],
            "https://github.com/scootie/scootie-maps/releases/download/maps-20261201T000000Z/bremen.scootiemap",
        )

    def test_check_complete_rejects_missing_sha(self):
        digest = "sha256:" + "b" * 64
        assets = [
            {"name": "bremen.scootiemap", "size": 12345, "state": "uploaded", "digest": digest},
        ]
        with self.assertRaises(ra.ReleaseError):
            ra.check_complete(assets, ["bremen"])

    def test_check_complete_rejects_unexpected_asset(self):
        digest = "sha256:" + "c" * 64
        assets = [
            {"name": "bremen.scootiemap", "size": 12345, "state": "uploaded", "digest": digest},
            {"name": "bremen.scootiemap.sha256", "size": 90, "state": "uploaded", "digest": digest},
            {"name": "bayern.scootiemap", "size": 99999, "state": "uploaded", "digest": digest},
        ]
        with self.assertRaises(ra.ReleaseError):
            ra.check_complete(assets, ["bremen"])


if __name__ == "__main__":
    unittest.main()
