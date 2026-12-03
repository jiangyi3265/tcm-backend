"""Synthetic local files and mocked services only; no network or production data."""
import copy
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile
from contextlib import ExitStack
from unittest.mock import patch

import otcm_backend_release as release


class RequestTests(unittest.TestCase):
    def request(self):
        return {'target': '43.166.154.98', 'mode': 'inspect', 'expectedBackendSha256': 'a' * 64,
                'expectedFrontendRevision': 'b' * 40}

    def test_inspection_requires_no_artifact(self):
        release.validate_request(self.request())

    def test_wrong_targets_and_identities_rejected(self):
        for field, value in [('target', '152.136.191.51'), ('mode', 'apply'), ('expectedBackendSha256', 'abc'),
                             ('expectedFrontendRevision', 'b' * 40 + '; echo x')]:
            with self.subTest(field=field), self.assertRaises(release.Guard):
                release.validate_request({**self.request(), field: value})

    def test_publish_requires_pinned_artifact_identity_and_trusted_url(self):
        request = {**self.request(), 'mode': 'publish', 'revision': 'c' * 40, 'sha256': 'd' * 64,
                   'artifactUrl': 'https://example.blob.core.windows.net/release.zip?signature=synthetic'}
        release.validate_request(request)
        for field, value in [('sha256', 'a' * 64), ('revision', 'master'), ('artifactUrl', 'http://example.blob.core.windows.net/a'),
                             ('artifactUrl', 'https://example.blob.core.windows.net.evil.test/a'),
                             ('artifactUrl', 'https://user:pass@example.blob.core.windows.net/a'),
                             ('artifactUrl', 'https://example.blob.core.windows.net:444/a')]:
            with self.subTest(field=field, value=value), self.assertRaises(release.Guard):
                release.validate_request({**request, field: value})


class DiagnosticsTests(unittest.TestCase):
    def test_order_pairs_count_family_members_once_without_exposing_identifiers(self):
        rows = [
            {'first': 'Robin', 'last': 'Gray', 'email': 'other@example.invalid',
             'email2': ' FAMILY@example.invalid ', 'phone': '2125550101', 'created': '2026-10-01'},
            {'name': 'Mann Reed', 'email': 'family@example.invalid', 'phone': '2125550101'},
            {'first': 'Gray', 'last': 'Robin', 'email': 'family@example.invalid',
             'aliases': ['other@example.invalid'], 'phone': '+12125550101', 'publicBooking': 1,
             'created': '2026-12-01'},
        ]
        result = release.summarize_order_pairs(rows)
        self.assertEqual(result['oppositeDisplayPairs'], 1)
        self.assertEqual(result['byNameFieldsEmailPhoneAndPublicBooking'],
                         {'structured/structured/primaryAndAlias/onlyPlusOnePrefix/publicProfiles1': 1})
        self.assertEqual(result['sharedByAtLeastThreeNewerPrefixedPublicProfile'],
                         {'structured/structured/primaryAndAlias': 1})
        for private in ('Robin', '@', '212555', '2026-'):
            self.assertNotIn(private, json.dumps(result))

    def test_order_pairs_respect_compound_parts_and_legacy_display(self):
        rows = [
            {'name': 'Lynn van Reed', 'email': 'one@example.invalid'},
            {'first': 'Lynn', 'last': 'van Reed', 'email': 'one@example.invalid'},
            {'name': 'Kai West', 'aliases': ['two@example.invalid']},
            {'name': 'West Kai', 'aliases': ['two@example.invalid']},
            {'first': 'West', 'last': 'Kai', 'email': 'different@example.invalid'},
            {'first': 'Kai North', 'email': 'two@example.invalid'},
            {'name': 'Kai North', 'email': 'two@example.invalid'},
        ]
        expected = {'displayOnly/structured/bothPrimary/missing/publicProfiles0': 1,
                    'displayOnly/displayOnly/aliasesOnly/missing/publicProfiles0': 1,
                    'displayOnly/partial/bothPrimary/missing/publicProfiles0': 1}
        for ordered in (rows, list(reversed(rows))):
            result = release.summarize_order_pairs(ordered)
            self.assertEqual(result['oppositeDisplayPairs'], 3)
            self.assertEqual(result['byNameFieldsEmailPhoneAndPublicBooking'], expected)
        self.assertEqual(release.summarize_order_pairs(
            [{'name': 'North May West', 'email': 'a'}, {'name': 'West May North', 'email': 'a'}]
        )['oppositeDisplayPairs'], 0)

    def test_order_probe_is_readonly_bounded_and_redacts_failures(self):
        inputs = [({'name': 'Private Person', 'email': 'test@example.invalid'}, True),
                  ({'overflow': 1}, False)]
        for row, available in inputs:
            encoded = json.dumps(row).encode().hex()
            with patch.object(release.promotion, 'query', return_value=encoded) as query:
                report = release.patient_order_diagnostics({})
            self.assertIs(report['available'], available)
            sql = query.call_args[0][1]
            self.assertTrue(sql.strip().startswith('SELECT '))
            self.assertIn('is_active=1', sql)
            self.assertIn('LIMIT ' + str(release.MAX_ORDER_PROFILES + 1), sql)
            self.assertNotIn('Private', json.dumps(report))
        with patch.object(release.promotion, 'query', side_effect=ValueError('Private secret')):
            self.assertEqual(release.patient_order_diagnostics({})['reason'], 'query-or-projection-unavailable')
        with patch.object(release, 'MAX_ORDER_PAIRS', 0), self.assertRaisesRegex(release.Guard, '^pair-bound$'):
            release.summarize_order_pairs([{'first': 'A', 'last': 'B', 'email': 'e'},
                                          {'first': 'B', 'last': 'A', 'email': 'e'}])

    def test_business_error_marker_has_timestamp_without_message_disclosure(self):
        rows = [json.dumps({'MESSAGE': 'ERROR TCM\u4e1a\u52a1\u5f02\u5e38: Enter a valid email address.',
                            '__REALTIME_TIMESTAMP': '1793354711000000'}),
                json.dumps({'MESSAGE': 'ERROR private patient detail token', '__REALTIME_TIMESTAMP': '1793354712000000'}),
                json.dumps({'MESSAGE': 'WARN private non-error'}), 'bad-json']
        result = release.business_error_summary(rows)
        self.assertEqual(result['errorEntries'], 2)
        self.assertEqual(result['categories'], {'invalidEmailValidation': 1, 'unclassified': 1})
        self.assertEqual(result['timestampRangesUtc']['invalidEmailValidation']['first'], '2026-10-30T10:05:11+00:00')
        self.assertEqual(result['unparsedEntries'], 1)
        self.assertNotIn('private', json.dumps(result))

    def test_server_error_times_are_utc_per_fixed_function_group(self):
        text = ('private-ip - - [30/Oct/2026:18:05:11 +0800] "POST /api/inventory/invoices/private?token=private HTTP/1.1" 500 2\n'
                'private-ip - - [30/Oct/2026:06:10:11 -0400] "POST /api/inventory/private HTTP/1.1" 500 2\n'
                'private-ip - - [30/Oct/2026:10:20:11 +0000] "POST /api/settings/smtp HTTP/1.1" 502 2\n'
                'private-ip - - [30/Oct/2026:10:21:11 +0000] "POST /api/login HTTP/1.1" 500 2\n'
                'private-ip - - [30/Oct/2026:10:22:11 +0000] "POST /api/email-logs/private/resend HTTP/1.1" 500 2\n'
                'private-ip - - [30/Oct/2026:10:23:11 +0000] "GET /api/bootstrap HTTP/1.1" 503 2\n')
        result = release.http_status_summary(text)
        timing = result['serverErrorTimestampsByRouteGroup']['inventory']['500']
        self.assertEqual(timing, {'timestampSamples': 2, 'missingOrInvalidTimestamp': 0,
                                 'firstUtc': '2026-10-30T10:05:11+00:00', 'lastUtc': '2026-10-30T10:10:11+00:00'})
        self.assertEqual(set(result['authenticationAndServerErrorsByRouteGroup']),
                         {'inventory', 'settings', 'authentication', 'emailLogs', 'bootstrap'})
        self.assertNotIn('private', json.dumps(result))

    def test_server_error_timestamps_fail_closed_without_disclosing_raw_values(self):
        text = ('private-ip - - [99/Oct/2026:18:05:11 +0800] "GET /api/settings-private HTTP/1.1" 500 2\n'
                'private-ip - - "GET /api/private HTTP/1.1" 500 2 "[30/Oct/2026:18:05:11 +0800] private-agent"\n'
                'private-ip - - [30/Bad/2026:18:05:11 +0800] "GET /api/private HTTP/1.1" 500 2\n'
                'private-ip - - [30/Oct/2026:18:05:11 +0800] "GET /api/settings HTTP/1.1" 200 2\n')
        result = release.http_status_summary(text)
        self.assertEqual(result['serverErrorTimestampsByRouteGroup'], {'otherApi': {'500': {
            'timestampSamples': 0, 'missingOrInvalidTimestamp': 3, 'firstUtc': None, 'lastUtc': None}}})
        self.assertNotIn('private', json.dumps(result))
        self.assertNotIn('Bad', json.dumps(result))

    def test_business_error_untrusted_timestamp_is_not_returned(self):
        result = release.business_error_summary([json.dumps({'MESSAGE': 'private', 'PRIORITY': '3',
                                                            '__REALTIME_TIMESTAMP': 'private'})])
        self.assertEqual(result['categories']['unclassified'], 1)
        self.assertIsNone(result['timestampRangesUtc']['unclassified'])
        self.assertNotIn('private', json.dumps(result))

    def test_http_errors_return_only_fixed_groups_and_numeric_status(self):
        text = ('private-ip "GET /api/public-booking/options?private-token=x HTTP/1.1" 401 1\n'
                'private-ip "POST /api/files/upload?private-token=x HTTP/2.0" 503 2\n'
                'private-ip "GET /api/patients/private-id HTTP/1.1" 403 3\n'
                'private-ip "GET /api/private-route HTTP/1.1" 500 1\n'
                'private-ip "GET /login HTTP/1.1" 401 1\n'
                'private-ip "GET /api/public-booking-malicious HTTP/1.1" 403 1\n'
                'private-ip "POST /api/public-booking HTTP/1.1" 401 1\n'
                'private-ip "GET /api/public/files/access?resource=private HTTP/1.1" 403 1\n'
                'private-ip "GET /api/public/files-malicious HTTP/1.1" 403 1\n'
                'private-ip "GET /booking HTTP/1.1" 200 1\n'
                'private unparsed line')
        result = release.http_status_summary(text)
        self.assertEqual(result['parsedRequests'], 10)
        self.assertEqual(result['unparsedLines'], 1)
        self.assertEqual(result['httpStatusCounts'], {'401': 3, '503': 1, '403': 4, '500': 1, '200': 1})
        self.assertEqual(result['authenticationAndServerErrorsByRouteGroup'], {
            'publicBooking': {'401': 2}, 'files': {'503': 1}, 'patients': {'403': 1}, 'publicFiles': {'403': 1},
            'otherApi': {'500': 1, '403': 2}, 'authentication': {'401': 1}})
        self.assertNotIn('private', json.dumps(result))

    def test_r2_flags_match_application_without_returning_values(self):
        props = {'tcm.r2.enabled': 'true', 'tcm.r2.endpoint': 'https://private.invalid', 'tcm.r2.bucket': 'private',
                 'tcm.r2.access-key-id': 'private', 'tcm.r2.secret-access-key': 'private'}
        self.assertEqual(release.r2_configuration(props), {'enabled': True, 'configured': True, 'backupOnWrite': True, 'backupEffective': True})
        self.assertNotIn('private', json.dumps(release.r2_configuration(props)))
        for key in ('endpoint', 'bucket', 'access-key-id', 'secret-access-key'):
            self.assertFalse(release.r2_configuration({**props, 'tcm.r2.' + key: None})['configured'])
        self.assertFalse(release.r2_configuration({**props, 'tcm.r2.backup-on-write': 'false'})['backupEffective'])
        self.assertFalse(release.r2_configuration({})['enabled'])

    def test_upload_journal_excludes_other_failures_and_all_raw_content(self):
        records = [
            {'MESSAGE': 'WARN Cloudflare R2 backup failed for private-patient: Read timed out'},
            {'MESSAGE': 'ERROR /api/files/upload IOException: private-file permission denied'},
            {'MESSAGE': 'ERROR /api/appointments SocketTimeoutException unrelated-private'},
            {'MESSAGE': 'ERROR CloudflareR2StorageService SocketTimeoutException private-url'},
            {'MESSAGE': 'WARN Cloudflare R2 restore failed for private-name: denied'},
            {'MESSAGE': 123},
        ]
        result = release.upload_journal_summary([json.dumps(item) for item in records] + ['bad-json'])
        self.assertEqual(result['matchingEntries'], 4)
        self.assertEqual(result['categories']['r2BackupFailure'], 1)
        self.assertEqual(result['categories']['timeout'], 2)
        self.assertEqual(result['exceptionClasses'], {'IOException': 1, 'SocketTimeoutException': 1})
        self.assertEqual(result['unparsedEntries'], 1)
        self.assertNotIn('private', json.dumps(result))

    def test_request_timings_use_declared_columns_and_upload_requests_only(self):
        fmt = '$remote_addr "$request" $status $request_time "$upstream_response_time"'
        text = ('private "POST /api/files/upload HTTP/1.1" 499 15.123 "15.100"\n'
                'private "POST /api/files/upload?token=private HTTP/1.1" 200 1.001 "0.500, 0.400"\n'
                'private "POST /other HTTP/1.1" 500 999.0 "998.0"\n'
                'private "POST /api/files/upload HTTP/1.1" 413 0.001 "-"\n')
        result = release.request_timing_summary(text, fmt)
        self.assertEqual(result['request_time']['samples'], 3)
        self.assertEqual(result['request_time']['maxSeconds'], 15.123)
        self.assertEqual(result['upstream_response_time']['samples'], 2)
        self.assertEqual(result['upstream_response_time']['minSeconds'], 0.9)
        self.assertNotIn('private', json.dumps(result))

    def test_request_timings_not_guessed_without_log_format(self):
        self.assertEqual(release.request_timing_summary('private 50.0', ''), {'available': False})
        self.assertEqual(release.request_timing_summary('private 50.0', '$remote_addr $request'), {'available': False})

    def test_recent_journal_scoped_and_bounded(self):
        with patch.object(release.promotion, 'run', return_value='a' * 32), \
                patch.object(release, 'filtered_journal_entries', return_value=([], False)) as query:
            report = release.recent_upload_journal()
        self.assertTrue(report['available'])
        self.assertTrue(report['filteredBeforeLimit'])
        query.assert_called_once_with('a' * 32, 'uploads')

    def test_public_file_markers_return_safe_exception_classes_only(self):
        rows = [json.dumps({'MESSAGE': 'ERROR /api/public/files/private?token=secret ClientAbortException private-path'}),
                json.dumps({'MESSAGE': 'at TcmFileAccessController private-id IOException private-path'})]
        report = release.upload_journal_summary(rows)
        self.assertEqual(report['matchingEntries'], 2)
        self.assertEqual(report['exceptionClasses'], {'ClientAbortException': 1, 'IOException': 1})
        self.assertNotIn('private', json.dumps(report))
        self.assertNotIn('secret', json.dumps(report))

    def test_r2_failures_classify_only_fixed_code_text_with_category_times(self):
        rows = [json.dumps({'MESSAGE': message, '__REALTIME_TIMESTAMP': str(1794307887000000 + index * 1000000)})
                for index, message in enumerate([
                    'WARN Cloudflare R2 backup failed for private-path: local file not found',
                    'WARN Cloudflare R2 restore failed for private-key: download HTTP 403: private-provider-body',
                    'WARN Cloudflare R2 backup failed for private-path: upload HTTP 500: private-provider-body',
                    'WARN Cloudflare R2 backup failed for private-path: private-unrecognized-reason'])]
        report = release.upload_journal_summary(rows)
        self.assertEqual(report['r2FailureDetails']['categories'], {'localFileMissing': 1, 'httpFailure': 2, 'unknown': 1})
        self.assertEqual(report['r2FailureDetails']['httpStatusCounts'], {'403': 1, '500': 1})
        self.assertEqual(report['timestampRangesUtc']['r2BackupFailure'],
                         {'first': '2026-11-10T10:51:27+00:00', 'last': '2026-11-10T10:51:30+00:00'})
        self.assertNotIn('private', json.dumps(report))

    def test_upload_logs_return_only_aggregates(self):
        text = ('private-patient-address "POST /api/files/upload HTTP/1.1" 413 0\n'
                'private-email "POST /api/files/upload?secret=private HTTP/2.0" 200 8\n'
                'private "GET /api/files/upload HTTP/1.1" 401 0\n'
                'private "POST /another/upload HTTP/1.1" 500 0\n'
                'client intended to send too large body, request: "POST /api/files/upload HTTP/1.1"\n')
        report = release.upload_log_summary(text)
        self.assertEqual(report['httpStatusCounts'], {'413': 1, '200': 1})
        self.assertEqual(report['errorCounts']['bodyTooLarge'], 1)
        self.assertNotIn('private', json.dumps(report))

    def test_patient_query_is_read_only_and_returns_no_identifiers(self):
        with patch.object(release.promotion, 'query', side_effect=['0\tid\n1\temail', '2\t6', '3', '8\t4']) as query, \
                patch.object(release, 'patient_name_detail', return_value={'available': False}) as detail:
            report = release.patient_diagnostics({})
        self.assertEqual(report['indexes'], [{'unique': True, 'columns': ['id']}, {'unique': False, 'columns': ['email']}])
        self.assertEqual(report['patientsInSharedEmailGroups'], 6)
        self.assertEqual(report['patientsWithMultiplePublicBookingNames'], 3)
        for call in query.call_args_list:
            self.assertTrue(call.args[1].startswith('SELECT '))
        detail.assert_called_once_with({}, 4, 8)


class PublicFileIncidentTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.datetime(2026, 11, 10, 20, tzinfo=datetime.timezone.utc)
        self.group = {'firstUtc': '2026-11-10T10:51:27+00:00', 'lastUtc': '2026-11-10T10:51:28+00:00'}
        self.summary = {'serverErrorTimestampsByRouteGroup': {'publicFiles': {'500': self.group}}}

    def line(self, message, timestamp='2026-11-10T10:51:27+00:00'):
        micros = int(datetime.datetime.fromisoformat(timestamp).timestamp() * 1000000)
        return json.dumps({'MESSAGE': message, '__REALTIME_TIMESTAMP': str(micros)})

    def test_full_tiny_window_includes_separate_exception_cause_without_disclosing_text(self):
        lines = [self.line('ERROR /api/public/files/private?signature=secret request failed'),
                 self.line('org.apache.catalina.connector.ClientAbortException: java.io.IOException: Broken pipe'),
                 self.line('at private.path.TcmFileAccessController.access(private-file)'),
                 self.line('private.UntrustedException: private detail'),
                 self.line('FileNotFoundException: outside-private', '2026-11-10T10:52:00+00:00')]
        with patch.object(release.promotion, 'run', return_value='a' * 32), \
                patch.object(release.subprocess, 'run', return_value=subprocess.CompletedProcess(
                    ['journalctl'], 0, '\n'.join(lines).encode(), b'')) as run:
            report = release.public_file_incident_journal(self.summary, self.now)
        self.assertTrue(report['available'])
        self.assertEqual(report['startUtc'], '2026-11-10T10:51:20+00:00')
        self.assertEqual(report['endUtc'], '2026-11-10T10:51:40+00:00')
        self.assertEqual(report['entriesExamined'], 4)
        self.assertEqual(report['outsideWindowEntries'], 1)
        self.assertEqual(report['categories']['clientDisconnected'], 1)
        self.assertEqual(report['categories']['publicFileError'], 1)
        self.assertEqual(report['exceptionClasses'], {'ClientAbortException': 1, 'IOException': 1})
        args = run.call_args.args[0]
        self.assertIn('--since=2026-11-10 10:51:20 UTC', args)
        self.assertIn('--until=2026-11-10 10:51:40 UTC', args)
        self.assertIn('--lines=2001', args)
        self.assertFalse(any(value.startswith('--grep') for value in args))
        self.assertNotIn('private', json.dumps(report))
        self.assertNotIn('secret', json.dumps(report))
        self.assertNotIn('UntrustedException', json.dumps(report))

    def test_stale_future_untrusted_or_absent_window_does_not_query_journal(self):
        groups = [None, {'firstUtc': 'private', 'lastUtc': 'private'},
                  {'firstUtc': '2026-11-07T10:51:27+00:00', 'lastUtc': '2026-11-07T10:51:28+00:00'},
                  {'firstUtc': '2026-11-11T10:51:27+00:00', 'lastUtc': '2026-11-11T10:51:28+00:00'},
                  {'firstUtc': '2026-11-10T10:51:27', 'lastUtc': '2026-11-10T10:51:28'}]
        with patch.object(release.promotion, 'run') as systemctl, patch.object(release.subprocess, 'run') as journal:
            for group in groups:
                summary = {'serverErrorTimestampsByRouteGroup': {'publicFiles': {'500': group}}}
                report = release.public_file_incident_journal(summary, self.now)
                self.assertFalse(report['available'])
                self.assertNotIn('private', json.dumps(report))
            systemctl.assert_not_called()
            journal.assert_not_called()

    def test_bounded_latest_window_empty_output_and_restart_are_explicit(self):
        old_first = copy.deepcopy(self.summary)
        old_first['serverErrorTimestampsByRouteGroup']['publicFiles']['500']['firstUtc'] = '2026-11-01T10:00:00+00:00'
        with patch.object(release.promotion, 'run', return_value='a' * 32), \
                patch.object(release.subprocess, 'run', return_value=subprocess.CompletedProcess(['journalctl'], 0, b'-- No entries --', b'')):
            report = release.public_file_incident_journal(old_first, self.now)
        self.assertTrue(report['available'])
        self.assertEqual(report['startUtc'], '2026-11-10T10:51:21+00:00')
        self.assertEqual(report['entriesExamined'], 0)
        lines = '\n'.join([self.line('private ordinary line')] * 2000 + [self.line('FileNotFoundException: private omitted')])
        with patch.object(release.promotion, 'run', return_value='a' * 32), \
                patch.object(release.subprocess, 'run', return_value=subprocess.CompletedProcess(['journalctl'], 0, lines.encode(), b'')):
            report = release.public_file_incident_journal(self.summary, self.now)
        self.assertTrue(report['truncated'])
        self.assertEqual(report['entriesExamined'], 2000)
        self.assertEqual(report['exceptionClasses'], {})
        with patch.object(release.promotion, 'run', side_effect=['a' * 32, 'b' * 32]), \
                patch.object(release.subprocess, 'run', return_value=subprocess.CompletedProcess(['journalctl'], 0, b'', b'')):
            report = release.public_file_incident_journal(self.summary, self.now)
        self.assertFalse(report['available'])
        self.assertNotIn('exceptionClasses', report)


class HistoricalNameTests(unittest.TestCase):
    def row(self, **updates):
        return {'rowType': 'snapshot', 'profile': 'private-fixture-id', 'currentName': 'Lee Alice', 'currentFirst': 'Alice', 'currentLast': 'Lee',
                'submittedName': 'Lee Alice', 'submittedFirst': 'Alice', 'submittedLast': 'Lee',
                'submittedEmail': 'private-family@example.invalid', 'baselineMismatch': 1, **updates}

    def meta(self, **updates):
        return {'rowType': 'profile', 'profile': 'private-fixture-id', 'deleted': 0, 'merged': 0, 'activeState': 1,
                'mergedFromProfiles': 0, 'mergeTargetExists': 0, 'appointments': 1, 'consultations': 0,
                'undeletedConsultations': 0, 'directFiles': 0, 'consultationLinkedFiles': 0,
                'mergeResidual': self.residual(), **updates}

    def residual(self, **updates):
        return {'targetProfile': 'private-target', 'targetFirst': 'Alice', 'targetLast': 'Lee',
                'targetEmail': 'private-family@example.invalid', 'targetDeleted': 0, 'targetMerged': 0,
                'targetActiveState': 1, 'clinicClockAvailable': 1,
                'fileDistinctIds': 0, 'fileNonemptyPaths': 0, 'fileBlankConsultations': 0, 'fileSourceConsultations': 0,
                'fileTargetConsultations': 0, 'fileOtherConsultations': 0, 'fileOrphanConsultations': 0, 'fileTombstones': 0,
                'futureOrOngoingActiveAppointments': 0, 'activeAppointmentsMissingSchedule': 0,
                'pendingNotificationClaims': 0, 'nonemptyOrInvalidNotificationOutboxes': 0, **updates}

    def peer(self, **updates):
        return {'rowType': 'peer', 'profile': 'private-fixture-id', 'first': 'Alice', 'last': 'Lee',
                'email': 'private-family@example.invalid', 'deleted': 0, 'merged': 0, 'activeState': 1, **updates}

    def projection(self, snapshots):
        profiles = set(row['profile'] for row in snapshots)
        return snapshots + [self.meta(profile=profile) for profile in profiles]

    def test_unicode_whitespace_and_case_are_formatting_only(self):
        row = self.row(submittedName=' LEE\u00a0\t Alice ', submittedFirst=' ALICE ', submittedLast='lee')
        self.assertEqual(release.classify_name_difference(row), 'caseOrWhitespaceOnly')

    def test_complete_structured_name_can_explain_display_order(self):
        self.assertEqual(release.classify_name_difference(self.row(submittedName='Alice Lee')), 'displayOrderCompatible')
        self.assertEqual(release.classify_name_difference(self.row(currentFirst=None, currentLast=None,
                        currentName='Alice Lee')), 'displayOrderCompatible')

    def test_matching_structured_parts_do_not_require_identical_display_label(self):
        self.assertEqual(release.classify_name_difference(self.row(currentName='A. Lee')), 'structuredNameMatches')
        self.assertEqual(release.classify_name_difference(self.row(currentName='张三', currentFirst='三', currentLast='张',
                        submittedName='张 三', submittedFirst='三', submittedLast='张')), 'structuredNameMatches')

    def test_matching_split_fields_do_not_clear_an_overwritten_display_name(self):
        report = release.summarize_name_rows([self.row(currentName='Unrelated Person')], 1, 1)
        self.assertEqual(report['snapshotCategories']['structuredNameMatches'], 1)
        self.assertEqual(report['profilesExplainedByFormattingOrStructuredName'], 0)
        self.assertEqual(report['profilesRequiringRecordReview'], 1)

    def test_repartitioned_or_changed_name_parts_are_not_hidden_by_same_display(self):
        row = self.row(currentName='Lee Mary Jane', currentFirst='Mary Jane', currentLast='Lee',
                       submittedName='Lee Mary Jane', submittedFirst='Jane', submittedLast='Lee Mary')
        self.assertEqual(release.classify_name_difference(row), 'structuredNameConflict')
        self.assertEqual(release.classify_name_difference(self.row(submittedFirst='Bob', submittedLast=None)), 'structuredNameConflict')

    def test_two_legacy_names_in_reverse_order_remain_ambiguous(self):
        row = self.row(currentFirst=None, currentLast=None, submittedFirst=None, submittedLast=None, submittedName='Alice Lee')
        self.assertEqual(release.classify_name_difference(row), 'legacyOrderAmbiguous')

    def test_accents_and_punctuation_are_not_removed_and_missing_data_is_not_guessed(self):
        self.assertEqual(release.classify_name_difference(self.row(submittedFirst='Álice')), 'structuredNameConflict')
        self.assertEqual(release.classify_name_difference(self.row(submittedFirst="Ali'ce")), 'structuredNameConflict')
        self.assertEqual(release.classify_name_difference(self.row(currentFirst=None, currentLast=None, submittedFirst=None,
                        submittedLast=None, submittedName=None)), 'insufficientNameData')
        self.assertEqual(release.classify_name_difference(self.row(currentFirst=None, currentLast=None, submittedFirst=None,
                        submittedLast=None, submittedName='Another Name')), 'unexplainedNameDifference')

    def test_multiple_names_at_shared_email_are_review_candidates_not_cleared(self):
        rows = [self.row(currentFirst=None, currentLast=None, submittedName='Alice Lee'),
                self.row(currentFirst=None, currentLast=None, submittedName='Lee Alice', submittedFirst='Lee',
                         submittedLast='Alice', submittedEmail='PRIVATE-FAMILY@example.invalid', baselineMismatch=0)]
        report = release.summarize_name_rows(rows, 1, 1)
        self.assertEqual(report['snapshotCategories']['displayOrderCompatible'], 1)
        self.assertEqual(report['profilesWithMultipleStructuredNamesAtSameEmail'], 1)
        self.assertEqual(report['profilesRequiringRecordReview'], 1)
        self.assertEqual(report['profilesExplainedByFormattingOrStructuredName'], 0)
        self.assertNotIn('private-', json.dumps(report))
        self.assertNotIn('Alice', json.dumps(report))

    def test_repeated_same_person_snapshots_do_not_inflate_profile_count(self):
        rows = [self.row(submittedName='Alice Lee'), self.row(submittedName=' lee  alice ')]
        report = release.summarize_name_rows(rows, 1, 2)
        self.assertEqual(report['profilesExplainedByFormattingOrStructuredName'], 1)
        self.assertEqual(report['profilesRequiringRecordReview'], 0)
        self.assertEqual(sum(report['snapshotCategories'].values()), 2)

    def test_changed_baseline_rejected(self):
        with self.assertRaises(release.Guard):
            release.summarize_name_rows([self.row()], 2, 1)
        with self.assertRaises(release.Guard):
            release.summarize_name_rows([self.row()], 1, 2)

    def test_seven_candidate_profiles_are_reviewed_without_exporting_identities(self):
        rows = [self.row(profile='private-fixture-' + str(index), submittedName='Alice Lee')
                for index in range(7)]
        with patch.object(release.promotion, 'mysql', return_value=('fixture_db', {}, [])), \
                patch.object(release.promotion, 'run', return_value='\n'.join(json.dumps(row) for row in self.projection(rows))) as run:
            report = release.patient_name_detail({}, 7, 7)
        self.assertTrue(report['available'])
        self.assertTrue(report['readOnly'])
        self.assertEqual(report['databaseWrites'], 0)
        self.assertEqual(report['profilesReviewed'], 7)
        self.assertEqual(report['relatedPublicSnapshotsReviewed'], 7)
        self.assertEqual(report['snapshotCategories']['displayOrderCompatible'], 7)
        query = run.call_args.kwargs['input'].decode()
        self.assertIn('candidate_count)=7', query)
        self.assertTrue(query.startswith('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ; START TRANSACTION READ ONLY; '))
        self.assertIn('LIMIT 5001;', query)
        self.assertTrue(query.endswith('LIMIT 2001; ROLLBACK;'))
        for identity in ('private-fixture-', 'Alice', 'Lee', 'private-family@example.invalid'):
            self.assertNotIn(identity, json.dumps(report))

    def test_twenty_one_candidate_profiles_are_rejected_without_querying_identities(self):
        with patch.object(release.promotion, 'mysql') as mysql:
            report = release.patient_name_detail({}, 21, 21)
        self.assertFalse(report['available'])
        self.assertEqual(report['reason'], 'candidate-profile-bound-exceeded')
        self.assertTrue(report['readOnly'])
        self.assertEqual(report['databaseWrites'], 0)
        mysql.assert_not_called()

    def test_projection_is_read_only_bounded_and_does_not_export_raw_rows(self):
        row = self.row(submittedName='Alice Lee')
        with patch.object(release.promotion, 'mysql', return_value=('fixture_db', {}, [])), \
                patch.object(release.promotion, 'run', return_value='\n'.join(json.dumps(item) for item in self.projection([row]))) as run:
            report = release.patient_name_detail({}, 1, 1)
        args = run.call_args.args[0]
        query = run.call_args.kwargs['input'].decode()
        self.assertIn('--raw', args)
        self.assertTrue(query.startswith('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ; START TRANSACTION READ ONLY; SELECT JSON_OBJECT('))
        self.assertTrue(query.endswith('LIMIT 2001; ROLLBACK;'))
        self.assertEqual(query.count('START TRANSACTION'), 1)
        self.assertEqual(query.count('ROLLBACK'), 1)
        self.assertIn('LIMIT 5001;', query)
        self.assertIn('LIMIT 21;', query)
        self.assertIn('SELECT DISTINCT candidate.patient_id', query)
        self.assertIn('candidate_count)=1', query)
        self.assertNotIn('SELECT payload', query)
        self.assertNotIn('p.payload', query)
        self.assertNotIn('c.payload', query)
        self.assertNotIn('file_name', query)
        self.assertNotIn("'filePath',", query)
        self.assertIn('COUNT(DISTINCT f.id)', query)
        self.assertIn("CONVERT_TZ(UTC_TIMESTAMP(),'+00:00','America/Toronto')", query)
        self.assertIn("'mergeResidual',CASE WHEN", query)
        self.assertIn("'activeState',CAST(p.is_active AS SIGNED)", query)
        self.assertIn("'mergeTargetExists',CAST(EXISTS(SELECT 1", query)
        self.assertNotIn('private-', json.dumps(report))
        self.assertNotIn('Alice', json.dumps(report))
        self.assertTrue(report['available'])

    def test_parse_failures_do_not_leak_identity_strings(self):
        with patch.object(release.promotion, 'mysql', return_value=('fixture_db', {}, [])), \
                patch.object(release.promotion, 'run', return_value='private-person-not-json'):
            report = release.patient_name_detail({}, 1, 1)
        self.assertFalse(report['available'])
        self.assertEqual(report['errorType'], 'JSONDecodeError')
        self.assertNotIn('private-person', json.dumps(report))

    def test_lifecycle_merge_background_and_counts_are_separate_from_identity_proof(self):
        rows = [self.row(profile='private-active'), self.row(profile='private-deleted'), self.row(profile='private-merged'),
                self.row(profile='private-inactive'), self.row(profile='private-unknown'),
                self.meta(profile='private-active', mergedFromProfiles=2, appointments=8, consultations=3,
                          undeletedConsultations=2, directFiles=4, consultationLinkedFiles=4),
                self.meta(profile='private-deleted', deleted=1),
                self.meta(profile='private-merged', deleted=1, merged=1, activeState=0, mergeTargetExists=1),
                self.meta(profile='private-inactive', activeState=0), self.meta(profile='private-unknown', activeState=None)]
        report = release.summarize_name_review(rows, 5, 5)['recordContext']
        self.assertEqual(report['candidateLifecycleCounts'], {'active': 1, 'deleted': 1, 'merged': 1, 'inactive': 1, 'unknown': 1})
        active = next(row for row in report['profiles'] if row['lifecycle'] == 'active')
        self.assertEqual(active['assessment'], 'historical-merge-context-review')
        self.assertEqual(active['associationCounts']['consultations'], 3)
        self.assertEqual(active['associationCounts']['undeletedConsultations'], 2)
        self.assertEqual(active['associationCounts']['directFiles'], 4)
        self.assertEqual(active['currentDisplayStructure'], 'matchesLastFirst')
        merged = next(row for row in report['profiles'] if row['lifecycle'] == 'merged')
        self.assertTrue(merged['deleted'])
        self.assertTrue(merged['merged'])
        self.assertTrue(merged['mergeTargetExists'])
        self.assertFalse(merged['identityReassignmentProven'])
        self.assertEqual(report['automaticRepairEligibleProfiles'], 0)
        self.assertNotIn('private-', json.dumps(report))

    def test_unique_other_profile_match_is_review_only_and_counts_distinct_identity_once(self):
        rows = [self.row(currentName='Unrelated Name'), self.row(currentName='Unrelated Name'), self.meta(),
                self.peer(profile='private-other')]
        detail = release.summarize_name_review(rows, 1, 2)['recordContext']['profiles'][0]
        self.assertEqual(detail['currentDisplayStructure'], 'differsFromStructuredName')
        self.assertEqual(detail['identityMatchSnapshotCounts']['oneOtherProfileOnly'], 2)
        self.assertEqual(detail['distinctIdentityMatchCounts']['oneOtherProfileOnly'], 1)
        self.assertEqual(detail['distinctIndependentProfilesMatched'], 1)
        self.assertEqual(detail['assessment'], 'unique-other-profile-match-review')
        self.assertFalse(detail['identityReassignmentProven'])

    def test_multiple_existing_profiles_are_ambiguous_and_retired_profiles_are_excluded(self):
        rows = [self.row(), self.meta(), self.peer(), self.peer(profile='private-inactive', activeState=0),
                self.peer(profile='private-unknown', activeState=None), self.peer(profile='private-deleted', deleted=1),
                self.peer(profile='private-merged', merged=1)]
        context = release.summarize_name_review(rows, 1, 1)['recordContext']
        detail = context['profiles'][0]
        self.assertEqual(context['relatedEmailProfilesExamined'], 5)
        self.assertEqual(detail['identityMatchSnapshotCounts']['multipleIndependentProfiles'], 1)
        self.assertEqual(detail['distinctIndependentProfilesMatched'], 3)
        self.assertEqual(detail['matchedProfileStates'], {'active': 1, 'inactive': 1, 'unknown': 1})
        self.assertEqual(detail['assessment'], 'ambiguous-identity-review')

    def test_strict_name_email_matching_normalizes_whitespace_but_not_accents_or_name_order(self):
        rows = [self.row(submittedFirst=' ALICE\u00a0 ', submittedEmail='\tPRIVATE-FAMILY@example.invalid\u00a0'), self.meta(),
                self.peer(), self.peer(profile='private-accent', first='Álice'),
                self.peer(profile='private-reverse', first='Lee', last='Alice'),
                self.peer(profile='private-internal-whitespace', email='private- family@example.invalid'),
                self.peer(profile='private-legacy', first=None, last=None)]
        detail = release.summarize_name_review(rows, 1, 1)['recordContext']['profiles'][0]
        self.assertEqual(detail['identityMatchSnapshotCounts']['currentProfileOnly'], 1)
        self.assertEqual(detail['distinctIndependentProfilesMatched'], 1)

    def test_incomplete_identity_and_distinct_family_names_are_not_repair_proof(self):
        rows = [self.row(), self.row(submittedFirst='Bob'), self.row(submittedEmail=None), self.meta(), self.peer()]
        detail = release.summarize_name_review(rows, 1, 3)['recordContext']['profiles'][0]
        self.assertEqual(detail['identityMatchSnapshotCounts']['noStructuredIndependentProfileMatch'], 1)
        self.assertEqual(detail['identityMatchSnapshotCounts']['incompleteSubmittedIdentity'], 1)
        self.assertEqual(detail['distinctCompleteSubmittedIdentities'], 2)
        self.assertEqual(detail['assessment'], 'ambiguous-identity-review')
        self.assertFalse(detail['identityReassignmentProven'])

    def test_random_run_local_labels_do_not_copy_identifiers_or_patient_data(self):
        rows = [self.row(profile='private-one'), self.row(profile='private-two'),
                self.meta(profile='private-one'), self.meta(profile='private-two')]
        with patch.object(release.secrets, 'SystemRandom') as random:
            random.return_value.shuffle.side_effect = lambda values: values.reverse()
            report = release.summarize_name_review(rows, 2, 2)
        random.return_value.shuffle.assert_called_once()
        self.assertEqual([item['label'] for item in report['recordContext']['profiles']], ['profile1', 'profile2'])
        for value in ('private-', 'Alice', 'Lee', '@example.invalid'):
            self.assertNotIn(value, json.dumps(report))

    def test_extended_projection_rejects_missing_metadata_duplicate_peers_and_excess_scope(self):
        valid = [self.row(), self.meta(), self.peer()]
        for rows in ([self.row()], valid + [self.peer()], valid + [self.meta()],
                     [self.row(), self.meta(directFiles=-1)], [self.row(), self.meta(deleted='private-value')],
                     [self.row(), {key: value for key, value in self.meta().items() if key != 'activeState'}],
                     [self.row(), self.meta(), {key: value for key, value in self.peer().items() if key != 'email'}],
                     [self.row(), self.meta(), {'rowType': 'private-identity'}]):
            with self.subTest(size=len(rows)), self.assertRaises(release.Guard):
                release.summarize_name_review(rows, 1, 1)
        with patch.object(release, 'MAX_NAME_REVIEW_PEERS', 1), self.assertRaises(release.Guard):
            release.summarize_name_review(valid + [self.peer(profile='private-other')], 1, 1)
        with patch.object(release, 'MAX_NAME_REVIEW_SNAPSHOTS', 1), self.assertRaises(release.Guard):
            release.summarize_name_review(valid + [self.row()], 1, 2)

    def test_extended_failure_and_oversize_output_never_export_identity(self):
        outputs = ['\n'.join(json.dumps(row) for row in [self.row(), self.meta(directFiles=-1)]),
                   'private-identity' * (8 * 1024 * 1024 // len('private-identity') + 1)]
        for output in outputs:
            with patch.object(release.promotion, 'mysql', return_value=('fixture_db', {}, [])), \
                    patch.object(release.promotion, 'run', return_value=output):
                report = release.patient_name_detail({}, 1, 1)
            self.assertFalse(report['available'])
            self.assertEqual(report['errorType'], 'Guard')
            self.assertNotIn('private-', json.dumps(report))
            self.assertNotIn('Alice', json.dumps(report))

    def test_empty_candidate_review_needs_no_database_query(self):
        with patch.object(release.promotion, 'mysql') as mysql:
            report = release.patient_name_detail({}, 0, 0)
        mysql.assert_not_called()
        self.assertTrue(report['recordContext']['available'])
        self.assertEqual(report['recordContext']['profiles'], [])

    def test_mysql_json_boolean_expressions_are_valid_markers_not_association_counts(self):
        rows = [self.row(), self.meta(deleted=False, merged=True, activeState=False, mergeTargetExists=True),
                self.peer(activeState=True)]
        context = release.summarize_name_review(rows, 1, 1)['recordContext']
        self.assertEqual(context['candidateLifecycleCounts']['merged'], 1)
        self.assertTrue(context['profiles'][0]['mergeTargetExists'])
        self.assertEqual(context['profiles'][0]['matchedProfileStates']['active'], 1)
        with self.assertRaises(release.Guard):
            release.summarize_name_review([self.row(), self.meta(appointments=True)], 1, 1)

    def test_unknown_active_state_is_not_promoted_to_active(self):
        for active in (None, -1, 2):
            with self.subTest(active=active):
                rows = [self.row(), self.meta(activeState=active), self.peer(activeState=active)]
                detail = release.summarize_name_review(rows, 1, 1)['recordContext']['profiles'][0]
                self.assertEqual(detail['lifecycle'], 'unknown')
                self.assertEqual(detail['matchedProfileStates'], {'active': 0, 'inactive': 0, 'unknown': 1})
        for active in ('private-active', '1', b'\x01'):
            with self.subTest(shape=type(active).__name__), self.assertRaises(release.Guard):
                release.summarize_name_review([self.row(), self.meta(activeState=active)], 1, 1)

    def test_failure_categories_are_fixed_allowlist_values_without_error_text(self):
        rows = [self.row(), self.meta(appointments=True)]
        with patch.object(release.promotion, 'mysql', return_value=('fixture_db', {}, [])), \
                patch.object(release.promotion, 'run', return_value='\n'.join(json.dumps(row) for row in rows)):
            report = release.patient_name_detail({}, 1, 1)
        self.assertEqual(report['failureCategory'], 'association-count-shape')
        self.assertNotIn('private-', json.dumps(report))
        for error in (release.Guard('private-person@example.invalid'), RuntimeError('private-person@example.invalid')):
            with patch.object(release.promotion, 'mysql', side_effect=error):
                report = release.patient_name_detail({}, 1, 1)
            self.assertIn(report['failureCategory'], ('unclassified-validation-failure', 'projection-command-or-parse-failure'))
            self.assertNotIn('private-person', json.dumps(report))

    def residual_report(self, meta_updates=None, residual_updates=None, row_updates=None, peers=None):
        snapshots = [self.row(currentName='Unrelated display', **(row_updates or {})) for unused in range(15)]
        residual = self.residual(fileDistinctIds=3, fileNonemptyPaths=3, fileBlankConsultations=3)
        residual.update(residual_updates or {})
        meta = self.meta(merged=1, activeState=0, mergeTargetExists=1, appointments=15, directFiles=3,
                         mergeResidual=residual)
        meta.update(meta_updates or {})
        rows = snapshots + [meta] + (peers if peers is not None else [self.peer(profile='private-target')])
        return release.summarize_name_review(rows, 1, 15)['recordContext']['profiles'][0]['mergeResidualCheck']

    def test_existing_merge_residual_requires_exact_target_and_records_but_does_not_repair(self):
        report = self.residual_report()
        self.assertTrue(report['allReadOnlyPreconditionsPassed'])
        self.assertTrue(report['requiresReviewedRepairPlan'])
        self.assertTrue(report['readOnly'])
        self.assertEqual(report['databaseWrites'], 0)
        self.assertEqual(report['targetIdentityMatchingPublicSnapshots'], 15)
        self.assertEqual(report['sourceActiveState'], 0)
        self.assertFalse(report['sourceDeleted'])
        self.assertTrue(report['sourceDiffersFromCurrentMergeRetirementState'])
        self.assertEqual(report['counts']['fileDistinctIds'], 3)
        for value in ('private-', 'Alice', 'Lee', '@example.invalid'):
            self.assertNotIn(value, json.dumps(report))

    def test_merge_residual_blocks_wrong_self_retired_missing_or_nonunique_targets(self):
        for updates in ({'targetProfile': 'private-fixture-id'}, {'targetProfile': 'private-another'},
                        {'targetProfile': None}, {'targetDeleted': True}, {'targetMerged': True},
                        {'targetActiveState': None}, {'targetActiveState': 0},
                        {'targetFirst': 'Bob'}, {'targetEmail': 'other@example.invalid'}):
            with self.subTest(keys=list(updates)):
                self.assertFalse(self.residual_report(residual_updates=updates)['allReadOnlyPreconditionsPassed'])
        self.assertFalse(self.residual_report(peers=[self.peer(profile='private-target'),
                         self.peer(profile='private-duplicate')])['allReadOnlyPreconditionsPassed'])
        self.assertFalse(self.residual_report(meta_updates={'mergeTargetExists': 0})['allReadOnlyPreconditionsPassed'])
        self.assertFalse(self.residual_report(row_updates={'submittedEmail': None})['allReadOnlyPreconditionsPassed'])

    def test_merge_residual_blocks_uncovered_clinical_records_and_invalid_file_ownership(self):
        for updates in ({'appointments': 16}, {'consultations': 1}, {'activeState': 1}, {'activeState': None}):
            with self.subTest(meta=updates):
                self.assertFalse(self.residual_report(meta_updates=updates)['allReadOnlyPreconditionsPassed'])
        for updates in ({'fileDistinctIds': 2}, {'fileNonemptyPaths': 2}, {'fileBlankConsultations': 2},
                        {'fileBlankConsultations': 2, 'fileOtherConsultations': 1},
                        {'fileBlankConsultations': 2, 'fileOrphanConsultations': 1}):
            with self.subTest(file=updates):
                self.assertFalse(self.residual_report(residual_updates=updates)['allReadOnlyPreconditionsPassed'])
        report = self.residual_report(residual_updates={'fileBlankConsultations': 2, 'fileTargetConsultations': 1, 'fileTombstones': 1})
        self.assertTrue(report['allReadOnlyPreconditionsPassed'])
        self.assertEqual(report['counts']['fileTombstones'], 1)

    def test_merge_residual_blocks_future_pending_and_unknown_time_without_guessing(self):
        for updates in ({'futureOrOngoingActiveAppointments': 1}, {'activeAppointmentsMissingSchedule': 1},
                        {'pendingNotificationClaims': 1}, {'nonemptyOrInvalidNotificationOutboxes': 1},
                        {'clinicClockAvailable': 0}):
            with self.subTest(notification=updates):
                self.assertFalse(self.residual_report(residual_updates=updates)['allReadOnlyPreconditionsPassed'])

    def test_merge_residual_projection_is_required_only_for_merged_candidates_and_fails_closed(self):
        plain = release.summarize_name_review([self.row(), self.meta(mergeResidual=None)], 1, 1)
        self.assertNotIn('mergeResidualCheck', plain['recordContext']['profiles'][0])
        for residual in (None, {}, self.residual(fileDistinctIds=True), self.residual(targetProfile=['private-id'])):
            with self.subTest(shape=type(residual).__name__), self.assertRaises(release.Guard):
                self.residual_report(meta_updates={'mergeResidual': residual})


class StageTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.jar = self.root / 'source.jar'
        with zipfile.ZipFile(self.jar, 'w') as jar:
            jar.writestr('BOOT-INF/classes/com/ruoyi/RuoYiApplication.class', b'synthetic')
            jar.writestr('BOOT-INF/classes/git.properties', 'git.commit.id=' + 'c' * 40)
        self.request = {'revision': 'c' * 40, 'sha256': release.promotion.digest(self.jar), 'artifactUrl': 'unused-by-mock'}
        self.manifest = {'revision': self.request['revision'], 'sha256': self.request['sha256'], 'publicBaseUrl': 'https://www.otcm.app'}
        self.archive = self.root / 'source.zip'
        self.directory = self.root / 'stage'
        self.directory.mkdir()
        fake = types.SimpleNamespace(MAX_ARTIFACT_BYTES=160*1024*1024,
                 download_github_archive=lambda url, path: shutil.copyfile(self.archive, path))
        self.stack.enter_context(patch.dict(sys.modules, {'production_deploy': fake}))

    def bundle(self, extra=None):
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.write(self.jar, 'backend.jar')
            archive.writestr('manifest.json', json.dumps(self.manifest))
            if extra:
                archive.writestr(extra, 'forbidden')

    def test_verified_bundle_stages_without_execution(self):
        self.bundle()
        staged = release.stage(self.request, self.directory)
        self.assertEqual(release.promotion.digest(staged), self.request['sha256'])

    def test_archive_with_traversal_rejected(self):
        self.bundle('../escape')
        with self.assertRaises(release.Guard):
            release.stage(self.request, self.directory)
        self.assertFalse((self.root / 'escape').exists())

    def test_manifest_identity_mismatch_rejected(self):
        self.manifest['revision'] = 'd' * 40
        self.bundle()
        with self.assertRaises(release.Guard):
            release.stage(self.request, self.directory)

    def test_jar_digest_mismatch_rejected(self):
        self.request['sha256'] = self.manifest['sha256'] = 'a' * 64
        self.bundle()
        with self.assertRaises(release.Guard):
            release.stage(self.request, self.directory)

    def test_jar_embedded_revision_mismatch_rejected(self):
        self.request['revision'] = self.manifest['revision'] = 'd' * 40
        self.bundle()
        with self.assertRaises(release.Guard):
            release.stage(self.request, self.directory)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = pathlib.Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.app = self.root / 'app'
        self.app.mkdir()
        self.jar = self.app / 'yy.jar'
        self.jar.write_bytes(b'old synthetic backend')
        self.new = self.root / 'incoming.jar'
        self.new.write_bytes(b'new synthetic backend')
        self.preserved = self.app / 'preserved.properties'
        self.preserved.write_bytes(b'token.secret=synthetic\ntoken.expireTime=1440\n')
        self.backups = self.root / 'backups'
        self.web = self.root / 'web'
        self.web.mkdir()
        (self.web / 'version.json').write_text(json.dumps({'version': 'b' * 40}))
        self.request = {'mode': 'publish', 'revision': 'c' * 40, 'sha256': release.promotion.digest(self.new),
                        'expectedBackendSha256': release.promotion.digest(self.jar), 'expectedFrontendRevision': 'b' * 40}
        self.state = {'jar': self.jar, 'cwd': self.app, 'pid': 123, 'args': ['java', '-jar', 'yy.jar'], 'environment': {},
                      'properties': {'token.expireTime': '1440', 'token.secret': 'synthetic'}}
        for obj, field, value in [(release, 'BACKUPS', self.backups), (release, 'WEB', self.web),
                                  (release.session, 'PRESERVED', self.preserved)]:
            self.stack.enter_context(patch.object(obj, field, value))
        self.stack.enter_context(patch.object(release.os, 'geteuid', return_value=self.root.stat().st_uid, create=True))
        self.stack.enter_context(patch.object(release.stat, 'S_IMODE', wraps=release.stat.S_IMODE))
        # Windows does not implement POSIX mode bits. Deployment guard semantics
        # are exercised separately on Linux CI; all control-flow cases run here.
        if os.name == 'nt':
            original = release.stat.S_IMODE
            self.stack.enter_context(patch.object(release.stat, 'S_IMODE', side_effect=lambda value: 0o700))
        self.stack.enter_context(patch.object(release.session, 'atomic_copy', side_effect=lambda a, b, *args: shutil.copyfile(a, b)))
        self.stack.enter_context(patch.object(release.session, 'atomic_write', side_effect=lambda a, b, *args: a.write_bytes(b)))
        self.stack.enter_context(patch.object(release.session, 'backup_smtp_key'))
        self.stack.enter_context(patch.object(release.session, 'service_metadata', return_value={'systemd': 'same', 'environmentFiles': {}}))
        self.fingerprints = self.stack.enter_context(patch.object(release, 'fingerprints', return_value={'config': 'unchanged'}))
        self.dump = self.stack.enter_context(patch.object(release, 'dump_database', side_effect=lambda state, dest: dest.write_bytes(b'private db snapshot')))
        self.health = self.stack.enter_context(patch.object(release.session, 'health', return_value=True))
        self.runtime = self.stack.enter_context(patch.object(release.promotion, 'runtime', return_value=copy.deepcopy(self.state)))
        self.run = self.stack.enter_context(patch.object(release.promotion, 'run', return_value='123'))

    def commands(self):
        return [call.args[0] for call in self.run.call_args_list]

    def test_success_backs_up_and_preserves_data_frontend_config(self):
        report = release.publish(self.request, self.state, self.new)
        self.assertTrue(report['ok'])
        self.assertTrue(report['configurationAndSecretsUnchanged'])
        self.assertTrue(report['frontendUnchanged'])
        self.assertEqual(report['databaseWrites'], 0)
        self.assertEqual(report['schemaChanges'], 0)
        self.assertEqual(self.jar.read_bytes(), b'new synthetic backend')
        backup = pathlib.Path(report['backup'])
        self.assertEqual((backup / 'previous.jar').read_bytes(), b'old synthetic backend')
        self.assertEqual((backup / 'application-otcm-preserved.properties').read_bytes(), self.preserved.read_bytes())
        self.assertEqual(self.commands()[1:], [['systemctl', 'stop', 'yiyuanjava'], ['systemctl', 'start', 'yiyuanjava']])
        self.assertNotIn('synthetic', json.dumps(report))

    def test_bad_health_rolls_back_previous_backend(self):
        self.health.side_effect = [False, True]
        report = release.publish(self.request, self.state, self.new)
        self.assertFalse(report['ok'])
        self.assertTrue(report['rollbackPerformed'])
        self.assertTrue(report['serviceHealthy'])
        self.assertEqual(self.jar.read_bytes(), b'old synthetic backend')

    def test_configuration_change_after_start_rolls_back(self):
        changed = copy.deepcopy(self.state)
        changed['properties']['token.expireTime'] = '120'
        self.runtime.side_effect = [changed, self.state]
        report = release.publish(self.request, self.state, self.new)
        self.assertFalse(report['ok'])
        self.assertTrue(report['rollbackPerformed'])
        self.assertEqual(self.jar.read_bytes(), b'old synthetic backend')

    def test_failed_backup_does_not_stop_service(self):
        self.dump.side_effect = RuntimeError('synthetic private failure')
        with self.assertRaises(RuntimeError):
            release.publish(self.request, self.state, self.new)
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.jar.read_bytes(), b'old synthetic backend')

    def test_changed_config_before_stop_does_not_touch_service(self):
        self.fingerprints.side_effect = [{'config': 'original'}, {'config': 'drift'}]
        report = release.publish(self.request, self.state, self.new)
        self.assertFalse(report['ok'])
        self.assertFalse(report['rollbackPerformed'])
        self.assertEqual(self.commands(), [])

    def test_failed_stop_still_attempts_rollback_start(self):
        calls = []
        def fail_once(args):
            calls.append(args)
            if len(calls) == 2:
                raise RuntimeError('synthetic stop failure')
            return '123'
        self.run.side_effect = fail_once
        report = release.publish(self.request, self.state, self.new)
        self.assertTrue(report['rollbackPerformed'])
        self.assertTrue(report['serviceHealthy'])
        self.assertEqual(self.jar.read_bytes(), b'old synthetic backend')

    def test_failed_rollback_is_reported(self):
        self.health.side_effect = [False, False]
        report = release.publish(self.request, self.state, self.new)
        self.assertFalse(report['ok'])
        self.assertFalse(report['serviceHealthy'])
        self.assertIn('rollbackErrorType', report)


class InvoiceIncidentTests(unittest.TestCase):
    def row(self, **changes):
        return {'ageSeconds': 100, 'createdUtc': '2026-11-18T12:00:00Z', 'delivery': 'failed',
                'recipient': 'private@example.invalid', 'patientId': 'private-patient',
                'consultationId': 'private-consultation', 'deliveryErrorType': 'MailSendException',
                'deliveryCauseType': 'SocketException', 'smtpCode': None, 'attachmentCount': '1',
                'attachmentError': 'false', 'invoiceGenerationFailed': None, **changes}

    def test_matching_later_success_uses_all_three_nonempty_identity_fields(self):
        rows = [self.row(), self.row(delivery='sent', ageSeconds=80), self.row(delivery='sent', ageSeconds=30),
                self.row(consultationId='other-private-consultation'),
                self.row(patientId='other-private-patient'), self.row(recipient='other-private@example.invalid'),
                self.row(patientId=''), self.row(consultationId='')]
        result = release.summarize_invoice_incident(rows)
        self.assertEqual(result['sent'], 2)
        self.assertEqual(result['failed'], 6)
        self.assertEqual(result['failedAttemptsWithLaterMatchingSuccess'], 1)
        self.assertEqual(result['failureSamples'][0]['secondsUntilFirstLaterSuccess'], 20)
        self.assertEqual(result['failureCauseTypes'], {'SocketException': 6})
        self.assertNotIn('private', json.dumps(result))
        self.assertIn('cannot prove', result['originLimitation'])

    def test_an_earlier_or_same_second_success_is_not_claimed_as_recovery(self):
        result = release.summarize_invoice_incident([
            self.row(), self.row(delivery='sent', ageSeconds=100), self.row(delivery='sent', ageSeconds=200)])
        self.assertEqual(result['failedAttemptsWithLaterMatchingSuccess'], 0)
        self.assertIsNone(result['failureSamples'][0]['secondsUntilFirstLaterSuccess'])

    def test_sample_bound_keeps_recent_twenty_and_does_not_truncate_aggregate(self):
        result = release.summarize_invoice_incident([self.row(ageSeconds=age) for age in range(30, 0, -1)])
        self.assertEqual(result['failed'], 30)
        self.assertEqual(len(result['failureSamples']), 20)
        self.assertTrue(result['failureSamplesTruncated'])
        self.assertEqual(result['failureSamples'][0]['ageSeconds'], 1)
        self.assertEqual(result['failureSamples'][-1]['ageSeconds'], 20)

    def test_all_untrusted_diagnostics_are_allowlisted(self):
        result = release.summarize_invoice_incident([self.row(
            deliveryErrorType='private-secret', deliveryCauseType='private-secret', smtpCode='private-secret',
            attachmentCount='private-secret', attachmentError='private-secret', invoiceGenerationFailed='private-secret')])
        self.assertNotIn('private', json.dumps(result))
        sample = result['failureSamples'][0]
        self.assertEqual(sample['deliveryCauseType'], 'unknown')
        self.assertEqual(sample['smtpCode'], 'unavailable')
        self.assertIsNone(sample['attachmentCount'])
        self.assertIsNone(sample['attachmentError'])

    def test_bad_schema_dates_and_row_bounds_rejected(self):
        for row in [self.row(subject='private'), self.row(createdUtc='private'),
                    self.row(createdUtc='2026-99-18T12:00:00Z'), self.row(ageSeconds=-1),
                    self.row(ageSeconds=172801), self.row(patientId=['private'])]:
            with self.subTest(row=row), self.assertRaises((release.Guard, ValueError)):
                release.summarize_invoice_incident([row])
        with patch.object(release, 'MAX_EMAIL_DIAGNOSTIC_ROWS', 1), self.assertRaises(release.Guard):
            release.summarize_invoice_incident([self.row(), self.row()])

    def test_pinned_admin_timeout_policy_and_safe_runtime_projection(self):
        props = {'spring.mail.password': 'private-secret', 'spring.mail.host': 'private-host',
                 'spring.mail.properties.mail.smtp.connectiontimeout': '15000',
                 'spring.mail.properties.mail.smtp.timeout': '60000',
                 'spring.mail.properties.mail.smtp.writetimeout': '60000'}
        with patch.object(release, 'REQUEST', {'expectedBackendSha256': 'a8a1b4efe4e8342d84854e147883ee1a81777e41042fdfc65ede60f4bf4d8380'}):
            result = release.smtp_incident_summary([{'validObject': 1, 'port': '465', 'security': 'ssl'}], props)
        self.assertEqual(result['source'], 'admin')
        self.assertEqual(set(result['adminTimeoutsMs'].values()), {5000})
        self.assertEqual(result['environmentTimeoutsMs']['timeout'], 60000)
        self.assertNotIn('private', json.dumps(result))
        result = release.smtp_incident_summary([], props)
        self.assertEqual(result['source'], 'environment')
        self.assertIsNone(result['adminTimeoutsMs'])
        result = release.smtp_incident_summary([{'validObject': 1, 'port': 'private', 'security': 'private'}], {})
        self.assertIsNone(result['adminTimeoutsMs'], 'Do not infer a hardcoded policy for a new artifact')
        self.assertIsNone(result['adminPort'])
        self.assertNotIn('private', json.dumps(result))

    def test_query_uses_read_only_transactions_and_projects_no_secrets_or_content(self):
        outputs = [json.dumps(self.row()), json.dumps({'validObject': 1, 'port': '465', 'security': 'ssl'})]
        with patch.object(release, 'email_service_clock', return_value=('a' * 32, 100)), \
                patch.object(release.promotion, 'mysql', return_value=('test', {}, [])), \
                patch.object(release.promotion, 'run', side_effect=outputs) as run:
            result = release.invoice_incident_diagnostics({'properties': {}})
        self.assertTrue(result['available'])
        self.assertEqual(result['databaseWrites'], 0)
        self.assertEqual(result['messagesSent'], 0)
        for call in run.call_args_list:
            sql = call.kwargs['input'].decode()
            self.assertTrue(sql.startswith('START TRANSACTION READ ONLY; SELECT '))
            self.assertTrue(sql.endswith('; ROLLBACK;'))
            for forbidden in ['encryptedPassword', '$.host', '$.username', '$.fromAddress', 'subject', 'body',
                              'INSERT ', 'UPDATE ', 'DELETE ', 'COMMIT', 'SELECT setting_value']:
                self.assertNotIn(forbidden, sql)
        invoice_sql = run.call_args_list[0].kwargs['input'].decode()
        self.assertIn('BETWEEN 0 AND 172800', invoice_sql)
        self.assertIn('ORDER BY create_time DESC LIMIT 20001', invoice_sql)
        self.assertNotIn('private', json.dumps(result))

    def test_read_failure_or_restart_is_sanitized_and_not_a_global_probe_failure(self):
        with patch.object(release, 'email_service_clock', return_value=('a' * 32, 100)), \
                patch.object(release.promotion, 'mysql', side_effect=RuntimeError('private-secret')):
            result = release.invoice_incident_diagnostics({})
        self.assertFalse(result['available'])
        self.assertNotIn('private', json.dumps(result))
        with patch.object(release, 'email_service_clock', side_effect=[('a' * 32, 100), ('b' * 32, 1)]), \
                patch.object(release.promotion, 'mysql', return_value=('test', {}, [])), \
                patch.object(release.promotion, 'run', return_value=''):
            result = release.invoice_incident_diagnostics({})
        self.assertFalse(result['available'])
        self.assertEqual(result['databaseWrites'], 0)


if __name__ == '__main__':
    unittest.main()
