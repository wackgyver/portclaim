"""Synthetic WoW cache fixtures only. Never locate/read an installed game."""
import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from client.common import wow


def cache(name="Dance", body="/dance", saved_id="0000000000000004", icon="236172"):
    return f'VER 3 {saved_id} "{name}" "{icon}"\n{body}\nEND\n'.encode()


class WowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "SyntheticWoW"
        self.base = self.root / "_forever_" / "WTF" / "Account"
        self.base.mkdir(parents=True)
        (self.root / ".build.info").write_text("Version!STRING:0\n1.16.0\n")

    def put(self, relative, raw=None):
        path = self.base / relative / "macros-cache.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(cache() if raw is None else raw)
        return path

    def slots(self, character=""):
        catalog = wow.scan_macros(self.root, character)
        keys = [catalog["macros"][0]["key"]] + [None] * 5
        return wow.resolve_macros(catalog, keys)

    def test_empty_selector_lists_accounts_not_first_character(self):
        self.put("B")
        self.put("A")
        self.put("A/Realm/Hero", cache(saved_id="0000000000000100"))
        result = wow.scan_macros(self.root)
        self.assertEqual(result["characters"], ["A/Realm/Hero"])
        self.assertEqual([m["account"] for m in result["macros"]], ["A", "B"])
        self.assertEqual({m["scope"] for m in result["macros"]}, {"account"})
        self.assertNotEqual(result["macros"][0]["key"], result["macros"][1]["key"])
        self.assertEqual(result["root"], str(self.root))
        self.assertIn("1.16.0", result["build"])

    def test_selected_character_scope_and_opaque_id(self):
        self.put("A")
        self.put("B")
        self.put("A/Realm/Hero", cache(saved_id="AbCd000000000100"))
        self.put("A/Realm/Other")
        records = wow.scan_macros(self.root, "A/Realm/Hero")["macros"]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1]["saved_id"], "abcd000000000100")
        self.assertEqual(records[1]["character"], "A/Realm/Hero")
        self.assertEqual(records[1]["scope"], "character")
        self.assertEqual(records[1]["icon"], 236172)
        self.assertEqual(records[1]["fingerprint"], hashlib.sha256(b"/dance").hexdigest())

    def test_multiline_unicode_and_crlf(self):
        body = '/say café\n/run print("data only")'
        records = wow._parse(cache(name="Écho", body=body).replace(b"\n", b"\r\n"), "A")
        self.assertEqual(records[0]["name"], "Écho")
        self.assertEqual(records[0]["body"], body)
        self.assertEqual(wow._parse(b"", "A"), [])

    def test_strict_version_quoting_bounds_and_truncation(self):
        bad = [cache().replace(b"VER 3", b"VER 2"), cache().replace(b'"236172"', b"236172"),
               cache().replace(b'"Dance"', b'"bad"quote"'), cache()[:-5], b"\xff", b"\n",
               cache(body="bad\x00"), cache(name="x" * (wow.MAX_NAME_BYTES + 1)),
               cache(body="x" * (wow.MAX_BODY_BYTES + 1)), cache(icon="4294967296"),
               cache().replace(b"0000000000000004", b"4"), cache() + b"garbage\n",
               b"x" * (wow.MAX_CACHE_BYTES + 1)]
        for raw in bad:
            with self.subTest(raw=raw[:50]), self.assertRaises(wow.WowError):
                wow._parse(raw, "A")

    def test_duplicate_scoped_ids_rejected_not_duplicate_names(self):
        with self.assertRaises(wow.WowError):
            wow._parse(cache() + cache(name="Different"), "A")
        self.assertEqual(len(wow._parse(cache() + cache(saved_id="0000000000000005"), "A")), 2)

    def test_old_cache_excluded(self):
        path = self.put("A")
        path.with_suffix(".txt.old").write_bytes(b"not a macro")
        self.assertEqual(len(wow.scan_macros(self.root)["macros"]), 1)

    def test_cache_and_discovery_limits(self):
        path = self.put("A", b"x" * (wow.MAX_CACHE_BYTES + 1))
        with self.assertRaises(wow.WowError):
            wow.scan_macros(self.root)
        path.write_bytes(cache())
        self.put("B")
        with patch.object(wow, "MAX_CACHES", 1), self.assertRaises(wow.WowError):
            wow.scan_macros(self.root)
        with patch.object(wow, "MAX_ENTRIES", 1), self.assertRaises(wow.WowError):
            wow.scan_macros(self.root)

    def test_reads_bounded_and_fifo_refused_without_blocking(self):
        import os
        path = self.put("A")
        if hasattr(os, "mkfifo"):
            path.unlink()
            os.mkfifo(path)
            with self.assertRaises(wow.WowError):
                wow.scan_macros(self.root)
            path.unlink()
            path.write_bytes(cache())
        original = os.fstat
        calls = 0

        def changing_stat(fd):
            nonlocal calls
            calls += 1
            value = original(fd)
            if calls == 2:
                class Changed:
                    st_size = value.st_size + 1
                    st_mtime_ns = value.st_mtime_ns
                return Changed()
            return value

        with patch.object(wow.os, "fstat", changing_stat), self.assertRaises(wow.WowError):
            wow._read(path, self.root, wow.MAX_CACHE_BYTES)

    def test_invalid_selectors_missing_roots_and_symlink_cache(self):
        self.put("A")
        for selector in ("../A/Hero", "A/Realm/Hero/extra", "A\\Realm/Hero", "A/Realm/Missing", 2):
            with self.subTest(selector=selector), self.assertRaises(wow.WowError):
                wow.scan_macros(self.root, selector)
        with self.assertRaises(wow.WowError):
            wow.scan_macros(self.root / "missing")
        path = self.base / "A" / "macros-cache.txt"
        saved = path.with_name("fake-target.txt")
        path.rename(saved)
        path.symlink_to(saved)
        with self.assertRaises(wow.WowError):
            wow.scan_macros(self.root)

    def test_resolve_exactly_six_and_changed_references(self):
        path = self.put("A")
        old = self.slots()
        catalog = wow.scan_macros(self.root)
        for keys in ([None] * 5, [None] * 7, ["missing"] + [None] * 5, [{}] + [None] * 5):
            with self.assertRaises(wow.WowError):
                wow.resolve_macros(catalog, keys)
        self.assertEqual(wow.resolve_macros(catalog, [None, "", None, None, None, None]), [None] * 6)
        path.write_bytes(cache(body="/wave"))
        with self.assertRaises(wow.WowError):
            wow.resolve_macros(wow.scan_macros(self.root), [old[0]["key"]] + [None] * 5)
        with self.assertRaises(wow.WowError):
            wow.export_addon(self.root, old)
        self.assertFalse((self.root / "_forever_" / "Interface").exists())

    def test_rename_icon_change_and_forged_record_are_stale(self):
        path = self.put("A")
        old = self.slots()
        for raw in (cache(name="New"), cache(icon="5")):
            path.write_bytes(raw)
            with self.assertRaises(wow.WowError):
                wow.export_addon(self.root, old)
        path.write_bytes(cache())
        forged = copy.deepcopy(old)
        forged[0]["body"] = "/changed"
        with self.assertRaises(wow.WowError):
            wow.export_addon(self.root, forged)

    def test_export_only_own_folder_atomic_data_receipt_and_backup(self):
        self.put("A")
        other = self.root / "_forever_" / "Interface" / "AddOns" / "OtherAddon" / "keep.lua"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"untouched")
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        receipt = wow.export_addon(self.root, self.slots())
        dest = Path(receipt["directory"])
        self.assertIsNone(receipt["backup"])
        self.assertEqual(set(p.name for p in dest.iterdir()),
                         {"Data.lua", "PortClaimDeck.lua", "PortClaimDeck.toc", "receipt.json"})
        for path, content in before.items():
            self.assertEqual((self.root / path).read_bytes(), content)
        self.assertEqual(json.loads((dest / "receipt.json").read_text()), receipt)
        for name, digest in receipt["files"].items():
            self.assertEqual(hashlib.sha256((dest / name).read_bytes()).hexdigest(), digest)
        first = (dest / "Data.lua").read_bytes()
        (dest / "unowned.txt").write_bytes(b"preserve extra file")
        second = wow.export_addon(self.root, [None] * 6, general="say")
        self.assertEqual((dest / "unowned.txt").read_bytes(), b"preserve extra file")
        self.assertEqual((Path(second["backup"]) / "Data.lua").read_bytes(), first)
        self.assertIn(b"false,false,false,false,false,false", (dest / "Data.lua").read_bytes())
        self.assertFalse(list(dest.glob(".portclaim-*")))
        for path in self.root.rglob("*"):
            if path.is_file() and path.relative_to(self.root) not in before:
                self.assertTrue(path.is_relative_to(dest))

    def test_export_symlink_and_cross_account_refused(self):
        self.put("A")
        self.put("B")
        catalog = wow.scan_macros(self.root)
        records = catalog["macros"] + [None] * 4
        with self.assertRaises(wow.WowError):
            wow.export_addon(self.root, records)
        parent = self.root / "_forever_" / "Interface" / "AddOns"
        parent.mkdir(parents=True)
        elsewhere = Path(self.temp.name) / "elsewhere"
        elsewhere.mkdir()
        (parent / "PortClaimDeck").symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(wow.WowError):
            wow.export_addon(self.root, [None] * 6)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_export_failure_leaves_inert_data_and_backup(self):
        self.put("A")
        receipt = wow.export_addon(self.root, self.slots())
        dest = Path(receipt["directory"])
        original = wow._atomic

        def fail(path, raw):
            if path == dest / "PortClaimDeck.lua":
                raise OSError("synthetic failure")
            original(path, raw)

        with patch.object(wow, "_atomic", fail), self.assertRaises(wow.WowError):
            wow.export_addon(self.root, self.slots())
        self.assertEqual((dest / "Data.lua").read_bytes(), b"PortClaimDeckData=nil\n")
        self.assertEqual(len(list(dest.glob("backup-*/Data.lua"))), 1)

    def test_verify_receipt_current_selection_and_settings(self):
        path = self.put("A")
        slots = self.slots()
        with self.assertRaises(wow.WowError):
            wow.verify_addon(self.root, slots)
        receipt = wow.export_addon(self.root, slots)
        self.assertTrue(wow.verify_addon(self.root, slots))
        self.assertTrue(receipt["reload_required"])
        self.assertEqual(receipt["selections"][0],
                         {"key": slots[0]["key"], "fingerprint": slots[0]["fingerprint"]})
        for records, general in (([None] * 6, "general"), (slots, "say")):
            with self.assertRaises(wow.WowError):
                wow.verify_addon(self.root, records, general=general)
        path.write_bytes(cache(body="/wave"))
        with self.assertRaises(wow.WowError):
            wow.verify_addon(self.root, slots)
        with self.assertRaises(wow.WowError):
            wow.verify_addon(self.root, self.slots())

    def test_unknown_folder_and_modified_owned_files_never_overwritten(self):
        self.put("A")
        dest = self.root / "_forever_" / "Interface" / "AddOns" / "PortClaimDeck"
        dest.mkdir(parents=True)
        unknown = dest / "Data.lua"
        unknown.write_bytes(b"not owned")
        with self.assertRaises(wow.WowError):
            wow.export_addon(self.root, self.slots())
        self.assertEqual(unknown.read_bytes(), b"not owned")
        unknown.unlink()
        dest.rmdir()
        wow.export_addon(self.root, self.slots())
        for name in ("Data.lua", "PortClaimDeck.lua", "PortClaimDeck.toc"):
            path = dest / name
            original = path.read_bytes()
            path.write_bytes(original + b"\n-- externally changed\n")
            with self.assertRaises(wow.WowError):
                wow.verify_addon(self.root, self.slots())
            with self.assertRaises(wow.WowError):
                wow.export_addon(self.root, self.slots())
            self.assertEqual(path.read_bytes(), original + b"\n-- externally changed\n")
            path.write_bytes(original)
        self.assertTrue(wow.verify_addon(self.root, self.slots()))

    def test_verify_rejects_receipt_tampering(self):
        self.put("A")
        receipt = wow.export_addon(self.root, self.slots())
        path = Path(receipt["directory"]) / "receipt.json"
        changed = copy.deepcopy(receipt)
        changed["selections"][0]["fingerprint"] = "0" * 64
        path.write_text(json.dumps(changed))
        with self.assertRaises(wow.WowError):
            wow.verify_addon(self.root, self.slots())
        path.write_text('{"owner":"a","owner":"b"}')
        with self.assertRaises(wow.WowError):
            wow.export_addon(self.root, self.slots())

    def test_export_selected_character_and_input_validation(self):
        self.put("A/Realm/Hero")
        character = "A/Realm/Hero"
        receipt = wow.export_addon(self.root, self.slots(character), character=character)
        self.assertEqual(receipt["character"], character)
        for general in ("party", None, 1):
            with self.assertRaises(wow.WowError):
                wow.export_addon(self.root, [None] * 6, general=general)
        for records in ([None] * 5, [{"body": "forged"}] + [None] * 5):
            with self.assertRaises(wow.WowError):
                wow.export_addon(self.root, records)

    @unittest.skipUnless(shutil.which("lua"), "optional installed Lua interpreter")
    def test_lua_escaping_and_generated_data_roundtrip(self):
        text = '"\\\n\r\t\x00 café 123 ]] ; error("injection") --'
        code = "local s=" + wow.lua_string(text) + "; io.write(s)"
        result = subprocess.run(["lua", "-"], input=code.encode(), capture_output=True, check=True)
        self.assertEqual(result.stdout, text.encode())
        self.put("A", cache(body='/run print("only matching data")\n/say café'))
        receipt = wow.export_addon(self.root, self.slots())
        data = Path(receipt["directory"]) / "Data.lua"
        code = "dofile(arg[1]); io.write(PortClaimDeckData.slots[1].body)"
        result = subprocess.run(["lua", "-", str(data)], input=code.encode(), capture_output=True, check=True)
        self.assertEqual(result.stdout.decode(), self.slots()[0]["body"])


if __name__ == "__main__":
    unittest.main()
