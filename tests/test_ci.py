"""Isolated Runtime HTTP integration tests; hook subprocesses cannot spawn children."""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
ID = '12345678-1234-1234-1234-123456789012'
PARENT = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
SPACE = 'fixture-space'
TOKEN = 'fixture-bearer'
HEALTH = {'status': 'ready', 'instance_id': 'fixture-runtime', 'account_id': 'fixture-account',
          'generation': 1, 'capabilities': [], 'active_space_id': SPACE,
          'data_dir': '/fixture', 'workspace_mode': 'normal', 'store_ready': True}
LAUNCHER = r'''
import json, os, pathlib, runpy, sys
root = pathlib.Path(os.environ['TEST_ROOT'])
port = int(os.environ['RSRS_RPC_PORT'])
def audit(event, args):
    denied = event in ('subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn')
    if event == 'socket.connect':
        denied = args[1] != ('127.0.0.1', port)
    if event == 'socket.getaddrinfo':
        denied = args[0] != '127.0.0.1' or args[1] != port
    if event == 'open':
        denied = str(args[0]).replace(chr(92), '/').endswith('/agent.json')
    if denied:
        (root / 'denied').write_text(event, encoding='utf-8')
        raise SystemExit(91)
sys.addaudithook(audit)
sys.path.insert(0, str(pathlib.Path(os.environ['TEST_HOOK']).parent))
sys.argv = [os.environ['TEST_HOOK'], sys.argv[1]]
runpy.run_path(sys.argv[0], run_name='__main__')
'''


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='runtime-hook-', dir=ROOT)
        self.addCleanup(self.temp.cleanup)
        self.case = Path(self.temp.name)
        self.requests = []
        self.health = copy.deepcopy(HEALTH)
        self.responses = {}
        self.memories = {
            ID: {'id': ID, 'title': 'fixture fact', 'content': 'complete fixture body', 'parent_id': PARENT, 'space_id': SPACE},
            PARENT: {'id': PARENT, 'title': 'fixture parent', 'content': 'parent full body', 'space_id': SPACE},
        }
        fixture = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get('Content-Length', 0)))
                body = json.loads(raw) if raw else None
                fixture.requests.append((self.command, self.path, body, self.headers.get('Authorization')))
                path = self.path.split('?', 1)[0]
                code = 200
                if self.headers.get('Authorization') != 'Bearer ' + TOKEN:
                    code, value = 401, {'title': 'Unauthorized'}
                elif path in fixture.responses:
                    code, value = fixture.responses[path]
                    if callable(value):
                        value = value()
                elif path == '/v1/health':
                    value = fixture.health
                elif path == '/v1/status/light':
                    value = {'space_id': SPACE, 'memory_count': 2, 'diary_count': 0, 'indexed_count': 2}
                elif path == '/v1/memories/recall':
                    value = {'hits': [{'score': 0.8, 'memory': fixture.memories[ID]}]}
                elif path.startswith('/v1/memories/') and path[len('/v1/memories/'):] in fixture.memories:
                    value = fixture.memories[path[len('/v1/memories/'):]]
                else:
                    code, value = 404, {'title': 'Not found'}
                data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PATCH = do_DELETE = handle_request
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.url = 'http://127.0.0.1:' + str(self.server.server_port)
        self.launcher = self.case / 'launcher.py'
        self.launcher.write_text(LAUNCHER, encoding='utf-8')
        self.config = self.case / 'config.json'
        self.config.write_text(json.dumps({'skip_prefixes': ['Recap:']}), encoding='utf-8')
        self.env = {k: v for k, v in os.environ.items() if k.upper() in {
            'PATH', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'PATHEXT', 'TEMP', 'TMP', 'COMSPEC'}}
        self.env.update(HOME=str(self.case), USERPROFILE=str(self.case), RSRS_DATA_DIR=str(self.case / 'runtime-root'),
                        RSRS_RPC_PORT=str(self.server.server_port), RSRS_RPC_TOKEN=TOKEN,
                        RESPITE_CONFIG=str(self.config), RESPITE_DATA=str(self.case),
                        RESPITE_LOG=str(self.case / 'log'), RESPITE_PENDING_NUDGE=str(self.case / 'pending'),
                        RESPITE_NUDGE_STATE=str(self.case / 'counter'), RESPITE_TURN_STATE=str(self.case / 'turns'),
                        TEST_ROOT=str(self.case), TEST_HOOK=str(ROOT / 'hooks/respire.py'),
                        PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def call(self, prompt='ordinary project input', event='UserPromptSubmit', session='A', active=False, **extra):
        payload = dict(prompt=prompt, session_id=session, stop_hook_active=active, **extra)
        result = subprocess.run([sys.executable, str(self.launcher), event], input=json.dumps(payload),
                                text=True, encoding='utf-8', capture_output=True, cwd=self.case, env=self.env, timeout=22)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.case / 'denied').exists(), 'Hook attempted forbidden process, network or config access')
        self.assertEqual(result.stderr, '')
        return result.stdout

    def paths(self):
        return [request[1] for request in self.requests]

    def denied(self, output):
        return bool(output and json.loads(output)['hookSpecificOutput']['permissionDecision'] == 'deny')


class CredentialGuard(RuntimeCase):
    def test_normal_input_requires_live_runtime(self):
        out = self.call()
        self.assertIn('fixture fact', out)
        self.assertNotIn('complete fixture body', out)
        self.assertEqual(self.paths(), ['/v1/health', '/v1/memories/recall'])
        self.assertEqual(self.requests[-1][2], {'query': 'ordinary project input', 'top_k': 5})
        self.assertTrue(all(request[3] == 'Bearer ' + TOKEN for request in self.requests))

    def test_credentials_have_zero_calls_and_no_disclosure(self):
        self.test_normal_input_requires_live_runtime()
        for prompt in ('api_key=fixture-sensitive-value', 'remember: password=fixture-sensitive-value',
                       'Bearer fixture-sensitive-value', 'token: fixture-sensitive-value'):
            before = len(self.requests)
            out = self.call(prompt)
            self.assertIn('skipped', out)
            self.assertEqual(len(self.requests), before)
            self.assertNotIn('fixture-sensitive-value', out + (self.case / 'log').read_text(encoding='utf-8'))

    def test_dead_runtime_does_not_pass_positive_control(self):
        self.responses['/v1/health'] = (503, {'title': 'Unavailable'})
        self.assertEqual(self.call(), '')
        self.assertEqual(self.paths(), ['/v1/health'])
        self.assertIn('fatal', (self.case / 'log').read_text(encoding='utf-8'))

    def test_auth_denial_never_retries(self):
        self.env['RSRS_RPC_TOKEN'] = 'wrong-fixture-bearer'
        self.assertEqual(self.call(), '')
        self.assertEqual(self.paths(), ['/v1/health'])

    def test_malformed_recall_is_visible_in_log(self):
        for response in (b'invalid JSON', {'hits': {}}, {'hits': [None]}):
            self.responses['/v1/memories/recall'] = (200, response)
            self.assertEqual(self.call(), '')
        self.assertIn('fatal', (self.case / 'log').read_text(encoding='utf-8'))

    def test_session_defers_status_guidance_until_real_prompt(self):
        self.health['account_id'] = None
        self.responses['/v1/status/light'] = (200, {'memory_count': 0, 'indexed_count': 0})
        self.assertEqual(self.call(event='SessionStart'), '')
        self.assertEqual(self.paths(), ['/v1/health', '/v1/status/light'])
        self.assertEqual(self.call('Recap: internal input'), '')
        out = self.call('/nomem first real request')
        self.assertIn('signed-in account', out)
        self.assertIn('store is empty', out)
        self.assertFalse((self.case / 'pending').exists())
        self.assertEqual(self.call('/nomem second real request'), '')

    def test_session_probe_failure_is_deferred(self):
        self.responses['/v1/status/light'] = (403, {'title': 'Denied'})
        self.assertEqual(self.call(event='SessionStart'), '')
        self.assertIn('unavailable', self.call('/nomem next'))

    def test_on_prompt_restores_pending_nudge_if_do_recall_raises(self):
        import importlib.util
        from unittest import mock
        hooks_dir = str(ROOT / 'hooks')
        sys.path.insert(0, hooks_dir)
        try:
            spec = importlib.util.spec_from_file_location('respire_hook_mod', ROOT / 'hooks' / 'respire.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        finally:
            if sys.path and sys.path[0] == hooks_dir:
                sys.path.pop(0)
        pending_file = self.case / 'pending'
        with mock.patch.dict(os.environ, {'RESPITE_PENDING_NUDGE': str(pending_file),
                                         'RESPITE_TURN_STATE': str(self.case / 'turns')}):
            mod.write_pending_nudge('deferred guidance')
            with mock.patch.object(mod, 'do_recall', side_effect=RuntimeError('boom')):
                with self.assertRaises(RuntimeError):
                    mod.on_prompt({'prompt': 'real question', 'session_id': 's1'},
                                  {'skip_prefixes': [], 'min_prompt_chars': 2, 'log': False}, object())
            self.assertEqual(pending_file.read_text(encoding='utf-8').strip(), 'deferred guidance')

    def test_missing_index_guidance_uses_runtime_routes(self):
        self.responses['/v1/status/light'] = (200, {'memory_count': 3, 'indexed_count': 0})
        self.call(event='SessionStart')
        self.assertIn('/v1/models/catalog', self.call('/nomem next'))

    def test_prefixes_handoff_without_any_runtime_calls(self):
        for prefix in ('记：', '存：', '记录：', '记住：', 'remember:', 'store:'):
            out = self.call(prefix + ' fix the app')
            self.assertIn('Nothing was written', out)
            self.assertIn('DO NOT execute engineering tasks', out)
            self.assertIn('/v1/agent-config', out)
        self.assertEqual(self.requests, [])

    def test_nomem_empty_short_and_internal_have_zero_calls(self):
        for prompt in ('/nomem ignored', '#nomem ignored', '', 'a', 'Recap: internal', '/respire:recall'):
            self.assertEqual(self.call(prompt), '')
        self.assertEqual(self.requests, [])

    def test_slash_command_strips_only_command_token(self):
        self.call('/respire:recall project decision')
        self.assertEqual(self.requests[-1][2]['query'], 'project decision')

    def test_threshold_and_superseded_title_tier(self):
        self.memories[ID]['superseded_by'] = PARENT
        self.assertIn('superseded', self.call())
        self.config.write_text(json.dumps({'recall_threshold': 0.9}), encoding='utf-8')
        self.assertEqual(self.call(), '')

    def test_disabled_guidance_has_zero_calls(self):
        self.config.write_text(json.dumps({'enabled': False}), encoding='utf-8')
        for event in ('SessionStart', 'UserPromptSubmit', 'Stop'):
            self.assertEqual(self.call(event=event), '')
        self.assertEqual(self.requests, [])


def assert_versions(root):
    version=json.loads((root/'kimi.plugin.json').read_text(encoding='utf-8'))['version']
    hook=re.search(r'^VERSION = "([^"]+)"',(root/'hooks/respire.py').read_text(encoding='utf-8'),re.M).group(1)
    if version!=hook:raise ValueError(f'kimi.plugin.json {version} != hook VERSION {hook}')

class VersionConsistency(unittest.TestCase):
    def test_actual_versions_agree(self):
        assert_versions(ROOT)

    def test_each_mismatch_is_rejected(self):
        for component in ('manifest','hook'):
            with self.subTest(component=component), tempfile.TemporaryDirectory() as directory:
                fixture=Path(directory);(fixture/'hooks').mkdir()
                shutil.copy2(ROOT/'kimi.plugin.json',fixture/'kimi.plugin.json')
                shutil.copy2(ROOT/'hooks/respire.py',fixture/'hooks/respire.py')
                version=json.loads((fixture/'kimi.plugin.json').read_text(encoding='utf-8'))['version']
                hook=fixture/'hooks/respire.py'
                hook.write_text(re.sub(r'^VERSION = "[^"]+"',f'VERSION = "{version}"',hook.read_text(encoding='utf-8'),count=1,flags=re.M),encoding='utf-8')
                assert_versions(fixture)
                if component=='hook':hook.write_text(hook.read_text(encoding='utf-8').replace(f'VERSION = "{version}"','VERSION = "999.0.0"',1),encoding='utf-8')
                else:
                    path=fixture/'kimi.plugin.json';doc=json.loads(path.read_text(encoding='utf-8'));doc['version']='999.0.0';path.write_text(json.dumps(doc),encoding='utf-8')
                with self.assertRaises(ValueError):assert_versions(fixture)


class WriteGuard(RuntimeCase):
    def curl(self, body=None, method='POST', route='/v1/memories', flags='-q -sS', bearer=TOKEN, origin=None):
        payload = {'title': 'a fact', 'content': 'a full fact', 'importance': 'important',
                   'parent_id': PARENT, 'expected_scope': dict({key: self.health[key] for key in ('account_id', 'instance_id', 'generation')}, space_id=SPACE)}
        if body is not None:
            payload.update(body)
        return (f"curl {flags} -X{method} -H 'Authorization: Bearer {bearer}' "
                f"--json '{json.dumps(payload)}' '{origin or self.url}{route}'")

    def guard(self, command=None, tool='Shell', **inputs):
        if command is not None:
            inputs['command'] = command
        return self.call(event='PreToolUse', tool_name=tool, tool_input=inputs)

    def test_all_six_write_tools_and_prefixes_are_guarded(self):
        for operation in ('remember', 'update', 'attach', 'extract', 'forget', 'restore'):
            for prefix in ('memory_', 'mcp__respire__', 'mcp__respire__memory_', 'functions.memory_', 'functions.mcp__respire__memory_', 'mcp__filesystem__memory_'):
                with self.subTest(tool=prefix + operation):
                    self.assertTrue(self.denied(self.guard(tool=prefix + operation)))
            for prefix in ('', 'mcp__filesystem__', 'mcp__host__', 'functions.'):
                with self.subTest(tool=prefix + operation):
                    self.assertEqual(self.guard(tool=prefix + operation), '')
        self.assertEqual(self.requests, [])

    def test_read_tools_and_non_memory_commands_pass(self):
        for tool in ('memory_recall', 'mcp__respire__memory_show', 'functions.read_file'):
            self.assertEqual(self.guard(tool=tool), '')
        for command in ('git status', 'echo hello', 'echo "unterminated'):
            self.assertEqual(self.guard(command), '')
        self.assertEqual(self.requests, [])

    def test_literal_creation_checks_bearer_scope_and_parent(self):
        self.assertEqual(self.guard(self.curl()), '')
        self.assertEqual(self.paths(), ['/v1/health', '/v1/memories/' + PARENT + '?space_id=' + SPACE, '/v1/health'])
        self.assertTrue(all(request[0] == 'GET' and request[3] == 'Bearer ' + TOKEN for request in self.requests))

    def test_rpc_token_placeholders_check_scope_and_parent_without_disclosure(self):
        for bearer in ('$RSRS_RPC_TOKEN', '${RSRS_RPC_TOKEN}'):
            for flag in ('-H ', '-H', '-sSH', '--header ', '--header='):
                with self.subTest(bearer=bearer, flag=flag):
                    self.requests.clear()
                    command = self.curl(bearer=bearer).replace(
                        f"-H 'Authorization: Bearer {bearer}'", f'{flag}"Authorization: Bearer {bearer}"')
                    self.assertNotIn(TOKEN, command)
                    self.assertEqual(self.guard(command), '')
                    self.assertEqual(self.paths(), ['/v1/health', '/v1/memories/' + PARENT + '?space_id=' + SPACE, '/v1/health'])
                    self.assertTrue(all(request[0] == 'GET' and request[3] == 'Bearer ' + TOKEN for request in self.requests))
            for body in ({'parent_id': ''}, {'expected_scope': {}}):
                self.assertTrue(self.denied(self.guard(self.curl(body, bearer=bearer))))
            self.assertTrue(self.denied(self.guard(self.curl(bearer=bearer, origin='http://example.invalid'))))

    def test_rpc_token_placeholders_use_guard_client_file_token(self):
        del self.env['RSRS_RPC_TOKEN']
        token_file = Path(self.env['RSRS_DATA_DIR']) / 'runtime' / 'token'
        token_file.parent.mkdir(parents=True)
        token_file.write_text(TOKEN, encoding='utf-8')
        for bearer in ('$RSRS_RPC_TOKEN', '${RSRS_RPC_TOKEN}'):
            with self.subTest(bearer=bearer):
                self.requests.clear()
                self.assertEqual(self.guard(self.curl(bearer=bearer)), '')
                self.assertEqual(self.paths(), ['/v1/health', '/v1/memories/' + PARENT + '?space_id=' + SPACE, '/v1/health'])
                self.assertTrue(all(request[3] == 'Bearer ' + TOKEN for request in self.requests))
        self.env['RSRS_RPC_TOKEN'] = 'wrong-token'
        for bearer in ('$RSRS_RPC_TOKEN', '${RSRS_RPC_TOKEN}'):
            self.requests.clear()
            self.assertTrue(self.denied(self.guard(self.curl(bearer=bearer))))
            self.assertEqual(self.paths(), ['/v1/health'])

    def test_other_dynamic_bearers_and_placeholder_extensions_deny(self):
        for bearer in ('$OTHER_TOKEN', '${OTHER_TOKEN}', '$RSRS_RPC_TOKEN_SUFFIX',
                       '${RSRS_RPC_TOKEN:-other}', '${RSRS_RPC_TOKEN}suffix',
                       '${RSRS_RPC_TOKEN}$(printf suffix)', '$RSRS_RPC_TOKEN $OTHER_TOKEN',
                       '$(printf token)', '`printf token`'):
            for quote in ("'", '"'):
                with self.subTest(bearer=bearer, quote=quote):
                    command = self.curl(bearer=bearer).replace(
                        f"'Authorization: Bearer {bearer}'", f'{quote}Authorization: Bearer {bearer}{quote}')
                    output = self.guard(command)
                    self.assertTrue(self.denied(output))
                    self.assertNotIn(TOKEN, output)
        self.assertTrue(all(request[1] == '/v1/health' for request in self.requests))

    def test_shell_names_and_cmd_field_are_guarded(self):
        for tool in ('Bash', 'Shell', 'functions.exec_command', 'mcp__host__run_shell_command', 'functions.shell'):
            self.assertTrue(self.denied(self.guard(tool=tool, cmd=self.curl({'parent_id': ''}))))
        self.assertTrue(all(request[1] == '/v1/health' for request in self.requests))

    def test_command_does_not_hide_cmd_or_script(self):
        for key in ('cmd', 'script'):
            self.assertTrue(self.denied(self.guard('echo safe', **{key: self.curl({'parent_id': ''})})))

    def test_non_string_shell_inputs_fail_closed(self):
        for value in (None, [], ['curl', self.url + '/v1/memories'], {}, 3):
            self.assertTrue(self.denied(self.call(event='PreToolUse', tool_name='Shell', tool_input={'command': value})))

    def test_dequoted_url_and_joined_short_flags(self):
        command = self.curl(flags='-q -sfSXPOST').replace(' -XPOST', '').replace(f"'{self.url}/v1/memories'", f'{self.url}/v1/"memories"')
        self.assertEqual(self.guard(command), '')
        self.assertIn('/v1/memories/' + PARENT + '?space_id=' + SPACE, self.paths())
        bad = self.curl({'parent_id': ''}).replace(f"'{self.url}/v1/memories'", f'{self.url}/v1/"memories"')
        self.assertTrue(self.denied(self.guard(bad)))

    def test_attached_header_data_and_request_flags(self):
        payload = json.dumps({'content': 'fact', 'importance': 'important', 'parent_id': PARENT,
                              'expected_scope': dict({key: self.health[key] for key in ('account_id', 'instance_id', 'generation')}, space_id=SPACE)})
        command = f"curl -q -sSXPOST -H'Authorization: Bearer {TOKEN}' -d'{payload}' {self.url}/v1/memories"
        self.assertEqual(self.guard(command), '')

    def test_read_only_requests_do_not_check_parents(self):
        for command in (f'curl -q {self.url}/v1/memories', f'curl --disable -XGET {self.url}/v1/memories/{ID}',
                        f'curl -q -i {self.url}/v1/memories', f'curl -q -sSi {self.url}/v1/memories',
                        f'curl -q --include {self.url}/v1/memories',
                        f"curl -q --json '{{}}' {self.url}/v1/memories/recall",
                        f"curl -q --json '{{}}' {self.url}/v1/memories/candidates"):
            self.assertEqual(self.guard(command), '')
        self.assertEqual(self.requests, [])

    def test_curl_without_leading_disable_config_on_memories_denies(self):
        for command in (f'curl {self.url}/v1/memories',
                        f'curl -sS {self.url}/v1/memories',
                        f'curl -sS -q {self.url}/v1/memories',
                        self.curl(flags='-sS')):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_trivial_create_still_checks_auth_and_scope(self):
        self.assertEqual(self.guard(self.curl({'importance': 'trivial', 'parent_id': PARENT})), '')
        self.assertTrue(self.denied(self.guard(self.curl({'importance': 'trivial'}, bearer='wrong-token'))))

    def test_important_create_and_merge_need_parent(self):
        for route in ('/v1/memories', '/v1/memories/merge'):
            self.assertTrue(self.denied(self.guard(self.curl({'parent_id': None}, route=route))))
        self.assertTrue(self.denied(self.guard(self.curl({'importance': 'trivial', 'parent_id': None}, route='/v1/memories/merge'))))

    def test_empty_bad_and_self_parents_are_rejected(self):
        for parent in ('', None, 'not-an-id', 'a' * 8):
            self.assertTrue(self.denied(self.guard(self.curl({'parent_id': parent}))))
        self.assertTrue(self.denied(self.guard(self.curl({'parent_id': ID}, method='PATCH', route='/v1/memories/' + ID))))

    def test_promotion_reads_target_and_existing_parent(self):
        payload = {'importance': 'important', 'expected_scope': dict({key: self.health[key] for key in ('account_id', 'instance_id', 'generation')}, space_id=SPACE)}
        command = f"curl -q -XPATCH -H 'Authorization: Bearer {TOKEN}' --json '{json.dumps(payload)}' {self.url}/v1/memories/{ID}"
        self.assertEqual(self.guard(command), '')
        self.assertIn('/v1/memories/' + ID + '?space_id=' + SPACE, self.paths())
        self.assertIn('/v1/memories/' + PARENT + '?space_id=' + SPACE, self.paths())
        self.memories[ID]['parent_id'] = None
        self.assertTrue(self.denied(self.guard(command)))
        reparent_promo = f"curl -q -XPATCH -H 'Authorization: Bearer {TOKEN}' --json '{json.dumps(dict(payload, parent_id=PARENT))}' {self.url}/v1/memories/{ID}"
        self.assertTrue(self.denied(self.guard(reparent_promo)))

    def test_parent_auth_schema_and_space_errors_deny(self):
        for code, response in ((403, {}), (404, {}), (200, {'id': PARENT}),
                               (200, {'id': ID, 'content': 'body', 'space_id': SPACE}),
                               (200, {'id': PARENT, 'content': 'body', 'space_id': 'other-space'})):
            self.responses['/v1/memories/' + PARENT] = (code, response)
            self.assertTrue(self.denied(self.guard(self.curl())))

    def test_origin_and_bearer_must_match_local_reader(self):
        for command in (self.curl(origin='http://example.invalid'), self.curl(bearer='wrong-token'),
                        self.curl().replace('Authorization:', 'X-Other:')):
            self.assertTrue(self.denied(self.guard(command)))

        self.assertTrue(all(request[1] == '/v1/health' for request in self.requests))

    def test_missing_wrong_and_malformed_scope_deny(self):
        for scope in (None, {}, {'account_id': 'other'}, dict(account_id='other', instance_id='fixture-runtime', generation=1),
                      dict(account_id='fixture-account', instance_id='fixture-runtime', generation=True),
                      dict(account_id='fixture-account', instance_id='fixture-runtime', generation=1),
                      dict(account_id='fixture-account', instance_id='fixture-runtime', generation=1, space_id='other-space')):
            self.assertTrue(self.denied(self.guard(self.curl({'expected_scope': scope}))))

    def test_mode_account_and_generation_changes_deny(self):
        for key, value in (('workspace_mode', 'readonly'), ('workspace_mode', 'off'), ('store_ready', False), ('account_id', None)):
            self.health = dict(HEALTH, **{key: value})
            self.assertTrue(self.denied(self.guard(self.curl())))
        self.health = dict(HEALTH)
        def switched_parent():
            self.health['generation'] += 1
            return self.memories[PARENT]
        self.responses['/v1/memories/' + PARENT] = (200, switched_parent)
        self.assertTrue(self.denied(self.guard(self.curl())))

    def test_missing_or_invalid_write_readiness_deny(self):
        for key, invalid in (('store_ready', (None, False, 1, 'true')),
                             ('workspace_mode', (None, '', 'unknown'))):
            for missing, value in ((True, None), *((False, value) for value in invalid)):
                with self.subTest(key=key, missing=missing, value=value):
                    self.health = dict(HEALTH)
                    if missing:
                        del self.health[key]
                    else:
                        self.health[key] = value
                    self.requests.clear()
                    self.assertTrue(self.denied(self.guard(self.curl())))
                    self.assertEqual(self.paths(), ['/v1/health'])

    def test_empty_payload_space_cannot_override_expected_scope(self):
        for active_space in (None, ''):
            with self.subTest(active_space=active_space):
                self.health = dict(HEALTH)
                if active_space is None:
                    del self.health['active_space_id']
                else:
                    self.health['active_space_id'] = active_space
                self.requests.clear()
                self.assertTrue(self.denied(self.guard(self.curl({'space_id': ''}))))
                self.assertEqual(self.paths(), ['/v1/health'])

    def test_force_and_parent_clearing_deny(self):
        for key in ('force', 'force_store', 'clear_parent', 'no_parent'):
            self.assertTrue(self.denied(self.guard(self.curl({key: True}))))

    def test_opaque_commands_substitutions_files_and_wrappers_deny(self):
        for command in (f'curl -XPOST --json @payload.json {self.url}/v1/memories',
                        f'curl -XPOST --data-binary @- {self.url}/v1/memories',
                        f'curl -XPOST --json "$BODY" {self.url}/v1/memories',
                        'sh -c ' + json.dumps(self.curl()),
                        'env ' + self.curl(), 'eval ' + self.curl(),
                        self.curl() + ' > out', self.curl().replace('curl ', 'curl -L ', 1),
                        self.curl().replace('curl ', 'curl --config cfg ', 1),
                        self.curl() + ' --next http://example.invalid',
                        self.curl().replace('/v1/memories', '/v1/other/../memories'),
                        self.curl().replace('/v1/memories', '/v1/%6demories'),
                        self.curl() + " '"):
            self.assertTrue(self.denied(self.guard(command)), command)

    def test_http_configs_without_literal_memory_path_deny(self):
        for client in ('curl', 'curl.exe', '/usr/bin/curl', 'wget', 'wget.exe'):
            flags_list = ('--config cfg', '--config=cfg')
            if 'curl' in client:
                flags_list += ('-K cfg', '-Kcfg', '-sSKcfg', '-vKcfg', '-4Kcfg')
            for flags in flags_list:
                with self.subTest(client=client, flags=flags):
                    self.assertTrue(self.denied(self.guard(f'{client} {flags} http://127.0.0.1:15169/')))
        self.assertTrue(self.denied(self.guard('echo safe; curl -K cfg "$RSRS_RPC_URL"')))
        self.assertEqual(self.requests, [])

    def test_http_file_indirection_without_memory_signals_deny(self):
        for client, flags_list in (
                ('curl', ('-K cfg', '-Kcfg', '-sSKcfg', '--config cfg', '--config=cfg')),
                ('wget', ('-i urls', '-iurls', '--input-file urls', '--input-file=urls',
                          '--config cfg', '--config=cfg', '--post-file body', '--post-file=body',
                          '--body-file body', '--body-file=body'))):
            for flags in flags_list:
                for target in ('', ' https://example.invalid/'):
                    with self.subTest(client=client, flags=flags, target=target):
                        self.assertTrue(self.denied(self.guard(f'{client} {flags}{target}')))
        self.assertEqual(self.requests, [])

    def test_dynamic_v1_write_options_without_literal_memories_deny(self):
        for client, flags in (('curl', '-d {}'), ('curl', '-sSd{}'),
                              ('curl', '--data-raw={}'), ('curl', '--data-binary {}'),
                              ('curl', '--json {}'), ('curl', '-F key=value'),
                              ('curl', '-T body'), ('curl', '-X POST'),
                              ('curl', '-sSXDELETE'), ('curl', '--request PATCH'),
                              ('curl', '--request=POST'), ('wget', '--post-data=body')):
            for url in ('"https://example.invalid/v1/${a}${b}"',
                        '"https://example.invalid/v1/$endpoint"'):
                with self.subTest(client=client, flags=flags, url=url):
                    self.assertTrue(self.denied(self.guard(f'{client} {flags} {url}')))
        for command in ('a=mem; b=ories; curl -d {} "https://example.invalid/v1/${a}${b}"',
                        "cmd /c 'curl -XPOST https://example.invalid/v1/%a%%b%'",
                        "cmd /v:on /c 'curl -XPOST https://example.invalid/v1/!a!!b!'",
                        "sh -c 'curl --json {} https://example.invalid/v1/${a}${b}'"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_dynamic_write_urls_across_segments_deny(self):
        for client, flags in (('curl', '-XPOST -d {}'), ('curl', '--form key=value'),
                              ('curl', '--form=key=value'), ('curl', '--form-string key=value'),
                              ('curl', '--upload-file body'), ('curl', '--upload-file=body'),
                              ('curl', '--data-urlencode key=value'), ('curl', '--request=PATCH'),
                              ('wget', '--post-data=body'), ('wget', '--body-data body'),
                              ('wget', '--body-data=body'), ('wget', '--method POST'),
                              ('wget', '--method=POST'), ('wget', '--method=DELETE')):
            for url in ('"$A$B"', '"${A}${B}"'):
                command = f'A=/v1; B=/memories; {client} {flags} {url}'
                for key in ('command', 'cmd', 'script'):
                    with self.subTest(command=command, key=key):
                        self.assertTrue(self.denied(self.guard(**{key: command})))
        for command in ('curl -XPOST --json \'{}\' "$b/"',
                        'curl -XPOST --json \'{}\' "${base}/"',
                        'curl -XPOST --json \'{}\' "$(printf %s https://example.invalid/)"',
                        'curl -XPOST --json \'{}\' `printf https://example.invalid/`',
                        'curl --url="$A$B" --form key=value',
                        'curl --url "$A$B" --upload-file body',
                        "sh -c 'A=/v1; B=/memories; curl -XPOST -d {} \"$A$B\"'",
                        "cmd /c 'set A=/v1 & set B=/memories & curl -XPOST -d {} %A%%B%'",
                        "cmd /v:on /c 'curl -XPOST -d {} !A!!B!'",
                        'wget --post-data=body "$b/"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_mutating_inspectors_deny(self):
        for command in ("awk 'BEGIN {system(\"touch marker\")} /memories/' /v1/input",
                        "awk -v a=/v1 -v b=memories 'BEGIN {system(\"touch marker\")}'",
                        r"sed -n '/\/v1\/memories/e touch marker' README.md",
                        r"sed -n 's#/v1/memories#value#e' README.md",
                        "sed -n '1e touch marker' docs/v1/memories.txt",
                        "sed '1etouch marker' docs/v1/memories.txt",
                        "sed -n -e '1etouch marker' docs/v1/memories.txt",
                        "sed -n -e'1etouch marker' docs/v1/memories.txt",
                        'sed -i s/a/b/ docs/v1/memories.txt',
                        'sed --in-place=.bak s/a/b/ docs/v1/memories.txt',
                        'git -c alias.inspect=!touch inspect docs/v1/memories.txt',
                        "git -c 'alias.inspect=!touch marker' inspect /v1/ memories",
                        'find docs/v1/memories -delete',
                        'find . -path /v1/ -name memories -delete',
                        'find docs/v1/memories -execdir touch marker \\;',
                        "env sed -i s/a/b/ docs/v1/memories.txt",
                        "sh -c 'find docs/v1/memories -delete'"):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_read_only_memory_path_inspection_passes(self):
        for command in ('grep -n /v1/memories README.md', 'rg -F /v1/memories .',
                        'cat docs/v1/memories.txt', 'git grep /v1/memories',
                        'head docs/v1/memories.txt', 'tail docs/v1/memories.txt',
                        'less docs/v1/memories.txt', 'ls docs/v1/memories',
                        'find . -path "*/v1/memories*"', 'jq . docs/v1/memories.json',
                        r"sed -n '/\/v1\/memories/p' README.md",
                        "sed -n -e '/v1/memories/p' README.md",
                        "sed -n -e'/v1/memories/p' README.md",
                        r"awk '/\/v1\/memories/ {print}' README.md",
                        'env rg -F /v1/memories .',
                        "sh -c 'git grep /v1/memories'",
                        'rg /v1/memories . | head -n 5',
                        'rg -i curl docs/v1/memories.txt',
                        "sed -i 's|http://old|https://new|' config.ini",
                        "sed -i 's/x/y/' node.js",
                        'find . -delete http.log',
                        "git config alias.x '!rm' http.log",
                        "sed -i 's|curl|curl -s|' notes.md",
                        "find . -name 'curl*' -delete",
                        'grep -rn "/v1/memories" "$DIR"',
                        *(f'{tool} /v1/memories "$DIR"' for tool in (
                            'rg', 'cat', 'head', 'tail', 'less', 'ls', 'find', 'jq',
                            'sed', 'awk', 'git', 'diff', 'wc', 'file'))):
            for key in ('command', 'cmd', 'script'):
                with self.subTest(command=command, key=key):
                    self.assertEqual(self.guard(**{key: command}), '')
        self.assertTrue(self.denied(self.guard('cat /v1/memories "$(curl -K cfg)"')))
        self.assertTrue(self.denied(self.guard('grep /v1/memories "`curl -K cfg`"')))
        self.assertTrue(self.denied(self.guard('rg /v1/memories .; curl -K cfg')))
        self.assertTrue(self.denied(self.guard('find /v1/memories -exec curl -K cfg \\;')))
        self.assertTrue(self.denied(self.guard("awk 'BEGIN {system(\"curl -d {} /v1/memories\")}'")))
        self.assertEqual(self.requests, [])

    def test_http_interpolation_with_memory_signals_deny(self):
        for command in ('curl -XPOST --json \'{}\' "$RSRS_BASE/"',
                        'curl -XPOST --json \'{}\' "${RSRS_BASE}/"',
                        'curl -XPOST --json \'{}\' "https://example.invalid/v1/$RSRS_ENDPOINT"',
                        'curl -XPOST --json \'{}\' "$(printf %s http://127.0.0.1:15169/)"',
                        'curl -XPOST --json \'{}\' `printf http://127.0.0.1:15169/`',
                        'wget --post-data=body "$RSRS_BASE/"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_nested_shell_http_configs_and_interpolation_deny(self):
        shells = ("bash -c", "bash -lc", "bash -ec", "bash -lce",
                  "sh -c", "sh -lc", "cmd /c", "powershell -Command",
                  "powershell -c", "powershell -NoProfile -c",
                  "pwsh -NoProfile -Command")
        for prefix in ("", "env ", "busybox ", "command ", "exec ", "sudo ",
                       "env busybox command exec sudo ", "/usr/bin/env "):
            for shell in shells:
                variable = '%RSRS_BASE%' if shell == "cmd /c" else '"$RSRS_BASE/$m"'
                for script in ("curl -K cfg http://127.0.0.1:15169/", "curl --config cfg $RSRS_RPC_URL",
                               "curl -XPOST --json {} " + variable):
                    command = prefix + shell + " '" + script + "'"
                    with self.subTest(command=command):
                        self.assertTrue(self.denied(self.guard(command)))
        for command in ('bash -lc "sh -ec \'curl -K cfg http://127.0.0.1:15169/\'"',
                        'env bash -lc "busybox sh -ec \'curl --config cfg $RSRS_RPC_URL\'"'):
            with self.subTest(command=command):
                self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_shell_wrapper_and_shell_options_deny(self):
        for shell in ("env -i bash -c", "env X=1 sh -lc",
                      "env -u X -- X=1 bash -c", "env --chdir /tmp bash -c",
                      "sudo -u root dash -ec", "sudo --user=root X=1 bash -c",
                      "command -p zsh -c", "exec -a foo ash -c", "busybox ash -c",
                      "env -i X=1 command -p exec -a foo sudo -u root busybox ash -c",
                      "bash --rcfile f -c", "bash -o pipefail -c",
                      "bash +o pipefail -lc", "bash --init-file f -ec",
                      "bash -O extglob -c", "bash --rcfile -c -lc",
                      "zsh -o errexit -c", "cmd /d /s /c",
                      "powershell -ExecutionPolicy Bypass -Command",
                      "pwsh -WorkingDirectory f -c"):
            variable = '%RSRS_BASE%' if shell.startswith("cmd ") else '"$RSRS_BASE/$m"'
            for script in ("curl -K cfg http://127.0.0.1:15169/", "curl --config cfg $RSRS_RPC_URL",
                           "curl -XPOST --json {} " + variable):
                command = shell + " '" + script + "'"
                with self.subTest(command=command):
                    self.assertTrue(self.denied(self.guard(command)))
        self.assertEqual(self.requests, [])

    def test_literal_non_memory_http_and_quoted_dollars_pass(self):
        for command in ('curl https://example.invalid/', 'wget https://example.invalid/',
                        'curl -dOK https://example.invalid/',
                        "curl -H'X-Label: K' https://example.invalid/",
                        'echo $HOME; curl https://example.invalid/',
                        "bash -lc 'curl https://example.invalid/'",
                        "sh -ec 'curl https://example.invalid/'",
                        "env bash -c 'curl https://example.invalid/'",
                        "env -i X=1 bash --rcfile f -c 'curl https://example.invalid/'",
                        "sudo -u root bash -o pipefail -lc 'curl https://example.invalid/'",
                        "command -p exec -a foo busybox ash -ec 'curl https://example.invalid/'",
                        "env -u bash echo 'bash -c curl -K cfg'",
                        "sudo -u bash echo 'bash -c curl -K cfg'",
                        "exec -a bash echo 'bash -c curl -K cfg'",
                        "busybox sh -c 'curl https://example.invalid/'",
                        "bash --rcfile -c script.sh 'curl -K cfg'",
                        "powershell -ConfigurationName -c -File script.ps1 'curl -K cfg'",
                        "bash -- script.sh -c 'curl -K cfg'",
                        "env X=1 bash script.sh -c 'curl -K cfg'",
                        "command exec sudo bash -lc 'curl https://example.invalid/'",
                        "powershell -NoProfile -c 'curl https://example.invalid/'",
                        "bash script.sh -c 'curl -K cfg'",
                        "curl --json '{\"content\": \"$5\"}' https://example.invalid/"):
            with self.subTest(command=command):
                self.assertEqual(self.guard(command), '')
        self.assertEqual(self.requests, [])

    def test_dynamic_v1_get_requests_pass(self):
        for flags in ('', '-XGET', '-X GET', '-sSXGET', '-sSX GET', '--request=GET', '--request GET'):
            with self.subTest(flags=flags):
                self.assertEqual(self.guard(f'curl {flags} "https://example.invalid/v1/$endpoint"'), '')
        self.assertEqual(self.requests, [])

    def test_unrelated_dynamic_http_passes(self):
        for command in ('curl -s https://api.example.com/repos/$ID',
                        'curl -s "https://api.example.com/repos/${ID}"',
                        'wget "https://api.example.com/repos/$ID"',
                        'curl -i https://example.invalid/',
                        'curl -si https://example.invalid/',
                        'curl --include https://example.invalid/',
                        'curl --data "$body" https://example.invalid/',
                        'curl --header "$header" https://example.invalid/',
                        'curl -XPOST --json \'$literal\' https://example.invalid/',
                        'curl -XPOST --json \'{}\' \'$literal\'',
                        "bash -lc 'curl -s https://api.example.com/repos/$ID'",
                        "cmd /c 'curl https://api.example.com/repos/%ID%'",
                        'echo /v1/ memories; curl https://api.example.com/repos/$ID'):
            with self.subTest(command=command):
                self.assertEqual(self.guard(command), '')
        self.assertEqual(self.requests, [])

    def test_split_memory_paths_in_http_and_script_commands_deny(self):
        for command in ('python3 -c "import requests; requests.post(\'/v1/\'+\'memories\')"',
                        'python.exe -c "path = \'/v1/\' + \'memories\'"',
                        'env python3 -c "path = \'/v1/\' + \'memories\'"',
                        'node -e "fetch(\'/v1/\'+\'memories\')"',
                        'curl -XPOST /v1/ memories',
                        'wget --post-data=body /v1/ memories',
                        'echo safe; python3 -c "path = \'/v1/\' + \'memories\'"',
                        *(f'{client} -c "url = \'http://127.0.0.1:15169/v1/\' + \'mem\' + \'ories\'"'
                          for client in ('python', 'python3', 'node', 'http', 'httpie', 'nc', 'ncat', 'socat'))):
            for key in ('command', 'cmd', 'script'):
                with self.subTest(command=command, key=key):
                    self.assertTrue(self.denied(self.guard(**{key: command})))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.guard('python3 -c "path = \'/v1/\' + \'health\'"'), '')
        self.assertEqual(self.guard('echo /v1/ memories'), '')

    def test_every_command_in_sequence_is_checked(self):
        self.assertTrue(self.denied(self.guard('echo safe; ' + self.curl({'parent_id': ''}))))
        self.assertTrue(self.denied(self.guard(self.curl() + ' && ' + self.curl({'parent_id': ''}))))

    def test_uncontracted_mutation_routes_deny(self):
        for route in ('/v1/memories/restore', '/v1/memories/extract', '/v1/memories/' + ID + '/restore'):
            self.assertTrue(self.denied(self.guard(self.curl(route=route))))

    def test_denial_contains_no_credentials_or_input(self):
        output = self.guard(self.curl({'content': 'password=sensitive-fixture'}))
        self.assertTrue(self.denied(output))
        self.assertNotIn(TOKEN, output)
        self.assertNotIn('sensitive-fixture', output)

    def test_disabled_guidance_keeps_guard_active(self):
        self.config.write_text(json.dumps({'enabled': False}), encoding='utf-8')
        self.assertTrue(self.denied(self.guard(self.curl({'parent_id': ''}))))

    def test_empty_delete_verifies_scope_without_body(self):
        sys.path.insert(0, str(ROOT / 'hooks'))
        try:
            import respire_runtime
            sent = []
            client = respire_runtime.RuntimeClient(url='http://127.0.0.1:15169', token='t')
            h = {'status': 'ready', 'store_ready': True, 'workspace_mode': 'normal', 'account_id': 'a1', 'instance_id': 'i1', 'generation': 1, 'capabilities': []}
            client.health_info = h
            client.health = lambda: h
            client._send = lambda url, path, method='GET', body=None, timeout=1000, owner_token=None, proof=None: (h if path == '/v1/health' else sent.append((method, path, body)) or None)
            client.request('DELETE', '/v1/memories/00000000-0000-0000-0000-000000000001')
            self.assertEqual(sent, [('DELETE', '/v1/memories/00000000-0000-0000-0000-000000000001', None)])
        finally:
            sys.path.pop(0)

    def test_422_and_503_problem_details_and_m18_rules(self):
        import http.server, threading
        sys.path.insert(0, str(ROOT / 'hooks'))
        try:
            import respire_runtime
            from respire import STORE_PENDING
            for phrase in ('candidate_review_required', 'exact_revision', 'index_pending', '【Cause】', '【Action】', '【Result】'):
                self.assertIn(phrase, STORE_PENDING)

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_POST(self):
                    self.rfile.read(int(self.headers.get('Content-Length', 0)))
                    self.send_response(422)
                    self.send_header('Content-Type', 'application/problem+json')
                    self.end_headers()
                    self.wfile.write(b'{"code":"candidate_review_required","detail":"review candidates"}')
                def log_message(self, *args):
                    pass

            srv = http.server.HTTPServer(('127.0.0.1', 0), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                c = respire_runtime.RuntimeClient(url=f'http://127.0.0.1:{srv.server_address[1]}', token='t')
                with self.assertRaises(respire_runtime.RuntimeError) as ctx:
                    c._send(c.target, '/v1/memories', 'POST', {'content': 'x'})
                self.assertEqual(ctx.exception.code, 'candidate_review_required')
                self.assertEqual(ctx.exception.status, 422)
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            sys.path.pop(0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
