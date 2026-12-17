"""Opt-in, local-owner phone backend through Asterisk ARI + chan_websocket.

Asterisk owns SIP registration and the caller number. Only outbound PJSIP calls are
supported. No Twilio gateway, public listener, tunnel, or cloud telephony fallback.
Requires Asterisk 22.8+ (or 20.18+/23.2+) for JSON media controls/transport_data.
"""
import asyncio
import base64
import json
import math
import re
import time
import uuid
from urllib.parse import urlsplit

import aiohttp

from call_hooks import CallRefused, LineNotReady, owner_required
from phone_line import (PhoneLine, PhoneSession, RING_SECONDS, longest_call_seconds,
                        OVERRUN_SECONDS)


class ARIError(RuntimeError):
    pass


def configuration(env):
    url = env.get('SMITLINE_ASTERISK_ARI_URL') or 'http://127.0.0.1:8088/ari'
    try:
        parsed = urlsplit(url)
        port = parsed.port  # force port syntax/range validation before any request
    except (TypeError, ValueError):
        raise CallRefused('asterisk_configuration', 'Invalid SMITLINE_ASTERISK_ARI_URL.',
                          status=503) from None
    # This backend is deliberately local-only. DNS names and redirects are not trusted
    # with the installation's PBX password. TLS termination can be local as well.
    if (parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', '::1')
            or parsed.path.rstrip('/') != '/ari' or parsed.query or parsed.fragment
            or parsed.username or parsed.password):
        raise CallRefused('asterisk_configuration', 'SMITLINE_ASTERISK_ARI_URL must be a '
                          'loopback http(s) URL ending in /ari.', status=503)
    username = env.get('SMITLINE_ASTERISK_ARI_USERNAME') or 'smitline'
    password = env.get('SMITLINE_ASTERISK_ARI_PASSWORD')
    endpoint = env.get('SMITLINE_ASTERISK_ENDPOINT') or 'smitline-trunk'
    if (not password or ':' in username or any(c in username for c in '\r\n')
            or not re.fullmatch(r'[A-Za-z0-9_-]+', endpoint)):
        raise CallRefused('asterisk_configuration', 'Set a valid ARI username, '
                          'SMITLINE_ASTERISK_ARI_PASSWORD and a valid '
                          'SMITLINE_ASTERISK_ENDPOINT (letters, digits, _ or -).', status=503)
    # Optional caller ID for the originated channel. Without one, PJSIP treats the identity as
    # unavailable and sends From: "Anonymous" (even with from_user), which a FRITZ!Box turns
    # into a suppressed number. The PBX/provider still decides what the callee finally sees.
    caller_id = (env.get('SMITLINE_ASTERISK_CALLER_ID') or '').strip()
    if caller_id and not re.fullmatch(r'\+?[A-Za-z0-9_.-]{1,64}', caller_id):
        raise CallRefused('asterisk_configuration', 'SMITLINE_ASTERISK_CALLER_ID must be a '
                          'number or SIP user (letters, digits, +, _, . or -).', status=503)
    return url.rstrip('/'), aiohttp.BasicAuth(username, password), endpoint, caller_id


class ARICall:
    """Resources for exactly one call; IDs are allocated before writes for rollback.

    Per-call Stasis apps isolate event ownership (including concurrent daemon restarts).
    The event reader never waits for media output, so XON/mark/clear cannot deadlock it.
    """
    def __init__(self, http, url, session):
        self.http, self.url, self.session = http, url, session
        ident = 'smitline-' + uuid.uuid4().hex
        self.phone_id, self.media_id, self.bridge_id = (ident + suffix for suffix in
                                                       ('-phone', '-media', '-bridge'))
        self.app = 'smitline-asterisk-' + uuid.uuid4().hex
        self.answered = asyncio.Event()
        self.media_in_stasis = asyncio.Event()
        self.stopped = asyncio.Event()
        self.phone_answered_at = None
        self.phone_ended_at = None
        self.phone_created = self.media_created = self.bridge_created = False
        self.event_task = None
        self.events = None

    async def request(self, method, path, **params):
        async with self.http.request(method, self.url + path, params=params,
                                     allow_redirects=False) as response:
            if method == 'DELETE' and response.status == 404:
                return {}
            if not 200 <= response.status < 300:
                # Never surface response bodies, URLs or BasicAuth credentials to records.
                raise ARIError(f'Asterisk ARI {method} failed (HTTP {response.status}).')
            if response.status == 204:
                return {}
            raw = await response.read()
            return json.loads(raw) if raw else {}

    async def subscribe(self):
        self.events = await self.http.ws_connect(self.url + '/events', params={'app': self.app},
                                                heartbeat=20)
        self.event_task = asyncio.create_task(self._events(), name='asterisk-ari-events')

    async def _events(self):
        try:
            async for message in self.events:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                data = message.json()
                channel_id = (data.get('channel') or {}).get('id')
                event = data.get('type')
                if event == 'StasisStart' and channel_id == self.phone_id:
                    if self.phone_answered_at is None:
                        self.phone_answered_at = time.monotonic()
                    self.answered.set()
                elif event == 'StasisStart' and channel_id == self.media_id:
                    self.media_in_stasis.set()
                elif event == 'ChannelStateChange' and channel_id == self.phone_id:
                    if (data.get('channel') or {}).get('state') == 'Ringing':
                        self.session.ctx.set_status('ringing')
                elif event in ('ChannelDestroyed', 'StasisEnd') and channel_id in (self.phone_id, self.media_id):
                    if channel_id == self.media_id:
                        if not self.stopped.is_set() and not self.session._hanging_up:
                            self.session.fail('The Asterisk media channel ended unexpectedly.')
                        self.stopped.set()
                        continue
                    self._phone_ended()
                    if self.session.end_reason is None:
                        if self.answered.is_set():
                            self.session.end_reason = 'remote_hangup'
                        else:
                            cause = data.get('cause')
                            if cause == 17:
                                self.session.end_reason = 'busy'
                            elif cause in (16, 18, 19, 21):
                                self.session.end_reason = 'no_answer'
                            else:
                                self.session.fail('Asterisk could not place the call.')
                    self.stopped.set()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.session.fail('The Asterisk event connection failed.')
        finally:
            if not self.stopped.is_set():
                self.session.fail('The Asterisk event connection closed.')
                self.stopped.set()

    async def wait_for_answer(self, timeout):
        tasks = [asyncio.create_task(self.answered.wait()), asyncio.create_task(self.stopped.wait())]
        try:
            done, _ = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                self.session.end_reason = self.session.end_reason or 'no_answer'
                return False
            return self.answered.is_set() and not self.stopped.is_set() and not self.session.canceled
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def hangup(self):
        try:
            if self.phone_created:
                await self.request('DELETE', '/channels/' + self.phone_id)
                self._phone_ended()
                self.phone_created = False
        finally:
            # The owner must retry cleanup even if DELETE fails after hangup latched.
            self.stopped.set()

    def _phone_ended(self):
        if self.phone_ended_at is None:
            self.phone_ended_at = time.monotonic()

    def phone_seconds(self):
        """PSTN time, including media setup; round up, minimum 1s once answered.

        A terminal phone event freezes the clock. Local teardown keeps billing until
        DELETE succeeds (or the final observation if cleanup cannot confirm deletion).
        """
        if self.phone_answered_at is None:
            return 0
        end = self.phone_ended_at if self.phone_ended_at is not None else time.monotonic()
        return max(1, math.ceil(end - self.phone_answered_at))

    async def wait_for_media_stasis(self, timeout):
        tasks = [asyncio.create_task(self.media_in_stasis.wait()),
                 asyncio.create_task(self.stopped.wait())]
        try:
            done, _ = await asyncio.wait(tasks, timeout=timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if self.stopped.is_set() or self.session.canceled:
                return False
            if not done:
                raise ARIError('Asterisk media channel did not enter Stasis in time.')
            return self.answered.is_set() and self.media_in_stasis.is_set()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cleanup(self):
        self.stopped.set()
        for created, path in [(self.phone_created, '/channels/' + self.phone_id),
                              (self.media_created, '/channels/' + self.media_id),
                              (self.bridge_created, '/bridges/' + self.bridge_id)]:
            if created:
                for attempt in range(2):
                    try:
                        await self.request('DELETE', path)
                        if path == '/channels/' + self.phone_id:
                            self._phone_ended()
                        break
                    except Exception:
                        if attempt:
                            self.session.ctx.event('call.cleanup_failed', provider='asterisk',
                                                   resource=path.split('/')[1])
        if self.events is not None:
            await self.events.close()
        if self.event_task is not None:
            self.event_task.cancel()
            await asyncio.gather(self.event_task, return_exceptions=True)


class AsteriskSession(PhoneSession):
    """Same GPT-Live voice, policies, disclosure, tap and recording; different transport.

    The historical _twilio_* method names are internal PhoneSession hooks, not a
    Twilio protocol server. No Twilio REST client is constructed.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, twilio=None, from_number=None, token='', **kwargs)
        self.ari: ARICall | None = None
        self._media_writable = asyncio.Event()
        self._media_writable.set()
        self._media_generation = 0

    async def _end_call(self):
        try:
            if self.ari is not None:
                await self.ari.hangup()
        except Exception as error:
            # Record rather than leak an unobserved background hangup exception.
            # start() owns retries and finalization; it is woken by hangup's finally.
            self.fail(str(error) if isinstance(error, ARIError)
                      else 'The Asterisk hangup request failed.')
        finally:
            await self._close_stream()

    async def transfer(self):
        raise LineNotReady('Owner transfer is not supported by the Asterisk backend.')

    async def ring_owner(self, why):
        raise LineNotReady('connectOwner is not supported by the Asterisk backend.')

    async def _twilio_send(self, message):
        try:
            await self._send_media(message)
        except Exception:
            self.fail('The Asterisk media output failed.')
            # Output cannot play a goodbye/disclosure; do not wait on a failed pacer.
            self._hanging_up = True
            if self.ari is not None:
                self.ari.stopped.set()
            raise

    async def _send_media(self, message):
        if self.ws is None or self._closing_stream:
            return
        event = message.get('event')
        if event == 'media':
            generation = self._media_generation
            await asyncio.wait_for(self._media_writable.wait(), 10)
            # Interrupts can flush while the pacer is waiting for XON.
            if generation != self._media_generation or self._closing_stream:
                return
            payload = (message.get('media') or {}).get('payload')
            raw = base64.b64decode(payload, validate=True)
            if len(raw) % 160:
                raise ARIError('Asterisk output must contain whole 20ms ulaw frames.')
            for start in range(0, len(raw), 64000):
                await self.ws.send_bytes(raw[start:start + 64000])
            self.tap.push('agent', payload)
            self._record('agent', payload)
        elif event == 'clear':
            self._media_generation += 1
            await self.ws.send_json({'command': 'FLUSH_MEDIA'})
            self._media_writable.set()
        elif event == 'mark':
            await self.ws.send_json({'command': 'MARK_MEDIA',
                                     'correlation_id': message['mark']['name']})

    async def _read_twilio(self):
        assert self.ari is not None
        async for message in self.ws:
            if message.type == aiohttp.WSMsgType.BINARY:
                payload = base64.b64encode(message.data).decode('ascii')
                await self._receive_phone_audio(payload)
            elif message.type == aiohttp.WSMsgType.TEXT:
                data = message.json()
                event = data.get('event')
                if event == 'MEDIA_MARK_PROCESSED':
                    self.pacer.mark_played(data.get('correlation_id'))
                elif event == 'MEDIA_XOFF':
                    self._media_writable.clear()
                elif event == 'MEDIA_XON':
                    self._media_writable.set()
                elif event == 'ERROR':
                    self.fail('The Asterisk media driver reported an error.')
                    self.ari.stopped.set()
                    raise ARIError('The Asterisk media driver reported an error.')
            elif message.type == aiohttp.WSMsgType.ERROR:
                self.fail('The Asterisk media connection failed.')
                self.ari.stopped.set()
                raise ARIError('The Asterisk media connection failed.')
        # A media socket is not the PSTN leg. Only ARI phone terminal events can
        # establish remote_hangup; even a 1000 close is a failure if unsolicited.
        if not self._closing_stream and not self.ari.stopped.is_set():
            self.fail('The Asterisk media connection closed unexpectedly.')
            self.ari.stopped.set()


class AsteriskLine(PhoneLine):
    requires_gateway = False
    supports_dial_in = False
    provider_price = None  # PSTN tariffs belong to the subscriber, not Twilio's price API.

    def __init__(self, *, environ, live_factory=None, connect_timeout=RING_SECONDS + 5,
                 media_timeout: float = 10, server_mode=False):
        super().__init__(public_url=None, environ=environ, live_factory=live_factory,
                         connect_timeout=connect_timeout, status_grace=0)
        self.media_timeout = media_timeout
        self.server_mode = server_mode

    def _validate(self, owner, brief):
        env = self.environ()
        if self.server_mode or owner != 'local' or owner_required(env):
            raise CallRefused('asterisk_local_only', 'The global Asterisk line is only available '
                              'to the local owner; per-owner/server use is not supported.')
        if env.get('SMITLINE_ACCEPT_INBOUND') == '1':
            raise CallRefused('inbound_unavailable', 'Asterisk inbound calls are not supported.')
        if getattr(brief, 'connect_owner', False):
            raise CallRefused('connect_owner_unavailable', 'Asterisk connectOwner is not supported.')
        if brief.channel != 'phone' or getattr(brief, 'dial_in', None):
            raise CallRefused('dial_in_unavailable', 'Asterisk meeting phone dial-in is not supported.')
        if not re.fullmatch(r'(?:\+[1-9][0-9]{6,14}|00[1-9][0-9]{6,14})', brief.to):
            raise CallRefused('invalid_number', 'Asterisk requires an international phone number.')
        return configuration(env)

    def ready(self, hooks, owner, brief):
        self._validate(owner, brief)
        hooks.credentials(owner, 'openai')
        if self.sessions:
            raise CallRefused('line_busy', 'The Asterisk line already has a call in progress.', status=409)

    async def preflight(self, hooks, owner, brief):
        self.ready(hooks, owner, brief)
        return None  # No automatic network probes (and no tunnel).

    async def start(self, ctx):
        url, auth, endpoint, caller_id = self._validate(ctx.owner, ctx.brief)
        if self.sessions:
            return await ctx.refuse(CallRefused('line_busy', 'The Asterisk line is busy.', status=409))
        check = getattr(ctx, 'do_not_call_refusal', None)
        refusal = None if ctx.brief.rehearsal or check is None else check(ctx.brief.to)
        if refusal is not None:
            return await ctx.refuse(refusal)
        session = AsteriskSession(self, ctx, api_key=ctx.credentials('openai')['apiKey'],
                                 recording=self._recording(ctx))
        self.sessions[ctx.call_id] = session
        try:
            async with aiohttp.ClientSession(auth=auth, timeout=aiohttp.ClientTimeout(total=10),
                                             trust_env=False) as http:
                ari = session.ari = ARICall(http, url, session)
                run = stop = None
                try:
                    ctx.set_status('connecting')
                    await ari.subscribe()
                    if session.canceled:
                        return
                    session.call_sid = ari.phone_id
                    ctx.link(provider='asterisk', providerCallSid=ari.phone_id)
                    ari.phone_created = True  # even a lost response must be rolled back
                    identity = {'callerId': f'<{caller_id}>'} if caller_id else {}
                    await ari.request('POST', '/channels', endpoint=f'PJSIP/{ctx.brief.to}@{endpoint}',
                                      app=ari.app, channelId=ari.phone_id, timeout=RING_SECONDS,
                                      **identity)
                    if not await ari.wait_for_answer(self.connect_timeout):
                        return
                    ari.media_created = True
                    created = await ari.request('POST', '/channels/externalMedia', app=ari.app,
                        channelId=ari.media_id, transport='websocket', encapsulation='none',
                        external_host='INCOMING', connection_type='server', format='ulaw',
                        direction='both', transport_data='f(json)')
                    connection = (created.get('channelvars') or {}).get('MEDIA_WEBSOCKET_CONNECTION_ID')
                    if not connection:
                        connection = (await ari.request('GET', '/channels/' + ari.media_id + '/variable',
                                      variable='MEDIA_WEBSOCKET_CONNECTION_ID')).get('value')
                    if not connection or not re.fullmatch(r'[A-Za-z0-9_-]+', connection):
                        raise ARIError('Asterisk did not supply a valid media connection ID.')
                    media_url = url.rsplit('/ari', 1)[0] + '/media/' + connection
                    async with http.ws_connect(media_url, protocols=['media'], heartbeat=20,
                                               max_msg_size=65500) as ws:
                        start = await asyncio.wait_for(ws.receive(), self.media_timeout)
                        if start.type != aiohttp.WSMsgType.TEXT:
                            raise ARIError('Asterisk did not send MEDIA_START.')
                        data = start.json()
                        if (data.get('event') != 'MEDIA_START' or data.get('format') != 'ulaw'
                                or data.get('optimal_frame_size') != 160 or ws.protocol != 'media'):
                            raise ARIError('Asterisk media requires JSON controls and ulaw/160 framing.')
                        if session.canceled or ari.stopped.is_set():
                            return
                        if not await ari.wait_for_media_stasis(self.media_timeout):
                            return
                        ari.bridge_created = True
                        await ari.request('POST', '/bridges', bridgeId=ari.bridge_id,
                                          type='mixing,proxy_media')
                        await ari.request('POST', '/bridges/' + ari.bridge_id + '/addChannel',
                                          channel=ari.phone_id + ',' + ari.media_id)
                        run = asyncio.create_task(session.run(ws, {'callSid': ari.phone_id,
                                                                   'streamSid': ari.media_id}))
                        stop = asyncio.create_task(ari.stopped.wait())
                        done, _ = await asyncio.wait([run, stop],
                            timeout=longest_call_seconds(ctx.brief) + OVERRUN_SECONDS,
                            return_when=asyncio.FIRST_COMPLETED)
                        if not done:
                            session.fail('The call ran past its time limit and was ended.')
                        if not run.done():
                            await session._close_stream()
                            try:
                                await asyncio.wait_for(asyncio.shield(run), 7)
                            except asyncio.TimeoutError:
                                run.cancel()
                        if run.done() and not run.cancelled():
                            run.result()
                except asyncio.CancelledError:
                    session.canceled = True
                    session.end_reason = session.end_reason or 'canceled'
                    raise
                except Exception as error:
                    session.fail(str(error) if isinstance(error, ARIError)
                                 else 'The local Asterisk connection failed.')
                finally:
                    for task in (run, stop):
                        if task is not None:
                            task.cancel()
                    await asyncio.gather(*(t for t in (run, stop) if t is not None), return_exceptions=True)
                    await ari.cleanup()
        finally:
            self.sessions.pop(ctx.call_id, None)
            session.tap.close()
            session.phone_seconds = session.ari.phone_seconds() if session.ari is not None else 0
            usage = self._usage(session)
            usage['phoneProvider'] = 'asterisk'
            await ctx.finish(session.end_reason or 'hangup', usage=usage, error=session.error_detail)

    async def _cancel_remote(self, session):
        if session.ari is not None:
            session.ari.stopped.set()
            # start() owns resource cleanup, including an originate response still in flight.

    async def transfer(self, call_id):
        raise LineNotReady('Owner transfer is not supported by the Asterisk backend.')

    async def start_inbound(self, *args, **kwargs):
        raise CallRefused('inbound_unavailable', 'Asterisk inbound calls are not supported.')

    async def recording_audio(self, credentials, record, fmt):
        raise LineNotReady('Only Smitline local recordings are available for Asterisk calls.')
