"""Configuration-only tests: no SIP registration, Docker, or credentials needed."""
import importlib.util
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('fritzbox_config', Path(__file__).with_name('configure.py'))
assert SPEC is not None and SPEC.loader is not None
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)


class ConfigTests(unittest.TestCase):
    def env(self, **overrides):
        return {
            'FRITZBOX_HOST': '192.0.2.1',
            'FRITZBOX_SIP_USERNAME': 'test-phone',
            'FRITZBOX_SIP_PASSWORD': 'test-sip-password',
            'SMITLINE_ASTERISK_ARI_PASSWORD': 'test-ari-password-for-fixture',
            **overrides,
        }

    def test_outbound_registration_and_rejected_inbound(self):
        files = config.render(self.env())
        pjsip = files['pjsip.conf']
        self.assertIn('server_uri=sip:192.0.2.1:5060', pjsip)
        self.assertIn('client_uri=sip:test-phone@192.0.2.1:5060', pjsip)
        self.assertIn('contact=sip:192.0.2.1:5060', pjsip)
        self.assertIn('direct_media=no', pjsip)
        self.assertIn('allow=alaw,ulaw', pjsip)
        self.assertIn('context=fritzbox-reject', pjsip)
        self.assertIn('Hangup(21)', files['extensions.conf'])
        self.assertIn('bindaddr=127.0.0.1', files['http.conf'])
        self.assertIn('bind=0.0.0.0:5067', pjsip)
        self.assertIn('control_message_format=json', files['chan_websocket.conf'])

    def test_endpoint_and_ari_settings_match_daemon_contract(self):
        files = config.render(self.env(SMITLINE_ASTERISK_ENDPOINT='my-fritz',
                                      SMITLINE_ASTERISK_ARI_USERNAME='my-user'))
        self.assertIn('[my-fritz]\ntype=endpoint', files['pjsip.conf'])
        self.assertIn('[my-user]\ntype=user', files['ari.conf'])
        self.assertIn('read_only=no', files['ari.conf'])

    def test_caller_id_is_optional_and_asserted(self):
        pjsip = config.render(self.env())['pjsip.conf']
        self.assertNotIn('callerid=', pjsip)
        self.assertIn('send_pai=no', pjsip)
        pjsip = config.render(self.env(FRITZBOX_CALLER_ID='+4930123456'))['pjsip.conf']
        self.assertIn('callerid=<+4930123456>', pjsip)
        self.assertIn('send_pai=yes', pjsip)
        self.assertIn('from_user=test-phone', pjsip)

    def test_missing_and_injected_values_are_rejected_without_leaks(self):
        cases = [('FRITZBOX_SIP_PASSWORD', ''),
                 ('FRITZBOX_HOST', 'fritz.box\n[evil]'),
                 ('FRITZBOX_HOST', 'https://fritz.box'),
                 ('FRITZBOX_HOST', 'fritz.box;bad'),
                 ('FRITZBOX_SIP_USERNAME', 'test@other'),
                 ('FRITZBOX_SIP_PASSWORD', 'secret\n[evil]'),
                 ('FRITZBOX_SIP_PASSWORD', 'secret;comment'),
                 ('FRITZBOX_SIP_PASSWORD', '>fixture-sip-password'),
                 ('SMITLINE_ASTERISK_ARI_PASSWORD', '>fixture-ari-password'),
                 ('SMITLINE_ASTERISK_ENDPOINT', 'global'),
                 ('SMITLINE_ASTERISK_ENDPOINT', 'fritzbox-auth'),
                 ('SMITLINE_ASTERISK_ARI_USERNAME', 'general'),
                 ('SMITLINE_ASTERISK_ARI_PASSWORD', 'short'),
                 ('SMITLINE_ASTERISK_ENDPOINT', '../../evil'),
                 ('SMITLINE_ASTERISK_ENDPOINT', 'incompatible.endpoint'),
                 ('FRITZBOX_CALLER_ID', '030 123456'),
                 ('FRITZBOX_CALLER_ID', '+49301\n[evil]'),
                 ('FRITZBOX_CALLER_ID', '"Evil" <123>'),
                 ('FRITZBOX_SIP_BIND_PORT', '0'),
                 ('FRITZBOX_ARI_PORT', '65536')]
        for name, value in cases:
            with self.subTest(name=name, value=value):
                with self.assertRaises(ValueError) as raised:
                    config.render(self.env(**{name: value}))
                if name.endswith('PASSWORD') and value:
                    self.assertNotIn(value, str(raised.exception))

    def test_password_files_and_no_ambiguous_sources(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'sip-password'
            path.write_text('from-file-sip-password\n')
            env = self.env(FRITZBOX_SIP_PASSWORD='', FRITZBOX_SIP_PASSWORD_FILE=str(path))
            files = config.render(env)
            self.assertIn('password=from-file-sip-password', files['pjsip.conf'])
            with self.assertRaises(ValueError):
                config.render({**env, 'FRITZBOX_SIP_PASSWORD': 'ambiguous'})

    def test_private_files_and_idempotent_regeneration(self):
        with tempfile.TemporaryDirectory() as root:
            config.write_config(root, self.env())
            config.write_config(root, self.env())
            for path in Path(root).iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(root).stat().st_mode), 0o700)
            self.assertIn('astetcdir => ' + root, (Path(root) / 'asterisk.conf').read_text())

    def test_failed_validation_does_not_create_partial_files(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                config.write_config(root, self.env(FRITZBOX_SIP_PASSWORD=''))
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_config_error_exits_without_secret_or_traceback(self):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name('configure.py'))],
                                env=self.env(FRITZBOX_SIP_PASSWORD='secret;must-not-appear'),
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('secret;must-not-appear', result.stderr)
        self.assertNotIn('Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main()
