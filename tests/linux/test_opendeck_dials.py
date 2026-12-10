"""Optional dial helper: fake desktop/audio only, no real actions or capture."""
import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from integrations.omarchy import opendeck_dial_control as d

class Fake:
    def __init__(self):
        self.path = '[[EMPTY]]'; self.calls = []
        self.monitors = [{'name':'SUNSHINE','colorManagementPreset':'srgb'}]
    def __call__(self, argv):
        self.calls.append(argv)
        if argv[0].endswith('systemctl'):
            return 'HYPRLAND_INSTANCE_SIGNATURE=fake-1\nHOME=/test\nHUB_TOKEN=never-inherit\nLD_LIBRARY_PATH=never-inherit\n'
        if 'getoption' in argv: return json.dumps({'str':self.path})
        if 'monitors' in argv: return json.dumps(self.monitors)
        if 'eval' in argv:
            assert argv[-1].startswith('hl.config({decoration={screen_shader=')
            self.path = json.loads(argv[-1].split('screen_shader=',1)[1][:-3]); return 'ok'
        return ''

class TestControls(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/'private'; self.fake = Fake()
        self.c = d.Controls(self.root, self.fake)
    def test_dim_step_and_reset(self):
        self.assertEqual(self.c.action('dim', -1),95)
        self.assertEqual(Path(self.fake.path).read_text(),d.shader(95))
        self.c.action('reset'); self.assertEqual(self.fake.path,'')
    def test_floor_and_ceiling(self):
        self.assertEqual(self.c.action('dim',-16),25)
        self.assertEqual(self.c.action('dim',-16),25)
        self.assertEqual(self.c.action('dim',16),100)
        self.assertEqual(self.fake.path,'')
    def test_reload_empty_reconciles_to_100(self):
        self.c.action('dim',-10); self.fake.path='[[EMPTY]]'
        self.assertEqual(self.c.action('dim',-1),95)
    def test_foreign_shader_and_reset_refused(self):
        self.fake.path='/elsewhere/custom.frag'
        for name in ('dim','reset'):
            with self.assertRaises(ValueError): self.c.action(name,-1)
        self.assertFalse(any('eval' in a for a in self.fake.calls))
    def test_changed_own_shader_is_not_overwritten(self):
        self.c.action('dim',-1);p=Path(self.fake.path);p.write_text('not our shader')
        with self.assertRaises(ValueError): self.c.action('dim',-1)
        self.assertEqual(p.read_text(),'not our shader')
    def test_existing_target_symlink_refused(self):
        self.root.mkdir(mode=0o700); target=Path(self.tmp.name)/'target';target.write_text('keep')
        (self.root/'dim-95.frag').symlink_to(target)
        with self.assertRaises(ValueError): self.c.action('dim',-1)
        self.assertEqual(target.read_text(),'keep')
    def test_other_and_multiple_outputs_refused(self):
        for monitors in ([{'name':'DP-1','colorManagementPreset':'srgb'}],self.fake.monitors*2,[{'name':'SUNSHINE','colorManagementPreset':'hdr'}]):
            self.fake.monitors=monitors
            with self.assertRaises(ValueError): self.c.action('dim',-1)
        self.assertFalse(any('eval' in a for a in self.fake.calls))
    def test_hypr_absent_no_native_action(self):
        self.c.runner=lambda argv:'';self.c.env.pop('HYPRLAND_INSTANCE_SIGNATURE',None)
        with self.assertRaises(ValueError): self.c.action('volume',1)
    def test_volume_native_signed_and_zero(self):
        self.c.action('volume',2);self.c.action('volume',-3)
        a=[x for x in self.fake.calls if x[0]=='/usr/bin/omarchy']
        self.assertEqual([x[-1] for x in a],['+4','-6'])
        n=len(self.fake.calls);self.c.action('volume',0);self.assertEqual(len(self.fake.calls),n)
    def test_mute_and_idle_exact_commands(self):
        self.c.action('mute');self.c.action('idle-toggle')
        a=[x for x in self.fake.calls if x[0]=='/usr/bin/omarchy']
        self.assertEqual(a,[['/usr/bin/omarchy','audio','output','volume','mute-toggle'],['/usr/bin/omarchy','toggle','idle']])
    def test_no_hub_or_library_environment(self):
        with patch.dict(os.environ,{'HUB_TOKEN':'never','LD_PRELOAD':'never','PYTHONPATH':'never'}):
            c=d.Controls(self.root,self.fake);c.desktop()
        for k in ('HUB_TOKEN','LD_PRELOAD','LD_LIBRARY_PATH','PYTHONPATH'):
            self.assertNotIn(k,c.env)
    def test_no_invalid_tick_actions(self):
        for v in ('17','-17','1;echo bad','--','NaN','1.0','-32768'):
            with self.assertRaises(ValueError):d.checked_ticks(v)
        for v in (True,1.5,17,-17):
            with self.assertRaises(ValueError):self.c.action('dim',v)
        self.assertEqual(self.fake.calls,[])
        self.assertEqual(d.checked_ticks('-16'),-16)
    def test_private_directory_and_lock_refusal(self):
        self.root.mkdir(mode=0o755)
        with self.assertRaises(ValueError):self.c.action('mute')
        self.root.chmod(0o700); (self.root/'control.lock').symlink_to(Path(self.tmp.name)/'other')
        with self.assertRaises(OSError):self.c.action('mute')
    def test_lock_is_bounded(self):
        with d.locked(self.root):
            with self.assertRaises(ValueError):
                with d.locked(self.root,timeout=.02):pass
    def test_reset_can_recover_after_output_added(self):
        self.c.action('dim',-1);self.fake.monitors*=2
        self.c.action('reset');self.assertEqual(self.fake.path,'')
    @unittest.skipUnless(shutil.which('glslangValidator'), 'Optional offline GLSL validator')
    def test_every_generated_shader_validates(self):
        for level in range(25,101,5):
            p=Path(self.tmp.name)/f'{level}.frag';p.write_text(d.shader(level))
            subprocess.run([shutil.which('glslangValidator'),'-S','frag',str(p)],check=True,capture_output=True)

@unittest.skipUnless(Path('/usr/bin/omarchy-audio-output-volume').is_file(), 'Optional Omarchy native-script check')
class NativeVolumeWithFakeAudio(unittest.TestCase):
    """Execute installed native script with fake audio/sink/OSD; never touch real audio."""
    def test_volume_bounds_and_mute(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td);state=p/'state.json'
            scripts={
                'omarchy-audio-output-sink':'#!/bin/sh\necho test-only-sink\n',
                'omarchy-osd':'#!/bin/sh\nexit 0\n',
                'pactl':'''#!/usr/bin/python3
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_AUDIO_STATE']);s=json.loads(p.read_text());a=sys.argv[1:]
assert a[1]=='test-only-sink'
if a[0]=='get-sink-volume': print(f"Volume: front-left: {s['volume']}%")
elif a[0]=='get-sink-mute': print('Mute: '+('yes' if s['mute'] else 'no'))
elif a[0]=='set-sink-volume': s['volume']=int(a[2].removesuffix('%'))
elif a[0]=='set-sink-mute': s['mute']=not s['mute'] if a[2]=='toggle' else bool(int(a[2]))
else: raise RuntimeError('Unexpected audio call')
p.write_text(json.dumps(s))
'''}
            for name,text in scripts.items():f=p/name;f.write_text(text);f.chmod(0o700)
            env={'PATH':td+':/usr/bin:/bin','HOME':td,'XDG_RUNTIME_DIR':td,'FAKE_AUDIO_STATE':str(state)}
            def apply(vol,mute,action):
                state.write_text(json.dumps({'volume':vol,'mute':mute}))
                subprocess.run(['/usr/bin/bash','/usr/bin/omarchy-audio-output-volume',action],env=env,check=True,capture_output=True)
                return json.loads(state.read_text())
            self.assertEqual(apply(99,False,'+2')['volume'],100)
            self.assertEqual(apply(100,False,'+2')['volume'],100)
            self.assertEqual(apply(1,False,'-2')['volume'],0)
            self.assertEqual(apply(20,True,'+2'),{'volume':22,'mute':False})
            self.assertTrue(apply(30,False,'mute-toggle')['mute'])

if __name__=='__main__':unittest.main()
