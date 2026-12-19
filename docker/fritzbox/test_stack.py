"""Validate the single-stack Compose file without starting Docker or any calls."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ([os.environ['SMITLINE_TEST_COMPOSE']] if os.environ.get('SMITLINE_TEST_COMPOSE')
           else [shutil.which('docker'), 'compose'] if shutil.which('docker') else None)


@unittest.skipUnless(COMPOSE, 'Docker Compose CLI is not installed')
class StackTests(unittest.TestCase):
    def config(self, overrides=None, expect_ok=True):
        env = {key: value for key, value in os.environ.items() if key in ('PATH', 'HOME', 'TMPDIR')}
        env.update(OPENAI_API_KEY='sk-fixture', SMITLINE_OWNER_NAME='Fixture Owner',
                   SMITLINE_ASTERISK_ARI_PASSWORD='fixture-local-ari-password',
                   FRITZBOX_HOST='192.0.2.1', FRITZBOX_SIP_USERNAME='fixture-phone',
                   FRITZBOX_SIP_PASSWORD='fixture-sip-password')
        env.update(overrides or {})
        assert COMPOSE is not None
        result = subprocess.run(COMPOSE + ['-f', str(ROOT / 'compose.asterisk.yaml'),
                                'config', '--format', 'json'], env=env, cwd=ROOT,
                                capture_output=True, text=True, timeout=30)
        if not expect_ok:
            self.assertNotEqual(result.returncode, 0)
            for name, value in (overrides or {}).items():
                if value == '':
                    self.assertIn(name, result.stderr)
            return {}
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_stack_is_local_private_and_separates_credentials(self):
        config = self.config()
        self.assertEqual(set(config['services']), {'smitline', 'asterisk', 'console-proxy'})
        smitline, asterisk = (config['services'][name] for name in ('smitline', 'asterisk'))
        self.assertEqual(smitline['network_mode'], 'host')
        self.assertEqual(asterisk['network_mode'], 'host')
        self.assertFalse(smitline.get('ports'))
        self.assertFalse(asterisk.get('ports'))
        self.assertNotIn('FRITZBOX_SIP_PASSWORD', smitline['environment'])
        self.assertNotIn('OPENAI_API_KEY', asterisk['environment'])
        self.assertEqual(smitline['environment']['SMITLINE_PHONE_PROVIDER'], 'asterisk')
        self.assertEqual(smitline['environment']['SMITLINE_ASTERISK_ARI_URL'], 'http://127.0.0.1:8088/ari')
        self.assertEqual(smitline['environment']['SMITLINE_ASTERISK_ARI_PASSWORD'],
                         asterisk['environment']['SMITLINE_ASTERISK_ARI_PASSWORD'])
        self.assertEqual(smitline['environment']['SMITLINE_ASTERISK_ENDPOINT'],
                         asterisk['environment']['SMITLINE_ASTERISK_ENDPOINT'])
        self.assertEqual(smitline['environment']['SMITLINE_ASTERISK_CALLER_ID'], 'fixture-phone')
        self.assertEqual(smitline['environment']['SMITLINE_SERVER_MODE'], '0')
        self.assertEqual(smitline['environment']['SMITLINE_ACCEPT_INBOUND'], '0')
        self.assertEqual(smitline['environment']['SMITLINE_REQUIRE_OWNER'], '0')
        self.assertFalse(any(v.get('source') == '/var/run/docker.sock' for v in smitline['volumes']))
        self.assertTrue(any(v['target'] == '/data' and v['type'] == 'volume' for v in smitline['volumes']))
        self.assertEqual(smitline['depends_on']['asterisk']['condition'], 'service_healthy')
        self.assertEqual(asterisk['user'], '10001:10001')
        self.assertTrue(asterisk['read_only'])

    def test_listening_requires_explicit_opt_in(self):
        for value in (None, '', '0', '1'):
            with self.subTest(value=value):
                config = self.config({} if value is None else {'SMITLINE_LISTEN': value})
                self.assertEqual(config['services']['smitline']['environment']['SMITLINE_LISTEN'],
                                 value or '0')

    def test_voice_defaults_remain_editable_through_mcp(self):
        config = self.config({'SMITLINE_VOICE': 'marin', 'SMITLINE_MEETING_VOICE': 'marin'})
        for service in config['services'].values():
            self.assertNotIn('SMITLINE_VOICE', service.get('environment', {}))
            self.assertNotIn('SMITLINE_MEETING_VOICE', service.get('environment', {}))

    def test_console_proxy_uses_requested_caddyfile_without_credentials(self):
        config = self.config()
        proxy = config['services']['console-proxy']
        self.assertEqual(proxy['image'], 'caddy:2.8')
        self.assertEqual(proxy['network_mode'], 'host')
        self.assertEqual(proxy['depends_on']['smitline']['condition'], 'service_healthy')
        self.assertEqual(proxy['restart'], 'unless-stopped')
        self.assertFalse(proxy.get('environment'))
        self.assertTrue(any(c['source'] == 'caddyfile' and c['target'] == '/etc/caddy/Caddyfile'
                            for c in proxy['configs']))
        self.assertEqual(config['configs']['caddyfile']['content'],
                         ':8096 {\n'
                         '  handle /mcp {\n'
                         '    reverse_proxy 127.0.0.1:8095 {\n'
                         '      header_up Host 127.0.0.1:8095\n'
                         '      header_up -Origin\n'
                         '      flush_interval -1\n'
                         '    }\n'
                         '  }\n'
                         '  handle {\n'
                         '    reverse_proxy 127.0.0.1:8095 {\n'
                         '      header_up Host 127.0.0.1:8095\n'
                         '      header_up Origin http://127.0.0.1:8095\n'
                         '      flush_interval -1\n'
                         '    }\n'
                         '  }\n'
                         '}\n')

    def test_missing_credentials_fail_before_a_stack_can_start(self):
        for name in ('OPENAI_API_KEY', 'SMITLINE_OWNER_NAME', 'SMITLINE_ASTERISK_ARI_PASSWORD',
                     'FRITZBOX_SIP_USERNAME', 'FRITZBOX_SIP_PASSWORD'):
            with self.subTest(name=name):
                self.config({name: ''}, expect_ok=False)

    def test_port_and_volume_overrides_stay_consistent(self):
        config = self.config({'FRITZBOX_ARI_PORT': '18088', 'SMITLINE_VOLUME': 'test-resource-data'})
        self.assertEqual(config['services']['smitline']['environment']['SMITLINE_ASTERISK_ARI_URL'],
                         'http://127.0.0.1:18088/ari')
        self.assertEqual(config['volumes']['data']['name'], 'test-resource-data')
        self.assertEqual(config['services']['smitline']['environment']['SMITLINE_VOLUME'], 'test-resource-data')


if __name__ == '__main__':
    unittest.main()
