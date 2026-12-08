"""Opt-in, owner-bound MINI prepare/apply and one-owner media leases.

Import/constructor are inert. Every hardware action is an explicit authenticated
request. An interrupted/uncertain journal blocks new writes across hub restarts.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

if __package__:
    from .minikey_backend import Backend, model, wire
else:
    from minikey_backend import Backend, model, wire


class MiniKeyControlError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status=status


def digest(profile):
    return hashlib.sha256(json.dumps(profile,sort_keys=True,separators=(',',':')).encode()).hexdigest()


class Service:
    def __init__(self, *, enabled=False, backend=None,
                 journal=Path('/var/lib/usb-loom/minikey-last-apply.json'), clock=time.monotonic):
        self.enabled=enabled
        self.backend=backend if backend is not None else Backend()
        self.journal=Path(journal)
        self.clock=clock
        self.lock=threading.RLock()
        self.pending=None
        self.writing=False
        self.lease=None
        self.result=None

    def _owner(self, session, peer):
        wire.secret(session)
        return hashlib.sha256((peer+'\0'+session).encode()).hexdigest()

    def _enabled(self):
        if not self.enabled:
            raise MiniKeyControlError('Hub mini-keyboard operations are disabled; operator opt-in required',503)

    def _expire(self):
        if self.pending and self.pending['deadline']<=self.clock():
            self.pending=None
        if self.lease and self.lease['expires']<=self.clock():
            if self.lease['attached']:
                self.lease['cancelled']=True
            else:
                self.lease=None

    def _last(self):
        if self.result is not None and (self.writing or self.result['state']=='uncertain'):
            return dict(self.result)
        try:
            if self.journal.is_symlink():
                raise ValueError('Unsafe journal')
            with self.journal.open('rb') as f:
                raw=f.read(16385)
            if len(raw)>16384:
                raise ValueError('Large journal')
            result=json.loads(raw)
            if (not isinstance(result,dict) or set(result)!={'operation','owner','profile_sha256','state','completed','total'}
                    or result.get('state') not in
                    ('started','uncertain','not-sent','reports-sent')
                    or type(result.get('completed')) is not int or type(result.get('total')) is not int
                    or not 0<=result['completed']<=result['total']<=18
                    or result['total'] not in (3,6,9,12,15,18)
                    or (result['state']=='not-sent' and result['completed']!=0)
                    or (result['state']=='reports-sent' and result['completed']!=result['total'])):
                raise ValueError('Invalid journal')
            for field in ('operation','owner','profile_sha256'):wire.secret(result[field])
            return result
        except FileNotFoundError:
            return None
        except (OSError,ValueError,RecursionError):
            return {'state':'uncertain','completed':0,'total':0}

    def _save(self, result):
        self.journal.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        temporary=None
        try:
            fd,temporary=tempfile.mkstemp(prefix='.minikey-',dir=self.journal.parent)
            with os.fdopen(fd,'w') as f:
                json.dump(result,f,sort_keys=True)
                f.flush();os.fsync(f.fileno())
            os.replace(temporary,self.journal)
            directory=os.open(self.journal.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(directory)
            finally:os.close(directory)
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def _lock_journal(self):
        import fcntl
        self.journal.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd=os.open(str(self.journal)+'.lock',os.O_RDWR|os.O_CREAT|os.O_CLOEXEC|os.O_NOFOLLOW,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return fd
        except OSError:
            os.close(fd)
            raise MiniKeyControlError('Another hub process owns the programming journal',409) from None

    def snapshot(self):
        with self.lock:
            self._expire()
            last=self._last()
            return {'schema':2,'device':'1189:8890','programming_allowed':False,
                    'apply_available':bool(self.enabled),'forwarding_available':bool(self.enabled),
                    'busy':bool(self.writing or self.lease or self.pending),
                    'last_apply':None if last is None else {k:last[k] for k in ('state','completed','total')},
                    'devices':self.backend.snapshot()}

    def _idle(self, owner):
        self._expire()
        if self.writing or self.lease or (self.pending and self.pending['owner']!=owner):
            raise MiniKeyControlError('MINI busy: stop its media stream or wait for the other operation',409)

    def prepare(self, session, peer, body):
        self._enabled()
        owner=self._owner(session,peer)
        if not isinstance(body,dict) or set(body)!={'target','profile'}:
            raise MiniKeyControlError('Prepare requires target and profile')
        target=wire.target(body['target'])
        profile=model.validate_profile(body['profile'])
        if profile['variant']!='report3' or profile['layer']!=1:
            raise MiniKeyControlError('Live programming supports only report3, layer 1')
        if all(v=='unchanged' for v in profile['bindings'].values()):
            raise MiniKeyControlError('Profile contains no changes')
        with self.lock:
            self._idle(owner)
            last=self._last()
            if last and last['state'] in ('started','uncertain'):
                raise MiniKeyControlError('Previous write is uncertain. Operator must inspect and archive its journal before another write',409)
            # Replacement invalidates the previous proposal even if probing fails.
            self.pending=None
            identity=self.backend.verify(target)
            descriptor=self.backend.probe(target)  # GET_DESCRIPTOR only, no probe writes.
            reports=model.report3_buffers(profile,identity['descriptors'],descriptor)
            proposal={'operation':secrets.token_hex(32),'target':target,'profile':profile,
                      'profile_sha256':digest(profile),'total':len(reports),'expires_in':60,
                      'warning':'Persistent write. No configuration backup or verified rollback. Other slots/actions are not hardware-qualified. Partial saves are possible.'}
            self.pending={**proposal,'owner':owner,'deadline':self.clock()+60}
            return proposal

    def cancel(self, session, peer):
        owner=self._owner(session,peer)
        with self.lock:
            if self.pending and self.pending['owner']==owner:
                self.pending=None
        return {'cancelled':True}

    def apply(self, session, peer, body):
        self._enabled()
        owner=self._owner(session,peer)
        if (not isinstance(body,dict) or set(body)!={'operation','profile_sha256','accept_no_backup'}
                or body['accept_no_backup'] is not True):
            raise MiniKeyControlError('Explicit no-backup confirmation required')
        wire.secret(body['operation']);wire.secret(body['profile_sha256'])
        with self.lock:
            self._expire()
            previous=self._last()
            # Lost-response recovery never retransmits reports.
            if (previous and previous.get('operation')==body['operation']
                    and previous.get('owner')==owner and previous.get('profile_sha256')==body['profile_sha256']):
                return {k:v for k,v in previous.items() if k!='owner'}
            p=self.pending
            if (self.writing or self.lease or not p or p['owner']!=owner
                    or p['operation']!=body['operation'] or p['profile_sha256']!=body['profile_sha256']):
                raise MiniKeyControlError('Proposal expired, changed, consumed or owned by another session; prepare again',409)
            journal_fd=self._lock_journal()
            try:
                # Recheck under the process-wide lock; another service may have written
                # after prepare. Never overwrite its uncertain/started evidence.
                previous=self._last()
                if previous and previous['state'] in ('started','uncertain'):
                    raise MiniKeyControlError('Previous write uncertain; operator review required',409)
            except BaseException:
                os.close(journal_fd)
                raise
            self.pending=None;self.writing=True
            result={'operation':p['operation'],'owner':owner,'profile_sha256':p['profile_sha256'],
                    'state':'preparing','completed':0,'total':p['total']}
            self.result=dict(result)
        begun=False
        def before_write():
            nonlocal begun
            begun=True
            result['state']='started'
            self._save(result)
            with self.lock:self.result=dict(result)
        def progress(completed):
            result['completed']=completed
            self._save(result)
            with self.lock:self.result=dict(result)
        try:
            self.backend.program(p['target'],p['profile'],before_write,progress)
            result['state']='reports-sent'
            self._save(result)
        except Exception:
            result['state']='uncertain' if begun else 'not-sent'
            try:self._save(result)
            except OSError:pass  # Existing 'started' marker remains fail-closed.
        finally:
            with self.lock:
                self.result=dict(result);self.writing=False
            os.close(journal_fd)
        return {k:v for k,v in result.items() if k!='owner'}

    def claim(self, session, peer, body):
        self._enabled()
        owner=self._owner(session,peer)
        if not isinstance(body,dict) or set(body)!={'target'}:
            raise MiniKeyControlError('Claim requires an exact target')
        target=wire.target(body['target'])
        with self.lock:
            self._idle(owner)
            self.backend.verify(target)
            self.pending=None
            self.lease={'token':secrets.token_hex(32),'owner':owner,'target':target,
                        'attached':False,'cancelled':False,'expires':self.clock()+10}
            return {'lease':self.lease['token'],'expires_in':10}

    def release(self, session, peer, token):
        owner=self._owner(session,peer);wire.secret(token)
        with self.lock:
            if self.lease and self.lease['token']==token and self.lease['owner']==owner:
                self.lease['cancelled']=True
                if not self.lease['attached']:self.lease=None
        return {'released':True}

    @contextmanager
    def stream(self, session, peer, token):
        self._enabled()
        owner=self._owner(session,peer);wire.secret(token)
        with self.lock:
            self._expire();lease=self.lease
            if (not lease or lease['token']!=token or lease['owner']!=owner
                    or lease['attached'] or lease['cancelled']):
                raise MiniKeyControlError('Media lease unavailable or already used',409)
            lease['attached']=True
        try:
            with self.backend.capture(lease['target']) as capture:
                if not self.alive(lease):
                    raise MiniKeyControlError('Media lease expired/cancelled during acquisition',409)
                yield lease,capture
        finally:
            with self.lock:
                if self.lease is lease:self.lease=None

    def alive(self, lease):
        with self.lock:
            return self.lease is lease and not lease['cancelled'] and self.clock()<lease['expires']

    def touch(self, lease):
        with self.lock:
            if self.lease is lease and not lease['cancelled'] and self.clock()<lease['expires']:
                lease['expires']=self.clock()+3
