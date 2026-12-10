"""Fake compositor/proc/command tests: no Hyprland, input, or network execution."""
import copy
import hashlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from client.linux import wow_keyboard as keyboard

SIG = 'a' * 40 + '_123_456'
OTHER_SIG = 'b' * 40 + '_123_456'
IDENTITY = (123, 9876, '/usr/bin/Hyprland', 1, 2)
OWNED = {'name': keyboard.KEYBOARD_NAME, 'address': '0xabc123',
         'active_keymap': keyboard.KEYMAP_NAME, 'active_layout_index': 0}


class FileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.path = self.home / '.config/hypr/portclaim-wow.xkb'
        self.path.parent.mkdir(parents=True)
        self.data = (Path(__file__).resolve().parents[2] /
                     'integrations/omarchy/portclaim-wow.xkb').read_bytes()
        self.path.write_bytes(self.data)
        self.rule = self.path.parent / 'input.lua'
        self.rule.write_text(keyboard.MANAGED_RULE + '\n')
        for patcher in (patch.object(keyboard.Path, 'home', return_value=self.home),
                        patch.object(keyboard.subprocess, 'Popen',
                                     side_effect=AssertionError('native execution forbidden'))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_approved_asset_matches_exact_hash_and_hotpath(self):
        self.assertEqual(hashlib.sha256(self.data).hexdigest(), keyboard.KEYMAP_SHA256)
        self.assertEqual(keyboard.mapping_block_reason(), '')
        keyboard.require_function_keys()
        self.assertEqual(keyboard._file_pin(), keyboard._file_pin())

    def test_missing_wrong_and_oversized(self):
        for data in (None, b'incorrect', b'x' * 8193):
            with self.subTest(data_length=None if data is None else len(data)):
                if data is None:
                    self.path.unlink()
                else:
                    self.path.write_bytes(data)
                self.assertTrue(keyboard.mapping_block_reason())
                with self.assertRaises(ValueError):
                    keyboard.require_function_keys()

    def test_required_device_only_bind_options_cannot_be_removed(self):
        for old in ('keybinds = false,', 'resolve_binds_by_sym = true,'):
            self.rule.write_text(keyboard.MANAGED_RULE.replace(old, ''))
            self.assertTrue(keyboard.mapping_block_reason())
        self.rule.write_text(keyboard.MANAGED_RULE + '\nhl.device({name="portclaim-wow-deck"})')
        self.assertTrue(keyboard.mapping_block_reason())

    def test_same_keymap_but_changed_input_rule_changes_pin(self):
        first = keyboard._file_pin()
        self.rule.write_text('-- unrelated settings change\n' + keyboard.MANAGED_RULE)
        self.assertNotEqual(first, keyboard._file_pin())

    def test_wrong_owner(self):
        with patch.object(keyboard.os, 'getuid', return_value=os.getuid() + 1):
            self.assertTrue(keyboard.mapping_block_reason())

    def test_symlink_leaf_and_ancestor(self):
        real = self.home / 'real.xkb'
        self.path.rename(real)
        self.path.symlink_to(real)
        self.assertTrue(keyboard.mapping_block_reason())
        self.path.unlink()
        real.rename(self.path)
        original = self.home / 'original-hypr'
        self.path.parent.rename(original)
        self.path.parent.symlink_to(original, target_is_directory=True)
        self.assertTrue(keyboard.mapping_block_reason())

    def test_nonregular_and_fifo_do_not_block(self):
        self.path.unlink()
        self.path.mkdir()
        self.assertTrue(keyboard.mapping_block_reason())
        self.path.rmdir()
        os.mkfifo(self.path)
        self.assertTrue(keyboard.mapping_block_reason())

    def test_same_bytes_replacement_changes_pin(self):
        first = keyboard._file_pin()
        replacement = self.home / 'replacement'
        replacement.write_bytes(self.data)
        replacement.replace(self.path)
        self.assertNotEqual(first, keyboard._file_pin())

    def test_read_is_bounded_and_racing_file_is_rejected(self):
        original = os.fstat
        count = 0

        def fstat(fd):
            nonlocal count
            value = original(fd)
            count += 1
            if count == 2:
                fields = {field: getattr(value, field) for field in
                          ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
                fields['st_mtime_ns'] += 1
                return SimpleNamespace(**fields)
            return value

        with patch.object(keyboard.os, 'fstat', side_effect=fstat):
            self.assertTrue(keyboard.mapping_block_reason())


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.responses = {'instances': [{'instance': SIG, 'pid': 123}],
                          'configerrors': [''], 'binds': [], 'devices': {'keyboards': []},
                          'activewindow': {'address': '0x99', 'pid': 456, 'class': 'wow.exe',
                                           'xwayland': True, 'title': 'PRIVATE WINDOW TITLE'}}
        self.calls = []
        self.identities = {123: IDENTITY}
        self.file = ('file', 1, 2, 3, 4)
        for patcher in (patch.dict(os.environ, {}, clear=True),
                        patch.object(keyboard, '_file_pin', side_effect=lambda: self.file),
                        patch.object(keyboard, '_process_identity', side_effect=self.identity),
                        patch.object(keyboard, '_command', side_effect=self.command),
                        patch.object(keyboard.subprocess, 'Popen',
                                     side_effect=AssertionError('native execution forbidden'))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.guard = keyboard.Guard()

    def identity(self, pid):
        if pid not in self.identities:
            raise ValueError('fake unavailable public process')
        return self.identities[pid]

    def command(self, args):
        self.calls.append(args)
        if args == ['/usr/bin/hyprctl', 'instances', '-j']:
            return copy.deepcopy(self.responses['instances'])
        self.assertEqual(args[:4], ['/usr/bin/hyprctl', '-i', SIG, '-j'])
        self.assertIn(args[4], ('configerrors', 'binds', 'devices', 'activewindow'))
        return copy.deepcopy(self.responses[args[4]])

    def register(self):
        self.guard.preflight()
        self.responses['devices']['keyboards'] = [copy.deepcopy(OWNED)]
        self.assertTrue(self.guard.registered())

    def test_constructor_inert(self):
        with patch.object(keyboard, '_file_pin') as file, \
                patch.object(keyboard, '_process_identity') as identity:
            keyboard.Guard()
            file.assert_not_called()
            identity.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_pending_then_registered_then_verified(self):
        self.guard.preflight()
        self.assertFalse(self.guard.registered())
        self.assertFalse(self.guard.registered())
        self.responses['devices']['keyboards'] = [copy.deepcopy(OWNED)]
        self.assertTrue(self.guard.registered())
        self.guard.verify()
        self.assertTrue(self.guard.registered())
        self.assertEqual(sum('instances' in call for call in self.calls), 1)

    def test_methods_before_preflight_fail_without_queries(self):
        for method in ('registered', 'verify', 'active_window'):
            with self.subTest(method=method), self.assertRaises(ValueError):
                getattr(keyboard.Guard(), method)()
        self.assertEqual(self.calls, [])

    def test_environment_signature_never_falls_back(self):
        for signature in ('', 'bad', '../bad', OTHER_SIG):
            with self.subTest(signature=signature), \
                    patch.dict(os.environ, {'HYPRLAND_INSTANCE_SIGNATURE': signature}):
                with self.assertRaises(ValueError):
                    keyboard.Guard().preflight()
        self.assertFalse(any('devices' in call for call in self.calls))

    def test_explicit_selection_among_multiple_instances(self):
        self.responses['instances'].append({'instance': OTHER_SIG, 'pid': 124})
        self.identities[124] = (124, 222, '/usr/bin/Hyprland', 1, 3)
        with patch.dict(os.environ, {'HYPRLAND_INSTANCE_SIGNATURE': SIG}):
            self.guard.preflight()
        self.assertEqual(self.guard._signature, SIG)

    def test_ambiguous_missing_and_stale_instance(self):
        for instances in ([], [{'instance': SIG, 'pid': 999}],
                          [{'instance': SIG, 'pid': 123}, {'instance': OTHER_SIG, 'pid': 124}],
                          [{'instance': SIG, 'pid': 123}] * 2,
                          [{'instance': SIG, 'pid': True}], [{'instance': 'bad', 'pid': 123}]):
            with self.subTest(instances=instances):
                self.responses['instances'] = instances
                self.identities[124] = (124, 2, '/usr/bin/Hyprland', 1, 3)
                with self.assertRaises(ValueError):
                    keyboard.Guard().preflight()

    def test_stale_nonselected_instance_does_not_hide_live_own_instance(self):
        self.responses['instances'].append({'instance': OTHER_SIG, 'pid': 999})
        self.guard.preflight()

    def test_configerrors_empty_whitespace_only_or_fail_closed(self):
        for errors in ([], [''], [' ', '\n\t']):
            self.responses['configerrors'] = errors
            keyboard.Guard().preflight()
        for errors in (None, {}, ['PRIVATE CONFIG ERROR'], [' ', 0], [''] * 257):
            self.responses['configerrors'] = errors
            with self.assertRaises(ValueError) as caught:
                keyboard.Guard().preflight()
            self.assertNotIn('PRIVATE', str(caught.exception))

    def test_all_function_key_and_code_conflicts_regardless_modifiers(self):
        for number in range(13, 22):
            for key, code in ((f'F{number}', 0), ('', number + 178),
                              (f'code:{number + 178}', 0)):
                with self.subTest(key=key, code=code):
                    self.responses['binds'] = [{'key': key, 'keycode': code, 'modmask': 127,
                                               'dispatcher': 'exec', 'arg': 'PRIVATE COMMAND'}]
                    with self.assertRaises(ValueError) as caught:
                        keyboard.Guard().preflight()
                    self.assertNotIn('PRIVATE', str(caught.exception))
        self.responses['binds'] = [{'key': 'F12', 'keycode': 190},
                                   {'key': 'F22', 'keycode': 200}]
        self.guard.preflight()

    def test_malformed_bind_and_devices(self):
        for binds in ({}, [None], [{'key': 'A'}], [{'key': 'A', 'keycode': True}]):
            self.responses['binds'] = binds
            with self.assertRaises(ValueError):
                keyboard.Guard().preflight()
        self.responses['binds'] = []
        for devices in ({}, [], {'keyboards': [None]}, {'keyboards': [{'name': 12}]}):
            self.responses['devices'] = devices
            with self.assertRaises(ValueError):
                keyboard.Guard().preflight()

    def test_preexisting_exact_or_suffixed_device_blocks_preflight(self):
        for suffix in ('', '-1', '-2', '-123'):
            self.responses['devices']['keyboards'] = [dict(OWNED, name=keyboard.KEYBOARD_NAME + suffix)]
            with self.assertRaises(ValueError):
                keyboard.Guard().preflight()

    def test_unrelated_keyboards_are_untouched(self):
        main = dict(OWNED, name='main-keyboard', active_keymap='English (US)')
        self.responses['devices']['keyboards'] = [main]
        self.guard.preflight()
        self.responses['devices']['keyboards'].append(copy.deepcopy(OWNED))
        self.assertTrue(self.guard.registered())
        self.guard.verify()
        self.assertEqual(main['active_keymap'], 'English (US)')

    def test_wrong_mapping_address_and_duplicates_are_terminal(self):
        bad_devices = [[dict(OWNED, active_keymap='English (US)')],
                       [dict(OWNED, active_layout_index=1)],
                       [dict(OWNED, active_layout_index=False)],
                       [dict(OWNED, address='')], [dict(OWNED, address='0x0')],
                       [dict(OWNED, address='not hex')], [OWNED, OWNED],
                       [OWNED, dict(OWNED, name=keyboard.KEYBOARD_NAME + '-1')],
                       [dict(OWNED, name=keyboard.KEYBOARD_NAME + '-1')]]
        for devices in bad_devices:
            with self.subTest(devices=devices):
                self.responses['devices']['keyboards'] = []
                guard = keyboard.Guard()
                guard.preflight()
                self.responses['devices']['keyboards'] = devices
                with self.assertRaises(ValueError):
                    guard.registered()
                self.responses['devices']['keyboards'] = [OWNED]
                with self.assertRaises(ValueError):
                    guard.registered()

    def test_verify_rechecks_every_invariant(self):
        changes = (('configerrors', ['NEW ERROR']),
                   ('binds', [{'key': 'F13', 'keycode': 0}]),
                   ('devices', {'keyboards': []}),
                   ('devices', {'keyboards': [dict(OWNED, address='deadbeef')]}),
                   ('devices', {'keyboards': [dict(OWNED, active_keymap='wrong')]}),
                   ('devices', {'keyboards': [OWNED, dict(OWNED, name=keyboard.KEYBOARD_NAME + '-2')]}))
        baseline = copy.deepcopy(self.responses)
        for field, value in changes:
            with self.subTest(field=field, value=value):
                self.responses = copy.deepcopy(baseline)
                self.guard = keyboard.Guard()
                self.register()
                self.responses[field] = value
                with self.assertRaises(ValueError):
                    self.guard.verify()

    def test_disappearance_after_registration_is_not_pending(self):
        self.register()
        self.responses['devices']['keyboards'] = []
        with self.assertRaises(ValueError):
            self.guard.registered()

    def test_process_restart_missing_or_file_replacement_is_terminal(self):
        self.register()
        for identity in (None, (123, 9999, '/usr/bin/Hyprland', 1, 2)):
            self.guard._failed = False  # Isolate each invariant on the same fixture only.
            if identity is None:
                self.identities.clear()
            else:
                self.identities[123] = identity
            with self.assertRaises(ValueError):
                self.guard.verify()
        self.identities[123] = IDENTITY
        self.guard._failed = False
        self.file = ('replaced',)
        with self.assertRaises(ValueError):
            self.guard.verify()
        self.assertEqual(sum('instances' in call for call in self.calls), 1)

    def test_active_window_omits_titles_and_uses_pinned_instance(self):
        self.guard.preflight()
        result = self.guard.active_window()
        self.assertEqual(set(result), {'address', 'pid', 'class', 'xwayland'})
        self.assertNotIn('PRIVATE', repr(result))
        self.responses['activewindow'] = {}
        self.assertEqual(self.guard.active_window(), {})
        self.responses['activewindow'] = {'title': 'PRIVATE'}
        with self.assertRaises(ValueError) as caught:
            self.guard.active_window()
        self.assertNotIn('PRIVATE', str(caught.exception))


class ProcessIdentityTests(unittest.TestCase):
    def test_public_proc_fields_only_and_stale_wrong_owner_exe_rejected(self):
        owner = SimpleNamespace(st_uid=1000, st_dev=1, st_ino=2)
        fields = ['S'] + ['0'] * 18 + ['9876']
        data = ('123 (Hyprland) ' + ' '.join(fields)).encode()
        with patch.object(keyboard.os, 'getuid', return_value=1000), \
                patch.object(keyboard.Path, 'stat', return_value=owner) as procstat, \
                patch.object(keyboard.os, 'readlink', return_value='/usr/bin/Hyprland') as exe, \
                patch.object(keyboard.Path, 'open', side_effect=lambda *a, **kw: io.BytesIO(data)):
            self.assertEqual(keyboard._process_identity(123), IDENTITY)
            for bad_exe in ('/usr/bin/other', '/usr/bin/Hyprland (deleted)'):
                exe.return_value = bad_exe
                with self.assertRaises(ValueError):
                    keyboard._process_identity(123)
            exe.return_value = '/usr/bin/Hyprland'
            owner.st_uid = 1001
            with self.assertRaises(ValueError):
                keyboard._process_identity(123)
            owner.st_uid = 1000
            data = b'123 (Hyprland) Z ' + b'0 ' * 18 + b'9876'
            with self.assertRaises(ValueError):
                keyboard._process_identity(123)
            procstat.side_effect = FileNotFoundError('PRIVATE PATH')
            with self.assertRaises(ValueError) as caught:
                keyboard._process_identity(123)
            self.assertNotIn('PRIVATE', str(caught.exception))


class CommandTests(unittest.TestCase):
    def command(self, payload=b'[]', *, status=0, readable=True, wait_error=None):
        process = Mock()
        process.stdout.fileno.return_value = 77
        process.wait.return_value = status
        process.wait.side_effect = wait_error
        process.poll.return_value = None if wait_error or not readable else status
        selector = Mock()
        selector.__enter__ = Mock(return_value=selector)
        selector.__exit__ = Mock(return_value=False)
        selector.select.return_value = [True] if readable else []
        chunks = [payload[n:n + 8192] for n in range(0, len(payload), 8192)] + [b'']
        for patcher in (patch.object(keyboard.subprocess, 'Popen', return_value=process),
                        patch.object(keyboard.selectors, 'DefaultSelector', return_value=selector),
                        patch.object(keyboard.os, 'read', side_effect=chunks),
                        patch.object(keyboard.time, 'monotonic', return_value=10)):
            patcher.start()
            self.addCleanup(patcher.stop)
        return process

    def test_bounded_readonly_command_and_deadline(self):
        process = self.command(b'{"keyboards": []}')
        args = ['/usr/bin/hyprctl', '-i', SIG, '-j', 'devices']
        self.assertEqual(keyboard._command(args), {'keyboards': []})
        keyboard.subprocess.Popen.assert_called_once_with(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, close_fds=True)
        process.wait.assert_called_once_with(timeout=1.0)
        process.stdout.close.assert_called_once()

    def test_json_size_returncode_timeout_and_errors_are_sanitized(self):
        cases = ((b'PRIVATE INVALID JSON', 0, True, None),
                 (b'x' * (keyboard._MAX_OUTPUT + 1), 0, True, None),
                 (b'[]', 1, True, None), (b'[]', 0, False, None),
                 (b'[]', 0, True, subprocess.TimeoutExpired('PRIVATE COMMAND', 1)),
                 (b'\xff', 0, True, None))
        for payload, status, readable, error in cases:
            with self.subTest(length=len(payload), status=status, readable=readable):
                process = self.command(payload, status=status, readable=readable, wait_error=error)
                with self.assertRaises(ValueError) as caught:
                    keyboard._command(['/usr/bin/hyprctl', 'instances', '-j'])
                self.assertNotIn('PRIVATE', str(caught.exception))
                self.assertLess(len(str(caught.exception)), 160)
                self.assertTrue(caught.exception.__suppress_context__)
                process.stdout.close.assert_called_once()
                if not readable or error:
                    process.kill.assert_called_once()

    def test_launch_error_sanitized(self):
        with patch.object(keyboard.subprocess, 'Popen', side_effect=OSError('PRIVATE PATH')):
            with self.assertRaises(ValueError) as caught:
                keyboard._command(['/usr/bin/hyprctl', 'instances', '-j'])
        self.assertNotIn('PRIVATE', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
