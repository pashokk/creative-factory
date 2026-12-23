import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from types import SimpleNamespace
from PIL import Image, ImageChops

from creative_factory import destinations, naming, pipeline as p, packshot, registry


class Variations(unittest.TestCase):
    def test_lg_and_manual(self):
        game = 'Lemon or Gem (Car Flipper)'
        cache = {'LO':game.lower()}
        self.assertEqual(naming.assign_prefix(game,cache),'LG')
        self.assertEqual(naming.assign_prefix(game,cache,'cf'),'CF')
        with tempfile.TemporaryDirectory() as d:
            reg = registry.Registry(d+'/reg')
            self.assertEqual(reg.reserve(game,None,7),('LG',7))
            with self.assertRaises(ValueError):
                reg.reserve(game,None,7)

    def setUp(self):
        self.drive = Mock()
        tree = {'g':[('year','2025')], 'year':[('creatives','Creatives')],
                'creatives':[('v','Videos')], 'v':[('folder','LG[009]_Test_(01.01.25)')],
                'folder':[('a','LG009_v1_9x16_35s_EN.mp4'),('b','LG009_v3_4x5_35s_EN.mp4')]}
        self.drive.children.side_effect=lambda k,**kw:[dict(id=i,name=n) for i,n in tree.get(k,[])]
        self.drive.find_child.return_value=None
        self.drive.upload.return_value={'id':'file'}
        self.drive.download.return_value='footage'

    def test_game_scope(self):
        self.assertEqual(destinations.resolve(self.drive,'g','folder')['next_version'],4)
        with self.assertRaises(ValueError):
            destinations.resolve(self.drive,'other','folder')

    def test_append_without_reserving_or_replacing(self):
        spec=p.JobSpec('g','Game','Test','src','logo',destination_id='folder',angles=[
            dict(name='A',trim_len=30),dict(name='B',trim_len=30)],packshots={'1':{},'2':{}})
        reg=Mock()
        with tempfile.TemporaryDirectory() as d, patch.object(p,'build_audio',return_value=([],[])), \
                patch.object(p,'render_gameplay'),patch.object(packshot,'render_preview'), \
                patch.object(p.qa,'probe',return_value=SimpleNamespace(duration_s=35,size_bytes=1)), \
                patch.object(p.qa,'run_checks',return_value=SimpleNamespace(ok=True,problems=[])), \
                patch.object(p,'render_ratio',side_effect=lambda *a: Path(a[5]).touch()):
            result=p.run_angles_job(spec,self.drive,reg,d,lambda _:None)
            self.assertEqual([f['version'] for f in result['files']],[4,4,5,5])
            self.assertTrue(result['files'][0]['name'].startswith('LG009_v4_'))
            self.assertEqual(result['folder_id'],'folder')
            reg.reserve.assert_not_called()
            self.drive.ensure_folder.assert_not_called()
            spec.first_version=3
            with self.assertRaisesRegex(ValueError,'already taken'):
                p.run_angles_job(spec,self.drive,reg,d,lambda _:None)

    def test_batch_version_limit(self):
        spec = p.JobSpec("g","Game","Test","src","logo",destination_id="folder",
                         angle_count=2, angles=[dict(name="A"),dict(name="B")])
        for first in (1, 98, 99, 100, 0):
            spec.first_version = first
            self.assertEqual("Choose versions within v1–v99" in p.validate(spec), first not in (1,98))

    def test_dense(self):
        starts=p.dense_starts([3]*6,4,30)
        self.assertAlmostEqual(starts[0],4.3)
        self.assertLess(30-starts[-1]-3,2.5)
        with self.assertRaisesRegex(ValueError,'too short'):
            p.dense_starts([2,3],4,30)
        with self.assertRaisesRegex(ValueError,'packshot'):
            p.dense_starts([15,15],4,30)

    def test_branding_bounds(self):
        for r,(w,h) in p.RATIOS.items():
            spec=packshot.new_spec(title='W'*40,tagline='W'*70,cta='W'*20)
            im=packshot.render_image(spec,w,h,r)
            bounds=ImageChops.difference(im,Image.new('RGB',im.size,im.getpixel((0,0)))).getbbox()
            safe={'9x16':(48,288,888,1248),'16x9':(38,166,1768,743),'4x5':(48,203,888,862)}[r]
            l,t,x,y=safe
            self.assertTrue(bounds[0]>=l and bounds[1]>=t and bounds[2]<=x and bounds[3]<=y,(r,bounds))
