# Smitline + Asterisk in one Compose stack (local Linux / Coolify)

[`compose.asterisk.yaml`](../compose.asterisk.yaml) builds and starts both services
from this checkout with one command. It uses the generic [Asterisk backend](asterisk.md)
and ships the [FRITZ!Box PJSIP profile](fritzbox.md) for your existing landline.
No deployment, registration or test call is performed by adding these files to Git.

## Local command

Configure the dedicated IP telephone on the router as described in the FRITZ!Box
guide, then enter credentials locally:

```sh
cp docker/asterisk/stack.env.example .env.asterisk
chmod 600 .env.asterisk
# Edit .env.asterisk privately; never send it to an agent or commit it.
docker compose --env-file .env.asterisk -f compose.asterisk.yaml config --quiet
docker compose --env-file .env.asterisk -f compose.asterisk.yaml up -d --build
```

Required variables: `OPENAI_API_KEY`, `SMITLINE_OWNER_NAME`,
`SMITLINE_ASTERISK_ARI_PASSWORD` (unique, at least 16 characters),
`FRITZBOX_SIP_USERNAME`, `FRITZBOX_SIP_PASSWORD`. Optional settings and host ports
are in the example. Missing required values fail Compose interpolation before
containers can start. Do not share plain `docker compose config` output: it
contains expanded secrets. `config --quiet` validates without printing them.

Starting this stack registers a telephone on the router, **but does not make a
phone call**. Only a separately authorized call request does that. The app builds
from this fork/branch; the unmodified upstream Smitline image does not contain
the new adapter. Existing published upstream images must not be substituted for
this build.

## Coolify import

1. Add a Git-repository Docker Compose application/resource for
   `https://github.com/lud-hu/smitline`, selecting the feature branch containing
   this change (or `main` after merging it).
2. Select `/compose.asterisk.yaml` as **Docker Compose Location**, with **Base
   Directory** set to the repository root (`/`). Under **Advanced > Docker compose
   > Compose deployment**, choose **Raw (deploy file as-is)** so Coolify does not
   add service/proxy networks to the explicitly host-networked stack. Build both
   services; do not replace them with upstream app images.
3. Set the required variables above in Coolify's environment editor. Enter
   credentials there, not in Git or chat; mark secret variables as secret where
   supported. Keep credentials runtime-only, not build variables; the image builds
   need no secrets. Under **Advanced > Build**, use **Build arguments > Managed
   manually in Dockerfile** rather than injecting application secrets as build
   arguments. Set `FRITZBOX_HOST` to the router's LAN IP if host/container DNS does
   not resolve `fritz.box`.
4. Check for host-port conflicts and choose a unique `SMITLINE_VOLUME` if another
   instance already uses the default data volume. Keep the two services on the
   **same Linux Docker host**.
5. Do **not** assign a public Coolify domain, public ARI port, or enable Smitline
   server mode for this local-owner stack. It deliberately does not join the
   Coolify proxy network. Read the access section below before deploying.
6. Deploy only when ready to register the IP telephone. Check the service logs
   and health checks, then carry out the supervised call checklist separately.

Coolify import/deployment has not been exercised by the automated configuration
tests. This is a regular Compose application intended for that workflow, not a
verified one-click Coolify template.

## Networking and access

Both services use **Linux host networking**, so they share host loopback:

- Asterisk ARI/media: `127.0.0.1:8088` (or `FRITZBOX_ARI_PORT`).
- Runtime API: `127.0.0.1:8765` (or `SMITLINE_DAEMON_PORT`), with existing bearer auth.
- Console and local MCP endpoint: `127.0.0.1:8095` (or `SMITLINE_CONTROL_PORT`).
- Router-facing SIP/RTP: UDP 5067 and 10000–10099. **Restrict these to the
  router/trusted LAN using the host/network firewall before deployment.** Host
  networking does not enforce that boundary and may expose these listeners on
  other host interfaces; not declaring Docker `ports:` does not make them private.

There are no published Docker ports or automatic reverse-proxy labels. A Coolify
host is often a different machine from your browser. Open the console through a
private SSH tunnel, substituting your actual SSH host/user:

```sh
ssh -N -L 8095:127.0.0.1:8095 your-user@your-coolify-host
# Then open http://127.0.0.1:8095 on your own computer.
```

The local MCP endpoint uses Smitline's existing local token; follow
[agent connections](agents.md). Remote agents need an explicitly secured private
connection, such as a separate SSH tunnel, not an unauthenticated public proxy.
The adapter remains local-owner-only; turning on daemon `--server` is not a
workaround. Ordinary Coolify domain routing will not expose these loopback-only
listeners, by design. A separately reviewed private access layer can be added
later if needed.

The stack starts Asterisk before the app once its core is healthy. This is not a
claim that SIP registration, carrier caller ID or call audio have been tested.
ARI traffic stays on loopback; audio still goes from Smitline to OpenAI.

## Data, restarts and optional meetings

- Call records and settings persist in the named `/data` volume. Back it up and
  keep it private. Do not run `down --volumes` unless you intend to delete it.
- Router SIP credentials are passed **only to Asterisk**, OpenAI credentials
  **only to Smitline**; the local ARI password is shared by the two services.
- Asterisk runs unprivileged with dropped capabilities, read-only root filesystem
  and private tmpfs configuration. Both services restart unless stopped.
- The Docker socket is **not mounted by default**. Telephone calls do not need
  access to Docker. Browser meetings require enabling the explicitly commented
  socket mount in the file; that grants the app control of the Docker host and
  must be a deliberate decision. With it enabled, the existing Smitline supervisor
  starts meeting containers on demand using the matching base-version meeting
  image and the configured data volume. Browser meeting operation in this stack
  remains a separate acceptance test; it is not proven by a phone call or by
  Compose validation.

For a SIP provider other than FRITZ!Box, configure an appropriate Asterisk PJSIP
endpoint as described in the generic guide and replace the profile renderer/config
mounts. The ready-made stack does not pretend every SIP service shares FRITZ!Box's
registration settings.

## Verification boundaries

The configuration tests run the real Compose CLI's `config --format json`, verify
service wiring, credential separation, required inputs, loopback settings and
persistent-volume consistency. They start no containers and make no calls.
Docker image build, native Asterisk audio smoke, Coolify deployment and real
FRITZ!Box/carrier behavior are separate checks. Do not read a valid Compose file
as proof that those checks passed.
