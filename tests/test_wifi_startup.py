import unittest
from app.wifi_startup import validate_names, matches, encode, decode


class WifiStartupTests(unittest.TestCase):
    def test_exact_connected_match(self):
        self.assertFalse(matches(["Office"], [b"office", b"Office "]))
        self.assertFalse(matches(["Office"], []))
        self.assertTrue(matches(["Office"], [b"other", b"Office"]))

    def test_reject_invalid_lists(self):
        for names in ([], ["x"] * 2, ["é" * 17], ["x\n"], [1], "name", [" "],
                      [str(i) for i in range(11)]):
            with self.assertRaises(ValueError):
                validate_names(names)

    def test_encrypted_roundtrip_keeps_literal_names(self):
        names = ['Office & $() " <>', 'office', 'Office']
        blob = encode(names)
        self.assertNotIn(b'Office', blob)
        self.assertEqual(decode(blob), names)
        with self.assertRaises(Exception):
            decode(blob[:12])
