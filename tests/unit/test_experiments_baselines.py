"""Baseline cold-start inputs come from the benchmark's seed declaration."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from fuzzer.experiments.baselines import _declared_default_input, _value_bytes  # noqa: E402

ABI = {
    "frame_fields": [
        {"name": "CTRL", "offset": 0, "size": 8, "block_kind": "VAR_IN_OUT",
         "spec": {"kind": "opaque", "name": "XML_CONTROL", "byte_size": 8,
                  "members": [
                      {"name": "COMMAND", "offset": 0, "size": 2,
                       "spec": {"kind": "scalar", "name": "WORD", "size": 2}},
                      {"name": "STOP_POS", "offset": 2, "size": 2,
                       "spec": {"kind": "scalar", "name": "UINT", "size": 2}},
                  ]}},
        {"name": "NAME", "offset": 8, "size": 4, "block_kind": "VAR_INPUT",
         "spec": {"kind": "string", "name": "STRING", "byte_size": 4, "length": 3}},
    ],
    "shared_fields": [],
}

LAYOUT = {"size": 12, "align": 2, "target": "XML_READER", "kind": "FUNCTION_BLOCK",
          "fields": [
              {"name": "CTRL", "offset": 0, "size": 8, "align": 2,
               "block_kind": "VAR_IN_OUT", "spec": "XML_CONTROL"},
              {"name": "NAME", "offset": 8, "size": 4, "align": 1,
               "block_kind": "VAR_INPUT", "spec": "STRING"},
          ]}


class DeclaredDefaultInputTests(unittest.TestCase):
    def test_places_declared_seed_bytes_at_layout_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            common = Path(directory)
            bundle = common / "template" / "bundle"
            bundle.mkdir(parents=True)
            (bundle / "abi.json").write_text(json.dumps(ABI), encoding="utf-8")
            (bundle / "structural-seeds.json").write_text(json.dumps({
                "schema_version": "semantist.structural-seeds/1.0.0",
                "structs": [{"type": "XML_CONTROL",
                             "seed_members": {"COMMAND": 32769, "STOP_POS": 3}}],
            }), encoding="utf-8")
            data = _declared_default_input(common, LAYOUT)
            self.assertEqual(data[:4], b"\x01\x80\x03\x00")
            # The undeclared string field keeps the generic "A" default, the
            # same cold value the engine's own action frame carries.
            self.assertEqual(data[8:12], b"A\x00\x00\x00")

    def test_without_a_declaration_the_input_stays_generic(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            common = Path(directory)
            bundle = common / "template" / "bundle"
            bundle.mkdir(parents=True)
            (bundle / "abi.json").write_text(json.dumps(ABI), encoding="utf-8")
            data = _declared_default_input(common, LAYOUT)
            self.assertEqual(data[:4], b"\x00\x00\x00\x00")
            self.assertEqual(data[8:12], b"A\x00\x00\x00")

    def test_value_bytes_encode_hex_and_text_and_skip_zeros(self) -> None:
        self.assertEqual(_value_bytes("0x0102"), b"\x01\x02")
        self.assertEqual(_value_bytes("A"), b"A")
        self.assertEqual(_value_bytes("0"), b"")
        self.assertEqual(_value_bytes("0.0"), b"")


if __name__ == "__main__":
    unittest.main()
