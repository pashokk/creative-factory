import unittest
import subprocess
from creative_factory import effects


class Camera(unittest.TestCase):
    def test_zoom_and_return(self):
        edits = [dict(type="zoom", start=.2, end=1.8, x=.25, y=.6, scale=1.3)]
        graph = effects.build_filter(edits, 160, 240, 10)
        data = subprocess.check_output(["ffmpeg","-loglevel","error","-f","lavfi","-i",
            "smptebars=s=160x240:r=10:d=2","-filter_complex",graph,"-map","[vout]",
            "-pix_fmt","gray","-f","rawvideo","-"])
        n = 160*240
        self.assertEqual(len(data), n*20)
        self.assertEqual(data[:n], data[-n:])
        self.assertNotEqual(data[:n], data[10*n:11*n])
        with self.assertRaises(ValueError):
            effects.validate([dict(edits[0], x=99)])
