"""Static deployment contract checks; never invoke SSH or an installer."""
from pathlib import Path
import re
import unittest


class HubDeployContractTests(unittest.TestCase):
    def test_powershell_failure_does_not_echo_sensitive_remote_command(self):
        source = (Path(__file__).resolve().parents[2] / 'deploy/Deploy-Hub.ps1').read_text()
        self.assertIn('--token $Token', source)  # Legacy argument transport remains explicit.
        errors = re.findall(r'throw\s+"([^"\n]*)"', source)
        self.assertTrue(any('ssh failed' in message for message in errors))
        self.assertFalse(any('$remote' in message or '$Token' in message for message in errors))


if __name__ == '__main__':
    unittest.main()
