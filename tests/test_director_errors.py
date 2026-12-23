import io
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

from creative_factory import analysis as a


class DirectorErrors(unittest.TestCase):
    @patch('urllib.request.urlopen')
    def test_workspace_sent_only_to_claude(self, send):
        for provider, workspace, expected in [('anthropic', ' ws ', 'ws'), ('openai', 'ws', None),
                                               ('anthropic', '', None)]:
            with patch.dict(os.environ, ANTHROPIC_WORKSPACE_ID=workspace):
                send.return_value.__enter__.return_value = io.BytesIO(b'{}')
                a._post({}, 'test', provider)
                headers = dict(send.call_args.args[0].header_items())
                self.assertEqual(headers.get('Anthropic-workspace-id'), expected)

    @patch('urllib.request.urlopen')
    def test_billing_is_distinct_from_rate_limits(self, send):
        for provider, status, msg, hint in [
            ('anthropic', 400, 'include anthropic-workspace-id', 'ANTHROPIC_WORKSPACE_ID'),
            ('openai', 429, 'You have no credits remaining', 'billing'),
            ('openai', 429, 'rate limited', 'rate limited'),
        ]:
            body = json.dumps({'error': {'message': msg}}).encode()
            send.side_effect = urllib.error.HTTPError('url', status, '', {}, io.BytesIO(body))
            with self.assertRaisesRegex(a.AnalysisError, hint):
                a._post({}, 'test', provider)

    @patch.object(a, 'sample_frames', return_value=[])
    def test_remote_limit(self, frames):
        for raw in ['data: {"type":"error","error_type":"MaxTokensReachedException"}',
                    json.dumps({'output': 'STATE: Needs-Info\nNot done: model call failed: MaxTokensReachedException'})]:
            with self.assertRaisesRegex(a.AnalysisError, 'MAX_TOKENS'):
                a.suggest('v', '.', 'game', '', 30, prov='agentcore', post=lambda *_: {'raw': raw})
