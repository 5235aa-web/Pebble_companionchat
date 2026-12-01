# -*- coding: utf-8 -*-
"""Character prompt assembly and the provider helpers around it."""

import shutil
import tempfile
import unittest
from pathlib import Path

from backend import companion, companion_db, world_book_db


class LocalUrlTest(unittest.TestCase):
    def test_loopback_names_are_local(self):
        for url in ('http://localhost:11434', 'http://127.0.0.1:8080', 'http://0.0.0.0:8000'):
            self.assertTrue(companion._is_local_base_url(url), url)

    def test_remote_hosts_are_not_local(self):
        self.assertFalse(companion._is_local_base_url('https://api.openai.com/v1'))

    def test_missing_url_is_not_local(self):
        self.assertFalse(companion._is_local_base_url(None))
        self.assertFalse(companion._is_local_base_url(''))


class AudioRejectionTest(unittest.TestCase):
    """A refused input_audio block has to be recognised so the retry can drop it.

    Nothing decides up front whether a provider takes audio: the first request
    carries it, and a refusal teaches the client to send text only. Getting this
    predicate wrong either loses the turn (refusal treated as a normal error) or
    burns a round trip on every message.
    """

    def test_deepseek_refusal_is_recognised(self):
        chunk = {
            'type': 'error',
            'message': (
                'HTTP 422: {"error":{"message":"Failed to deserialize the JSON body into '
                'the target type: messages[31]: unknown variant `input_audio`, expected '
                'one of `text`, `image_url`, `file`"}}'
            ),
        }
        self.assertTrue(companion._is_audio_rejection(chunk))

    def test_other_wording_is_recognised(self):
        for message in (
            'unsupported content type: input_audio',
            'invalid content: audio block not supported',
            'the model does not support audio input',
        ):
            self.assertTrue(
                companion._is_audio_rejection({'type': 'error', 'message': message}), message
            )

    def test_unrelated_errors_are_left_alone(self):
        for message in (
            'HTTP 401: invalid api key',
            'unknown variant `foo`, expected one of `text`',
            'context length exceeded',
            '',
        ):
            self.assertFalse(
                companion._is_audio_rejection({'type': 'error', 'message': message}), message
            )

    def test_only_error_chunks_count(self):
        self.assertFalse(companion._is_audio_rejection(None))
        self.assertFalse(companion._is_audio_rejection({'type': 'content', 'content': 'hi'}))

    def test_strip_keeps_the_transcript(self):
        messages = [
            {'role': 'system', 'content': 'sys'},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': '你好'},
                {'type': 'input_audio', 'input_audio': {'data': 'x'}},
            ]},
        ]
        out = companion._strip_audio_parts(messages)
        self.assertEqual(out[0]['content'], 'sys')
        self.assertEqual(out[1]['content'], [{'type': 'text', 'text': '你好'}])

    def test_strip_leaves_a_placeholder_when_nothing_remains(self):
        messages = [{'role': 'user', 'content': [{'type': 'input_audio', 'input_audio': {}}]}]
        out = companion._strip_audio_parts(messages)
        self.assertEqual(out[0]['content'][0]['type'], 'text')
        self.assertTrue(out[0]['content'][0]['text'])


class InPlayPayloadTest(unittest.TestCase):
    def test_shape(self):
        payload = companion._in_play_payload([
            {'id': 1, 'content': 'likes tea', 'importance': 2, 'keys': ['tea']},
        ])
        self.assertEqual(len(payload), 1)
        entry = payload[0]
        self.assertEqual(entry['id'], 1)
        self.assertEqual(entry['key'], 'tea')
        self.assertEqual(entry['label'], 'likes tea')

    def test_label_is_truncated(self):
        payload = companion._in_play_payload([{'id': 1, 'content': 'x' * 200}])
        self.assertEqual(len(payload[0]['label']), 60)

    def test_importance_is_clamped(self):
        high = companion._in_play_payload([{'id': 1, 'content': 'a', 'importance': 99}])
        low = companion._in_play_payload([{'id': 2, 'content': 'b', 'importance': 0}])
        self.assertEqual(high[0]['weight'], 1.0)
        self.assertLess(low[0]['weight'], 1.0)

    def test_garbage_importance_falls_back(self):
        payload = companion._in_play_payload([{'id': 1, 'content': 'a', 'importance': 'high'}])
        self.assertGreater(payload[0]['weight'], 0)

    def test_missing_keys_yields_an_empty_key(self):
        self.assertEqual(companion._in_play_payload([{'content': 'a'}])[0]['key'], '')


class PromptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='pebble-prompt-'))
        self._companion = companion_db.DB_PATH
        self._world = world_book_db.DB_PATH
        companion_db.DB_PATH = self.tmp / 'companions.db'
        world_book_db.DB_PATH = companion_db.DB_PATH
        companion_db.create_companion('c1', {
            'name': 'Aria',
            'description': 'a wandering bard',
            'personality': 'warm, teasing',
            'scenario': 'a harbour tavern',
        })

    def tearDown(self):
        companion_db.DB_PATH = self._companion
        world_book_db.DB_PATH = self._world
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_card_fields_are_tagged(self):
        prompt = companion.Companion('c1').build_system_prompt()
        self.assertIn('[Character]', prompt)
        self.assertIn('Aria', prompt)
        self.assertIn('[Description]', prompt)
        self.assertIn('a wandering bard', prompt)
        self.assertIn('[Personality]', prompt)
        self.assertIn('[Scenario]', prompt)

    def test_empty_card_fields_are_omitted(self):
        companion_db.create_companion('c2', {'name': 'Bare'})
        prompt = companion.Companion('c2').build_system_prompt()
        self.assertIn('[Character]', prompt)
        self.assertNotIn('[Description]', prompt)
        self.assertNotIn('[Personality]', prompt)

    def test_memory_out_starts_empty(self):
        memory_out = []
        companion.Companion('c1').build_system_prompt(memory_out=memory_out)
        self.assertEqual(memory_out, [])

    def test_narration_prompt_is_concise_and_tag_free(self):
        c = companion.Companion('c1')
        self.assertNotIn('third-person voice-over', c.build_system_prompt([]))

        history = [
            {'role': 'user', 'content': 'Hi', 'message_type': 'chat'},
            {'role': 'user', 'content': 'Rain taps on the window.', 'message_type': 'narration'},
        ]
        prompt = c.build_system_prompt(history)
        self.assertIn('third-person voice-over', prompt)
        self.assertIn('Your next reply must be based on that narration message.', prompt)
        self.assertNotIn('[Narration]', prompt)
        self.assertNotIn('[/Narration]', prompt)
        self.assertNotIn('For example', prompt)

        messages = c._build_messages(history)
        self.assertEqual(messages[-1]['role'], 'user')
        self.assertEqual(messages[-1]['content'], 'Narration: Rain taps on the window.')
        self.assertNotIn('[Narration]', messages[-1]['content'])


class ImageRejectionAndVideoOverloadTest(unittest.TestCase):
    def test_overload_errors_do_not_trigger_unsupported_rejection(self):
        from backend import attachment_parser as ap

        for msg in (
            'HTTP 413: Payload Too Large',
            'HTTP 400: too many image_url blocks in message',
            'HTTP 400: maximum number of images exceeded (max 10)',
            'HTTP 400: prompt is too long: 210000 tokens > 131072 maximum context',
        ):
            chunk = {'type': 'error', 'message': msg}
            self.assertTrue(ap.is_image_overload_rejection(chunk), msg)
            self.assertFalse(ap.is_image_unsupported_rejection(chunk), msg)

    def test_true_unsupported_errors_recognised(self):
        from backend import attachment_parser as ap

        for msg in (
            'HTTP 400: this model does not support image input',
            'HTTP 422: unknown variant `image_url`, expected `text`',
            'HTTP 400: invalid content: expected a string',
        ):
            chunk = {'type': 'error', 'message': msg}
            self.assertTrue(ap.is_image_unsupported_rejection(chunk), msg)
            self.assertFalse(ap.is_image_overload_rejection(chunk), msg)

    def test_video_overload_retries_with_compact_storyboard_without_blacklisting(self):
        import asyncio
        import io
        from unittest import mock
        from PIL import Image
        from backend import attachment_parser as ap

        tmp = Path(tempfile.mkdtemp(prefix='pebble_vid_retry_'))
        orig_db = companion_db.DB_PATH
        orig_wb = world_book_db.DB_PATH
        companion_db.DB_PATH = tmp / 'companions.db'
        world_book_db.DB_PATH = companion_db.DB_PATH
        try:
            companion_db.create_companion('vid_c1', {'name': 'Aria'})
            frames = []
            for i in range(60):
                buf = io.BytesIO()
                Image.new('RGB', (64, 36), (i * 4 % 255, 100, 180)).save(buf, 'JPEG')
                url = ap.save_attachment_bytes('jpg', buf.getvalue(), prefix='vf_')
                frames.append({'time': round(i * 1.5, 2), 'url': url})
            att = {
                'kind': 'video',
                'name': 'clip.mp4',
                'duration': 90.0,
                'width': 640,
                'height': 360,
                'frames': frames,
                'transcript': '',
            }
            self.addCleanup(ap.delete_video_assets, att)

            calls = []

            async def fake_stream(messages, **_kwargs):
                user_msg = [m for m in messages if m.get('role') == 'user'][-1]
                img_count = sum(
                    1
                    for p in (user_msg.get('content') if isinstance(user_msg.get('content'), list) else [])
                    if isinstance(p, dict) and p.get('type') == 'image_url'
                )
                calls.append(img_count)
                if len(calls) == 1:
                    yield {'type': 'error', 'message': 'HTTP 400: too many image_url inputs (limit 5)'}
                    return
                yield {'type': 'content', 'content': '我看到完整视频了'}

            ap.IMAGE_REJECTED.clear()
            c = companion.Companion('vid_c1')
            cfg = {
                'provider_type': 'openai',
                'api_key': 'k',
                'base_url': 'https://api.example.com/v1',
                'model': 'vision-test',
            }

            async def collect():
                out = []
                with (
                    mock.patch.object(companion, 'call_llm_stream', side_effect=fake_stream),
                    mock.patch.object(companion, 'schedule_extraction'),
                ):
                    async for ev in c.generate_response_stream('看看视频', llm_config=cfg, attachments=[att]):
                        out.append(ev)
                return out

            events = asyncio.run(collect())
            self.assertEqual(calls[0], 7)   # 60 frames in 3x3 => 7 sheets
            self.assertEqual(calls[1], 4)   # compact retry => 4 sheets of 4x4
            self.assertNotIn(('openai', 'vision-test'), ap.IMAGE_REJECTED)
            done = [e for e in events if e.get('type') == 'done']
            self.assertEqual(done[-1]['final_content'], '我看到完整视频了')
        finally:
            companion_db.DB_PATH = orig_db
            world_book_db.DB_PATH = orig_wb
            ap.IMAGE_REJECTED.clear()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
