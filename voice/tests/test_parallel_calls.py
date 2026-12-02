import asyncio
import audioop
import base64
from collections import defaultdict
from contextlib import AsyncExitStack
from dataclasses import replace
import struct
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, ClientTimeout, TCPConnector, web
from aiohttp.test_utils import TestServer

from core_client import CoreClient
import realtime_bridge as bridge
from rtp import FRAME_BYTES, FRAME_MS, RtpSender, parse_rtp


CALLS = 40
FRAMES_PER_TURN = 16
GREETING = 'Здравствуйте, это тестовое приветствие.'


def alaw_sample(sample):
    return audioop.lin2alaw(struct.pack('<h', sample), 2)


class MediaPeer(asyncio.DatagramProtocol):
    def __init__(self):
        self.received = set()

    def datagram_received(self, data, addr):
        _, audio = parse_rtp(data)
        self.received.add(audio[:1])


class ParallelCallTest(unittest.IsolatedAsyncioTestCase):
    async def test_forty_simultaneous_calls_keep_media_and_transcripts_separate(self):
        loop = asyncio.get_running_loop()
        application = web.Application()
        application.router.add_post('/ari/{endpoint:.*}', self.asterisk_post)
        application.router.add_get('/ari/channels/{media_id}/variable', self.asterisk_variable)
        application.router.add_delete('/ari/{endpoint:.*}', self.asterisk_delete)
        application.router.add_post('/internal/voice/{action}', self.voice_backend)
        application.router.add_post('/api/v1/voice/caller-lookup', self.caller_lookup)
        application.router.add_post('/api/v1/voice/calls', self.core_start)
        application.router.add_post('/api/v1/voice/calls/{call_id}/{action}', self.core_call)
        application.router.add_get('/realtime', self.yandex)

        self.enterContext(self.assertLogs('iris', level='INFO'))
        self.peers = {}
        self.media = {}
        self.core_messages = defaultdict(list)
        self.core_finished = {}
        self.voice_sessions = set()
        self.bridges = set()
        self.active_websockets = 0
        self.peak_websockets = 0
        self.input_markers = {}
        self.output_samples = {}
        self.websockets_closed = asyncio.Event()

        channels = [f'fixture-{number}' for number in range(CALLS)]
        # Select distinct values after A-law quantization for every caller and every reply.
        samples = [index * 64 for index in range(-CALLS // 2, CALLS // 2 + 1) if index]
        for channel, sample in zip(channels, samples, strict=True):
            marker = alaw_sample(sample)
            self.assertNotIn(marker, self.input_markers)
            self.input_markers[marker] = channel
            self.output_samples[channel] = -sample
            transport, protocol = await loop.create_datagram_endpoint(MediaPeer, local_addr=('127.0.0.1', 0))
            self.addCleanup(transport.close)
            self.peers[channel] = (transport, protocol, marker)
        self.assertEqual(len(self.peers), CALLS)

        server = TestServer(application)
        async with (
            AsyncExitStack() as fixtures,
            ClientSession(connector=TCPConnector(limit=10), timeout=ClientTimeout(total=5)) as control_http,
            ClientSession(connector=TCPConnector(limit=CALLS), timeout=ClientTimeout(total=5)) as yandex_http,
        ):
            fixtures.push_async_callback(server.close)
            await server.start_server(access_log=None)
            root = str(server.make_url('/')).rstrip('/')
            settings = replace(bridge.settings, ari_url=root + '/ari')
            core = CoreClient(control_http, root, 'fixture-token')
            ari = self.ari = bridge.Ari(control_http, control_http, core, yandex_http=yandex_http)
            with (
                patch.object(bridge, 'settings', settings),
                patch.object(bridge, 'REALTIME_URL', str(server.make_url('/realtime'))),
                patch('call_context.BACKEND_URL', root + '/internal/voice'),
            ):
                for channel in channels:
                    await ari.on_event({'type': 'StasisStart', 'channel': {'id': channel}})
                jobs = tuple(ari.jobs.values())
                async with AsyncExitStack() as active_calls, asyncio.timeout(12):
                    active_calls.push_async_callback(self.stop_calls, ari, channels, jobs)
                    await self.wait_until(lambda: all(
                        call.core_active and call.core_active.done() and ("assistant", GREETING) in self.core_messages[channel]
                        for channel, call in ari.calls.items()
                    ) and len(ari.calls) == CALLS)
                    self.assertEqual(self.peak_websockets, CALLS)
                    self.assertEqual(self.active_websockets, CALLS)
                    self.assertEqual(await core.lookup_caller('+70000000001'), {'status': 'unknown'})
                    await self.send_overlapping_turns(channels, ari)
                    await self.wait_until(lambda: all(len(self.core_messages[channel]) == 3 for channel in channels))
                    for channel in channels:
                        self.assertEqual(self.core_messages[channel], [
                            ('assistant', GREETING), ('customer', f'Вопрос {channel}'), ('assistant', f'Ответ {channel}'),
                        ])
                        expected_audio = alaw_sample(self.output_samples[channel])
                        self.assertEqual(self.peers[channel][1].received, {alaw_sample(0), alaw_sample(100), expected_audio})
                    calls = tuple(ari.calls.values())
                    await active_calls.aclose()
                    await self.websockets_closed.wait()
                    self.assertEqual(self.core_finished, dict.fromkeys(channels, 'completed'))
                    self.assertFalse(ari.jobs or ari.calls or ari.media or self.bridges or self.media or self.voice_sessions)
                    for call in calls:
                        self.assertTrue(call.transport.is_closing())
                        self.assertTrue(call.ws.closed)
                        self.assertTrue(all(task.done() for task in call.tasks))

    async def stop_calls(self, ari, channels, jobs):
        for channel in channels:
            await ari.on_event({'type': 'StasisEnd', 'channel': {'id': channel}})
        async with asyncio.timeout(10):
            await asyncio.gather(*jobs)

    async def wait_until(self, ready):
        while not ready():
            await asyncio.sleep(0.005)

    async def send_overlapping_turns(self, channels, ari):
        senders = {channel: RtpSender() for channel in channels}
        for _ in range(FRAMES_PER_TURN):
            for channel in channels:
                transport, _, marker = self.peers[channel]
                dest = ari.calls[channel].transport.get_extra_info('sockname')
                transport.sendto(senders[channel].packet(marker * FRAME_BYTES), dest)
            await asyncio.sleep(FRAME_MS / 1000)

    async def asterisk_post(self, request):
        endpoint = request.match_info['endpoint']
        if endpoint == 'bridges':
            bridge_id = f'bridge-{len(self.bridges)}'
            self.bridges.add(bridge_id)
            return web.json_response({'id': bridge_id})
        if endpoint == 'channels/externalMedia':
            self.media[request.query['channelId']] = request.query['external_host']
            return web.json_response({'id': request.query['channelId']})
        return web.Response(status=204)

    async def asterisk_variable(self, request):
        if request.query['variable'] == 'UNICASTRTP_LOCAL_ADDRESS':
            return web.json_response({'value': '127.0.0.1'})
        local_endpoint = self.media[request.match_info['media_id']]
        channel = next(channel for channel, call in self.ari.calls.items()
                       if call.transport.get_extra_info('sockname')[1] == int(local_endpoint.split(':')[1]))
        peer = self.peers[channel][0].get_extra_info('sockname')
        return web.json_response({'value': str(peer[1])})

    async def asterisk_delete(self, request):
        endpoint = request.match_info['endpoint']
        kind, resource = endpoint.split('/', 1)
        if kind == 'bridges':
            self.bridges.discard(resource)
        else:
            self.media.pop(resource, None)
        return web.Response(status=204)

    async def voice_backend(self, request):
        action = request.match_info['action']
        call_id = (await request.json())['call_id']
        if action == 'start':
            self.voice_sessions.add(call_id)
        elif action == 'end':
            self.voice_sessions.discard(call_id)
        return web.json_response({'status': 'ok'})

    async def caller_lookup(self, request):
        return web.json_response({'status': 'unknown'})

    async def core_start(self, request):
        channel = (await request.json())['provider_call_id'].split(':', 1)[1]
        return web.json_response({'id': channel})

    async def core_call(self, request):
        channel = request.match_info['call_id']
        if request.match_info['action'] == 'messages':
            body = await request.json()
            self.core_messages[channel].append((body['speaker'], body['text']))
        elif request.match_info['action'] == 'finish':
            self.core_finished[channel] = (await request.json())['status']
        return web.json_response({'status': 'active'})

    async def yandex(self, request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.active_websockets += 1
        self.peak_websockets = max(self.peak_websockets, self.active_websockets)
        frames = 0
        try:
            async for message in socket:
                event = message.json()
                kind = event['type']
                if kind == 'session.update':
                    await socket.send_json({'type': 'session.updated', 'session': {'instructions': 'Fixture', **event['session']}})
                elif kind == 'response.create':
                    await self.voice_reply(socket, 'greeting', GREETING, 100)
                elif kind == 'input_audio_buffer.append':
                    frames += 1
                    if frames == FRAMES_PER_TURN:
                        pcm = base64.b64decode(event['audio'])
                        channel = self.input_markers[alaw_sample(struct.unpack_from('<h', pcm)[0])]
                        await socket.send_json({'type': 'input_audio_buffer.speech_started', 'item_id': 'speech'})
                        await socket.send_json({
                            'type': 'conversation.item.input_audio_transcription.completed',
                            'item_id': 'speech', 'transcript': f'Вопрос {channel}',
                        })
                        await self.voice_reply(socket, 'reply', f'Ответ {channel}', self.output_samples[channel])
        finally:
            self.active_websockets -= 1
            if self.active_websockets == 0:
                self.websockets_closed.set()
        return socket

    async def voice_reply(self, socket, response_id, transcript, sample):
        await socket.send_json({'type': 'response.created', 'response': {'id': response_id}})
        audio = base64.b64encode(struct.pack('<h', sample) * 640).decode('ascii')
        await socket.send_json({
            'type': 'response.output_audio.delta', 'response_id': response_id, 'item_id': f'{response_id}-audio', 'delta': audio,
        })
        await socket.send_json({
            'type': 'response.output_audio_transcript.done', 'response_id': response_id, 'transcript': transcript,
        })
        await socket.send_json({'type': 'response.done', 'response': {'id': response_id, 'status': 'completed'}})
