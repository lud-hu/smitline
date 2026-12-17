#!/usr/bin/env python3
"""Exercise real ARI/chan_websocket locally, without SIP, OpenAI, or a phone call.

For the disposable sidecar in docker/fritzbox/ci.example.yml only. This creates
and bridges two WebSocket channels, checks audio in both directions and actual
playout acknowledgements, then checks all created resources have been removed.
"""
import asyncio
import json
import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import aiohttp


async def smoke():
    origin = os.environ.get('SMITLINE_ASTERISK_ARI_URL', 'http://127.0.0.1:8088/ari').rstrip('/')
    parsed = urlsplit(origin)
    if parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('This disposable smoke test only runs against loopback')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('Credentials must not be embedded in the ARI URL')
    password = os.environ['SMITLINE_ASTERISK_ARI_PASSWORD']
    auth = aiohttp.BasicAuth(os.environ.get('SMITLINE_ASTERISK_ARI_USERNAME', 'smitline'), password)
    app = 'smitline-smoke-' + uuid.uuid4().hex
    bridge = app + '-bridge'
    channels = [app + '-a', app + '-b']
    websockets = []
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(auth=auth, timeout=timeout) as http:
        async def request(method, path, *, missing_ok=False, **params):
            async with http.request(method, origin + '/' + path, params=params,
                                    allow_redirects=False) as response:
                if missing_ok and response.status == 404:
                    return None
                if response.status >= 300:
                    raise RuntimeError(f'ARI smoke request failed: {method} {path}: HTTP {response.status}')
                return await response.json() if response.content_type == 'application/json' else None

        def ws_url(path):
            return urlunsplit(('wss' if parsed.scheme == 'https' else 'ws', parsed.netloc, path, '', ''))

        async def next_event(ws, expected):
            async with asyncio.timeout(5):
                async for message in ws:
                    if message.type == aiohttp.WSMsgType.TEXT:
                        event = json.loads(message.data)
                        if event.get('event') == expected:
                            return event
                    elif message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                          aiohttp.WSMsgType.ERROR):
                        break
            raise AssertionError('Expected media event: ' + expected)

        # Must subscribe first, or Asterisk rejects channels entering Stasis.
        events = await http.ws_connect(ws_url(parsed.path + '/events'), params={'app': app})
        try:
            info = await request('GET', 'asterisk/info')
            assert isinstance(info, dict), 'ARI did not return system information'
            print('Asterisk:', info['system']['version'])
            await request('POST', 'bridges/' + bridge, type='mixing,proxy_media')
            for channel in channels:
                created = await request('POST', 'channels/externalMedia', channelId=channel,
                                        app=app, transport='websocket', encapsulation='none',
                                        external_host='INCOMING', connection_type='server',
                                        format='ulaw', transport_data='f(json)')
                assert isinstance(created, dict), 'ARI did not return the media channel'
                connection = (created.get('channelvars') or {}).get('MEDIA_WEBSOCKET_CONNECTION_ID')
                if not connection:
                    variable = await request('GET', 'channels/' + channel + '/variable',
                                             variable='MEDIA_WEBSOCKET_CONNECTION_ID')
                    assert isinstance(variable, dict), 'ARI did not return the media connection ID'
                    connection = variable['value']
                media = await http.ws_connect(ws_url('/media/' + connection), protocols=('media',))
                websockets.append(media)
                started = await next_event(media, 'MEDIA_START')
                assert started['format'] == 'ulaw' and started['optimal_frame_size'] == 160, started
                # The media connection answers the channel; wait for its ARI StasisStart
                # before adding it. The HTTP answer may precede the event delivery.
                async with asyncio.timeout(5):
                    async for message in events:
                        if message.type == aiohttp.WSMsgType.TEXT:
                            event = json.loads(message.data)
                            if event.get('type') == 'StasisStart' and event['channel']['id'] == channel:
                                break
                        elif message.type != aiohttp.WSMsgType.BINARY:
                            raise AssertionError('ARI events closed before StasisStart')
                await request('POST', 'bridges/' + bridge + '/addChannel', channel=channel)
            # Non-silent mu-law fixtures are sent through real Asterisk framing and
            # bridging, not echoed by a fake server. Repeat in the reverse direction.
            for source, sink in ((websockets[0], websockets[1]), (websockets[1], websockets[0])):
                await source.send_bytes(bytes([0x00, 0x80]) * 400)
                await source.send_json({'command': 'MARK_MEDIA', 'correlation_id': 'played'})
                heard = False
                async with asyncio.timeout(5):
                    async for message in sink:
                        if message.type == aiohttp.WSMsgType.BINARY and any(
                                value not in (0x7f, 0xff) for value in message.data):
                            heard = True
                            break
                assert heard, 'No non-silent audio reached the peer channel'
                ack = await next_event(source, 'MEDIA_MARK_PROCESSED')
                assert ack.get('correlation_id') == 'played', ack
                await source.send_json({'command': 'FLUSH_MEDIA'})
            # Verify flushing a genuinely nonempty, paused queue. Merely sending
            # FLUSH_MEDIA after a played mark would test no interruption behavior.
            source = websockets[0]
            await source.send_json({'command': 'PAUSE_MEDIA'})
            await source.send_bytes(bytes([0x00, 0x80]) * 4000)  # 50 pending 20ms frames
            await source.send_json({'command': 'GET_STATUS'})
            queued = await next_event(source, 'STATUS')
            assert queued.get('media_paused') and queued.get('queue_length', 0) >= 40, queued
            await source.send_json({'command': 'FLUSH_MEDIA'})
            await source.send_json({'command': 'GET_STATUS'})
            flushed = await next_event(source, 'STATUS')
            assert flushed.get('queue_length') == 0 and not flushed.get('media_paused'), flushed
            await source.send_bytes(bytes([0x00, 0x80]) * 80)
            await source.send_json({'command': 'MARK_MEDIA', 'correlation_id': 'after-flush'})
            ack = await next_event(source, 'MEDIA_MARK_PROCESSED')
            assert ack.get('correlation_id') == 'after-flush', ack
            print('PASS: two-way ulaw audio, MEDIA_START, playout marks and pending-media flush')
        finally:
            for ws in websockets:
                await ws.close()
            for channel in channels:
                await request('DELETE', 'channels/' + channel, missing_ok=True)
            await request('DELETE', 'bridges/' + bridge, missing_ok=True)
            await events.close()
        for channel in channels:
            assert await request('GET', 'channels/' + channel, missing_ok=True) is None
        assert await request('GET', 'bridges/' + bridge, missing_ok=True) is None
        print('PASS: all smoke channels and the bridge removed')


if __name__ == '__main__':
    asyncio.run(smoke())
