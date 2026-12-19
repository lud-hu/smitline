"""Local HTTP/WebSocket contract tests. Never contacts a PBX or places a call."""
import asyncio
import base64
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestServer

from call_brief import CallBrief
from call_costs import call_cost
from call_hooks import DefaultCallHooks, CallRefused
from call_service import CallService, CallError
from call_store import CallStore
from asterisk_line import AsteriskLine
from test_phone import FakeLive, FakeSummarizer, brief, until


class FakeARI:
    def __init__(self):
        self.requests = []
        self.events = None
        self.media = None
        self.audio = []
        self.commands = []
        self.channels = set()
        self.bridges = set()
        self.answer = True
        self.fail_media = False
        self.bad_format = False
        self.no_media_start = False
        self.originate_gate = None
        self.mark_gate = False
        self.media_stasis_delay = 0.0
        self.no_media_stasis = False
        self.in_stasis = set()
        self.delete_failures = 0
        self.phone_delete_delay = 0.0
        self.premature_adds = 0

    async def handle(self, request):
        path = request.path
        self.requests.append((request.method, path, dict(request.query)))
        if request.headers.get('Authorization') != 'Basic ' + base64.b64encode(b'smitline:secret').decode():
            return web.Response(status=401)
        if path == '/ari/events':
            self.events = web.WebSocketResponse()
            await self.events.prepare(request)
            async for _ in self.events:
                pass
            return self.events
        if path.startswith('/media/'):
            assert self.events is not None
            self.media = web.WebSocketResponse(protocols=['media'])
            await self.media.prepare(request)
            if not self.no_media_start:
                await self.media.send_json({'event': 'MEDIA_START', 'format': 'alaw' if self.bad_format else 'ulaw',
                                            'optimal_frame_size': 160})
            # chan_websocket sends MEDIA_START before autoanswer/entering Stasis.
            await asyncio.sleep(self.media_stasis_delay)
            if not self.no_media_stasis and not self.events.closed:
                ident = next((x for x in self.channels if x.endswith('-media')), None)
                if ident:
                    self.in_stasis.add(ident)
                    await self.events.send_json({'type': 'StasisStart', 'channel': {'id': ident}})
            async for message in self.media:
                if message.type == WSMsgType.BINARY:
                    self.audio.append(message.data)
                elif message.type == WSMsgType.TEXT:
                    data = message.json()
                    self.commands.append(data)
                    if data['command'] == 'MARK_MEDIA' and not self.mark_gate:
                        await self.media.send_json({'event': 'MEDIA_MARK_PROCESSED',
                                                    'correlation_id': data['correlation_id']})
            return self.media
        if request.method == 'DELETE':
            ident = path.split('/')[-1]
            if ident.endswith('-phone'):
                if self.delete_failures:
                    self.delete_failures -= 1
                    return web.Response(status=503)
                await asyncio.sleep(self.phone_delete_delay)
            self.channels.discard(ident)
            self.bridges.discard(ident)
            return web.Response(status=204)
        if path == '/ari/channels':
            assert self.events is not None, 'subscribe before dialing'
            ident = request.query['channelId']
            self.channels.add(ident)
            if self.originate_gate:
                await self.originate_gate.wait()
            await self.events.send_json({'type': 'ChannelStateChange', 'channel': {'id': ident, 'state': 'Up'}})
            if self.answer:
                self.in_stasis.add(ident)
                await self.events.send_json({'type': 'StasisStart', 'channel': {'id': ident}})
            return web.json_response({'id': ident})
        if path == '/ari/channels/externalMedia':
            self.channels.add(request.query['channelId'])
            if self.fail_media:
                return web.Response(status=500)
            return web.json_response({'channelvars': {'MEDIA_WEBSOCKET_CONNECTION_ID': 'connection-id'}})
        if path == '/ari/bridges':
            self.bridges.add(request.query['bridgeId'])
        if path.endswith('/addChannel'):
            if not set(request.query['channel'].split(',')) <= self.in_stasis:
                self.premature_adds += 1
                return web.Response(status=422)
        return web.json_response({})

    async def destroy(self, cause=16):
        ident = next(x for x in self.channels if x.endswith('-phone'))
        await self.events.send_json({'type': 'ChannelDestroyed', 'channel': {'id': ident}, 'cause': cause})


class AsteriskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        self.ari = FakeARI()
        app = web.Application()
        app.router.add_route('*', '/{tail:.*}', self.ari.handle)
        self.server = TestServer(app)
        await self.server.start_server()
        self.temp = tempfile.TemporaryDirectory()
        self.env = {'OPENAI_API_KEY': 'sk-test', 'SMITLINE_PHONE_PROVIDER': 'asterisk',
                    'SMITLINE_ASTERISK_ARI_URL': str(self.server.make_url('/ari')),
                    'SMITLINE_ASTERISK_ARI_USERNAME': 'smitline',
                    'SMITLINE_ASTERISK_ARI_PASSWORD': 'secret'}
        store = CallStore(Path(self.temp.name) / 'calls')
        self.hooks = DefaultCallHooks(environ=self.env, store=store,
            clock=lambda: datetime(2026, 9, 30, 18, tzinfo=timezone.utc))
        self.line = AsteriskLine(environ=lambda: self.env, live_factory=FakeLive,
                                 connect_timeout=0.5, media_timeout=0.2)
        self.service = CallService(store, hooks=self.hooks, lines={'phone': self.line},
                                  summarizer_factory=lambda owner: FakeSummarizer(), environ={},
                                  shutdown_grace=0.1)

    async def asyncTearDown(self):
        await self.service.shutdown()
        await self.server.close()
        self.temp.cleanup()

    async def dial(self, **kw):
        return await self.service.create(brief(to='+14155550142', **kw))

    async def done(self, record):
        return await self.service.wait(record['id'], timeout=4, owner='local')

    async def test_complete_outbound_lifecycle_two_way_audio_and_cleanup(self):
        record = await self.dial(record=True)
        await until(lambda: FakeLive.instances and FakeLive.instances[-1].config)
        live = FakeLive.instances[-1]
        live.push({'type': 'session.started', 'session': {}})
        await until(lambda: self.line.session(record['id']).live is live)
        await self.ari.media.send_bytes(b'\xff' * 160)
        await until(lambda: live.audio)
        self.assertEqual(base64.b64decode(live.audio[0]), b'\xff' * 160)
        live.push({'type': 'session.output_audio.delta', 'delta': base64.b64encode(b'\x2a' * 1600).decode()})
        await until(lambda: self.ari.audio)
        self.assertTrue(all(len(x) == 160 for x in self.ari.audio))
        self.assertIsNotNone(self.line.listen(record['id']))
        await self.ari.destroy()
        result = await self.done(record)
        self.assertEqual(result['usage']['phoneProvider'], 'asterisk')
        self.assertEqual(result['line']['provider'], 'asterisk')
        self.assertFalse(self.ari.channels | self.ari.bridges)
        originate = next(q for m, p, q in self.ari.requests if p == '/ari/channels' and m == 'POST')
        self.assertEqual(originate['endpoint'], 'PJSIP/+14155550142@smitline-trunk')
        self.assertNotIn('callerId', originate)
        media = next(q for m, p, q in self.ari.requests if p == '/ari/channels/externalMedia' and m == 'POST')
        self.assertEqual(media['transport_data'], 'f(json)')
        self.assertEqual(media['external_host'], 'INCOMING')
        bridge = next(q for m, p, q in self.ari.requests if p == '/ari/bridges' and m == 'POST')
        self.assertIn('proxy_media', bridge['type'])

    async def test_configured_caller_id_is_sent_with_originate(self):
        self.env['SMITLINE_ASTERISK_CALLER_ID'] = 'fritz-phone'
        record = await self.dial()
        await until(lambda: any(p == '/ari/channels' for _, p, _ in self.ari.requests))
        originate = next(q for m, p, q in self.ari.requests if p == '/ari/channels' and m == 'POST')
        self.assertEqual(originate['callerId'], '<fritz-phone>')
        await self.ari.destroy()
        await self.done(record)

    async def test_up_is_not_answer_and_busy_never_starts_voice(self):
        self.ari.answer = False
        record = await self.dial()
        await until(lambda: self.ari.channels)
        self.assertFalse(FakeLive.instances)
        await self.ari.destroy(cause=17)
        done = await self.done(record)
        self.assertEqual(done['endReason'], 'busy')
        self.assertEqual(done['usage']['phoneSeconds'], 0)
        self.assertFalse(FakeLive.instances)
        self.assertFalse(self.ari.channels)

    async def test_no_answer_timeout_cleans_remote_channel(self):
        self.ari.answer = False
        record = await self.dial()
        done = await self.done(record)
        self.assertEqual(done['endReason'], 'no_answer')
        self.assertFalse(self.ari.channels)

    async def test_partial_external_media_failure_cleans_all_channels(self):
        self.ari.fail_media = True
        done = await self.done(await self.dial())
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels | self.ari.bridges)
        self.assertGreater(done['usage']['phoneSeconds'], 0)
        self.assertIn('asterisk', call_cost(done)['unpriced'])

    async def test_cancel_during_originate_cleans_late_created_channel(self):
        self.ari.originate_gate = asyncio.Event()
        record = await self.dial()
        await until(lambda: self.ari.channels)
        await self.line.end(record['id'])
        self.ari.originate_gate.set()
        done = await self.done(record)
        self.assertEqual(done['endReason'], 'canceled')
        self.assertFalse(self.ari.channels)
        self.assertFalse(FakeLive.instances)

    async def test_wrong_media_codec_fails_closed(self):
        self.ari.bad_format = True
        done = await self.done(await self.dial())
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels)
        self.assertFalse(FakeLive.instances)

    async def test_missing_media_start_times_out_and_cleans_up(self):
        self.ari.no_media_start = True
        done = await self.done(await self.dial())
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels)

    async def test_unsupported_owner_and_features_rejected_before_network(self):
        b = CallBrief.from_dict(brief(to='+14155550142', connectOwner=True))
        with self.assertRaises(CallRefused):
            self.line.ready(self.hooks, 'local', b)
        b = CallBrief.from_dict(brief(to='+14155550142'))
        for owner in ['alice', 'bob']:
            with self.assertRaises(CallRefused):
                self.line.ready(self.hooks, owner, b)
        self.env['SMITLINE_REQUIRE_OWNER'] = '1'
        with self.assertRaises(CallRefused):
            self.line.ready(self.hooks, 'local', b)
        self.assertFalse(self.ari.requests)

    async def test_global_inbound_setting_is_rejected(self):
        self.env['SMITLINE_ACCEPT_INBOUND'] = '1'
        with self.assertRaises(CallError):
            await self.dial()
        self.assertFalse(self.ari.requests)

    async def connected(self):
        record = await self.dial()
        await until(lambda: FakeLive.instances and self.line.session(record['id']).live)
        session = self.line.session(record['id'])
        assert session is not None
        return record, session

    async def test_xoff_clear_and_marks_do_not_deadlock_reader(self):
        record, session = await self.connected()
        await self.ari.media.send_json({'event': 'MEDIA_XOFF'})
        await until(lambda: not session._media_writable.is_set())
        send = asyncio.create_task(session._twilio_send({'event': 'media',
            'media': {'payload': base64.b64encode(b'\xff' * 160).decode()}}))
        await asyncio.sleep(0.03)
        self.assertFalse(send.done())
        await session._twilio_send({'event': 'clear'})
        await asyncio.wait_for(send, 1)
        self.assertFalse(self.ari.audio)
        await self.ari.media.send_json({'event': 'MEDIA_XON'})
        await session._twilio_send({'event': 'media', 'media': {
            'payload': base64.b64encode(b'\xff' * 160).decode()}})
        with mock.patch.object(session.pacer, 'mark_played') as played:
            await session._twilio_send({'event': 'mark', 'mark': {'name': 'played-1'}})
            await until(lambda: played.called)
            played.assert_called_with('played-1')
        self.assertIn({'command': 'FLUSH_MEDIA'}, self.ari.commands)
        await self.ari.destroy()
        await self.done(record)

    async def test_explicit_hangup_preserves_disclosure_path_and_removes_remote(self):
        record, session = await self.connected()
        session.disclosed.set()
        await session.hangup('hangup')
        done = await self.done(record)
        self.assertEqual(done['endReason'], 'hangup')
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_second_call_is_refused_and_transfer_never_contacts_twilio(self):
        record, session = await self.connected()
        with self.assertRaises(CallError) as error:
            await self.dial()
        self.assertEqual(error.exception.code, 'line_busy')
        from call_hooks import LineNotReady
        with self.assertRaises(LineNotReady):
            await self.line.transfer(record['id'])
        await self.ari.destroy()
        await self.done(record)

    async def test_media_disconnect_ends_remote_call(self):
        record, session = await self.connected()
        await self.ari.media.close()
        done = await self.done(record)
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_delayed_media_stasis_is_required_before_bridge_add(self):
        self.ari.media_stasis_delay = 0.2
        self.line.media_timeout = 0.5
        record = await self.dial()
        await until(lambda: FakeLive.instances or self.ari.premature_adds)
        self.assertEqual(self.ari.premature_adds, 0)
        await self.ari.destroy()
        self.assertEqual((await self.done(record))['status'], 'completed')

    async def test_missing_media_stasis_times_out_without_bridge_add(self):
        self.ari.no_media_stasis = True
        done = await self.done(await self.dial())
        self.assertEqual(done['status'], 'failed')
        self.assertEqual(self.ari.premature_adds, 0)
        self.assertFalse(FakeLive.instances)
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_phone_destroyed_while_waiting_for_media_stasis(self):
        self.ari.no_media_stasis = True
        self.line.media_timeout = 2
        record = await self.dial()
        await until(lambda: self.ari.media is not None)
        await self.ari.destroy()
        done = await self.done(record)
        self.assertEqual(done['endReason'], 'remote_hangup')
        self.assertEqual(self.ari.premature_adds, 0)
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_cancel_while_waiting_for_media_stasis(self):
        self.ari.no_media_stasis = True
        self.line.media_timeout = 2
        record = await self.dial()
        await until(lambda: self.ari.media is not None)
        await self.line.end(record['id'])
        done = await self.done(record)
        self.assertEqual(done['endReason'], 'canceled')
        self.assertEqual(self.ari.premature_adds, 0)
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_explicit_hangup_delete_failure_still_stops_and_retries_cleanup(self):
        record, session = await self.connected()
        session.disclosed.set()
        self.ari.delete_failures = 1
        await session.hangup('hangup')
        self.assertTrue(session.ari.stopped.is_set())
        self.assertTrue(session.ws.closed)
        done = await self.done(record)
        self.assertEqual(done['status'], 'failed')
        self.assertIn('503', done['error']['message'] if isinstance(done.get('error'), dict)
                      else str(done))
        self.assertFalse(self.ari.channels | self.ari.bridges)
        deletes = [p for m, p, q in self.ari.requests if m == 'DELETE' and p.endswith('-phone')]
        self.assertGreaterEqual(len(deletes), 2)

    async def test_abnormal_media_close_is_failure_not_phone_hangup(self):
        record, session = await self.connected()
        await self.ari.media.close(code=1011)
        done = await self.done(record)
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_background_hangup_delete_failure_is_recorded_and_task_observed(self):
        record, session = await self.connected()
        session.disclosed.set()
        self.ari.delete_failures = 1
        task = session._start_hangup('hangup')
        done = await self.done(record)
        await task
        self.assertEqual(done['status'], 'failed')
        self.assertIn('503', session.error_detail)
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_shutdown_cancels_media_stasis_wait_and_cleans_resources(self):
        self.ari.no_media_stasis = True
        self.line.media_timeout = 10
        await self.dial()
        await until(lambda: self.ari.media is not None)
        await self.service.shutdown()
        self.assertFalse(self.line.sessions)
        self.assertFalse(self.ari.channels | self.ari.bridges)
        self.assertFalse(FakeLive.instances)
        self.assertEqual(self.ari.premature_adds, 0)

    async def test_driver_error_immediately_fails_call(self):
        record, session = await self.connected()
        await self.ari.media.send_json({'event': 'ERROR', 'message': 'driver failed'})
        done = await self.done(record)
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_answered_call_with_no_media_start_is_still_billable_unpriced(self):
        self.ari.no_media_start = True
        self.line.media_timeout = 1.2
        done = await self.done(await self.dial())
        self.assertEqual(done['status'], 'failed')
        self.assertGreaterEqual(done['usage']['phoneSeconds'], 2)
        self.assertIn('asterisk', call_cost(done)['unpriced'])
        self.assertIsNone(call_cost(done)['items'][0]['amount'])

    async def test_phone_end_timestamp_excludes_cleanup_delay(self):
        record, session = await self.connected()
        await self.ari.destroy()
        await until(lambda: session.ari.stopped.is_set())
        self.ari.phone_delete_delay = 0.3
        done = await self.done(record)
        self.assertIsNotNone(session.ari.phone_ended_at)
        self.assertLess(session.ari.phone_ended_at - session.ari.phone_answered_at, 0.3)
        self.assertGreater(done['usage']['phoneSeconds'], 0)

    async def test_local_hangup_bills_until_delete_response(self):
        record, session = await self.connected()
        session.disclosed.set()
        self.ari.phone_delete_delay = 0.25
        await session.hangup('hangup')
        await self.done(record)
        self.assertGreaterEqual(session.ari.phone_ended_at - session.ari.phone_answered_at, 0.25)

    async def test_output_failure_ends_call_instead_of_leaving_silent_line(self):
        record, session = await self.connected()
        with mock.patch.object(session.ws, 'send_bytes', side_effect=ConnectionError('failed')):
            session.pacer.offer(base64.b64encode(b'\x2a' * 1600).decode())
            done = await self.done(record)
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_event_disconnect_fails_call_and_cleans_up(self):
        record, session = await self.connected()
        await self.ari.events.close()
        done = await self.done(record)
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(self.ari.channels | self.ari.bridges)

    async def test_meeting_dial_in_rejected_without_cloud_credentials(self):
        import dial_in
        credentials = mock.Mock(side_effect=AssertionError('must not fetch cloud credentials'))
        error = dial_in.phone_problem(self.line, credentials)
        self.assertEqual(error.code, 'dial_in_unavailable')
        credentials.assert_not_called()
        with self.assertRaises(CallRefused):
            await self.line.start_inbound(None)

    async def test_server_mode_disables_global_lan_line_even_for_local_owner(self):
        from asterisk_line import AsteriskLine
        line = AsteriskLine(environ=lambda: self.env, server_mode=True)
        with self.assertRaises(CallRefused):
            line.ready(self.hooks, 'local', CallBrief.from_dict(brief(to='+14155550142')))
        self.assertFalse(self.ari.requests)

    async def test_cancellation_retires_media_and_voice_tasks_and_remote_resources(self):
        record, session = await self.connected()
        await self.service.shutdown()
        await until(lambda: not self.ari.channels and not self.ari.bridges)
        await asyncio.sleep(0)
        names = {t.get_name() for t in asyncio.all_tasks() if not t.done()}
        self.assertFalse(names & {'voice', 'twilio-in', 'twilio-out', 'call-watchdog',
                                  'call-opening', 'asterisk-ari-events'})
        self.assertFalse(self.line.sessions)
        self.assertTrue(FakeLive.instances[-1].closed.is_set())

    async def test_daemon_wiring_uses_same_line_without_gateway_or_tunnel(self):
        from daemon_main import build_call_service, attach_phone_gateway
        root = Path(self.temp.name)
        (root / '.env').write_text('SMITLINE_PHONE_PROVIDER=asterisk\n')
        with mock.patch('tunnel.PublicUrl', side_effect=AssertionError('no tunnel')):
            with mock.patch.dict('os.environ', {'SMITLINE_PHONE_PROVIDER': 'asterisk'}):
                service = build_call_service(root, root / 'data', mock.Mock())
        try:
            self.assertIsInstance(service.phone_line, AsteriskLine)
            self.assertIs(service.lines['phone'], service.phone_line)
            self.assertIs(service.lines['meeting'].phone, service.phone_line)
            self.assertIsNone(service.public_url)
            app = web.Application()
            with mock.patch('phone_gateway.create_gateway_app', side_effect=AssertionError('no gateway')):
                attach_phone_gateway(app, service)
            self.assertEqual(len(app.on_startup), 2)  # aiohttp default + reconciliation
        finally:
            await service.shutdown()

    async def test_runtime_only_asks_hooks_for_openai_credentials(self):
        original = self.hooks.credentials
        def credentials(owner, provider):
            self.assertEqual(provider, 'openai')
            return original(owner, provider)
        with mock.patch.object(self.hooks, 'credentials', side_effect=credentials):
            record, session = await self.connected()
            await self.ari.destroy()
            await self.done(record)

    async def test_do_not_call_race_is_checked_immediately_before_dial(self):
        b = CallBrief.from_dict(brief(to='+14155550142'))
        ctx = mock.Mock(brief=b, owner='local', do_not_call_refusal=mock.Mock(
            return_value=CallRefused('do_not_call', 'Do not call.')), refuse=mock.AsyncMock())
        await self.line.start(ctx)
        ctx.refuse.assert_awaited_once()
        self.assertFalse(self.ari.requests)

    async def test_ari_http_auth_failure_never_falls_back_to_cloud(self):
        self.env['SMITLINE_ASTERISK_ARI_PASSWORD'] = 'wrong-password'
        done = await self.done(await self.dial())
        self.assertEqual(done['status'], 'failed')
        self.assertFalse(FakeLive.instances)
        self.assertFalse(self.ari.channels)
        self.assertNotIn('wrong-password', str(done))

    async def test_invalid_ari_configuration_is_a_pre_dial_refusal(self):
        for key, value in [('SMITLINE_ASTERISK_ARI_URL', 'http://[bad/ari'),
                           ('SMITLINE_ASTERISK_ARI_URL', 'http://127.0.0.1:bad/ari'),
                           ('SMITLINE_ASTERISK_ARI_USERNAME', 'user:password'),
                           ('SMITLINE_ASTERISK_ENDPOINT', 'asterisk/other'),
                           ('SMITLINE_ASTERISK_CALLER_ID', '"Evil" <123>'),
                           ('SMITLINE_ASTERISK_CALLER_ID', '123\r\nX-Evil: 1')]:
            with mock.patch.dict(self.env, {key: value}):
                with self.assertRaises(CallError):
                    await self.dial()
        self.assertFalse(self.ari.requests)

    async def test_non_loopback_pbx_is_rejected_without_network(self):
        for url in ['http://192.168.1.1:8088/ari', 'http://localhost:8088/ari',
                    'http://127.0.0.1:8088/ari?api_key=user:password']:
            self.env['SMITLINE_ASTERISK_ARI_URL'] = url
            with self.assertRaises(CallError):
                await self.dial()
        self.assertFalse(self.ari.requests)

    def test_invalid_tariff_overrides_never_invent_a_phone_price(self):
        record = {'channel': 'phone', 'usage': {'phoneProvider': 'asterisk', 'phoneSeconds': 61}}
        for value in ['nan', 'inf', '-0.01', 'not-a-number']:
            item = call_cost(record, {'SMITLINE_PHONE_PRICE_PER_MINUTE': value})['items'][0]
            self.assertIsNone(item['amount'])
        cost = call_cost(record)
        self.assertIn('asterisk', cost['unpriced'])
        self.assertEqual(call_cost(record, {'SMITLINE_PHONE_PRICE_PER_MINUTE': '0'})['phone'], 0)

    async def test_daemon_preserves_cloud_provider_default(self):
        from daemon_main import build_call_service
        from phone_line import PhoneLine
        root = Path(self.temp.name)
        for provider in ['', 'twilio', 'signalwire']:
            with mock.patch.dict('os.environ', {'SMITLINE_PHONE_PROVIDER': provider}):
                service = build_call_service(root, root / ('data-' + provider), mock.Mock())
            try:
                self.assertIs(type(service.phone_line), PhoneLine)
                self.assertIsNotNone(service.public_url)
            finally:
                await service.shutdown()
                await service.public_url.close()

    def test_unknown_tariff_is_not_twilio_and_override_is_explicit(self):
        record = {'channel': 'phone', 'usage': {'phoneProvider': 'asterisk', 'phoneSeconds': 61}}
        item = call_cost(record)['items'][0]
        self.assertIsNone(item['amount'])
        self.assertEqual(item['source'], 'unknown_tariff')
        item = call_cost(record, {'SMITLINE_PHONE_PRICE_PER_MINUTE': '0.02'})['items'][0]
        self.assertEqual(item['amount'], 0.04)
