"""Fake-device transactions/leases and local HTTP contract tests; no USB I/O."""
from contextlib import contextmanager
import io
import json
import shutil
import subprocess
from types import SimpleNamespace
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'hub'))
import minikey_control as control
import minikey_backend as backend
import server
from client.common.minikey import MiniKeyClient
from tests.common.test_minikey_hardware import USB_DESCRIPTOR, REPORT_DESCRIPTOR
from proto.minikey import default_profile

SESSION='a'*64
PEER='127.0.0.1'
TARGET={'connection_id':'6-1','generation':'b'*64}


def profile():
    p=default_profile();p['variant']='report3'
    return p


class FakeBackend:
    def __init__(self):
        self.generation=TARGET['generation'];self.writes=[];self.probes=0
        self.fail_at=None;self.captures=0;self.closed=0
    def snapshot(self):
        return []
    def verify(self,target):
        control.wire.target(target)
        if target['generation']!=self.generation:raise ValueError('stale')
        return {'descriptors':USB_DESCRIPTOR}
    def probe(self,target):
        self.verify(target);self.probes+=1;return REPORT_DESCRIPTOR
    def program(self,target,p,before,progress):
        self.verify(target);before()
        for i,r in enumerate(control.model.report3_buffers(p,USB_DESCRIPTOR,REPORT_DESCRIPTOR),1):
            self.writes.append(r)
            if i==self.fail_at:raise OSError('synthetic output failure')
            progress(i)
    @contextmanager
    def capture(self,target):
        self.verify(target);self.captures+=1
        try:yield Mock(read=Mock(return_value=[]))
        finally:self.closed+=1


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory())
        self.backend=FakeBackend();self.now=10
        self.svc=control.Service(enabled=True,backend=self.backend,journal=Path(self.tmp)/'journal.json',clock=lambda:self.now)
    def prepare(self):
        return self.svc.prepare(SESSION,PEER,{'target':TARGET,'profile':profile()})
    def apply_body(self,p):
        return {'operation':p['operation'],'profile_sha256':p['profile_sha256'],'accept_no_backup':True}
    def test_constructor_and_snapshot_never_open_or_write_hardware(self):
        self.assertEqual(self.backend.probes,0);self.assertFalse(list(Path(self.tmp).iterdir()))
        s=self.svc.snapshot();self.assertTrue(s['apply_available']);self.assertFalse(s['programming_allowed'])
        self.assertEqual(self.backend.probes,0);self.assertEqual(self.backend.writes,[])
    def test_incomplete_or_false_success_journal_blocks_writes(self):
        for value in ({'state':'reports-sent','completed':0,'total':3},
                      {'operation':'a'*64,'owner':'b'*64,'profile_sha256':'c'*64,
                       'state':'reports-sent','completed':2,'total':3}):
            self.svc.journal.write_text(json.dumps(value))
            with self.assertRaises(control.MiniKeyControlError):self.prepare()
            self.assertEqual(self.backend.writes,[])

    def test_opt_in_precedes_every_hardware_operation(self):
        self.svc.enabled=False
        for method,args in ((self.svc.prepare,{'target':TARGET,'profile':profile()}),
                            (self.svc.apply,{}),(self.svc.claim,{'target':TARGET})):
            with self.assertRaises(control.MiniKeyControlError):method(SESSION,PEER,args)
        self.assertEqual(self.backend.probes,0);self.assertEqual(self.backend.writes,[])
    def test_prepare_is_read_only_bound_to_exact_profile_and_owner(self):
        p=self.prepare()
        self.assertEqual(p['target'],TARGET);self.assertEqual(p['profile'],profile())
        self.assertEqual(p['total'],15);self.assertEqual(self.backend.probes,1)
        self.assertEqual(self.backend.writes,[]);self.assertFalse(self.svc.journal.exists())
        for session,peer in (('c'*64,PEER),(SESSION,'127.0.0.2')):
            with self.assertRaises(control.MiniKeyControlError):self.svc.apply(session,peer,self.apply_body(p))
        self.assertEqual(self.backend.writes,[])
    def test_expiration_changed_profile_and_no_backup_ack_fail_closed(self):
        p=self.prepare();body=self.apply_body(p)
        for field,val in (('profile_sha256','c'*64),('accept_no_backup',False),('accept_no_backup',1)):
            with self.assertRaises(ValueError):self.svc.apply(SESSION,PEER,{**body,field:val})
        self.now+=61
        with self.assertRaises(ValueError):self.svc.apply(SESSION,PEER,body)
        self.assertEqual(self.backend.writes,[])
    def test_reprepare_consumes_old_token_and_cancel_owns_only_own_proposal(self):
        p=self.prepare();q=self.prepare()
        with self.assertRaises(ValueError):self.svc.apply(SESSION,PEER,self.apply_body(p))
        self.svc.cancel('c'*64,PEER);self.assertIsNotNone(self.svc.pending)
        self.svc.cancel(SESSION,PEER);self.assertIsNone(self.svc.pending)
        with self.assertRaises(ValueError):self.svc.apply(SESSION,PEER,self.apply_body(q))
    def test_reconnection_aborts_before_output(self):
        p=self.prepare();self.backend.generation='c'*64
        result=self.svc.apply(SESSION,PEER,self.apply_body(p))
        self.assertEqual(result['state'],'not-sent');self.assertEqual(self.backend.writes,[])
    def test_apply_is_exact_and_duplicate_request_never_retransmits(self):
        p=self.prepare();body=self.apply_body(p)
        result=self.svc.apply(SESSION,PEER,body)
        self.assertEqual((result['state'],result['completed']),('reports-sent',15))
        self.assertEqual(self.svc.apply(SESSION,PEER,body),result)
        self.assertEqual(len(self.backend.writes),15)
        self.assertEqual(self.svc.journal.stat().st_mode&0o777,0o600)
        self.assertNotIn('owner',result)
    def test_partial_write_latches_across_restart_without_retry(self):
        p=self.prepare();self.backend.fail_at=2
        result=self.svc.apply(SESSION,PEER,self.apply_body(p))
        self.assertEqual((result['state'],result['completed']),('uncertain',1))
        self.assertEqual(len(self.backend.writes),2)
        self.svc=control.Service(enabled=True,backend=self.backend,journal=self.svc.journal)
        with self.assertRaises(control.MiniKeyControlError):self.prepare()
        self.assertEqual(self.svc.apply(SESSION,PEER,self.apply_body(p))['state'],'uncertain')
        self.assertEqual(len(self.backend.writes),2)
    def test_journal_failure_prevents_first_usb_output(self):
        p=self.prepare()
        with patch.object(self.svc,'_save',side_effect=OSError('disk')):
            r=self.svc.apply(SESSION,PEER,self.apply_body(p))
        self.assertEqual(r['state'],'uncertain');self.assertEqual(self.backend.writes,[])
    def test_corrupt_or_symlink_journal_blocks_prepare(self):
        self.svc.journal.write_text('{')
        with self.assertRaises(ValueError):self.prepare()
        self.svc.journal.unlink();self.svc.journal.symlink_to(Path(self.tmp)/'missing')
        with self.assertRaises(ValueError):self.prepare()
    def test_only_report3_layer1_and_nonempty_profiles(self):
        for change in ({'layer':2},{'variant':'report2'},{'bindings':dict.fromkeys(profile()['bindings'],'unchanged')}):
            with self.assertRaises(ValueError):self.svc.prepare(SESSION,PEER,{'target':TARGET,'profile':{**profile(),**change}})
        self.assertEqual(self.backend.probes,0)
    def test_claim_is_private_exclusive_and_not_capture_until_stream(self):
        lease=self.svc.claim(SESSION,PEER,{'target':TARGET})['lease']
        self.assertEqual(self.backend.captures,0)
        self.assertNotIn(lease,json.dumps(self.svc.snapshot()))
        with self.assertRaises(ValueError):self.prepare()
        with self.assertRaises(ValueError):self.svc.claim('c'*64,PEER,{'target':TARGET})
        self.svc.release('c'*64,PEER,lease);self.assertIsNotNone(self.svc.lease)
        with self.svc.stream(SESSION,PEER,lease) as (record,source):
            self.assertTrue(self.svc.alive(record));self.assertEqual(self.backend.captures,1)
            with self.assertRaises(ValueError):
                with self.svc.stream(SESSION,PEER,lease):pass
            self.svc.release(SESSION,PEER,lease);self.assertFalse(self.svc.alive(record))
            with self.assertRaises(ValueError):self.prepare() # Wait for actual capture closure.
        self.assertEqual(self.backend.closed,1);self.assertIsNone(self.svc.lease)
    def test_unattached_lease_expires_and_cannot_be_replayed(self):
        lease=self.svc.claim(SESSION,PEER,{'target':TARGET})['lease'];self.now+=11
        with self.assertRaises(ValueError):
            with self.svc.stream(SESSION,PEER,lease):pass
        self.assertEqual(self.backend.captures,0)
        self.prepare()
    def test_other_service_cannot_overwrite_active_or_uncertain_journal(self):
        p=self.prepare();entered=threading.Event();go=threading.Event()
        other=control.Service(enabled=True,backend=FakeBackend(),journal=self.svc.journal)
        q=other.prepare(SESSION,PEER,{'target':TARGET,'profile':profile()})
        original=self.backend.program
        def program(*args):entered.set();self.assertTrue(go.wait(2));original(*args)
        self.backend.program=program;self.backend.fail_at=2
        t=threading.Thread(target=self.svc.apply,args=(SESSION,PEER,self.apply_body(p)))
        t.start();self.assertTrue(entered.wait(1))
        try:
            with self.assertRaises(control.MiniKeyControlError):other.apply(SESSION,PEER,self.apply_body(q))
            self.assertEqual(other.backend.writes,[])
        finally:go.set();t.join(2)
        with self.assertRaises(control.MiniKeyControlError):other.prepare(SESSION,PEER,{'target':TARGET,'profile':profile()})
        self.assertEqual(json.loads(self.svc.journal.read_text())['state'],'uncertain')

    def test_expired_lease_during_capture_acquisition_is_not_resurrected(self):
        token=self.svc.claim(SESSION,PEER,{'target':TARGET})['lease']
        @contextmanager
        def capture(target):
            self.now+=11
            try:yield Mock()
            finally:self.backend.closed+=1
        self.backend.capture=capture
        with self.assertRaises(control.MiniKeyControlError):
            with self.svc.stream(SESSION,PEER,token):self.fail('expired lease yielded a stream')
        self.assertEqual(self.backend.closed,1);self.assertIsNone(self.svc.lease)

    def test_touch_cannot_renew_an_already_expired_lease(self):
        self.svc.claim(SESSION,PEER,{'target':TARGET});lease=self.svc.lease
        self.now+=11;self.svc.touch(lease)
        self.assertFalse(self.svc.alive(lease))

    def test_programming_reserves_device_during_io(self):
        p=self.prepare();entered=threading.Event();go=threading.Event()
        original=self.backend.program
        def program(*args):entered.set();self.assertTrue(go.wait(2));original(*args)
        self.backend.program=program
        t=threading.Thread(target=self.svc.apply,args=(SESSION,PEER,self.apply_body(p)))
        t.start();self.assertTrue(entered.wait(1))
        try:
            duplicate=self.svc.apply(SESSION,PEER,self.apply_body(p))
            self.assertEqual(duplicate['state'],'preparing')
            self.assertEqual(self.backend.writes,[])
            with self.assertRaises(ValueError):self.svc.claim(SESSION,PEER,{'target':TARGET})
            with self.assertRaises(ValueError):self.prepare()
        finally:go.set();t.join(2)
        self.assertFalse(t.is_alive())


class IdentityTests(unittest.TestCase):
    def test_exact_identity_generation_changes_on_reconnect(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);p=root/'6-1';p.mkdir()
            for name,value in {'busnum':'6','devnum':'7','bConfigurationValue':'1'}.items():(p/name).write_text(value)
            (p/'descriptors').write_bytes(USB_DESCRIPTOR)
            b=backend.Backend(root);first=b.identity('6-1')
            target={k:first[k] for k in ('connection_id','generation')}
            b.verify(target);(p/'devnum').write_text('8')
            with self.assertRaises(ValueError):b.verify(target)
            for name in ('../x','/dev/input/event0','6-1:1.0'):
                with self.assertRaises(ValueError):b.identity(name)
    def test_usb_send_rejects_short_transfer_and_never_retries(self):
        usb=backend.USB(Mock(),TARGET);usb.claimed=True;usb.lib=Mock()
        def transfer(handle,endpoint,payload,length,transferred,timeout):
            self.assertEqual((endpoint,length,timeout),(2,65,500));transferred._obj.value=64;return 0
        usb.lib.libusb_interrupt_transfer.side_effect=transfer
        with self.assertRaises(OSError):usb.send(bytes.fromhex('03 aa aa').ljust(65,b'\0'))
        self.assertEqual(usb.lib.libusb_interrupt_transfer.call_count,1)
    def test_flat_installed_imports_do_not_need_checkout_or_open_devices(self):
        root=Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as d:
            dest=Path(d)
            files={'hub/minikey.py':'minikey.py','hub/minikey_backend.py':'minikey_backend.py',
                   'hub/minikey_control.py':'minikey_control.py','proto/minikey.py':'minikey_protocol.py',
                   'proto/minikey_media.py':'minikey_media.py'}
            for source,name in files.items():shutil.copyfile(root/source,dest/name)
            code=f'import sys; sys.path.insert(0,{str(dest)!r}); import minikey_control as m; s=m.Service(); assert not s.enabled; assert s.lease is None'
            run=subprocess.run([sys.executable,'-I','-B','-c',code],cwd=dest,capture_output=True,text=True,timeout=10)
            self.assertEqual(run.returncode,0,run.stderr)
            self.assertEqual(set(p.name for p in dest.iterdir()),set(files.values()))

    def test_program_does_not_emit_later_reports_after_failure(self):
        b=backend.Backend();usb=Mock();usb.identity={'descriptors':USB_DESCRIPTOR};usb.descriptor=REPORT_DESCRIPTOR
        usb.send.side_effect=[None,OSError('short')]
        usb_context=Mock(__enter__=Mock(return_value=usb),__exit__=Mock(return_value=False))
        source=Mock(held=set());capture=Mock(__enter__=Mock(return_value=source),__exit__=Mock(return_value=False))
        before,progress=Mock(),Mock()
        with patch.object(backend,'USB',return_value=usb_context),patch.object(backend,'Inputs',return_value=capture),patch.object(b,'verify'),patch.object(backend.time,'sleep'):
            with self.assertRaises(OSError):b.program(TARGET,profile(),before,progress)
        self.assertEqual(usb.send.call_count,2);before.assert_called_once();progress.assert_called_once_with(1)
        usb_context.__exit__.assert_called_once();capture.__exit__.assert_called_once()


class StreamBoundaryTests(unittest.TestCase):
    def test_slow_writer_cannot_restamp_a_buffered_action_as_fresh(self):
        now=[0.0];sent=[];closed=[]
        capture=Mock(read=Mock(return_value=[('mute',0.0),('next',0.0)]))
        service=Mock();service.alive.return_value=True
        @contextmanager
        def stream(*args):
            try:yield object(),capture
            finally:closed.append(True)
        service.stream.side_effect=stream
        def write(raw):
            frame=json.loads(raw);sent.append(frame)
            if frame['action']=='mute':now[0]=.6
        h=SimpleNamespace(connection=Mock(),headers={},client_address=(PEER,1),
                          send_response=Mock(),send_header=Mock(),end_headers=Mock(),
                          wfile=Mock(write=Mock(side_effect=write)),_json=Mock())
        with patch.object(server,'MINIKEY',service),patch.object(server.time,'monotonic',side_effect=lambda:now[0]):
            server.Handler._minikey_stream(h)
        self.assertEqual([x['action'] for x in sent],[None,'mute'])
        self.assertEqual(closed,[True]);h._json.assert_not_called()

    def test_duplicate_control_json_is_rejected(self):
        raw=b'{"accept_no_backup":false,"accept_no_backup":true}'
        h=SimpleNamespace(path='/v1/minikey/apply',headers={'Content-Length':str(len(raw))},
                          connection=Mock(),rfile=io.BytesIO(raw))
        with self.assertRaises(ValueError):server.Handler._read_body(h)

    def test_auth_precedes_all_minikey_operations(self):
        for action in ('prepare','apply','claim','cancel','release','stream'):
            h=SimpleNamespace(path='/v1/minikey/'+action,_auth=Mock(return_value=False),_json=Mock(),_read_body=Mock())
            with patch.object(server,'MINIKEY') as service:
                (server.Handler.do_GET if action=='stream' else server.Handler.do_POST)(h)
                self.assertEqual(service.mock_calls,[])
                h._read_body.assert_not_called();self.assertEqual(h._json.call_args.args[0],401)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp=self.enterContext(tempfile.TemporaryDirectory());self.backend=FakeBackend()
        svc=control.Service(enabled=True,backend=self.backend,journal=Path(self.tmp)/'journal.json')
        self.enterContext(patch.object(server,'MINIKEY',svc));self.enterContext(patch.object(server,'DEFAULT_TOKEN','unit-test-token'))
        self.enterContext(patch.object(server.Handler,'log_message'))
        self.http=server.ThreadingHTTPServer(('127.0.0.1',0),server.Handler)
        self.thread=threading.Thread(target=self.http.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.close)
        self.client=MiniKeyClient(f'http://127.0.0.1:{self.http.server_port}','unit-test-token')
    def close(self):
        self.http.shutdown();self.http.server_close();self.thread.join(2)
    def test_prepare_apply_roundtrip_and_response_recovery(self):
        self.assertEqual(self.client.snapshot()['schema'],2)
        p=self.client.prepare(TARGET,profile());self.assertEqual(self.backend.writes,[])
        r=self.client.apply(p['operation'],p['profile_sha256'],accept_no_backup=True)
        self.assertEqual(r['state'],'reports-sent')
        self.assertEqual(self.client.apply(p['operation'],p['profile_sha256'],accept_no_backup=True),r)
        self.assertEqual(len(self.backend.writes),15)
    def test_bad_token_never_reaches_backend(self):
        c=MiniKeyClient(self.client.origin,'wrong')
        with self.assertRaises(ValueError):c.prepare(TARGET,profile())
        self.assertEqual(self.backend.probes,0)
    def test_full_http_media_path_to_fake_receiver_sink(self):
        from client.common.minikey_receiver import Receiver
        tap=threading.Event();sink=Mock();sink.tap.side_effect=lambda action:tap.set()
        @contextmanager
        def capture(target):
            self.backend.verify(target);self.backend.captures+=1
            sent=False
            def read(timeout):
                nonlocal sent
                if not sent:sent=True;return [('play_pause',time.monotonic())]
                time.sleep(.02);return []
            try:yield Mock(read=read)
            finally:self.backend.closed+=1
        self.backend.capture=capture
        r=Receiver(self.client,TARGET,sink_factory=lambda:sink)
        r.start()
        try:self.assertTrue(tap.wait(2))
        finally:r.stop();r.thread.join(5)
        self.assertFalse(r.thread.is_alive());sink.tap.assert_called_once_with('play_pause')
        sink.close.assert_called_once();self.assertEqual(self.backend.writes,[])
        for _ in range(50):
            if self.backend.closed:break
            time.sleep(.02)
        self.assertEqual(self.backend.closed,1)

    def test_media_handshake_and_release(self):
        lease=self.client.claim(TARGET)
        with self.client.stream(lease) as response:
            first=response.readline(257)
            self.assertIsNone(control.wire.Guard().accept(first))
            self.client.release(lease)
        for _ in range(30):
            if self.backend.closed:break
            time.sleep(.02)
        self.assertEqual(self.backend.closed,1)


if __name__=='__main__':unittest.main()
