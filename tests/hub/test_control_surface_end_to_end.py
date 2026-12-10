"""Owned fake SDK process -> loopback hub -> receiver -> fake sink. No hardware."""
from contextlib import contextmanager
from functools import partial
import sys
from pathlib import Path
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from client.common.control_surface import SurfaceClient
from client.common.control_surface_receiver import Receiver
from hub.control_surface_worker import WorkerCapture
from proto import control_surface as wire

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hub'))
import server

TARGET = {'connection_id': '1-2', 'generation': 'a' * 64}


class SDKFixture:
    def set_key_callback(self, callback):
        self.callback = callback

    def open(self):
        self.callback(self, NS(event_type=NS(value='button'), key=NS(value=1), state=1))
        self.callback(self, NS(event_type=NS(value='button'), key=NS(value=1), state=0))
        self.callback(self, NS(event_type=NS(value='knob_rotate'), knob_id=NS(value='knob_1'),
                               direction=NS(value='right'), state=0))
        return True

    def close(self, notify=True):
        assert notify is False


def sdk_fixture_factory(model):
    assert model == 'n3'
    return SDKFixture()


def akp03e_fixture_factory(model, *, invalid=False):
    # Only this trusted test factory joins the pure adapter to an injected fake.
    from hub.control_surface_akp03e import Adapter
    from tests.hub.test_control_surface_akp03e import FakeTransport, binding, report
    assert model == 'akp03e_v2'
    selected = {**binding(), **TARGET}
    fake = FakeTransport()
    fake.identity = dict(selected)
    fake.reports = ([report(0xff)] if invalid else
                    [report(1, 1), report(1, 0), report(0x91)])
    return Adapter(selected, fake_transport=fake)


class FixtureBackend:
    available = True
    reason = 'Qualified fake fixture only'

    def __init__(self, model='n3'):
        self.model = model
        self.captures = []
        self.invalid = False

    def snapshot(self):
        vid, pid = wire.model_spec(self.model)['usb_ids'][0]
        return [{**TARGET, 'model': self.model, 'qualified': True, 'vid': f'{vid:04x}', 'pid': f'{pid:04x}',
                 'usb_revision': '0002', 'product': 'Owned fake SDK fixture'}]

    def verify(self, target, model):
        if target != TARGET or model != self.model:
            raise ValueError('Wrong fixture identity')
        return self.snapshot()[0]

    @contextmanager
    def capture(self, target, model):
        self.verify(target, model)  # Provider also checks before acquisition.
        factory = (partial(akp03e_fixture_factory, invalid=self.invalid)
                   if model == 'akp03e_v2' else sdk_fixture_factory)
        with WorkerCapture(model, factory=factory) as capture:
            self.captures.append(capture)
            yield capture


class EndToEndTests(unittest.TestCase):
    model = 'n3'

    def setUp(self):
        self.backend = FixtureBackend(self.model)
        self.service = server.surface_control.Service(self.backend)
        self.enterContext(patch.object(server, 'SURFACES', self.service))
        self.enterContext(patch.object(server, 'DEFAULT_TOKEN', 'owned-cs-test-token'))
        self.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.client = SurfaceClient(f'http://127.0.0.1:{self.http.server_port}', 'owned-cs-test-token')
        self.receiver = None

    def tearDown(self):
        if self.receiver is not None:
            self.receiver.stop()
            if self.receiver.thread:
                self.receiver.thread.join(4)
                self.assertFalse(self.receiver.thread.is_alive(), 'Receiver did not drain')
        deadline = time.monotonic() + 3
        while self.service.snapshot()['busy'] and time.monotonic() < deadline:
            time.sleep(.01)
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(2)
        for capture in self.backend.captures:
            self.assertFalse(capture._process.is_alive(), 'Owned fake worker survived teardown')
        self.assertFalse(self.service.snapshot()['busy'])

    def exercise(self, observe):
        snapshot = self.client.snapshot()
        self.assertEqual(snapshot['devices'][0]['generation'], TARGET['generation'])
        self.assertEqual(self.backend.captures, [])  # Inspection did not spawn/capture.
        self.assertEqual(snapshot['sdk_revisions'], wire.SDK_REVISIONS)
        profile = wire.default_profile(self.model)
        profile['bindings'].update({'button_1': 'mute', 'knob_1.right': 'volume_up'})
        sink, factory = Mock(), Mock()
        factory.return_value = sink
        self.receiver = Receiver(self.client, TARGET, profile, observe_only=observe, sink_factory=factory)
        self.receiver.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.receiver.status()[1] == 3 and (observe or sink.tap.call_count == 2):
                break
            if not self.receiver.thread.is_alive():
                break
            time.sleep(.01)
        self.assertEqual(self.receiver.status()[1], 3, self.receiver.status())
        events = self.receiver.drain()
        self.assertEqual([event['kind'] for event in events], ['button', 'button', 'rotate'])
        if observe:
            factory.assert_not_called()
        else:
            factory.assert_called_once()
            self.assertEqual([call.args[0] for call in sink.tap.call_args_list], ['mute', 'volume_up'])
        self.receiver.stop()
        self.receiver.thread.join(4)
        self.assertFalse(self.receiver.thread.is_alive())
        if not observe:
            sink.close.assert_called_once()
        self.assertFalse(self.receiver.cleanup_failed)
        self.assertFalse(any(name.startswith(('StreamDock', 'ajazz_akp03e')) for name in sys.modules))

    def test_observer_receives_normalized_events_without_creating_sink(self):
        self.exercise(True)

    def test_explicit_profile_routes_media_taps_and_stop_drains_fake_process(self):
        self.exercise(False)


class AKP03EEndToEndTests(EndToEndTests):
    model = 'akp03e_v2'

    def test_unknown_report_ends_observation_without_reconnect_or_sink(self):
        self.backend.invalid = True
        sink = Mock()
        self.receiver = Receiver(self.client, TARGET, wire.default_profile(self.model),
                                 observe_only=True, sink_factory=sink)
        self.receiver.start()
        self.receiver.thread.join(5)
        self.assertFalse(self.receiver.thread.is_alive(), self.receiver.status())
        self.assertEqual(self.receiver.status()[1], 0)
        self.assertEqual(self.receiver.drain(), [])
        sink.assert_not_called()
        self.assertEqual(len(self.backend.captures), 1)  # No automatic replacement.


if __name__ == '__main__':
    unittest.main()
