"""Receiver window wiring with fake Tk windows; no network or local devices."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from client.ui import ReceiverApp


class BluetoothIntegrationTests(unittest.TestCase):
    def app(self):
        return SimpleNamespace(hub_var=Mock(get=Mock(return_value="http://hub.invalid:27180")),
                               root=Mock(), bluetooth_window=None)

    def test_explicit_open_freezes_target_and_reuses_window(self):
        app = self.app()
        with patch("client.bluetooth_ui.BluetoothWindow") as factory:
            ReceiverApp._open_bluetooth(app)
            factory.assert_called_once_with(app.root, "http://hub.invalid:27180")
            self.assertEqual(app._bluetooth_hub, "http://hub.invalid:27180")
            ReceiverApp._open_bluetooth(app)
            factory.assert_called_once()
            app.bluetooth_window.window.deiconify.assert_called_once()
            app.bluetooth_window.window.lift.assert_called_once()

    def test_changed_hub_never_retargets_or_cancels_existing_window(self):
        app = self.app()
        with patch("client.bluetooth_ui.BluetoothWindow") as factory, patch("client.ui.messagebox.showwarning") as warning:
            ReceiverApp._open_bluetooth(app)
            current = app.bluetooth_window
            app.hub_var.get.return_value = "http://different.invalid:27180"
            ReceiverApp._open_bluetooth(app)
            warning.assert_called_once()
            factory.assert_called_once()
            current.close.assert_not_called()
            self.assertEqual(app._bluetooth_hub, "http://hub.invalid:27180")

    def test_closed_window_can_be_reopened_for_new_hub(self):
        app = self.app()
        app.bluetooth_window = SimpleNamespace(window=Mock(winfo_exists=Mock(return_value=False)))
        with patch("client.bluetooth_ui.BluetoothWindow") as factory:
            ReceiverApp._open_bluetooth(app)
            factory.assert_called_once_with(app.root, "http://hub.invalid:27180")


if __name__ == "__main__":
    unittest.main()
