#!/usr/bin/env python3
"""Render a private, outbound-only Asterisk configuration; never print secrets.

This process runs inside the optional sidecar. It does not configure the FRITZ!Box.
SIP credentials never need to be provided to the Smitline daemon or an AI agent.
"""
import os
from pathlib import Path
import re
import sys


CONFIG_DIR = '/run/asterisk/config'


def _identifier(env, name, default=None):
    value = env.get(name) or default or ''
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', value):
        raise ValueError(f'{name} must be a nonempty simple identifier')
    return value


def _password(env, name, minimum=1):
    value, filename = env.get(name, ''), env.get(name + '_FILE', '')
    if value and filename:
        raise ValueError(f'Set only {name} or {name}_FILE, not both')
    if filename:
        try:
            value = Path(filename).read_text().removesuffix('\n')
        except (OSError, UnicodeError):
            raise ValueError(f'{name}_FILE cannot be read') from None
    # Asterisk configuration syntax has comment/escape semantics. Reject these
    # rather than silently changing credentials or permitting section injection.
    if (len(value) < minimum or len(value) > 1024
            or any(ord(char) < 32 or ord(char) > 126 or char in ';\\' for char in value)
            or value != value.strip() or value.startswith('>')):
        raise ValueError(f'{name} must have {minimum}–1024 printable ASCII characters; '
                         'no control characters, semicolons, backslashes, surrounding spaces or leading >')
    return value


def _port(env, name, default):
    try:
        value = int(env.get(name) or default)
        if not 1024 <= value <= 65535:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError(f'{name} must be a port between 1024 and 65535') from None
    return value


def _caller_id(env):
    """Optional FRITZBOX_CALLER_ID: one of the router's own numbers, digits with optional +."""
    value = (env.get('FRITZBOX_CALLER_ID') or '').strip()
    if value and not re.fullmatch(r'\+?[0-9]{3,20}', value):
        raise ValueError('FRITZBOX_CALLER_ID must be a phone number: digits with an optional leading +')
    return value


def render(env):
    """Return config text after validating every input, with no side effects."""
    host = env.get('FRITZBOX_HOST') or 'fritz.box'
    if (len(host) > 253 or not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?', host)
            or '..' in host):
        raise ValueError('FRITZBOX_HOST must be an IPv4 address or DNS hostname, not a URL')
    username = _identifier(env, 'FRITZBOX_SIP_USERNAME')
    password = _password(env, 'FRITZBOX_SIP_PASSWORD')
    endpoint = _identifier(env, 'SMITLINE_ASTERISK_ENDPOINT', 'fritzbox')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', endpoint):
        raise ValueError('SMITLINE_ASTERISK_ENDPOINT must contain letters, digits, _ or -')
    if endpoint.lower() in {'global', 'transport-udp', 'fritzbox-auth', 'fritzbox-aor',
                            'fritzbox-registration', 'fritzbox-identify'}:
        raise ValueError('SMITLINE_ASTERISK_ENDPOINT conflicts with a reserved section')
    ari_user = _identifier(env, 'SMITLINE_ASTERISK_ARI_USERNAME', 'smitline')
    if ari_user.lower() == 'general':
        raise ValueError('SMITLINE_ASTERISK_ARI_USERNAME conflicts with a reserved section')
    ari_password = _password(env, 'SMITLINE_ASTERISK_ARI_PASSWORD', minimum=16)
    sip_port = _port(env, 'FRITZBOX_SIP_PORT', 5060)
    bind_port = _port(env, 'FRITZBOX_SIP_BIND_PORT', 5067)
    ari_port = _port(env, 'FRITZBOX_ARI_PORT', 8088)
    caller_id = _caller_id(env)
    # from_user keeps the From URI on the IP-phone username (the FRITZ!Box authenticates it);
    # the requested number travels as caller ID and P-Asserted-Identity instead.
    identity = (f'callerid=<{caller_id}>\nsend_pai=yes' if caller_id else 'send_pai=no')
    return {
        'pjsip.conf': f'''[global]
type=global
user_agent=Smitline-FRITZBox

[transport-udp]
type=transport
protocol=udp
bind=0.0.0.0:{bind_port}

[fritzbox-auth]
type=auth
auth_type=userpass
username={username}
password={password}

[fritzbox-aor]
type=aor
contact=sip:{host}:{sip_port}

[{endpoint}]
type=endpoint
transport=transport-udp
context=fritzbox-reject
disallow=all
allow=alaw,ulaw
aors=fritzbox-aor
outbound_auth=fritzbox-auth
from_user={username}
from_domain={host}
direct_media=no
force_rport=yes
rewrite_contact=yes
rtp_symmetric=yes
dtmf_mode=rfc4733
trust_id_inbound=no
{identity}
send_rpid=no

[fritzbox-registration]
type=registration
transport=transport-udp
outbound_auth=fritzbox-auth
server_uri=sip:{host}:{sip_port}
client_uri=sip:{username}@{host}:{sip_port}
contact_user={username}
retry_interval=60
forbidden_retry_interval=600
expiration=300
line=yes
endpoint={endpoint}

[fritzbox-identify]
type=identify
endpoint={endpoint}
match={host}
''',
        'ari.conf': f'''[general]
enabled=yes
pretty=no

[{ari_user}]
type=user
read_only=no
password={ari_password}
''',
        'http.conf': f'''[general]
enabled=yes
bindaddr=127.0.0.1
bindport={ari_port}
''',
        'extensions.conf': '''[fritzbox-reject]
; This adapter never answers unsolicited incoming calls.
exten => _.,1,Hangup(21)
exten => s,1,Hangup(21)
''',
        'rtp.conf': '''[general]
rtpstart=10000
rtpend=10099
icesupport=no
''',
        'chan_websocket.conf': '''[global]
control_message_format=json
''',
        'modules.conf': '''[modules]
autoload=yes
; Never load the obsolete SIP stack or a manager-facing web interface.
noload=chan_sip.so
noload=res_http_post.so
''',
        'manager.conf': '[general]\nenabled=no\nwebenabled=no\n',
        'logger.conf': '[general]\n[logfiles]\nconsole => warning,error,notice\n',
    }


def write_config(directory, env):
    files = render(env)  # Fail before creating any files when validation fails.
    root = Path(directory)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    files['asterisk.conf'] = f'''[directories]
astetcdir => {root}
astmoddir => /usr/lib/asterisk/modules
astvarlibdir => /var/lib/asterisk
astdbdir => /run/asterisk
astkeydir => /run/asterisk
astdatadir => /var/lib/asterisk
astagidir => /var/lib/asterisk/agi-bin
astspooldir => /run/asterisk/spool
astrundir => /run/asterisk
astlogdir => /run/asterisk/log

[options]
verbose=0
debug=0
'''
    for subdir in ('spool', 'log'):
        # Don't touch host-global paths when used as a library by unit tests.
        if str(root) == CONFIG_DIR:
            (root.parent / subdir).mkdir(mode=0o700, exist_ok=True)
    for name, text in files.items():
        path = root / name
        # All files are on private tmpfs; O_NOFOLLOW also refuses stray symlinks.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(text)


def main():
    os.umask(0o077)
    try:
        write_config(CONFIG_DIR, os.environ)
    except (ValueError, OSError) as error:
        # OSError messages can contain secret file paths; only validation errors
        # have deliberately redacted, operator-facing messages.
        detail = str(error) if isinstance(error, ValueError) else 'cannot write private configuration'
        print('FRITZ!Box sidecar configuration: ' + detail, file=sys.stderr)
        return 2
    os.execvp('asterisk', ['asterisk', '-f', '-C', CONFIG_DIR + '/asterisk.conf'])
    return 0


if __name__ == '__main__':
    sys.exit(main())
