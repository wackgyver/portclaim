"""Exact-target MINI USB/evdev backend. Nothing opens on import or construction.

No resets, kernel-driver detach, variant probing, arbitrary reports or retries.
Source and flattened hub installations share the same independently written codec.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as C
import ctypes.util
import hashlib
import json
import os
from pathlib import Path
import re
import select
import stat
import struct
import sys
import time

_ROOT = Path(__file__).resolve().parent.parent
if Path(__file__).with_name('minikey_protocol.py').is_file():
    import minikey_protocol as model
    import minikey_media as wire
    import minikey as inventory
else:
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from proto import minikey as model, minikey_media as wire
    from hub import minikey as inventory


class Backend:
    def __init__(self, root=Path('/sys/bus/usb/devices')):
        self.root = Path(root)

    def identity(self, connection_id):
        if (not isinstance(connection_id, str) or len(connection_id)>128
                or re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', connection_id) is None):
            raise ValueError('Invalid USB connection')
        path = self.root/connection_id
        before = path.stat()
        with (path/'descriptors').open('rb') as f:
            raw = f.read(16385)
        if (len(raw) != 127 or hashlib.sha256(raw).hexdigest() != model.USB_DESCRIPTOR_SHA256
                or (path/'bConfigurationValue').read_text().strip() != '1'):
            raise ValueError('Unsupported MINI descriptors/configuration')
        bus, address = int((path/'busnum').read_text()), int((path/'devnum').read_text())
        after = path.stat()
        if not (1 <= bus <= 255 and 1 <= address <= 127) or (before.st_ino,before.st_ctime_ns)!=(after.st_ino,after.st_ctime_ns):
            raise ValueError('USB connection changed')
        generation = hashlib.sha256(json.dumps([bus,address,before.st_ino,before.st_ctime_ns,
                                                model.USB_DESCRIPTOR_SHA256]).encode()).hexdigest()
        return {'connection_id':connection_id,'generation':generation,'bus':bus,'address':address,
                'path':path,'descriptors':raw}

    def verify(self, target):
        target = wire.target(target)
        current = self.identity(target['connection_id'])
        if current['generation'] != target['generation']:
            raise ValueError('USB device reconnected; inspect and select again')
        return current

    def snapshot(self):
        rows = inventory.snapshot(self.root)['devices']
        for row in rows:
            try:
                row['generation'] = self.identity(row['connection_id'])['generation']
            except (OSError,ValueError):
                row['generation'] = None  # Unsupported rows cannot be targeted.
        return rows

    def probe(self, target):
        with USB(self, target) as usb:
            return usb.descriptor

    @contextmanager
    def capture(self, target):
        with Inputs(self, target) as source:
            yield source

    def program(self, target, profile, before_write, progress):
        # Exclusive evdev grabs also exclude another process's media stream.
        with Inputs(self, target) as source, USB(self, target) as usb:
            if source.held:
                raise ValueError('Release all MINI controls before programming')
            reports = model.report3_buffers(profile, usb.identity['descriptors'], usb.descriptor)
            usb.claim()
            before_write()  # Durable uncertainty marker MUST precede first output.
            for index, report in enumerate(reports,1):
                self.verify(target)
                usb.send(report)  # Raises on any short/failed transfer. Never retry.
                progress(index)
                time.sleep(.05)


class Descriptor(C.Structure):
    _fields_ = [('length',C.c_uint8),('kind',C.c_uint8),('usb',C.c_uint16),
                ('cls',C.c_uint8),('sub',C.c_uint8),('proto',C.c_uint8),('max0',C.c_uint8),
                ('vid',C.c_uint16),('pid',C.c_uint16),('release',C.c_uint16),
                ('manufacturer',C.c_uint8),('product',C.c_uint8),('serial',C.c_uint8),('configs',C.c_uint8)]


class USB:
    def __init__(self, backend, target):
        self.backend, self.target = backend, dict(target)
        self.context, self.handle = C.c_void_p(), C.c_void_p()
        self.devices = C.POINTER(C.c_void_p)()
        self.initialized = self.claimed = False

    def __enter__(self):
        try:
            self.identity = self.backend.verify(self.target)
            library = ctypes.util.find_library('usb-1.0')
            if not library:
                raise OSError('libusb-1.0 is required on the hub')
            self.lib = C.CDLL(library)
            v=C.c_void_p
            specs = {
                'init':([C.POINTER(v)],C.c_int), 'exit':([v],None),
                'get_device_list':([v,C.POINTER(C.POINTER(v))],C.c_ssize_t),
                'free_device_list':([C.POINTER(v),C.c_int],None),
                'get_device_descriptor':([v,C.POINTER(Descriptor)],C.c_int),
                'get_bus_number':([v],C.c_uint8),'get_device_address':([v],C.c_uint8),
                'open':([v,C.POINTER(v)],C.c_int),'close':([v],None),
                'kernel_driver_active':([v,C.c_int],C.c_int),
                'claim_interface':([v,C.c_int],C.c_int),'release_interface':([v,C.c_int],C.c_int),
                'control_transfer':([v,C.c_uint8,C.c_uint8,C.c_uint16,C.c_uint16,
                                     C.POINTER(C.c_ubyte),C.c_uint16,C.c_uint],C.c_int),
                'interrupt_transfer':([v,C.c_ubyte,C.POINTER(C.c_ubyte),C.c_int,
                                       C.POINTER(C.c_int),C.c_uint],C.c_int),
            }
            for name,(args,result) in specs.items():
                fn=getattr(self.lib,'libusb_'+name);fn.argtypes=args;fn.restype=result
            if self.lib.libusb_init(C.byref(self.context)):
                raise OSError('USB context unavailable')
            self.initialized=True
            count=self.lib.libusb_get_device_list(self.context,C.byref(self.devices))
            if not 0 <= count <= 1024:
                raise OSError('USB enumeration unavailable')
            matches=[]
            for i in range(count):
                dev=self.devices[i]
                if (self.lib.libusb_get_bus_number(dev),self.lib.libusb_get_device_address(dev)) == (self.identity['bus'],self.identity['address']):
                    desc=Descriptor()
                    if self.lib.libusb_get_device_descriptor(dev,C.byref(desc)) or (desc.vid,desc.pid)!=(0x1189,0x8890):
                        raise OSError('USB identity mismatch')
                    matches.append(dev)
            if len(matches)!=1 or self.lib.libusb_open(matches[0],C.byref(self.handle)):
                raise OSError('Selected USB connection unavailable')
            self.backend.verify(self.target)
            data=(C.c_ubyte*36)()
            n=self.lib.libusb_control_transfer(self.handle,0x81,6,0x2200,1,data,36,1500)
            if n != 36:
                raise OSError('Configuration descriptor read failed')
            self.descriptor=bytes(data)
            model.configuration_contract(self.identity['descriptors'],self.descriptor)
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def claim(self):
        if self.lib.libusb_kernel_driver_active(self.handle,1)!=0:
            raise OSError('Configuration interface has a driver; refusing detach')
        if self.lib.libusb_claim_interface(self.handle,1):
            raise OSError('Configuration interface busy')
        self.claimed=True
        self.backend.verify(self.target)

    def send(self, report):
        if not self.claimed or type(report) is not bytes or len(report)!=65 or report[0]!=3:
            raise ValueError('Invalid internal report envelope')
        transferred=C.c_int()
        data=(C.c_ubyte*65).from_buffer_copy(report)
        rc=self.lib.libusb_interrupt_transfer(self.handle,2,data,65,C.byref(transferred),500)
        if rc or transferred.value!=65:
            raise OSError('USB output uncertain; stopped without retry')

    def __exit__(self, kind, value, tb):
        release_error=False
        if self.claimed:
            release_error=bool(self.lib.libusb_release_interface(self.handle,1));self.claimed=False
        if self.handle:
            self.lib.libusb_close(self.handle);self.handle=C.c_void_p()
        if self.devices:
            self.lib.libusb_free_device_list(self.devices,1);self.devices=C.POINTER(C.c_void_p)()
        if self.initialized:
            self.lib.libusb_exit(self.context);self.initialized=False
        if release_error and kind is None:
            raise OSError('USB interface release failed; outcome requires inspection')


class Inputs:
    """Only nodes beneath the pinned composite USB device, never a typing keyboard."""
    EVENT=struct.Struct('@llHHi')

    def __init__(self, backend, target):
        self.backend,self.target=backend,dict(target)
        self.fds={};self.grabbed=[];self.held=set()

    def __enter__(self):
        import fcntl
        self.fcntl=fcntl
        try:
            identity=self.backend.verify(self.target)
            for interface in (0,2,3):
                parent=identity['path']/f"{identity['connection_id']}:1.{interface}"
                nodes=list(parent.glob('**/input*/event*'))
                if len(nodes)!=1:
                    raise OSError('Missing/ambiguous MINI input interface')
                node=nodes[0]
                if re.fullmatch(r'event[0-9]+',node.name) is None or not node.resolve().is_relative_to(parent.resolve()):
                    raise OSError('Input node parent mismatch')
                fd=os.open('/dev/input/'+node.name,os.O_RDONLY|os.O_NONBLOCK|os.O_CLOEXEC|os.O_NOFOLLOW)
                self.fds[fd]=interface
                st=os.fstat(fd)
                major,minor=map(int,(node/'dev').read_text().strip().split(':'))
                if not stat.S_ISCHR(st.st_mode) or (os.major(st.st_rdev),os.minor(st.st_rdev))!=(major,minor):
                    raise OSError('Input node changed')
                ident=bytearray(8);fcntl.ioctl(fd,0x80084502,ident,True)
                if struct.unpack('HHHH',ident)[:3]!=(3,0x1189,0x8890):
                    raise OSError('Input device identity mismatch')
                fcntl.ioctl(fd,0x40044590,1);self.grabbed.append(fd)
                fcntl.ioctl(fd,0x400445A0,struct.pack('i',time.CLOCK_MONOTONIC))
            for fd in self.fds:
                # Discard bounded pre-stream queues, including clock-change markers.
                # Never replay events buffered before this explicit capture.
                for _ in range(16):
                    try:raw=os.read(fd,self.EVENT.size*64)
                    except BlockingIOError:break
                    if not raw or len(raw)%self.EVENT.size:
                        raise OSError('MINI input disconnected during initialization')
                else:raise OSError('MINI input is busy; restart explicitly when idle')
                held=bytearray(96);fcntl.ioctl(fd,0x80604518,held,True)
                self.held.update((fd,code) for code in range(768) if held[code//8] & (1<<(code%8)))
            self.backend.verify(self.target)
            self.filter=wire.TapFilter(self.held)
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def read(self, timeout=.25):
        self.backend.verify(self.target)
        ready,_,_=select.select(list(self.fds),[],[],timeout)
        actions=[]
        for fd in ready:
            raw=os.read(fd,self.EVENT.size*64)
            if not raw or len(raw)%self.EVENT.size:
                raise OSError('MINI input disconnected')
            for seconds,microseconds,kind,code,value in self.EVENT.iter_unpack(raw):
                if kind==0 and code==3:
                    raise OSError('Input overflow; reconnect explicitly')
                if kind==1:
                    age=time.monotonic()-(seconds+microseconds/1e6)
                    if not -.1 <= age <= .5:
                        raise OSError('Stale input; reconnect explicitly')
                    action=self.filter.event(fd,code,value)
                    if action is not None:
                        actions.append((action, seconds+microseconds/1e6))
        return actions

    def __exit__(self,*args):
        for fd in reversed(self.grabbed):
            try:self.fcntl.ioctl(fd,0x40044590,0)
            except OSError:pass  # Closing the owned FD also releases the grab.
        failed=False
        for fd in self.fds:
            try:os.close(fd)
            except OSError:failed=True  # Do not retry close: the FD may already be released.
        self.grabbed.clear();self.fds.clear()
        if failed and (not args or args[0] is None):
            raise OSError('Input cleanup failed; outcome requires inspection')
