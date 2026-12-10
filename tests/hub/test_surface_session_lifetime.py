"""Simulated elapsed time, no network/hardware: healthy CS/1 is owner-lifetime, not one hour."""
from contextlib import contextmanager
import io
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from proto import control_surface as wire


class SessionLifetimeTests(unittest.TestCase):
    def test_healthy_stream_has_no_one_hour_wall_clock_cutoff(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'hub'))
        import server
        now = [0.0]
        source, service = Mock(), Mock()
        def read(_timeout):
            now[0] += 1000  # Compress healthy intervals; service.alive represents the renewed lease.
            return []
        source.read.side_effect = read
        @contextmanager
        def stream(*_):
            yield 'akp03e_v2', source
        service.stream.side_effect = stream
        service.alive.side_effect = lambda *_: source.read.call_count < 5
        handler = Mock(headers={wire.SESSION_HEADER: 'a' * 64, wire.LEASE_HEADER: 'b' * 64},
                       client_address=('127.0.0.1', 1234), wfile=io.BytesIO())
        with patch.object(server, 'SURFACES', service), \
                patch.object(server, 'time', SimpleNamespace(monotonic=lambda: now[0])):
            server.Handler._surface_stream(handler)
        self.assertEqual(source.read.call_count, 5)
        self.assertGreater(now[0], 3600)
        handler._json.assert_not_called()
        self.assertEqual(service.touch.call_count, 5)


if __name__ == '__main__':
    unittest.main()
