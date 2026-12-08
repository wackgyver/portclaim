"""Low-level ownership/cleanup contracts with synthetic sysfs and mocked syscalls."""
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

from hub import minikey_backend as backend

TARGET={'connection_id':'6-1','generation':'a'*64}


class InputTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'6-1';self.root.mkdir()
        for index,interface in enumerate((0,2,3)):
            node=self.root/f'6-1:1.{interface}'/f'input{index}'/f'event{100+index}'
            node.mkdir(parents=True);(node/'dev').write_text(f'13:{100+index}')
        self.owner=Mock();self.owner.verify.return_value={'path':self.root,'connection_id':'6-1'}
        self.source=backend.Inputs(self.owner,TARGET)
        self.fail_grab=None;self.fail_release=False;self.reads={}
    def ioctl(self,fd,request,value,*args):
        if request==0x80084502:value[:]=backend.struct.pack('HHHH',3,0x1189,0x8890,0)
        if request==0x40044590:
            if value==1 and fd==self.fail_grab:raise OSError('busy')
            if value==0 and self.fail_release:raise OSError('ungrab')
        if request==0x80604518 and fd==20:value[164//8]|=1<<(164%8)
        return 0
    def read(self,fd,length):
        self.reads[fd]=self.reads.get(fd,0)+1
        if self.reads[fd]==1:return self.source.EVENT.pack(0,0,1,164,1)
        raise BlockingIOError()
    def mocks(self):
        stack=ExitStack()
        self.open=stack.enter_context(patch.object(backend.os,'open',side_effect=[20,21,22]))
        stack.enter_context(patch.object(backend.os,'fstat',side_effect=lambda fd:SimpleNamespace(st_mode=backend.stat.S_IFCHR,st_rdev=backend.os.makedev(13,100+fd-20))))
        self.close=stack.enter_context(patch.object(backend.os,'close'))
        self.control=stack.enter_context(patch('fcntl.ioctl',side_effect=self.ioctl))
        stack.enter_context(patch.object(backend.os,'read',side_effect=self.read))
        return stack
    def test_grabs_only_selected_nodes_and_discards_initial_queue(self):
        with self.mocks():
            with self.source:
                self.assertEqual(self.source.held,{(20,164)})
                self.assertEqual(self.reads,{20:2,21:2,22:2})
                self.assertIsNone(self.source.filter.event(20,164,1))
                self.assertEqual([call.args[0] for call in self.open.call_args_list],
                                 ['/dev/input/event100','/dev/input/event101','/dev/input/event102'])
            self.assertEqual({call.args[0] for call in self.close.call_args_list},{20,21,22})
            self.assertEqual(self.source.fds,{})
    def test_second_grab_failure_closes_all_acquired_fds(self):
        self.fail_grab=21
        with self.mocks():
            with self.assertRaises(OSError):self.source.__enter__()
            self.assertEqual([call.args[0] for call in self.close.call_args_list],[20,21])
            self.assertEqual(self.source.fds,{})
            self.assertTrue(any(call.args==(20,0x40044590,0) for call in self.control.call_args_list))
    def test_ungrab_error_still_closes_all_owned_fds(self):
        self.fail_release=True
        with self.mocks():
            with self.source:pass
            self.assertEqual(self.close.call_count,3)
    def test_one_close_failure_does_not_leak_remaining_descriptors(self):
        with self.mocks():
            self.source.__enter__();self.close.side_effect=[OSError('close'),None,None]
            with self.assertRaises(OSError):self.source.__exit__(None,None,None)
            self.assertEqual(self.close.call_count,3);self.assertEqual(self.source.fds,{})
    def test_initial_drain_is_bounded(self):
        with self.mocks(),patch.object(backend.os,'read',return_value=self.source.EVENT.pack(0,0,1,164,1)) as read:
            with self.assertRaises(OSError):self.source.__enter__()
            self.assertEqual(read.call_count,16);self.assertEqual(self.close.call_count,3)
    def test_event_clock_is_carried_to_stream_layer(self):
        with self.mocks():
            with self.source:
                raw=self.source.EVENT.pack(5,125000,1,115,1)
                with patch.object(backend.select,'select',return_value=([21],[],[])),patch.object(backend.os,'read',return_value=raw),patch.object(backend.time,'monotonic',return_value=5.2):
                    self.assertEqual(self.source.read(),[('volume_up',5.125)])
                with patch.object(backend.select,'select',return_value=([21],[],[])),patch.object(backend.os,'read',return_value=raw),patch.object(backend.time,'monotonic',return_value=6):
                    with self.assertRaises(OSError):self.source.read()


class USBTests(unittest.TestCase):
    def test_short_transfer_is_one_attempt_never_a_retry(self):
        usb=backend.USB(Mock(),TARGET);usb.claimed=True;usb.lib=Mock()
        def send(handle,endpoint,data,length,transferred,timeout):
            self.assertEqual((endpoint,length,timeout),(2,65,500))
            backend.C.cast(transferred,backend.C.POINTER(backend.C.c_int))[0]=64
            return 0
        usb.lib.libusb_interrupt_transfer.side_effect=send
        with self.assertRaises(OSError):usb.send(b'\x03'+bytes(64))
        usb.lib.libusb_interrupt_transfer.assert_called_once()
    def test_invalid_envelopes_do_not_call_usb(self):
        usb=backend.USB(Mock(),TARGET);usb.claimed=True;usb.lib=Mock()
        for report in (bytes(65),b'\x03'+bytes(63),bytearray(65)):
            with self.assertRaises(ValueError):usb.send(report)
        usb.lib.libusb_interrupt_transfer.assert_not_called()
    def test_release_failure_still_closes_handle_context_and_list(self):
        usb=backend.USB(Mock(),TARGET);usb.lib=Mock();usb.lib.libusb_release_interface.return_value=1
        usb.claimed=usb.initialized=True;usb.handle=backend.C.c_void_p(123)
        usb.devices=(backend.C.c_void_p*1)(1)
        with self.assertRaises(OSError):usb.__exit__(None,None,None)
        self.assertEqual(usb.lib.libusb_release_interface.call_args.args[0].value,123)
        self.assertEqual(usb.lib.libusb_release_interface.call_args.args[1],1)
        usb.lib.libusb_close.assert_called_once();usb.lib.libusb_free_device_list.assert_called_once()
        usb.lib.libusb_exit.assert_called_once();self.assertFalse(usb.claimed)


if __name__=='__main__':unittest.main()
