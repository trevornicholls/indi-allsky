"""Small offline policy/transport checks; no socket, camera or production DB."""
import ast
import copy
import logging
import json
from pathlib import Path
from queue import Queue
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from datetime import datetime, timezone
import numpy as np
from astropy.io import fits
from indi_allsky.exposure import qhy5lii_c as C

CONFIG={'CCD_CONFIG':{m:{'GAIN':1,'BINNING':1} for m in ('DAY','NIGHT','MOONMODE')},
        'TARGET_ADU':75,'TARGET_ADU_DEV':20,'TARGET_ADU_DAY':100,'TARGET_ADU_DEV_DAY':25,
        'CCD_EXPOSURE_MIN':0,'CCD_EXPOSURE_MIN_DAY':0,'CCD_EXPOSURE_MAX':15,
        'ADU_FOV_DIV':4,'IMAGE_STACK_COUNT':1}
CONFIG['CCD_CONFIG']['EXPOSURE_CLASSNAME']=C.STRATEGY
for mode, cap in [('DAY',1),('NIGHT',14),('MOONMODE',14)]:CONFIG['CCD_CONFIG'][mode]['GAIN']=cap
RAW={'valid':True,'clipped':False}
def command(e=15,g=1,epoch=1,mode='night',kind='normal'):
 return dict(session='test',sequence=1,epoch=epoch,mode=mode,kind=kind,exposure=e,gain=g,binning=1,bounds=C.limits(CONFIG,mode))
def clipping_command(*args,**kwargs):
 # Recorded daylight numbers now exercise Night clipping with identical bounds.
 c=command(*args,**kwargs);c['bounds'].update(target=100.,deviation=25.);return c
def frame(c):
 data=np.random.default_rng(42).integers(10,180,(960,1280),dtype=np.uint8)
 h=fits.PrimaryHDU(data)
 for k,v in {'EXPTIME':c['exposure'],'GAIN':c['gain'],'XBINNING':1,'YBINNING':1,'BAYERPAT':'GRBG','DATE-OBS':datetime.now(timezone.utc).isoformat()}.items():h.header[k]=v
 return fits.HDUList([h])
class Checks(unittest.TestCase):
 def test_integer_grid_and_ceiling(self):
  b=C.limits(CONFIG,'night');self.assertEqual(b['codes'],[1,3,5,7,8,9,10,11,12,13,14])
  for g in (1.5,22.1,float('nan'),True):
   with self.assertRaises(C.ControlError):C.validate((1,g,1),b)
  for e in (15.000001,0,float('nan')):
   with self.assertRaises(C.ControlError):C.validate((e,1,1),b)
  self.assertEqual(C.clamp((99,22,1),b),(15.,14,1))
 def test_exposure_priority_and_limits(self):
  p=C.Policy();self.assertEqual(p.decide(command(1),0,RAW),(2.,1,1))
  p=C.Policy();self.assertEqual(p.decide(command(),0,RAW),(15.,1,1));self.assertEqual(p.decide(command(),0,RAW),(15.,3,1))
  self.assertEqual(C.Policy().decide(command(15,14),0,RAW),(15.,14,1))
  self.assertEqual(C.Policy().decide(command(.001),255,dict(RAW,clipped=True)),(.0005,1,1))
 def test_settling_and_stable(self):
  p=C.Policy();p.decide(command(),0,RAW);p.decide(command(),0,RAW)
  self.assertEqual(p.decide(command(g=3),200,RAW),(15.,3,1));self.assertIn('settling',p.status)
  p.decide(command(g=3),200,RAW);self.assertIn('qualifying',p.status)
  self.assertEqual(p.decide(command(g=3),200,RAW)[1],3);self.assertIsNotNone(p.bracket)
  p=C.Policy();p.decide(command(),75,RAW);self.assertFalse(p.stable);p.decide(command(),75,RAW);self.assertTrue(p.stable)
 def test_bracket_reconsideration(self):
  p=C.Policy();p.epoch=('test',1);p.last_settings=(15.,3,1);p.bracket={'lower':1,'upper':3,'reference':10.}
  p.decide(command(g=3),10,RAW);self.assertEqual(p.decide(command(g=3),10,RAW),(15.,5,1))
  p=C.Policy();p.epoch=('test',1);p.last_settings=(4.,3,1);p.bracket={'lower':1,'upper':3,'reference':10.}
  p.decide(command(4,3),75,RAW);self.assertEqual(p.decide(command(4,3),75,RAW),(4.,1,1));self.assertFalse(p.stable)
 def test_mode_and_invalid(self):
  p=C.Policy();p.decide(command(),75,RAW);p.decide(command(),75,RAW);self.assertTrue(p.stable)
  p.decide(command(.01,1,2,'day'),100,RAW);self.assertFalse(p.stable);self.assertEqual(p.target,100)
  p.decide(command(),float('nan'),RAW)
  with self.assertRaises(C.ControlError):p.decide(command(),float('nan'),RAW)
 def test_sqms_restore_and_single_flight(self):
  q=Queue();g=C.FrameGate(CONFIG,q,[0,0]);g.set_mode('night');g.ordinary=(.25,1,1)
  c=g.start(10,10,1,'sqm');g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':10.});g.frame(frame(c))
  with self.assertRaises(C.ControlError):g.start(1,1,1,'normal')
  q.put({'command':c,'ok':True,'proposal':None});self.assertEqual(g.poll(True),(.25,1,1))
  p=C.Policy();self.assertIsNone(p.decide(command(kind='sqm'),0,RAW))
  self.assertEqual(p.decide(command(),75,RAW),(15.,1,1));self.assertIn('settling',p.status)
  self.assertEqual(p.decide(command(),75,RAW),(15.,1,1));self.assertIn('qualifying',p.status)
 def test_feedback_identity_order_and_idle(self):
  q=Queue();g=C.FrameGate(CONFIG,q,[0,0]);g.set_mode('night');c=g.start(.01,1,1,'normal')
  g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':.01});g.frame(frame(c))
  q.put({'command':dict(c,session='old'),'ok':True});q.put({'command':c,'ok':True,'proposal':(.02,1,1)})
  self.assertIsNone(g.poll(False));self.assertIsNotNone(g.pending);self.assertEqual(g.poll(True),(.02,1,1))
  q.put({'command':c,'ok':True,'proposal':(.02,1,1)});g.poll(True);self.assertIsNone(g.fault) # completed duplicate ignored
 def test_old_mode_feedback_not_applied(self):
  q=Queue();g=C.FrameGate(CONFIG,q,[0,0]);g.set_mode('night');c=g.start(1,3,1,'normal');g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':1.});g.frame(frame(c));g.set_mode('day')
  q.put({'command':c,'ok':True,'proposal':(15.,5,1)});self.assertEqual(g.poll(True),(1.,1,1))
 def test_fault_and_replacement(self):
  shared=[0,0];g=C.FrameGate(CONFIG,Queue(),shared);g.set_mode('day');g.start(.01,1,1,'normal')
  with self.assertRaises(C.ControlError):C.FrameGate(CONFIG,Queue(),shared)
  g.sent_time=time.monotonic()-400;g.poll(True);first=g.fault;g.fail('later');self.assertEqual(g.fault,first)
 def test_native_faults_and_metadata(self):
  self.assertFalse(C.native_statistics(np.zeros((960,1280),dtype=np.uint8),CONFIG)['uniform'])
  self.assertFalse(C.native_statistics(np.full((960,1280),99,dtype=np.uint8),CONFIG)['valid'])
  self.assertTrue(C.native_statistics(np.full((960,1280),255,dtype=np.uint8),CONFIG)['clipped'])
  g=C.FrameGate(CONFIG,Queue(),[0,0]);g.set_mode('day');c=g.start(.01,1,1,'normal');g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':.01});h=frame(c);h[0].header['GAIN']=1.5
  with self.assertRaises(C.ControlError):g.frame(h)
 def test_property_final_guard(self):
  g=C.FrameGate(CONFIG,Queue(),[0,0]);g.set_mode('night');g.start(.01,3,1,'normal')
  with self.assertRaises(C.ControlError):g.property('CCD_GAIN',{'GAIN':3.5})
  g.property('CCD_GAIN',{'GAIN':3});g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':.01})
  with self.assertRaises(C.ControlError):g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':.01})
 def test_adapter_and_truthful_telemetry(self):
  x=C.Exposure(CONFIG);c=command();job={'c_command':c,'c_native':RAW};x.prepare(job,[1,1]);x.compare_exposure(75,15,1);self.assertFalse(x.target_adu_found)
  x.prepare(job,[1,1]);x.compare_exposure(75,15,1);self.assertTrue(x.target_adu_found);self.assertEqual(x.reply['command'],c)
  x.prepare(job,[1,2]);x.compare_exposure(0,15,1);self.assertFalse(x.target_adu_found);self.assertEqual(x.reply['proposal'],(15,1,1))
class SqmProposalHandoff(unittest.TestCase):
    # Use the capture dispatch methods without importing the production Flask app.
    @classmethod
    def setUpClass(cls):
        path = Path(__file__).resolve().parents[1] / 'indi_allsky/capture.py'
        tree = ast.parse(path.read_text())
        worker = next(node for node in tree.body
                      if isinstance(node, ast.ClassDef) and node.name == 'CaptureWorker')
        methods = [node for node in worker.body
                   if isinstance(node, ast.FunctionDef) and node.name in ('shoot', '_c_apply', '_c_warm_start', 'reconfigureCcd')]
        cls.capture_methods = {'qhy_c': C, 'logger': logging.getLogger(__name__)}
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), 'exec'),
             cls.capture_methods)

    def setUp(self):
        self.config = copy.deepcopy(CONFIG)
        self.config['CCD_CONFIG']['NIGHT']['GAIN'] = 22
        self.feedback = Queue()
        self.gate = C.FrameGate(self.config, self.feedback, [0, 0])
        self.gate.set_mode('night')
        self.submissions = []
        self.capture = SimpleNamespace(
            c_gate=self.gate,
            _expUtils=SimpleNamespace(EXPOSURE_CURRENT=0., GAIN_CURRENT=1),
            indiclient=SimpleNamespace(setCcdExposure=Mock(side_effect=self.record_submission)),
        )

    def record_submission(self, exposure, gain, binning, *, sync, timeout, sqm_exposure):
        self.gate.property('CCD_EXPOSURE', {'CCD_EXPOSURE_VALUE': exposure})
        self.submissions.append(((exposure, gain, binning), sqm_exposure))

    def apply(self, settings):
        self.capture_methods['_c_apply'](self.capture, settings)

    def start(self, settings=None):
        sqm = settings is not None
        if settings is None:
            exp = self.capture._expUtils
            settings = (exp.EXPOSURE_NEXT, exp.GAIN_NEXT, exp.BINNING_NEXT)
        self.capture_methods['shoot'](self.capture, *settings, sync=False, sqm_exposure=sqm)
        return self.gate.pending

    def queue_ack(self, command, proposal=None, ok=True):
        hd = frame(command)
        hd[0].data[0, 0] = command['sequence']
        self.gate.frame(hd)
        ack = {'command': command, 'ok': ok, 'proposal': proposal}
        self.feedback.put(ack)
        return ack

    def poll(self, idle=True):
        settings = self.gate.poll(idle)
        if settings is not None:
            self.apply(settings)

    def accept(self, ordinary, proposal):
        self.apply(ordinary)
        self.queue_ack(self.start(), proposal)
        self.poll()

    def start_sqm(self):
        return self.start((2., 3, 1))

    def startup(self, mode='night', gain=7, age=900, *, mutate=None, focus=False, snap=float):
        from contextlib import nullcontext
        from unittest.mock import MagicMock
        now = 1798822800.
        stamp = datetime.fromtimestamp(now - age)
        readout = dict(format='INDI_RAW', bin_x=1, bin_y=1, speed=0, traffic=30)
        cmd = dict(command(11.398315, gain, mode=mode), readout=readout)
        data = dict(utc_offset=stamp.astimezone().utcoffset().total_seconds(),
                    qhy_controller=dict(command=cmd, ok=True, proposal=[15, 14, 1]),
                    qhy_native=dict(valid=True, fits_gain=gain, fits_exposure=11.39832))
        last = SimpleNamespace(id=9, camera_id=1, fileSize=20000, createDate=stamp,
                               night=mode!='day', moonmode=mode=='moon', exclude=False,
                               exposure=cmd['exposure'], gain=gain, binmode=1, data=data)
        last = mutate(last) if mutate else last
        image = MagicMock()
        first = image.query.filter_by.return_value.order_by.return_value.first
        if isinstance(last, Exception):
            first.side_effect = last
        else:
            first.return_value = last
        self.capture_methods.update(IndiAllSkyDbImageTable=image, app=SimpleNamespace(app_context=nullcontext),
                                    time=SimpleNamespace(time=lambda: now),
                                    constants=SimpleNamespace(NIGHT_NIGHT=0, NIGHT_MOONMODE=1))
        self.gate.readout = lambda: dict(format='INDI_RAW', bin_x=1, bin_y=1, speed=0, traffic=30)
        self.gate.next = self.gate.ordinary = (.005, 1, 1)
        c = self.capture
        c.config = dict(self.config, CAMERA_INTERFACE='indi', INDI_CONFIG_DEFAULTS={}, DAYTIME_CAPTURE=True)
        c.camera_id, c.night, c.moonmode = 1, mode!='day', mode=='moon'
        c.focus_mode, c.reconfigure_camera, c._c_startup_gain = focus, True, snap
        c.indiclient.configureCcdDevice = Mock()
        c.indiclient.disableCcdCooler = Mock()
        c.night_av = MagicMock()
        c._c_apply = self.apply
        c._c_warm_start = lambda fn: self.capture_methods['_c_warm_start'](c, fn)
        for name, key in [('DAY','day'), ('NIGHT','night'), ('MOONMODE','moon')]:
            setattr(c._expUtils, 'GAIN_MIN_'+name, 1)
            setattr(c._expUtils, 'GAIN_MAX_'+name, C.limits(c.config,key)['cap'])
            setattr(c._expUtils, 'BINNING_'+name, 1)
        self.capture_methods['reconfigureCcd'](c)
        if not focus:
            image.query.filter_by.assert_called_once_with(camera_id=1)
            first.assert_called_once_with()
        else:
            first.assert_not_called()
        return first

    def test_startup_modes_dispatch_and_feedback(self):
        for mode, gain in [('day',1), ('night',7), ('moon',5)]:
            with self.subTest(mode=mode):
                self.setUp()
                first = self.startup(mode, gain)
                cmd = self.start()
                self.assertEqual(self.submissions, [((11.398315,gain,1),False)])
                self.assertEqual((cmd['mode'],cmd['sequence']), (mode,1))
                self.queue_ack(cmd, (10.,gain,1))
                self.poll()
                self.assertEqual(self.capture._expUtils.EXPOSURE_NEXT,10.)
                self.capture.reconfigure_camera = True
                self.capture.night, self.capture.moonmode = mode=='day', False
                self.capture_methods['reconfigureCcd'](self.capture)
                self.assertEqual(first.call_count,1)
                self.assertEqual(self.capture._expUtils.GAIN_NEXT,1)

    def test_startup_fallback(self):
        def change(**changes):
            return lambda row: SimpleNamespace(**(vars(row) | changes))
        def metadata(key, **changes):
            def update(row):
                row.data[key].update(changes)
                return row
            return update
        cases = [dict(age=901), dict(age=-1), dict(focus=True), dict(gain=2), dict(gain=23),
                 dict(gain=1.5), dict(gain=7, mode='day'), dict(snap=lambda g: 5),
                 dict(mutate=lambda r: None), dict(mutate=lambda r: RuntimeError('database unavailable')),
                 dict(mutate=metadata('qhy_native', valid=False)), dict(mutate=metadata('qhy_controller', ok=False)),
                 dict(mutate=metadata('qhy_native', fits_gain=1)), dict(mutate=metadata('qhy_native', fits_exposure=11)),
                 dict(mutate=metadata('qhy_controller', command=dict(command(),kind='sqm')))]
        for values in [dict(camera_id=2), dict(createDate=None), dict(fileSize=0), dict(exclude=True),
                       dict(gain=float('nan')), dict(exposure=float('inf')), dict(exposure=16),
                       dict(data={}), dict(night=False), dict(moonmode=True), dict(moonmode=None), dict(binmode=2)]:
            cases.append(dict(mutate=change(**values)))
        for i, case in enumerate(cases):
            with self.subTest(case=i):
                self.setUp()
                self.startup(**case)
                self.start()
                self.assertEqual(self.submissions, [((.005,1,1),False)])

    def test_startup_incompatible_readout_and_limits(self):
        def change(row):
            row.data['qhy_controller']['command']['readout']['speed'] = 1
            return row
        self.startup(mutate=change)
        self.assertEqual(self.gate.next,(.005,1,1))
        self.gate.hardware_max = 5
        self.startup()
        self.assertEqual(self.gate.next,(.005,1,1))

    def test_actual_submission_preserves_accepted_ordinary_proposal(self):
        cases = (
            ((9.960938, 19, 1), (4.980469, 19, 1)),
            ((8.971049, 7, 1), (11.213811, 7, 1)),
            ((15., 20, 1), (15., 21, 1)),
            ((1., 5, 1), (1., 5, 1)),
        )
        for ordinary, proposal in cases:
            with self.subTest(proposal=proposal):
                self.setUp()
                self.accept(ordinary, proposal)
                sqm = self.start_sqm()
                self.assertEqual(sqm['kind'], 'sqm')
                self.poll()
                self.assertIs(self.gate.pending, sqm)
                ack = self.queue_ack(sqm)
                self.poll(idle=False)
                self.assertIs(self.gate.pending, sqm)
                self.assertEqual(len(self.submissions), 2)
                self.poll()
                resumed = self.start()
                self.assertEqual(self.submissions, [(ordinary, False), ((2., 3, 1), True),
                                                    (proposal, False)])
                self.assertEqual(resumed['kind'], 'normal')
                self.assertEqual(resumed['sequence'], sqm['sequence'] + 1)

                self.queue_ack(resumed, (.75, 5, 1))
                self.poll()
                self.feedback.put(ack)
                self.poll()
                self.start()
                self.assertEqual(self.submissions[-1], ((.75, 5, 1), False))
                self.assertIsNone(self.gate.fault)

    def test_bounds_change_discards_proposal(self):
        self.accept((4., 7, 1), (8., 7, 1))
        sqm = self.start_sqm()
        self.config['CCD_EXPOSURE_MAX'] = 5.
        self.queue_ack(sqm)
        self.poll()
        self.start()
        self.assertEqual(self.submissions[-1], ((4., 7, 1), False))

    def test_bounds_change_after_sqm_ack_blocks_invalid_dispatch(self):
        self.accept((4., 7, 1), (8., 7, 1))
        self.queue_ack(self.start_sqm())
        self.poll()
        self.config['CCD_EXPOSURE_MAX'] = 5.
        self.start()
        self.assertEqual(len(self.submissions), 2)
        self.assertEqual(self.gate.shared[0], 2)
        self.assertIn('outside mode limits', self.gate.fault)

    def test_epoch_change_discards_even_in_bounds_proposal(self):
        for when in ('before sqm', 'during sqm', 'after sqm'):
            with self.subTest(when=when):
                self.setUp()
                self.accept((4., 7, 1), (8., 7, 1))
                if when == 'before sqm':
                    self.gate.set_mode('moon')
                sqm = self.start_sqm()
                if when == 'during sqm':
                    self.gate.set_mode('moon')
                self.queue_ack(sqm)
                self.poll()
                if when == 'after sqm':
                    self.gate.set_mode('moon')
                # Same staging as CaptureWorker.reconfigureCcd().
                self.apply(C.clamp(self.gate.next, self.gate.bounds()))
                resumed = self.start()
                self.assertEqual(resumed['epoch'], self.gate.epoch)
                self.assertEqual(self.submissions[-1], ((4., 7, 1), False))

    def test_sqm_faults_block_ordinary_submission(self):
        for failure in ('processing failure', 'missing blob', 'missing ack'):
            with self.subTest(failure=failure):
                self.setUp()
                self.accept((4., 7, 1), (8., 7, 1))
                sqm = self.start_sqm()
                if failure == 'processing failure':
                    self.queue_ack(sqm, ok=False)
                elif failure == 'missing blob':
                    self.gate.sent_time -= 400
                else:
                    hd = frame(sqm)
                    hd[0].data[0, 0] = sqm['sequence']
                    self.gate.frame(hd)
                    self.gate.blob_time -= 61
                self.poll()
                self.assertEqual(self.gate.shared[0], 2)
                self.assertIsNotNone(self.gate.fault)
                self.start()
                self.assertEqual(len(self.submissions), 2)

    def test_ordinary_dispatch_without_sqm(self):
        self.accept((4., 7, 1), (8., 7, 1))
        normal = self.start()
        self.assertEqual(self.submissions[-1], ((8., 7, 1), False))
        self.queue_ack(normal, (6., 7, 1))
        self.poll()
        self.start()
        self.assertEqual(self.submissions[-1], ((6., 7, 1), False))


class ClippingRegression(unittest.TestCase):
 def sample(self,p,e,adu,clip,epoch=1,mode='night',gain=1,kind='normal'):
  return p.decide(clipping_command(e,gain,epoch,mode,kind),adu,dict(RAW,clipped=clip>=.01,clip_fraction=clip))
 def test_recorded_live_conflict(self):
  p=C.Policy()
  for e,a,clip in [(0.5,244.718,.986606),(.25,202.372,.445638),(.125,114.608,.066192)]:
   self.sample(p,e,a,clip)
  self.assertEqual(self.sample(p,.0625,57.9406,.0063855),(.0625,1,1))
  # Recovery is qualified/bounded, not the old immediate ADU ramp to .085185.
  probe=self.sample(p,.0625,57.9406,.0063855)[0]
  self.assertGreater(probe,.0625);self.assertLessEqual(probe,.0625*1.25)
  self.assertLess(probe,.085185)
 def test_clip_recovery_qualified_without_further_dimming(self):
  p=C.Policy();self.sample(p,.125,114.6,.066)
  self.assertEqual(self.sample(p,.0625,58,.006),(.0625,1,1))
  probe=self.sample(p,.0625,58,.006)[0];self.assertEqual(probe,.078125)
  # A failed probe goes back to qualified safe data; next search is smaller.
  self.assertEqual(self.sample(p,probe,60,.02),(.0625,1,1))
  self.sample(p,.0625,58,.006)
  next_probe=self.sample(p,.0625,58,.006)[0]
  self.assertGreater(next_probe,.0625);self.assertLess(next_probe,probe)
  p=C.Policy();self.sample(p,.125,114.6,.066)
  self.assertEqual(self.sample(p,.062499,58,.006),(.062499,1,1))
  self.assertGreater(self.sample(p,.062499,58,.006)[0],.062499)
 def test_clip_state_scoped_to_ordinary_gain_and_mode(self):
  p=C.Policy();self.sample(p,.125,114.6,.066);self.sample(p,.0625,58,.006)
  before=(p.clip_limit,p.clip_bad)
  self.sample(p,10,0,0,kind='sqm')
  self.assertEqual((p.clip_limit,p.clip_bad),before)
  for _ in range(3):self.assertEqual(self.sample(p,.0625,58,.006),(.0625,1,1))
  self.sample(p,.0625,40,0,epoch=2,mode='night')
  self.assertIsNone(p.clip_bad)
  self.assertGreater(self.sample(p,.0625,40,0,epoch=2,mode='night')[0],.0625)
  self.sample(p,.125,100,.02,epoch=2,mode='night')
  self.assertIsNotNone(p.clip_bad)
  self.sample(p,.0625,45,0,epoch=2,mode='night',gain=3)
  self.assertIsNone(p.clip_limit);self.assertIsNone(p.clip_bad)

class ClippingRecoveryRegression(unittest.TestCase):
 """Small closed-loop policy checks; response functions are explicit fakes."""
 def run_frames(self,p,e,response,count,mode='night',gain=1,recorded_day_target=True):
  out=[]
  for _ in range(count):
   a,clip=response(e)
   c=(clipping_command if recorded_day_target else command)(e,gain,mode=mode)
   result=p.decide(c,a,dict(RAW,clipped=clip>=.01,clip_fraction=clip))
   out.append((e,a,clip,result[0],p.status));e=result[0]
   self.assertLessEqual(e,15);self.assertGreaterEqual(e,.000001)
   self.assertEqual(result[1:],(gain,1))
   if p.status == 'clipping recovery: bounded exposure probe':
    actual=out[-1][0]
    self.assertLessEqual(result[0],max(actual*1.25,actual+.000001)+.00000051)
  return e,out
 def test_steady_dark_recovers_after_recorded_flash(self):
  p=C.Policy()
  # Exact isolated event and first post-event safe values from the run.
  e=p.decide(command(9.375,14),241.982024,dict(RAW,clipped=True,clip_fraction=.986577))[0]
  self.assertEqual(e,4.6875)
  # Local response model uses observed 4.6875s/26.707 and pre-flash
  # 9.375s/52.553 values. It is not a counterfactual camera measurement.
  response=lambda e:(26.707+(e-4.6875)*(52.553-26.707)/4.6875,0.00004)
  e,out=self.run_frames(p,e,response,24,mode='night',gain=14,recorded_day_target=False)
  self.assertGreater(e,9.375)
  self.assertTrue(p.stable)
  self.assertTrue(all(x[3]>=x[0] for x in out))
 def test_static_boundary_closes_without_repeated_halving(self):
  p=C.Policy();e=p.decide(clipping_command(.125),114.608,dict(RAW,clipped=True,clip_fraction=.066192))[0]
  response=lambda e:(800*e,0.02 if e>.075 else 0.001)
  e,out=self.run_frames(p,e,response,100)
  self.assertLessEqual(e,.075);self.assertGreater(e,.07)
  self.assertEqual(len(set(x[0] for x in out[-40:])),1)
  self.assertTrue(all(x[3]>.5*x[0] for x in out))
  self.assertIn('clipping-limited',p.status)
  self.assertFalse(p.stable)
 def test_small_clipping_spike_uses_previous_safe_setting(self):
  p=C.Policy();e=p.decide(clipping_command(.125),114.608,dict(RAW,clipped=True,clip_fraction=.066192))[0]
  response=lambda e:(800*e,.02 if e>.075 else .001)
  e,_=self.run_frames(p,e,response,50)
  old=e
  proposal=p.decide(clipping_command(e),800*e,dict(RAW,clipped=True,clip_fraction=.0102))
  self.assertGreater(proposal[0],old*.8)
  e,out=self.run_frames(p,proposal[0],response,60)
  self.assertGreater(e,.07);self.assertLessEqual(e,.075)
  self.assertEqual(len(set(x[0] for x in out[-20:])),1)
 def test_changing_sky_requalifies_boundary(self):
  p=C.Policy();e=p.decide(clipping_command(.125),114.608,dict(RAW,clipped=True,clip_fraction=.066192))[0]
  e,_=self.run_frames(p,e,lambda e:(800*e,.02 if e>.075 else .006),40)
  old=e
  e,out=self.run_frames(p,e,lambda e:(500*e,.02 if e>.12 else .001),60)
  self.assertGreater(e,old*1.4);self.assertLessEqual(e,.12)
  self.assertEqual(len(set(x[0] for x in out[-20:])),1)
  e,out=self.run_frames(p,e,lambda e:(1500*e,.02 if e>.04 else .001),60)
  self.assertLessEqual(e,.04);self.assertGreater(e,.035)
  self.assertEqual(len(set(x[0] for x in out[-20:])),1)

class FitsRepresentationRegression(unittest.TestCase):
 def gate(self,e):
  g=C.FrameGate(CONFIG,Queue(),[0,0]);g.set_mode('night');c=g.start(e,1,1,'normal');g.property('CCD_EXPOSURE',{'CCD_EXPOSURE_VALUE':e});return g,c
 def test_preserved_native_header(self):
  path=Path(__file__).parent/'fixtures/qhy-failed-feedback-header.txt'
  self.assertTrue(path.is_file())
  g,c=self.gate(10.002973)
  # Recreate the original request boundary with selected original header cards.
  # Pixels are deterministic synthetic data; original native evidence stays external.
  g.sent_wall=datetime(2026,10,30,17,17,14,tzinfo=timezone.utc).timestamp()
  with frame(c) as h:
   h[0].header.update(fits.Header.fromtextfile(path))
   self.assertEqual(h[0].header['EXPTIME'],10.002970)
   cmd,raw=g.frame(h)
  self.assertEqual(cmd['exposure'],10.002973);self.assertTrue(raw['valid'])
 def test_scientific_header_precision_and_strict_rejections(self):
  for e in (.000123,.123456,1.234567,9.999999,10.002973,14.999999,15.):
   g,c=self.gate(e);h=frame(c);h[0].header['EXPTIME']=float(format(e,'.6E'));g.frame(h)
  for key,value in [('EXPTIME',10.002983),('EXPTIME',10.003973),('GAIN',2.),('XBINNING',2),('BAYERPAT','RGGB'),('DATE-OBS','2020-01-01T00:00:00')]:
   with self.subTest(key=key,value=value):
    g,c=self.gate(10.002973);h=frame(c);h[0].header[key]=value
    with self.assertRaises(C.ControlError):g.frame(h)
  g,c=self.gate(10.002973);h=frame(c);h[0].header['EXPTIME']=10.002970;g.frame(h)
  with self.assertRaises(C.ControlError):g.frame(h)

if __name__=='__main__':unittest.main()
