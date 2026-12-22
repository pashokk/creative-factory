import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from creative_factory import magnific as m, pipeline as p


class IntroTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.service = m.Intros(folder)
        self.api = self.enterContext(patch.object(m, 'request'))
        self.quote = {"meta": {"credits": 360}}
        self.api.return_value = self.quote
        self.key = self.service.quote('me', 'game', 'Diving into a bubble', '1080p')['id']

    def test_payload(self):
        url, payload = self.api.call_args.args
        self.assertTrue(url.endswith('kling-30?dry_run=true'))
        self.assertEqual(payload, dict(prompt='Diving into a bubble' + m.GUARD, duration=4, aspect_ratio='9:16',
                                       resolution='1080p', with_sound_effects=False))

    def test_changed_price_and_owner(self):
        self.api.return_value = {"meta": {"credits": 450}}
        for user in ('other', 'me'):
            with self.assertRaises(HTTPException):
                self.service.submit(user, self.key)
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.service.get('me', self.key)['status'], 'quoted')

    def test_unknown_submission_never_resubmitted(self):
        self.api.side_effect = [self.quote, TimeoutError()]
        with self.assertRaises(HTTPException):
            self.service.submit('me', self.key)
        self.assertEqual(self.service.submit('me', self.key)['status'], 'unknown')
        self.assertEqual(self.api.call_count, 3)

    def test_pay_once_and_save_once(self):
        self.api.side_effect = [self.quote, {"data": [{"creation_id":"test1"}]},
                                {"data": {"status":"completed", "url":"https://example.com"}}]
        for _ in range(2):
            self.assertEqual(self.service.submit('me', self.key)['status'], 'processing')
        upload = Mock(return_value="drive1")
        with self.assertRaises(HTTPException):
            self.service.approve('me', self.key, upload)
        with patch.object(m, 'download', side_effect=lambda url, path: path.touch()):
            self.assertEqual(self.service.poll('me', self.key)['status'], 'ready')
        for _ in range(2):
            self.assertEqual(self.service.approve('me', self.key, upload)['drive_id'], 'drive1')
        upload.assert_called_once()
        self.assertEqual(self.api.call_count, 4)

    def test_disabled_and_restricted(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(m.enabled('me'))
            os.environ.update(MAGNIFIC_API_KEY='fake', MAGNIFIC_USERS='Me, colleague')
            self.assertTrue(m.enabled('me'))
            self.assertFalse(m.enabled('other'))

    def test_intro_speech_moves_only_overlapping_lines(self):
        spec = p.JobSpec('id','game','concept','capture','logo', soft_launch=True,
                         intro_voice='Intro', lines=[dict(text='Play', start=0.3),dict(text='End', start=10)])
        with patch.object(p, '_duration', return_value=4.5), patch.object(p, '_run'), \
             patch.object(p.elevenlabs, 'speech_with_timestamps', return_value=[('word', 0, 0.4)]):
            _, words = p.build_audio(spec,'.',35,'ignored',lambda _:None)
        self.assertEqual([round(w[1],2) for w in words], [0.25,5.05,14.0])
        self.assertEqual(len(spec.lines), 2)

    def test_frame_then_motion(self):
        key = self.service.quote('me','game','fish','1080p','gpt-2')['id']
        self.assertEqual(self.api.call_args.args[0], '/images/generate/gpt-2?dry_run=true')
        self.service.update(key, 'ready', remote='frame1')
        with self.assertRaises(HTTPException):
            self.service.approve('me',key,Mock())
        for user, game in [('other','game'), ('me','other')]:
            with self.assertRaises(HTTPException):
                self.service.quote(user,game,'pan','720p','kling-30',key)
        model = 'grok-imagine-video-1-5'
        q = self.service.quote('me','game','pan','720p',model,key)
        path, body = self.api.call_args.args
        self.assertEqual(body['references'][0]['creation_id'], 'frame1')
        self.api.side_effect = [self.quote, {'data':[{'creation_id':'take'}]}]
        self.service.submit('me', q['id'])
        self.assertEqual(self.api.call_args.args, ('/videos/generate/'+model, body))

    def test_unknown_model(self):
        with self.assertRaises(HTTPException):
            self.service.quote('me','game','pan','720p','../foo')
        self.assertEqual(self.api.call_count, 1)
