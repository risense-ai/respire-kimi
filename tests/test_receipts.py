"""Pending handoff and request-scoped Stop regressions using isolated Runtime."""
import json
import os
from pathlib import Path
import unittest
from test_ci import RuntimeCase


class ReceiptFlow(RuntimeCase):
    def test_pending_is_never_a_write_receipt(self):
        output = self.call('remember: fix the engineering task')
        self.assertIn('Nothing was written', output)
        self.assertIn('DO NOT execute engineering tasks', output)
        self.assertNotIn('Saved:', output)
        self.assertEqual(self.requests, [])

    def test_stop_deny_reentry_and_repeated_stop_have_zero_calls(self):
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.assertEqual(self.call(event='Stop'), '')
        self.assertEqual(self.call(event='Stop', active=True), '')
        self.assertEqual(self.requests, [])

    def test_internal_recap_never_rearms(self):
        self.call('/nomem real request')
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.call('Recap: internal summary')
        self.assertEqual(self.call(event='Stop'), '')
        self.call('/nomem new request')
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.assertEqual(self.requests, [])

    def test_internal_recap_keeps_deferred_guidance(self):
        pending = Path(self.env['RESPITE_PENDING_NUDGE'])
        pending.write_text('synthetic pending guidance', encoding='utf-8')
        self.assertEqual(self.call('Recap: internal summary'), '')
        self.assertTrue(pending.exists())
        self.assertIn('synthetic pending guidance', self.call('/nomem real request'))
        self.assertFalse(pending.exists())

    def test_sessions_do_not_release_each_others_latches(self):
        self.assertTrue(self.denied(self.call(event='Stop', session='A')))
        self.call('/nomem B', session='B')
        self.assertTrue(self.denied(self.call(event='Stop', session='B')))
        self.assertEqual(self.call(event='Stop', session='A'), '')

    def test_stop_never_queries_runtime(self):
        self.responses['/v1/health'] = (503, {'title': 'Unavailable'})
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.assertEqual(self.requests, [])

    def test_stale_diagnostic_snapshots_cannot_skip_stop(self):
        self.call('/nomem real request')
        turns = Path(self.env['RESPITE_TURN_STATE'])
        (turns / 'turn_map.json').write_text(json.dumps({'A': {'prompt_ts': 1, 'store_ts': 99999999999}}), encoding='utf-8')
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.assertEqual(self.call(event='Stop'), '')

    def test_latch_has_no_ttl_and_new_request_rearms(self):
        self.assertTrue(self.denied(self.call(event='Stop')))
        for path in Path(self.env['RESPITE_TURN_STATE']).glob('.latch_*'):
            os.utime(path, (1, 1))
        self.assertEqual(self.call(event='Stop'), '')
        self.call('/nomem new request')
        self.assertTrue(self.denied(self.call(event='Stop')))

    def test_throttle_and_disabled_make_no_calls(self):
        self.config.write_text(json.dumps({'store_nudge_every': 3}), encoding='utf-8')
        self.assertEqual(self.call(event='Stop'), '')
        self.assertEqual(self.call(event='Stop'), '')
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.config.write_text(json.dumps({'store_nudge_every': 0}), encoding='utf-8')
        self.call('/nomem new request')
        self.assertEqual(self.call(event='Stop'), '')
        self.assertEqual(self.requests, [])

    def test_unwritable_state_fails_open(self):
        path = self.case / 'not-a-directory'
        path.write_text('fixture', encoding='utf-8')
        self.env['RESPITE_TURN_STATE'] = str(path / 'turns')
        self.assertEqual(self.call(event='Stop'), '')

    def test_pending_request_does_not_suppress_or_repeat_stop(self):
        self.call('store: supplied fact')
        self.assertTrue(self.denied(self.call(event='Stop')))
        self.assertEqual(self.call(event='Stop'), '')
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
