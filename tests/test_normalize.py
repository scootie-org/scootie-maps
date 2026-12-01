import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from build_geocoder import normalize  # noqa: E402


class TestNormalize(unittest.TestCase):
    def test_parity_fixtures(self):
        fixture = ROOT / "tests" / "normalize_cases.txt"
        cases = 0
        for raw in fixture.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            inp, expected = raw.split("\t", 1)
            self.assertEqual(normalize(inp), expected, f"normalize({inp!r})")
            cases += 1
        self.assertGreaterEqual(cases, 20)


if __name__ == "__main__":
    unittest.main()
