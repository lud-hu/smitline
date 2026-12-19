# Local Asterisk / SIP phone backend

The opt-in `asterisk` backend connects Smitline to a **local Asterisk PBX** using
ARI for call control and `chan_websocket` for bidirectional audio. Asterisk handles
SIP registration, authentication, RTP, codec negotiation and the provider-facing
telephone connection. Smitline retains its existing call API, GPT-Live voice,
AI disclosure, guardrails, transcripts, listening, recording and structured result.

```text
Agent -> Smitline -> local Asterisk ARI + media WebSocket
                         |
                         +-> PJSIP endpoint -> SIP provider / PBX / FRITZ!Box -> telephone network
Smitline <-> OpenAI GPT-Live (audio is not processed entirely on your computer)
```

This is a **generic Asterisk integration**, not a direct SIP client or a universal
SIP-provider setup wizard. Any SIP service you can correctly configure as an
outbound Asterisk/PJSIP endpoint is a candidate; provider-specific interoperability
and caller-ID rules must still be tested. The included [FRITZ!Box profile](fritzbox.md)
is one concrete deployment recipe, not a dependency of the runtime adapter.

For a new local installation, a [single Smitline + Asterisk Compose stack](asterisk-compose.md)
is provided, with Linux/Coolify instructions and the FRITZ!Box configuration profile.

## Configure your existing Asterisk

- Use Asterisk **22.8+** (or 20.18+/23.2+) with ARI, `chan_websocket` JSON controls,
  PJSIP, and `ulaw`. The supplied optional image pins Asterisk 22.12.0.
- Configure a PJSIP endpoint and outbound registration/authentication for your
  provider. The endpoint must accept internationally formatted destinations.
  Smitline originates `PJSIP/<number>@<endpoint>`. Set `SMITLINE_ASTERISK_CALLER_ID`
  (a number or SIP user) so the call is not sent as `From: "Anonymous"`; PJSIP anonymizes
  calls without a caller ID even when `from_user` is set. Your provider/PBX decides
  which number the callee finally sees.
- Keep `direct_media=no` on the provider endpoint. Asterisk can transcode its
  negotiated codec to the adapter's G.711 mu-law, 8 kHz, 160-byte/20ms frames.
- Enable a read/write ARI user and the HTTP/media WebSocket service **only on
  loopback**, with a unique strong password. Do not enable public ARI or forward
  SIP/RTP/ARI ports from the internet for this integration.
- Run Smitline and Asterisk in the same host/network namespace. Docker bridge
  networking does not share the host's `127.0.0.1`. The adapter uses literal
  `127.0.0.1` or `::1`, not DNS hostnames or remote PBX addresses.
- Prevent unsolicited inbound calls from entering the assistant. This backend
  only handles outgoing calls; use a rejecting context for the dedicated endpoint.

SIP credentials stay in Asterisk. The daemon only needs its local ARI password:

```dotenv
OPENAI_API_KEY=your-openai-project-api-key
SMITLINE_PHONE_PROVIDER=asterisk
SMITLINE_ASTERISK_ARI_URL=http://127.0.0.1:8088/ari
SMITLINE_ASTERISK_ARI_USERNAME=smitline
SMITLINE_ASTERISK_ARI_PASSWORD=your-unique-strong-local-ari-password
SMITLINE_ASTERISK_ENDPOINT=smitline-trunk
```

The endpoint defaults to `smitline-trunk`; choose the name you configured in
PJSIP. The FRITZ!Box recipe explicitly selects `fritzbox` instead. Settings are
read from the daemon's private `.env` or startup environment. Restart the daemon
after choosing a different backend. Do not paste passwords into an agent chat.

Create calls through the usual MCP/CLI/SDK/REST interface. There is no Twilio or
SignalWire account requirement, public phone gateway, tunnel, cloud SIP trunk or
automatic cloud telephony fallback. Existing cloud providers remain the defaults
unless you explicitly select `asterisk`.

`setup status` describes saved local configuration only; it does not claim that
ARI, SIP registration, caller ID, or audio have been live verified. The backend
uses OpenAI API billing, which is not included in ChatGPT Plus. Carrier pricing is
reported as unknown, not as a borrowed Twilio rate. If desired,
`SMITLINE_PHONE_PRICE_PER_MINUTE` supplies a finite nonnegative **USD** estimate;
only your provider's actual bill establishes your tariff.

## Scope and verification

- One outgoing call at a time, local owner only.
- No incoming calls, server/multi-owner use, owner-phone takeover/transfer, or
  meeting phone dial-in. Browser-based meetings and cloud backends are unchanged.
- Backend tests exercise controlled HTTP/WebSocket and voice test doubles. They
  do not prove compatibility with an arbitrary SIP provider or FRITZ!Box firmware.
- Follow the [supervised hardware checklist](fritzbox.md#supervised-hardware-acceptance-checklist)
  for your provider too: authorized destination only, expected caller ID, two-way
  audio, interruption, cancellation, busy/no-answer, remote hangup and no orphan
  channels. Validate DTMF, recording consent and hold features separately.
- The optional image/media CI template and its execution limits are documented in
  the [FRITZ!Box recipe](fritzbox.md#automated-verification-without-device-credentials).

Implementation: `meeting-runtime/asterisk_line.py`. Run its device-free tests as
`python -m unittest test_asterisk` from `meeting-runtime` in the normal test image.

References: [Asterisk media WebSockets](https://docs.asterisk.org/Configuration/Channel-Drivers/WebSocket/),
[ARI channels](https://docs.asterisk.org/Asterisk_22_Documentation/API_Documentation/Asterisk_REST_Interface/Channels_REST_API/).
