"""Run only the installed Lua interpreter against a synthetic WoW API."""
from pathlib import Path
import shutil
import subprocess
import unittest


class CompanionMockTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("lua"), "optional installed Lua interpreter")
    def test_offline_companion_harness(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["lua", str(root / "tests/wow/companion_mock.lua"),
             str(root / "integrations/wow/PortClaimDeck/PortClaimDeck.lua")],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS companion fake API checks:", result.stdout)


if __name__ == "__main__":
    unittest.main()
