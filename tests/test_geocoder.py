import struct
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from build_geocoder import (  # noqa: E402
    decode_street_houses,
    encode_geocoder,
    gen_aliases,
    normalize,
    verify_geocoder_bytes,
)


class TestGeocoderBinary(unittest.TestCase):
    def test_roundtrip_and_sorting(self):
        places = [
            {
                "name": "München",
                "admin_level": 6,
                "population": 1500000,
                "centroid_lat": 48.137154,
                "centroid_lon": 11.576124,
                "aliases": gen_aliases({"name:en": "Munich", "alt_name": "Minga"}, "München"),
                "streets": [
                    {
                        "display": "Marienplatz",
                        "postcode": "80331",
                        "centroid_lat": 48.13743,
                        "centroid_lon": 11.57549,
                        "houses": [
                            ("10", 48.13750, 11.57560),
                            ("2", 48.13740, 11.57545),
                            ("2a", 48.13741, 11.57546),
                            ("1", 48.13739, 11.57544),
                            ("1", 48.13739, 11.57544),  # duplicate deduped
                        ],
                    },
                    {
                        "display": "Schillerstraße",
                        "postcode": "80336",
                        "centroid_lat": 48.1380,
                        "centroid_lon": 11.5600,
                        "houses": [
                            ("99", 48.6000, 11.9000),  # far away -> abs_coords escape
                        ],
                    },
                ],
            },
            {
                "name": "Schwabing-West",
                "admin_level": 9,
                "population": 68000,
                "centroid_lat": 48.165,
                "centroid_lon": 11.570,
                "aliases": gen_aliases({}, "Schwabing-West"),
                "streets": [
                    {
                        "display": "Kurfürstenplatz",
                        "postcode": "80796",
                        "centroid_lat": 48.161,
                        "centroid_lon": 11.572,
                        "houses": [],
                    }
                ],
            },
        ]

        blob = encode_geocoder(places)
        summary = verify_geocoder_bytes(blob)
        self.assertEqual(summary["places"], 2)
        self.assertEqual(summary["streets"], 3)
        self.assertEqual(summary["addresses"], 5)
        self.assertGreaterEqual(summary["aliases"], 5)  # muenchen, munich, minga, schwabing-west, schwabing

        # Marienplatz is street index 0 inside München (first place by population)
        houses = decode_street_houses(blob, 0)
        self.assertEqual([h[0] for h in houses], ["1", "2", "2a", "10"])
        self.assertAlmostEqual(houses[0][1], 48.13739, places=4)
        self.assertAlmostEqual(houses[0][2], 11.57544, places=4)

        # Far outlier triggers abs_coords escape and keeps full 1e-6 precision
        far_houses = decode_street_houses(blob, 1)
        self.assertEqual(len(far_houses), 1)
        self.assertEqual(far_houses[0][0], "99")
        self.assertAlmostEqual(far_houses[0][1], 48.6000, places=5)
        self.assertAlmostEqual(far_houses[0][2], 11.9000, places=5)

    def test_crc_detects_corruption(self):
        blob = bytearray(encode_geocoder([
            {
                "name": "Berlin",
                "admin_level": 4,
                "population": 3700000,
                "centroid_lat": 52.52,
                "centroid_lon": 13.405,
                "aliases": [("Berlin", normalize("Berlin"))],
                "streets": [{
                    "display": "Alexanderplatz",
                    "postcode": "10178",
                    "centroid_lat": 52.5219,
                    "centroid_lon": 13.4132,
                    "houses": [("1", 52.5219, 13.4132)],
                }],
            }
        ]))
        blob[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            verify_geocoder_bytes(bytes(blob))

    def test_gen_aliases_strips_district_numbers_and_drops_numeric_aliases(self):
        # Numbered district keeps its real name and segments, never a leading digit.
        aliases = gen_aliases(
            {"alt_name": "01; 80331; Altstadt", "old_name": "1937-1945 Altstadt"},
            "01 Altstadt-Lehel",
        )
        norms = [nrm for _, nrm in aliases]
        self.assertIn("altstadt-lehel", norms)
        self.assertIn("altstadt", norms)
        self.assertIn("lehel", norms)
        self.assertTrue(all("a" <= n[0] <= "z" for n in norms), norms)

        # Purely generic numbered districts produce no aliases at all.
        self.assertEqual(gen_aliases({}, "1. Bezirk"), [])
        self.assertEqual(gen_aliases({}, "12. Stadtbezirk"), [])
        self.assertEqual(gen_aliases({"alt_name": "20e arrondissement"}, "20e arrondissement"), [])

        # encode_geocoder also refuses to emit non-alphabetic alias keys.
        blob = encode_geocoder([
            {
                "name": "München",
                "admin_level": 6,
                "population": 1500000,
                "centroid_lat": 48.137,
                "centroid_lon": 11.576,
                "aliases": [
                    ("01 München", "01 muenchen"),
                    ("München", "muenchen"),
                ],
                "streets": [],
            }
        ])
        summary = verify_geocoder_bytes(blob)
        self.assertEqual(summary["aliases"], 1)


if __name__ == "__main__":
    unittest.main()
