"""Synthetic, isolated regression tests; not captured hardware telegrams."""
import ast
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


# Extract the actual production code, avoiding import-time application state,
# terminal interaction, USB access and all database writes.
SOURCE = Path(__file__).resolve().parents[1] / "meter.py"
NAMES = {"LiveMessage", "dd3_mode_d", "run_sml_reader", "read_live_message",
         "meter_identity", "_clean_identity_value", "values_to_dict", "_json_safe"}


def namespace():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [node for node in tree.body if getattr(node, "name", None) in NAMES]
    if {node.name for node in nodes} != NAMES:
        raise AssertionError("Expected production functions not found")
    env = {"re": re, "subprocess": SimpleNamespace(run=Mock(), PIPE=subprocess.PIPE),
           "SML_READER": Mock(), "choose_usb_device": lambda: "synthetic-usb",
           "load_settings": lambda: {"protocol_mode": "auto"}, "print": Mock(),
           "parse_sml_hex_output": Mock(), "run_iec_reader": Mock(),
           "parse_iec_message": Mock(), "get_raw": lambda msg, code: None}
    env["SML_READER"].is_file.return_value = True
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), env)
    return env


def block(n):
    lines = ["/EBZ5DD3-SYNTHETIC", "0.0.0(TESTPREFIX)", "96.1.0(TESTDD30001)",
             "1.8.0(000042*kWh)" if n == 5 else "1.8.0(000042.125*kWh)",
             "96.5.0(00000000)", "96.8.0(00000000)"]
    if n >= 9:
        lines += [f"{code}(15.5*W)" for code in ("16.7.0", "36.7.0", "56.7.0", "76.7.0")]
    if n == 12:
        lines += [f"{code}(230.0*V)" for code in ("32.7.0", "52.7.0", "72.7.0")]
    return ("\r\n".join(lines) + "\r\n!").encode("ascii")


def parity(data):
    return bytes(b | ((b.bit_count() % 2) << 7) for b in data)


def hex_wire(data):
    return data.hex().encode("ascii")


class DD3ModeDTest(unittest.TestCase):
    def setUp(self):
        self.env = namespace()
        self.parse = self.env["dd3_mode_d"]

    def test_three_data_sets_and_identity(self):
        for n in (5, 9, 12):
            with self.subTest(fields=n):
                msg = self.parse(hex_wire(parity(block(n))))
                self.assertEqual(msg.protocol, "iec_mode_d")
                self.assertTrue(msg.bcc_valid)  # legacy generic validity flag
                self.assertEqual(len(msg.values), n)
                self.assertEqual(self.env["meter_identity"](msg)["technical_source"], "obis:96.1.0")
                self.assertEqual(self.env["meter_identity"](msg)["technical_id"], "TESTDD30001")
                vals = self.env["values_to_dict"](msg)
                self.assertEqual(vals["1.8.0"]["unit"], "kWh")
                self.assertEqual("16.7.0" in vals, n >= 9)
                self.assertEqual("32.7.0" in vals, n == 12)
                if n == 12:
                    self.assertEqual(vals["32.7.0"]["unit"], "V")

    def test_last_complete_frame(self):
        data = parity(b"fragment!" + block(5) + block(12) + block(9)[:-1])
        self.assertEqual(len(self.parse(hex_wire(data)).values), 12)

    def test_bad_parity(self):
        data = bytearray(parity(block(9)))
        data[20] ^= 128
        with self.assertRaises(RuntimeError):
            self.parse(hex_wire(data))

    def test_incomplete_block(self):
        with self.assertRaises(RuntimeError):
            self.parse(hex_wire(parity(block(5)[:-1])))

    def test_non_dd3_fallback(self):
        self.assertIsNone(self.parse(b"1b1b1b1b01010101"))
        self.assertIsNone(self.parse(b"not hex"))

    def test_auto_passive_dispatch(self):
        self.env["subprocess"].run.return_value = SimpleNamespace(
            returncode=0, stdout=hex_wire(parity(block(12))), stderr=b"")
        self.assertEqual(self.env["read_live_message"]().protocol, "iec_mode_d")
        self.env["run_iec_reader"].assert_not_called()
        self.env["parse_sml_hex_output"].assert_not_called()

    def test_sml_path_preserved(self):
        mock_sml = SimpleNamespace(protocol="sml")
        self.env["subprocess"].run.return_value = SimpleNamespace(
            returncode=0, stdout=b"1b1b1b1b01010101", stderr=b"")
        self.env["parse_sml_hex_output"].return_value = mock_sml
        self.assertIs(self.env["read_live_message"](), mock_sml)

    def test_iec_fallback_preserved(self):
        self.env["subprocess"].run.return_value = SimpleNamespace(
            returncode=0, stdout=b"0102", stderr=b"")
        self.env["parse_sml_hex_output"].side_effect = RuntimeError("not SML")
        mock_iec = SimpleNamespace()
        self.env["parse_iec_message"].return_value = mock_iec
        self.assertIs(self.env["read_live_message"](), mock_iec)
        self.assertEqual(mock_iec.protocol, "iec62056")
        self.env["run_iec_reader"].assert_called_once()


if __name__ == "__main__":
    unittest.main()
