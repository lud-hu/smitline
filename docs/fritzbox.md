# FRITZ!Box / existing landline (local SIP adapter)

> Opt-in developer preview. Automated tests do not establish interoperability with
> your FRITZ!Box, its firmware, your carrier, or your LAN. Complete the supervised
> hardware checklist below before relying on calls. No test in this repository
> needs your actual SIP credentials or places a PSTN call automatically.

The generic [`asterisk` backend](asterisk.md), with this FRITZ!Box profile, places outgoing calls through an IP telephone
registered on your FRITZ!Box. A local Asterisk instance handles SIP registration,
SDP/RTP, and G.711 codec conversion. Smitline handles the existing call brief,
conversation, AI disclosure, transcripts, guardrails, and result API.

```text
Agent -> Smitline Calls API -> local Asterisk ARI / media WebSocket
                                 | SIP + RTP
                                 v
                              FRITZ!Box -> your existing telephone provider

Smitline <-> OpenAI GPT-Live (conversation audio still leaves your computer)
```

This is **not** Smitline's cloud `sip` or `sip-webhook` mode. It needs no
SignalWire/Twilio account, public phone gateway, Cloudflare tunnel, or router port
forwarding. There is no automatic cloud telephony fallback. Your FRITZ!Box chooses
the outgoing number assigned to the IP telephone; a brief cannot spoof a different
caller ID. Carrier charges and number presentation still depend on your contract.
ChatGPT Plus does not pay for GPT-Live: OpenAI API access/billing is separate.

## Requirements and initial scope

- A telephony-capable FRITZ!Box that allows a LAN/WLAN IP telephone to register.
- A Linux host in the same trusted LAN, with Docker Compose for the optional
  sidecar, or an already configured Asterisk **22.8.0 or later** with JSON
  `chan_websocket`, ARI, PJSIP and G.711 codecs. The supplied image builds on the
  prebuilt community image `andrius/asterisk:22.12.0-alpine`, pinned by digest.
- The Smitline daemon on that **same host/network namespace**. `127.0.0.1` in a
  normal bridged Docker container is not the host. For initial testing, run the
  daemon from this checkout on the host. A daemon container needs host networking
  too; do not make ARI public to work around an incorrect network configuration.
- An OpenAI API key with access to the voice model, as for other Smitline calls.

This backend is intended for a single local owner and outgoing calls. Incoming
calls are rejected by the supplied dialplan. Owner-phone takeover, hosted/multiple
owners and meeting phone dial-in are not supported by this adapter. Existing
browser-based Zoom/Teams/Meet behavior and default cloud phone providers are
unchanged. Start testing without recording, hold features, or phone-menu tasks;
validate the features you need separately before using them on real calls.

Want both services in one deployment? Use the [single Smitline + Asterisk Compose
stack](asterisk-compose.md), including the local Coolify import instructions. The
manual sidecar-only setup below remains available for an existing Smitline daemon.

## 1. Create a dedicated IP telephone on the router

In the FRITZ!Box interface, create a new telephone under **Telephony -> Telephony
Devices -> Configure New Device -> Telephone -> LAN/WLAN (IP telephone)**. Labels
vary by firmware/language.

1. Choose dedicated SIP credentials, not the router's administrator credentials.
2. Assign **your existing landline number for outgoing calls**.
3. Do not select any incoming numbers for this device if the firmware allows it.
   The sidecar also rejects unsolicited incoming calls.
4. Keep registration restricted to the home network. Do not enable registration
   from the internet or add public SIP/RTP/ARI port forwards.

Enter passwords locally in the files below, not in an agent conversation or a
pull request. Use the FRITZ!Box's IP address if `fritz.box` does not resolve on the
Linux host. IPv4/DNS names are supported by the supplied configuration renderer.

## 2. Configure and start the optional Asterisk sidecar

From the repository root:

```sh
cp docker/fritzbox/env.example .env.fritzbox
chmod 600 .env.fritzbox
```

Edit `.env.fritzbox` locally:

```dotenv
FRITZBOX_HOST=fritz.box
FRITZBOX_SIP_USERNAME=your-dedicated-ip-phone-username
FRITZBOX_SIP_PASSWORD=your-dedicated-ip-phone-password
SMITLINE_ASTERISK_ARI_USERNAME=smitline
SMITLINE_ASTERISK_ARI_PASSWORD=your-new-random-local-ari-password
SMITLINE_ASTERISK_ENDPOINT=fritzbox
```

The ARI password must have at least 16 characters and must differ from your router
and SIP passwords. The sidecar renderer refuses control characters, semicolons,
backslashes, a leading `>` and surrounding whitespace in passwords rather than ambiguously
escaping Asterisk configuration syntax. You can instead use `*_PASSWORD_FILE`
with a read-only secret file mounted into the sidecar (leave the corresponding
environment value empty). The Compose example does not mount secret files for
you. The renderer never prints passwords; generated files are mode 0600 on private
tmpfs. Do not enable SIP packet logging when sharing diagnostics.

```sh
docker compose -f compose.fritzbox.yaml build
docker compose -f compose.fritzbox.yaml up -d
# Local diagnostics only; redact identifiers before sharing output.
docker compose -f compose.fritzbox.yaml exec fritzbox \
  asterisk -C /run/asterisk/config/asterisk.conf -rx 'pjsip show registrations'
```

Expect the registration to become `Registered`. Starting the sidecar registers a
telephone but does not place a phone call. Restarting it replaces its private
configuration from the environment. The Compose service does not auto-restart.

Network details:

- Asterisk ARI and media WebSockets bind **127.0.0.1:8088** only.
- SIP listens on UDP 5067; the router normally listens on UDP 5060.
- RTP uses UDP 10000–10099 on the host. Allow this only on your trusted LAN as
  necessary for the router; never forward it from the internet.
- The supplied Compose file uses Linux host networking, no Docker socket, no
  added capabilities, a read-only root filesystem and an unprivileged user.

If a port conflicts, `.env.fritzbox` supports `FRITZBOX_SIP_BIND_PORT`,
`FRITZBOX_SIP_PORT` and `FRITZBOX_ARI_PORT`. Match a changed ARI port in the daemon's
URL below. Keep the default loopback binding.

## 3. Select the backend in Smitline

In the daemon's private `.env` (or its startup environment):

```dotenv
OPENAI_API_KEY=your-openai-project-api-key
SMITLINE_PHONE_PROVIDER=asterisk
SMITLINE_ASTERISK_ARI_URL=http://127.0.0.1:8088/ari
SMITLINE_ASTERISK_ARI_USERNAME=smitline
SMITLINE_ASTERISK_ARI_PASSWORD=the-same-local-ari-password-as-above
SMITLINE_ASTERISK_ENDPOINT=fritzbox
# The IP phone's username. Without it Asterisk sends "Anonymous" and the
# FRITZ!Box suppresses your number; the router presents the phone's outgoing number.
SMITLINE_ASTERISK_CALLER_ID=your-dedicated-ip-phone-username
```

Restart the daemon after selecting a different backend. Do not put FRITZ!Box SIP
credentials in this file. `SMITLINE_PHONE_AUDIO` and cloud SIP-trunk credentials
are not needed for the local backend. You still create calls through the usual
MCP, CLI, SDK, or `/v1/calls` API and read the same result shape.

Do not infer a carrier bill from the default Twilio/SignalWire rates. Your actual
landline tariff is external to Smitline. OpenAI usage remains separately metered.

## Supervised hardware acceptance checklist

Only begin this section once the owner has provided credentials locally and
explicitly authorized the chosen test destination. Use your own consenting phone,
not an emergency/premium number or an uninvolved recipient. Do not disable the
normal do-not-call, destination, calling-hour and rate-limit checks to force a call.

- [ ] Router IP telephone registration is `Registered`; ARI stays loopback-only.
- [ ] Place one short call to an explicitly authorized destination.
- [ ] Recipient sees the expected existing landline number (or the presentation
      behavior agreed with your carrier).
- [ ] Both parties hear intelligible audio without echo/dropouts; the opening
      identifies the named owner and discloses the AI assistant.
- [ ] Operator ends a ringing call; it stops ringing and leaves no Asterisk legs.
- [ ] Recipient hangs up an answered call; Smitline finalizes and releases all legs.
- [ ] Busy/no-answer and unavailable Asterisk/router produce a failed/non-answered
      result rather than dialing through a cloud provider.
- [ ] Interrupt the assistant, then verify queued speech stops rather than playing
      over the recipient. Verify maximum call duration and an instructed early end.
- [ ] Result/transcript reflect the conversation. Check any reported carrier cost
      against your actual tariff rather than assuming it is zero.
- [ ] Test DTMF/phone menus, recording consent and hold behavior separately if needed.

Stop after the first unexpected billing, caller-ID, audio or cleanup behavior.
The sidecar can be stopped with `docker compose -f compose.fritzbox.yaml down`.

## Automated verification without device credentials

```sh
python3 -m unittest discover -s docker/fritzbox -p 'test_*.py' -v
# Run the runtime suite in the usual meeting image; see docs/development.md.
```

Runtime adapter tests use controlled ARI/WebSocket and voice test doubles. The
optional **FRITZBox adapter** CI template at `docker/fritzbox/ci.example.yml` builds
the real pinned Asterisk image and bridges two local WebSocket channels to test
G.711 audio and playout controls. To enable it, a repository maintainer must copy
it to `.github/workflows/fritzbox.yml` with an account/token authorized to manage
workflows. It is not enabled by merely including the template in this PR.

The template's SIP registration is directed only to an unused loopback port, and
it never calls a telephone number or OpenAI. `scripts/smoke-asterisk-ari.py` is for
that disposable loopback instance, not a production PBX. Passing it is not evidence
that a FRITZ!Box/carrier combination has been tested. Where Docker is unavailable,
the image build and this real-Asterisk smoke test remain unverified; unit tests
are not a substitute for them.

References: [Asterisk media WebSockets](https://docs.asterisk.org/Configuration/Channel-Drivers/WebSocket/),
[ARI channels](https://docs.asterisk.org/Asterisk_22_Documentation/API_Documentation/Asterisk_REST_Interface/Channels_REST_API/).
