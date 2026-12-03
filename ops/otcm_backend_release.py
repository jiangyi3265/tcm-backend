#!/usr/bin/env python3
"""Fixed OTCM backend-only release; no schema, patient, frontend or config edits."""
import datetime
import gzip
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile

import otcm_promotion as promotion
import otcm_session_config as session
import otcm_frontend_release as frontend

REQUEST = {}
APP = promotion.APP
WEB = promotion.WEB
BACKUPS = pathlib.Path('/www/backup/otcm-backend-releases')
LOCK = pathlib.Path('/www/backup/otcm-releases/release.lock')


class Guard(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Guard(message)


def validate_request(request):
    require(request.get('target') == '43.166.154.98', 'Wrong production target')
    require(request.get('mode') in ('inspect', 'publish'), 'Invalid release mode')
    for name, length in [('expectedBackendSha256', 64), ('expectedFrontendRevision', 40)]:
        require(re.fullmatch('[0-9a-f]{%d}' % length, request.get(name, '')), 'Invalid expected release identity')
    if request['mode'] == 'publish':
        require(re.fullmatch(r'[0-9a-f]{40}', request.get('revision', '')), 'Invalid backend revision')
        require(re.fullmatch(r'[0-9a-f]{64}', request.get('sha256', '')), 'Invalid backend digest')
        require(request['sha256'] != request['expectedBackendSha256'], 'Release must change the backend')
        url = request.get('artifactUrl', '')
        parsed = urllib.parse.urlsplit(url)
        require(len(url) <= 8192 and parsed.scheme == 'https' and not parsed.username and not parsed.password
                and parsed.port in (None, 443) and parsed.hostname
                and parsed.hostname.endswith(('.blob.core.windows.net', '.actions.githubusercontent.com')),
                'Untrusted artifact URL')


def validate_current(request):
    state = promotion.runtime()
    require(state['cwd'] == APP and state['jar'] == APP / 'yy.jar', 'Unexpected service paths')
    require(promotion.digest(state['jar']) == request['expectedBackendSha256'], 'Current backend differs from reviewed release')
    require(json.loads((WEB / 'version.json').read_text()) == {'version': request['expectedFrontendRevision']},
            'Current frontend differs from reviewed release')
    require(session.PRESERVED.resolve() == session.PRESERVED and session.PRESERVED.is_file(), 'Unexpected preserved config path')
    require(stat.S_IMODE(session.PRESERVED.stat().st_mode) == 0o600, 'Unexpected preserved config permissions')
    require(str(session.PRESERVED) in state['environment'].get('SPRING_CONFIG_ADDITIONAL_LOCATION', ''),
            'Preserved config is not explicitly loaded')
    require(session.health(), 'Existing service is not healthy')
    return state


def patient_diagnostics(state):
    indexes = promotion.query(state, "SELECT NON_UNIQUE,GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) "
                              "FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE() "
                              "AND TABLE_NAME='tcm_patient' GROUP BY INDEX_NAME,NON_UNIQUE")
    result = []
    for line in indexes.splitlines():
        non_unique, columns = line.split('\t')
        require(non_unique in ('0', '1') and re.fullmatch(r'[a-z_,]+', columns), 'Unexpected patient index shape')
        result.append({'unique': non_unique == '0', 'columns': columns.split(',')})
    groups = promotion.query(state, "SELECT COUNT(*),COALESCE(SUM(n),0) FROM (SELECT COUNT(*) n FROM tcm_patient "
                             "WHERE deleted_at IS NULL AND merged_into IS NULL AND TRIM(COALESCE(email,''))<>'' "
                             "GROUP BY LOWER(TRIM(email)) HAVING COUNT(*)>1) shared")
    numbers = groups.split('\t')
    require(len(numbers) == 2 and all(x.isdigit() for x in numbers), 'Unexpected family aggregate shape')
    source = "(SELECT patient_id,CASE WHEN JSON_VALID(payload) THEN payload ELSE '{}' END AS j FROM tcm_appointment) snapshots"
    predicate = "LOWER(JSON_UNQUOTE(JSON_EXTRACT(j,'$.bookingSource')))='public' "
    name = "LOWER(TRIM(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(j,'$.patientName')),'')))"
    snapshots = promotion.query(state, "SELECT COUNT(*) FROM (SELECT patient_id FROM " + source + " WHERE "
        + predicate + "AND " + name + "<>'' GROUP BY patient_id HAVING COUNT(DISTINCT " + name + ")>1) mixed")
    require(snapshots.isdigit(), 'Unexpected booking snapshot aggregate')
    mismatch = promotion.query(state, "SELECT COUNT(*),COUNT(DISTINCT snapshots.patient_id) FROM " + source
        + " JOIN tcm_patient p ON p.id=snapshots.patient_id WHERE " + predicate + "AND " + name
        + "<>'' AND " + name + "<>LOWER(TRIM(COALESCE(p.name,'')))")
    mismatches = mismatch.split('\t')
    require(len(mismatches) == 2 and all(x.isdigit() for x in mismatches), 'Unexpected booking name aggregate')
    detail = patient_name_detail(state, int(mismatches[1]), int(mismatches[0]))
    return {'indexes': result, 'sharedEmailGroups': int(numbers[0]), 'patientsInSharedEmailGroups': int(numbers[1]),
            'patientsWithMultiplePublicBookingNames': int(snapshots),
            'publicBookingSnapshotsWithDifferentCurrentName': int(mismatches[0]),
            'patientsWithPublicBookingNameMismatch': int(mismatches[1]),
            'nameDifferenceBreakdown': detail,
            'scope': 'Aggregate only; no patient names, addresses or identifiers returned.'}


NAME_DIFFERENCE_CATEGORIES = ('caseOrWhitespaceOnly', 'displayOrderCompatible', 'structuredNameMatches',
                              'structuredNameConflict', 'legacyOrderAmbiguous', 'insufficientNameData',
                              'unexplainedNameDifference')
MAX_NAME_REVIEW_PROFILES = 20
MAX_NAME_REVIEW_SNAPSHOTS = 5000
MAX_NAME_REVIEW_PEERS = 2000


def identity_text(value):
    # Deliberately do not strip accents, punctuation or reorder name tokens.
    # Unicode whitespace + lower-case match the new booking normalisation.
    return ' '.join(value.split()).lower() if isinstance(value, str) else ''


MAX_ORDER_PROFILES = 20000
MAX_ORDER_PAIRS = 20000


def order_name_forms(row):
    """Whole given/family fields support compound names. Split free text only for two words."""
    first, last, full = (identity_text(row.get(key)) for key in ('first', 'last', 'name'))
    if first and last:
        visible = first + ' ' + last
        return 'structured', visible, last + ' ' + first
    if first or last:
        visible, shape = first or last, 'partial'
    else:
        # The pre-fix patient list rotates the first token of a name-only record.
        parts = full.split()
        visible = ' '.join(parts[1:] + parts[:1])
        shape = 'displayOnly'
    words = visible.split()
    return shape, visible, ' '.join(reversed(words)) if len(words) == 2 else ''


def order_phone_relation(left, right):
    left, right = (str(value or '').strip() for value in (left, right))
    if not left or not right:
        return 'missing'
    if left == right:
        return 'same'
    if (re.fullmatch(r'[0-9]{10}', left) and right == '+1' + left
            or re.fullmatch(r'[0-9]{10}', right) and left == '+1' + right):
        return 'onlyPlusOnePrefix'
    return 'other'


def summarize_order_pairs(rows):
    require(len(rows) <= MAX_ORDER_PROFILES, 'profile-bound')
    forms, contacts, aliases_by_address = [], [], {}
    primary = []
    for i, row in enumerate(rows):
        require(isinstance(row, dict) and not row.get('overflow'), 'projection-bound')
        forms.append(order_name_forms(row))
        address = lambda value: value.strip().lower() if isinstance(value, str) else ''
        primary.append(address(row.get('email')))
        aliases = row.get('aliases')
        addresses = {address(value) for value in (aliases if isinstance(aliases, list) else [])
                     + [row.get('email'), row.get('email1'), row.get('email2'), row.get('email3')]}
        addresses.discard('')
        require(len(addresses) <= 32, 'alias-bound')
        contacts.append(addresses)
        for email in addresses:
            aliases_by_address[email] = aliases_by_address.get(email, 0) + 1

    # Index only an actual on-screen name. Probe using its opposite order.
    # Indexing both directions also supports a compound structured name on either side.
    same, opposite = {}, {}
    categories, pattern_counts, count = {}, {}, 0
    for i, (shape, visible, reverse) in enumerate(forms):
        if not visible:
            continue
        peers = set()
        for email in contacts[i]:
            peers.update(opposite.get((email, visible), ()))
            if reverse and reverse != visible:
                peers.update(same.get((email, reverse), ()))
        count += len(peers)
        require(count <= MAX_ORDER_PAIRS, 'pair-bound')
        for j in peers:
            jshape, _, _ = forms[j]
            shared = contacts[i] & contacts[j]
            relation = ('bothPrimary' if primary[i] == primary[j] and primary[i] in shared
                        else 'primaryAndAlias' if primary[i] in shared or primary[j] in shared else 'aliasesOnly')
            phone = order_phone_relation(rows[i].get('phone'), rows[j].get('phone'))
            public_count = int(bool(rows[i].get('publicBooking'))) + int(bool(rows[j].get('publicBooking')))
            key = '/'.join(sorted((shape, jshape)) + [relation, phone, 'publicProfiles' + str(public_count)])
            categories[key] = categories.get(key, 0) + 1
            # Match the observable screenshot pattern. Dates and identities stay server-local.
            if phone == 'onlyPlusOnePrefix' and any(aliases_by_address[email] >= 3 for email in shared):
                prefixed, other = (i, j) if str(rows[i]['phone']).strip().startswith('+1') else (j, i)
                newer = (rows[prefixed].get('created') or '') > (rows[other].get('created') or '')
                if rows[prefixed].get('publicBooking') and newer and rows[other].get('created'):
                    key = '/'.join([forms[other][0], forms[prefixed][0], relation])
                    pattern_counts[key] = pattern_counts.get(key, 0) + 1
        for email in contacts[i]:
            same.setdefault((email, visible), []).append(i)
            if reverse and reverse != visible:
                opposite.setdefault((email, reverse), []).append(i)
    return {'available': True, 'readOnly': True, 'databaseWrites': 0, 'activeProfiles': len(rows),
            'oppositeDisplayPairs': count, 'byNameFieldsEmailPhoneAndPublicBooking': categories,
            'sharedByAtLeastThreeNewerPrefixedPublicProfile': pattern_counts,
            'scope': 'Distinct active pairs with shared listed email and opposite display orders using pre-fix patient-list formatting. Pattern breakdown keys give older/newer name field shapes and the email relationship. Counts cannot identify patients or establish ownership.'}


def patient_order_diagnostics(state):
    # No IDs, full payloads or clinical content are selected. Limit each encoded
    # projection in SQL as well as the overall profile and pair counts.
    sql = """
        SELECT IF(OCTET_LENGTH(r)>4096,HEX('{"overflow":1}'),HEX(r)) FROM (
          SELECT JSON_OBJECT('first',p.first_name,'last',p.last_name,'name',p.name,
                 'email',p.email,'aliases',JSON_EXTRACT(j,'$.emails'),
                 'email1',JSON_EXTRACT(j,'$.email1'),'email2',JSON_EXTRACT(j,'$.email2'),
                 'email3',JSON_EXTRACT(j,'$.email3'),
                 'phone',COALESCE(NULLIF(p.phone,''),NULLIF(JSON_UNQUOTE(JSON_EXTRACT(j,'$.mobilePhone')),''),
                                  JSON_UNQUOTE(JSON_EXTRACT(j,'$.businessPhone'))),
                 'created',p.create_time,'publicBooking',CAST(EXISTS(
                   SELECT 1 FROM tcm_appointment a WHERE a.patient_id=p.id AND
                   LOWER(JSON_UNQUOTE(JSON_EXTRACT(IF(JSON_VALID(a.payload),a.payload,'{}'),'$.bookingSource')))='public'
                 ) AS UNSIGNED)) AS r
          FROM (SELECT id,name,first_name,last_name,email,phone,create_time,
                 IF(JSON_VALID(payload),payload,'{}') AS j FROM tcm_patient
                 WHERE is_active=1 AND COALESCE(deleted_at,'')='' AND COALESCE(merged_into,'')=''
                 LIMIT %d) p) projected
    """ % (MAX_ORDER_PROFILES + 1)
    try:
        output = promotion.query(state, sql)
        require(len(output) <= 16 * 1024 * 1024, 'projection-bound')
        rows = [json.loads(bytes.fromhex(line)) for line in output.splitlines()]
        return summarize_order_pairs(rows)
    except Exception as error:
        reason = str(error) if isinstance(error, Guard) else ''
        return {'available': False, 'readOnly': True, 'databaseWrites': 0,
                'reason': reason if reason in {'profile-bound', 'pair-bound', 'projection-bound', 'alias-bound'}
                else 'query-or-projection-unavailable'}


def classify_name_difference(row):
    current = identity_text(row.get('currentName'))
    submitted = identity_text(row.get('submittedName'))
    current_parts = tuple(identity_text(row.get(key)) for key in ('currentFirst', 'currentLast'))
    submitted_parts = tuple(identity_text(row.get(key)) for key in ('submittedFirst', 'submittedLast'))
    if all(current_parts) and all(submitted_parts):
        if current_parts != submitted_parts:
            return 'structuredNameConflict'
        if current and current == submitted:
            return 'caseOrWhitespaceOnly'
        forms = {' '.join(current_parts), ' '.join(reversed(current_parts))}
        return 'displayOrderCompatible' if current in forms and submitted in forms else 'structuredNameMatches'
    # A differing known first/last part cannot be explained away by a display name.
    if any(left and right and left != right for left, right in zip(current_parts, submitted_parts)):
        return 'structuredNameConflict'
    if current and current == submitted:
        return 'caseOrWhitespaceOnly'
    complete = current_parts if all(current_parts) else submitted_parts if all(submitted_parts) else None
    if complete:
        forms = {' '.join(complete), ' '.join(reversed(complete))}
        if current in forms and submitted in forms:
            return 'displayOrderCompatible'
    if not current or not submitted:
        return 'insufficientNameData'
    if not complete and len(current.split()) == 2 and current.split() == list(reversed(submitted.split())):
        return 'legacyOrderAmbiguous'
    return 'unexplainedNameDifference'


def summarize_name_rows(rows, expected_profiles, expected_mismatches):
    require(len(rows) <= MAX_NAME_REVIEW_SNAPSHOTS, 'Historical name review exceeded snapshot bound')
    counts = {key: 0 for key in NAME_DIFFERENCE_CATEGORIES}
    profiles = {}
    for row in rows:
        require(isinstance(row, dict) and isinstance(row.get('profile'), str) and row['profile'], 'Invalid name review row')
        require(type(row.get('baselineMismatch')) in (int, bool) and row['baselineMismatch'] in (0, 1), 'Invalid mismatch marker')
        record = profiles.setdefault(row['profile'], {'categories': set(), 'namesByEmail': {}, 'structuredNames': set()})
        if row['baselineMismatch']:
            category = classify_name_difference(row)
            counts[category] += 1
            record['categories'].add(category)
        pair = tuple(identity_text(row.get(key)) for key in ('submittedFirst', 'submittedLast'))
        if all(pair):
            record['structuredNames'].add(pair)
            email = row['submittedEmail'].strip().lower() if isinstance(row.get('submittedEmail'), str) else ''
            if email:
                record['namesByEmail'].setdefault(email, set()).add(pair)
    require(len(profiles) == expected_profiles and sum(counts.values()) == expected_mismatches,
            'Historical candidate set changed during read-only inspection')
    require(len(profiles) <= MAX_NAME_REVIEW_PROFILES, 'Historical name review exceeded profile bound')
    # Matching split fields do not prove that an arbitrary conflicting display
    # name is harmless: the display field may have been overwritten separately.
    explained = {'caseOrWhitespaceOnly', 'displayOrderCompatible'}
    multiple_names = sum(len(record['structuredNames']) > 1 for record in profiles.values())
    shared_email_names = sum(any(len(names) > 1 for names in record['namesByEmail'].values()) for record in profiles.values())
    explained_profiles = sum(bool(record['categories']) and record['categories'] <= explained
                             and len(record['structuredNames']) <= 1 for record in profiles.values())
    return {'available': True, 'readOnly': True, 'databaseWrites': 0, 'profilesReviewed': len(profiles),
            'relatedPublicSnapshotsReviewed': len(rows), 'baselineMismatchedSnapshotsReviewed': sum(counts.values()),
            'snapshotCategories': counts, 'profilesExplainedByFormattingOrStructuredName': explained_profiles,
            'profilesRequiringRecordReview': len(profiles) - explained_profiles,
            'profilesWithMultipleStructuredSubmittedNames': multiple_names,
            'profilesWithMultipleStructuredNamesAtSameEmail': shared_email_names,
            'scope': 'Original display-name mismatch candidates only; names, emails and IDs stay in server process memory.',
            'interpretation': 'Compatibility is not proof of identity. Different submitted names may reflect a correction or shared-email misassociation; no clinical records are changed.'}


def name_review_lifecycle(row):
    for key in ('deleted', 'merged'):
        require(type(row.get(key)) in (int, bool) and row[key] in (0, 1), 'Invalid lifecycle marker')
    require('activeState' in row and (row['activeState'] is None or type(row['activeState']) in (int, bool)), 'Invalid active marker')
    if row['merged']:
        return 'merged'
    if row['deleted']:
        return 'deleted'
    return {0: 'inactive', 1: 'active'}.get(row.get('activeState'), 'unknown')


def name_review_identity(row, first, last, email):
    pair = tuple(identity_text(row.get(key)) for key in (first, last))
    address = row.get(email)
    address = address.strip().lower() if isinstance(address, str) else ''
    return (*pair, address) if all(pair) and address else None


def name_review_display_structure(row):
    parts = tuple(identity_text(row.get(key)) for key in ('currentFirst', 'currentLast'))
    if not all(parts):
        return 'incompleteStructuredName'
    display = identity_text(row.get('currentName'))
    forward, reverse = display == ' '.join(parts), display == ' '.join(reversed(parts))
    return 'matchesBothOrders' if forward and reverse else 'matchesFirstLast' if forward else 'matchesLastFirst' if reverse else 'differsFromStructuredName'


def summarize_merge_residual(related, meta, identities):
    raw = meta.get('mergeResidual')
    count_keys = ('fileDistinctIds', 'fileNonemptyPaths', 'fileBlankConsultations', 'fileSourceConsultations',
                  'fileTargetConsultations', 'fileOtherConsultations', 'fileOrphanConsultations', 'fileTombstones',
                  'futureOrOngoingActiveAppointments', 'activeAppointmentsMissingSchedule',
                  'pendingNotificationClaims', 'nonemptyOrInvalidNotificationOutboxes')
    require(isinstance(raw, dict) and all(type(raw.get(key)) is int and raw[key] >= 0 for key in count_keys),
            'Invalid merge residual projection')
    require(all(type(raw.get(key)) in (int, bool) and raw[key] in (0, 1)
                for key in ('targetDeleted', 'targetMerged', 'clinicClockAvailable')),
            'Invalid merge residual projection')
    require('targetActiveState' in raw and (raw['targetActiveState'] is None
            or type(raw['targetActiveState']) in (int, bool)), 'Invalid merge residual projection')
    require(all(key in raw for key in ('targetProfile', 'targetFirst', 'targetLast', 'targetEmail')),
            'Invalid merge residual projection')
    target = raw['targetProfile']
    require(target is None or isinstance(target, str), 'Invalid merge residual projection')
    identity = name_review_identity(raw, 'targetFirst', 'targetLast', 'targetEmail')
    submitted = [name_review_identity(row, 'submittedFirst', 'submittedLast', 'submittedEmail') for row in related]
    strict_matches = sum(identity is not None and value == identity for value in submitted)
    matches = identities.get(identity, []) if identity else []
    source_parts_match = identity is not None and all(tuple(identity_text(row.get(key))
                                for key in ('currentFirst', 'currentLast')) == identity[:2] for row in related)
    unique_target_match = len(matches) == 1 and matches[0][0] == target
    file_classified = sum(raw[key] for key in ('fileBlankConsultations', 'fileSourceConsultations',
                                             'fileTargetConsultations', 'fileOtherConsultations', 'fileOrphanConsultations'))
    checks = {
        'targetExistsAndDiffersFromSource': bool(meta['mergeTargetExists']) and bool(target) and target != meta['profile'],
        'targetIsActiveIndependentProfile': not raw['targetDeleted'] and not raw['targetMerged'] and raw['targetActiveState'] == 1,
        'targetIsTheUniqueStructuredIdentityMatch': unique_target_match,
        'allPublicSnapshotsStrictlyMatchTarget': bool(related) and strict_matches == len(related),
        'sourceStructuredNameMatchesTarget': source_parts_match,
        'allSourceAppointmentsCoveredByPublicSnapshots': meta['appointments'] == len(related),
        'sourceHasNoConsultationsIncludingDeleted': meta['consultations'] == 0,
        'sourceIsInactive': meta['activeState'] == 0,
        'filesHaveDistinctIdsAndNonemptyPaths': raw['fileDistinctIds'] == meta['directFiles'] == raw['fileNonemptyPaths'],
        'fileConsultationOwnershipFullyClassified': file_classified == meta['directFiles'],
        'filesHaveNoOtherOrMissingConsultationOwner': raw['fileOtherConsultations'] == raw['fileOrphanConsultations'] == 0,
        'clinicClockAvailable': bool(raw['clinicClockAvailable']),
        'noFutureOrOngoingActiveAppointments': raw['futureOrOngoingActiveAppointments'] == 0,
        'noActiveAppointmentsWithMissingSchedule': raw['activeAppointmentsMissingSchedule'] == 0,
        'noPendingNotificationClaims': raw['pendingNotificationClaims'] == 0,
        'noNonemptyOrInvalidNotificationOutboxes': raw['nonemptyOrInvalidNotificationOutboxes'] == 0,
    }
    return {'readOnly': True, 'databaseWrites': 0,
            'sourceActiveState': int(meta['activeState']) if meta['activeState'] is not None else None,
            'sourceDeleted': bool(meta['deleted']),
            'sourceDiffersFromCurrentMergeRetirementState': not meta['deleted'] or meta['activeState'] != 0,
            'targetIdentityMatchingPublicSnapshots': strict_matches, 'sourcePublicSnapshots': len(related),
            'counts': {key: raw[key] for key in count_keys}, 'checks': checks,
            'allReadOnlyPreconditionsPassed': all(checks.values()), 'requiresReviewedRepairPlan': True}


def summarize_name_review(rows, expected_profiles, expected_mismatches):
    """Project an explicitly whitelisted report; identifiers never leave memory."""
    grouped = {key: [] for key in ('snapshot', 'profile', 'peer')}
    for row in rows:
        require(isinstance(row, dict) and row.get('rowType') in grouped, 'Invalid historical review projection')
        grouped[row['rowType']].append(row)
    snapshots, metadata, peers = (grouped[key] for key in ('snapshot', 'profile', 'peer'))
    require(len(metadata) <= MAX_NAME_REVIEW_PROFILES and len(peers) <= MAX_NAME_REVIEW_PEERS,
            'Historical review exceeded related profile bound')
    report = summarize_name_rows(snapshots, expected_profiles, expected_mismatches)
    by_profile = {}
    for row in snapshots:
        require(all(key in row for key in ('currentName', 'currentFirst', 'currentLast', 'submittedName',
                                          'submittedFirst', 'submittedLast', 'submittedEmail')), 'Incomplete snapshot projection')
        by_profile.setdefault(row['profile'], []).append(row)
    require(all(any(row['baselineMismatch'] for row in related) for related in by_profile.values()),
            'Candidate lacks a baseline mismatch')
    stats = {}
    count_fields = ('mergedFromProfiles', 'mergeTargetExists', 'appointments', 'consultations',
                    'undeletedConsultations', 'directFiles', 'consultationLinkedFiles')
    for row in metadata:
        require(isinstance(row.get('profile'), str) and row['profile'] not in stats, 'Invalid candidate metadata')
        name_review_lifecycle(row)
        require(all(type(row.get(key)) is int and row[key] >= 0 for key in count_fields if key != 'mergeTargetExists'),
                'Invalid association count')
        require(type(row.get('mergeTargetExists')) in (int, bool) and row['mergeTargetExists'] in (0, 1),
                'Invalid merge target marker')
        require(row['undeletedConsultations'] <= row['consultations'],
                'Inconsistent association count')
        stats[row['profile']] = row
    require(set(stats) == set(by_profile), 'Historical candidate metadata changed')
    peer_ids, identities = set(), {}
    for peer in peers:
        require(isinstance(peer.get('profile'), str) and peer['profile'] and peer['profile'] not in peer_ids,
                'Invalid related profile projection')
        peer_ids.add(peer['profile'])
        require(all(key in peer for key in ('first', 'last', 'email')), 'Incomplete related identity projection')
        lifecycle = name_review_lifecycle(peer)
        identity = name_review_identity(peer, 'first', 'last', 'email')
        if identity and lifecycle not in ('deleted', 'merged'):
            identities.setdefault(identity, []).append((peer['profile'], lifecycle))
    labels = list(by_profile)
    secrets.SystemRandom().shuffle(labels)
    details = []
    lifecycles = {key: 0 for key in ('active', 'inactive', 'unknown', 'deleted', 'merged')}
    for index, profile in enumerate(labels, 1):
        related, meta = by_profile[profile], stats[profile]
        lifecycle = name_review_lifecycle(meta)
        lifecycles[lifecycle] += 1
        categories = {key: 0 for key in NAME_DIFFERENCE_CATEGORIES}
        match_counts = {key: 0 for key in ('incompleteSubmittedIdentity', 'noStructuredIndependentProfileMatch',
                         'currentProfileOnly', 'oneOtherProfileOnly', 'multipleIndependentProfiles')}
        unique_identities, matched_profiles = set(), {}
        distinct_match_counts = {key: 0 for key in match_counts if key != 'incompleteSubmittedIdentity'}
        for row in related:
            if row['baselineMismatch']:
                categories[classify_name_difference(row)] += 1
            identity = name_review_identity(row, 'submittedFirst', 'submittedLast', 'submittedEmail')
            if identity is None:
                match_counts['incompleteSubmittedIdentity'] += 1
                continue
            matches = identities.get(identity, [])
            if not matches:
                category = 'noStructuredIndependentProfileMatch'
            elif len(matches) > 1:
                category = 'multipleIndependentProfiles'
            else:
                category = 'currentProfileOnly' if matches[0][0] == profile else 'oneOtherProfileOnly'
            match_counts[category] += 1
            if identity not in unique_identities:
                distinct_match_counts[category] += 1
                unique_identities.add(identity)
            matched_profiles.update(matches)
        review = 'manual-record-review'
        if lifecycle == 'merged' or meta['mergedFromProfiles']:
            review = 'historical-merge-context-review'
        elif lifecycle == 'deleted':
            review = 'historical-deleted-profile-review'
        elif match_counts['multipleIndependentProfiles'] or len(unique_identities) > 1:
            review = 'ambiguous-identity-review'
        elif match_counts['oneOtherProfileOnly']:
            review = 'unique-other-profile-match-review'
        elif sum(categories.values()) == categories['caseOrWhitespaceOnly'] + categories['displayOrderCompatible']:
            review = 'formatting-compatible-no-identity-change-established'
        details.append({'label': 'profile' + str(index), 'lifecycle': lifecycle,
                        'deleted': bool(meta['deleted']), 'merged': bool(meta['merged']),
                        'currentDisplayStructure': name_review_display_structure(related[0]),
                        'mergedFromProfiles': meta['mergedFromProfiles'], 'mergeTargetExists': bool(meta['mergeTargetExists']),
                        'relatedPublicSnapshots': len(related), 'mismatchedSnapshots': sum(categories.values()),
                        'snapshotCategories': categories,
                        'associationCounts': {key: meta[key] for key in count_fields if key not in ('mergedFromProfiles', 'mergeTargetExists')},
                        'identityMatchSnapshotCounts': match_counts, 'distinctCompleteSubmittedIdentities': len(unique_identities),
                        'distinctIdentityMatchCounts': distinct_match_counts,
                        'distinctIndependentProfilesMatched': len(matched_profiles),
                        'matchedProfileStates': {key: sum(value == key for value in matched_profiles.values())
                                                 for key in ('active', 'inactive', 'unknown')},
                        'assessment': review, 'identityReassignmentProven': False})
        if meta['merged']:
            details[-1]['mergeResidualCheck'] = summarize_merge_residual(related, meta, identities)
    report['recordContext'] = {
        'available': True, 'candidateLifecycleCounts': lifecycles, 'profiles': details,
        'relatedEmailProfilesExamined': len(peers), 'automaticRepairEligibleProfiles': 0,
        'labelScope': 'Randomly assigned per run; labels cannot be used as stable identifiers.',
        'identityMatchScope': 'Exact normalized first name, last name and primary email; independent means not deleted or merged. Inactive and unknown states remain separately counted. Legacy display-only identities and secondary emails are not inferred.',
        'associationScope': 'Counts only, including deleted consultations and file tombstones. Direct and consultation-linked file counts can overlap; embedded clinical payloads and record ownership are not inspected.',
        'repairBoundary': 'Current names and emails do not prove historical identity ownership. Even a unique other-profile match requires record review; no rename, merge, split or clinical reassignment is authorized by this report.'}
    return report


def name_review_email_pool_key(expression):
    # A whitespace-removing SQL superset avoids missing peers with padded email
    # addresses. Exact trim/lower equality is checked in Python; collation folding
    # and removal of internal whitespace cannot establish an identity match.
    whitespace = '\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680' + ''.join(chr(n) for n in range(0x2000, 0x200b)) + '\u2028\u2029\u202f\u205f\u3000'
    result = 'COALESCE(' + expression + ",'')"
    for character in whitespace:
        result = 'REPLACE(' + result + ',CONVERT(0x' + character.encode().hex() + " USING utf8mb4),'')"
    return 'LOWER(' + result + ')'


def name_review_failure_category(error):
    # Never return exception text, even if a future dependency puts identity data
    # in it. Only exact, locally defined validation messages map to fixed codes.
    if not isinstance(error, Guard):
        return 'projection-command-or-parse-failure'
    return {
        'Historical name review response exceeded bound': 'response-byte-bound',
        'Historical name review exceeded snapshot bound': 'snapshot-count-bound',
        'Historical name review exceeded profile bound': 'candidate-profile-bound',
        'Historical review exceeded related profile bound': 'related-profile-count-bound',
        'Historical candidate set changed during read-only inspection': 'candidate-baseline-changed',
        'Invalid name review row': 'snapshot-row-shape',
        'Invalid mismatch marker': 'snapshot-mismatch-marker-shape',
        'Invalid lifecycle marker': 'lifecycle-marker-shape',
        'Invalid active marker': 'active-state-marker-shape',
        'Invalid merge target marker': 'merge-target-marker-shape',
        'Invalid historical review projection': 'projection-kind-shape',
        'Incomplete snapshot projection': 'snapshot-projection-incomplete',
        'Candidate lacks a baseline mismatch': 'candidate-without-baseline-mismatch',
        'Invalid candidate metadata': 'candidate-metadata-shape',
        'Invalid association count': 'association-count-shape',
        'Inconsistent association count': 'association-count-inconsistent',
        'Historical candidate metadata changed': 'candidate-metadata-scope-changed',
        'Invalid related profile projection': 'related-profile-identity-shape',
        'Incomplete related identity projection': 'related-profile-projection-incomplete',
        'Invalid merge residual projection': 'merge-residual-projection-shape',
    }.get(str(error), 'unclassified-validation-failure')


def patient_name_detail(state, expected_profiles, expected_mismatches):
    if expected_profiles > MAX_NAME_REVIEW_PROFILES:
        return {'available': False, 'reason': 'candidate-profile-bound-exceeded', 'readOnly': True, 'databaseWrites': 0}
    if not expected_profiles:
        return summarize_name_review([], 0, expected_mismatches)
    source = "(SELECT patient_id,CASE WHEN JSON_VALID(payload) THEN payload ELSE '{}' END AS j FROM tcm_appointment)"
    public = lambda alias: "LOWER(JSON_UNQUOTE(JSON_EXTRACT(" + alias + ".j,'$.bookingSource')))='public'"
    display = lambda alias: "LOWER(TRIM(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(" + alias + ".j,'$.patientName')),'')))"
    mismatch = lambda alias, patient: display(alias) + "<>'' AND " + display(alias) + "<>LOWER(TRIM(COALESCE(" + patient + ".name,'')))"
    candidates = "SELECT DISTINCT candidate.patient_id FROM " + source + " candidate JOIN tcm_patient cp ON cp.id=candidate.patient_id WHERE " + public('candidate') + ' AND ' + mismatch('candidate', 'cp')
    def text_field(key):
        field = "JSON_EXTRACT(snapshots.j,'$." + key + "')"
        return "CASE WHEN JSON_TYPE(" + field + ")='STRING' THEN JSON_UNQUOTE(" + field + ") ELSE NULL END"
    fields = ["'rowType','snapshot'", "'profile',p.id", "'currentName',p.name", "'currentFirst',p.first_name", "'currentLast',p.last_name"]
    for output, key in [('submittedName', 'patientName'), ('submittedFirst', 'firstName'), ('submittedLast', 'lastName'), ('submittedEmail', 'email')]:
        fields.append("'" + output + "'," + text_field(key))
    fields.append("'baselineMismatch',(" + mismatch('snapshots', 'p') + ')')
    # Recheck the candidate count inside the same read view before projecting
    # identities. If it changed, return no identities instead of widening scope.
    same_scope = '(SELECT COUNT(*) FROM (' + candidates + ') candidate_count)=' + str(expected_profiles)
    sql = "SELECT JSON_OBJECT(" + ','.join(fields) + ') FROM ' + source + ' snapshots JOIN tcm_patient p ON p.id=snapshots.patient_id JOIN (' + candidates + ') candidates ON candidates.patient_id=p.id WHERE ' + public('snapshots') + ' AND ' + same_scope + ' LIMIT ' + str(MAX_NAME_REVIEW_SNAPSHOTS + 1)
    lifecycle = lambda alias: ["'deleted',(" + alias + ".deleted_at IS NOT NULL)",
                               "'merged',(TRIM(COALESCE(" + alias + ".merged_into,''))<>'')",
                               "'activeState',CAST(" + alias + '.is_active AS SIGNED)']
    metadata = ["'rowType','profile'", "'profile',p.id"] + lifecycle('p') + [
        "'mergedFromProfiles',(SELECT COUNT(*) FROM tcm_patient m WHERE m.merged_into=p.id)",
        "'mergeTargetExists',CAST(EXISTS(SELECT 1 FROM tcm_patient target WHERE target.id=p.merged_into) AS UNSIGNED)",
        "'appointments',(SELECT COUNT(*) FROM tcm_appointment a WHERE a.patient_id=p.id)",
        "'consultations',(SELECT COUNT(*) FROM tcm_consultation c WHERE c.patient_id=p.id)",
        "'undeletedConsultations',(SELECT COUNT(*) FROM tcm_consultation c WHERE c.patient_id=p.id AND c.deleted_at IS NULL)",
        "'directFiles',(SELECT COUNT(*) FROM tcm_patient_file f WHERE f.patient_id=p.id)",
        "'consultationLinkedFiles',(SELECT COUNT(*) FROM tcm_patient_file f JOIN tcm_consultation c ON c.id=f.consultation_id WHERE c.patient_id=p.id)"]
    file_count = lambda condition: '(SELECT COUNT(*) FROM tcm_patient_file f WHERE f.patient_id=p.id AND ' + condition + ')'
    clinic_now = "CONVERT_TZ(UTC_TIMESTAMP(),'+00:00','America/Toronto')"
    active = "a.status IN ('booked','confirmed')"
    appointment_count = lambda condition: '(SELECT COUNT(*) FROM tcm_appointment a WHERE a.patient_id=p.id AND ' + condition + ')'
    pending_paths = ["'$." + key + suffix + "'" for key in ('confirmationEmailSentAt', 'reminderEmailSentAt',
                     'aftercareEmailSentAt', 'followUpEmailSentAt', 'changeEmailSentAt', 'cancelEmailSentAt', 'internalBookingEmailSentAt')
                     for suffix in ('PendingToken', 'PendingAt')]
    pending = 'JSON_CONTAINS_PATH(related.j,\'one\',' + ','.join(pending_paths) + ')'
    outbox = "JSON_EXTRACT(related.j,'$.notificationOutbox')"
    outbox_pending = "JSON_CONTAINS_PATH(related.j,'one','$.notificationOutbox') AND (JSON_TYPE(" + outbox + ")<>'OBJECT' OR JSON_LENGTH(" + outbox + ')>0)'
    related_count = lambda condition: '(SELECT COUNT(*) FROM ' + source + ' related WHERE related.patient_id=p.id AND (' + condition + '))'
    residual_fields = ["'targetProfile',mt.id", "'targetFirst',mt.first_name", "'targetLast',mt.last_name", "'targetEmail',mt.email",
        "'targetDeleted',(mt.deleted_at IS NOT NULL)", "'targetMerged',(TRIM(COALESCE(mt.merged_into,''))<>'')",
        "'targetActiveState',CAST(mt.is_active AS SIGNED)", "'clinicClockAvailable',(" + clinic_now + ' IS NOT NULL)',
        "'fileDistinctIds',(SELECT COUNT(DISTINCT f.id) FROM tcm_patient_file f WHERE f.patient_id=p.id)",
        "'fileNonemptyPaths'," + file_count(name_review_email_pool_key('f.file_path') + "<>''"),
        "'fileBlankConsultations'," + file_count("TRIM(COALESCE(f.consultation_id,''))=''"),
        "'fileSourceConsultations'," + file_count('EXISTS(SELECT 1 FROM tcm_consultation c WHERE c.id=f.consultation_id AND c.patient_id=p.id)'),
        "'fileTargetConsultations'," + file_count('EXISTS(SELECT 1 FROM tcm_consultation c WHERE c.id=f.consultation_id AND c.patient_id=p.merged_into AND c.patient_id<>p.id)'),
        "'fileOtherConsultations'," + file_count("EXISTS(SELECT 1 FROM tcm_consultation c WHERE c.id=f.consultation_id AND COALESCE(c.patient_id,'')<>p.id AND COALESCE(c.patient_id,'')<>p.merged_into)"),
        "'fileOrphanConsultations'," + file_count("TRIM(COALESCE(f.consultation_id,''))<>'' AND NOT EXISTS(SELECT 1 FROM tcm_consultation c WHERE c.id=f.consultation_id)"),
        "'fileTombstones'," + file_count("f.file_type='__deleted__'"),
        "'futureOrOngoingActiveAppointments'," + appointment_count(active + ' AND (a.start_time>=' + clinic_now + ' OR a.end_time>=' + clinic_now + ')'),
        "'activeAppointmentsMissingSchedule'," + appointment_count(active + " AND (a.start_time IS NULL OR a.end_time IS NULL OR YEAR(a.start_time)=0 OR YEAR(a.end_time)=0)"),
        "'pendingNotificationClaims'," + related_count(pending),
        "'nonemptyOrInvalidNotificationOutboxes'," + related_count(outbox_pending)]
    metadata.append("'mergeResidual',CASE WHEN TRIM(COALESCE(p.merged_into,''))<>'' THEN JSON_OBJECT(" + ','.join(residual_fields) + ') ELSE NULL END')
    meta_sql = 'SELECT JSON_OBJECT(' + ','.join(metadata) + ') FROM tcm_patient p LEFT JOIN tcm_patient mt ON mt.id=p.merged_into JOIN (' + candidates + ') candidates ON candidates.patient_id=p.id WHERE ' + same_scope + ' LIMIT ' + str(MAX_NAME_REVIEW_PROFILES + 1)
    email_key = name_review_email_pool_key(text_field('email'))
    email_pool = 'SELECT DISTINCT ' + email_key + ' AS email_key FROM ' + source + ' snapshots JOIN (' + candidates + ') candidates ON candidates.patient_id=snapshots.patient_id WHERE ' + public('snapshots') + ' AND ' + same_scope
    peer_fields = ["'rowType','peer'", "'profile',peer.id", "'first',peer.first_name", "'last',peer.last_name", "'email',peer.email"] + lifecycle('peer')
    peer_sql = 'SELECT JSON_OBJECT(' + ','.join(peer_fields) + ') FROM tcm_patient peer WHERE EXISTS(SELECT 1 FROM (' + email_pool + ') emails WHERE emails.email_key<>' + "'' AND emails.email_key=" + name_review_email_pool_key('peer.email') + ') LIMIT ' + str(MAX_NAME_REVIEW_PEERS + 1)
    try:
        database, env, options = promotion.mysql(state)
        # --raw preserves JSON escaping rather than applying mysql's second
        # layer of backslash escaping. Raw identity data is never printed/saved.
        output = promotion.run(['mysql'] + options + ['--batch', '--raw', '--skip-column-names', '--default-character-set=utf8mb4', database],
                               input=('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ; START TRANSACTION READ ONLY; '
                                      + sql + '; ' + meta_sql + '; ' + peer_sql + '; ROLLBACK;').encode(), env=env)
        require(len(output.encode()) <= 8 * 1024 * 1024, 'Historical name review response exceeded bound')
        rows = [json.loads(line) for line in output.splitlines()]
        return summarize_name_review(rows, expected_profiles, expected_mismatches)
    except Exception as error:
        # No exception message or raw row can leave this process, including JSON errors.
        return {'available': False, 'reason': 'bounded-name-review-unavailable', 'errorType': type(error).__name__,
                'failureCategory': name_review_failure_category(error), 'readOnly': True, 'databaseWrites': 0}


def upload_log_summary(text):
    counts = {}
    for match in re.finditer(r'"(?:POST|PUT) /api/files/upload(?:\?[^\s"]*)? HTTP/[^\s"]+"\s+(\d{3})\b', text):
        code = match[1]
        counts[code] = counts.get(code, 0) + 1
    errors = {name: sum('/api/files/upload' in line and phrase in line.lower() for line in text.splitlines())
              for name, phrase in [('bodyTooLarge', 'too large body'), ('permissionDenied', 'permission denied'),
                                   ('upstreamTimeout', 'upstream timed out'), ('connectionRefused', 'connection refused')]}
    return {'httpStatusCounts': counts, 'errorCounts': errors}


def r2_configuration(properties):
    configured = all(str(properties.get('tcm.r2.' + key) or '').strip()
                     for key in ('endpoint', 'bucket', 'access-key-id', 'secret-access-key'))
    enabled = str(properties.get('tcm.r2.enabled', 'false')).lower() == 'true'
    on_write = str(properties.get('tcm.r2.backup-on-write', 'true')).lower() == 'true'
    return {'enabled': enabled, 'configured': bool(configured), 'backupOnWrite': on_write,
            'backupEffective': enabled and bool(configured) and on_write}


EMAIL_FAILURE_MARKER = '\u90ae\u4ef6\u53d1\u9001\u5931\u8d25:'
UPLOAD_JOURNAL_PATTERN = (r'Cloudflare R2 (?:backup|restore) failed|file upload failed|TcmFileController|'
                          r'TcmFileAccessController|/api/files/upload|/api/public/files|'
                          r'HospitalFileStorage|CloudflareR2StorageService')
FILTERED_JOURNAL_QUERIES = {
    'email': ('24 hours ago', EMAIL_FAILURE_MARKER),
    'uploads': ('48 hours ago', UPLOAD_JOURNAL_PATTERN + r'|\bERROR\b'),
}
FILTERED_JOURNAL_LIMIT = 20000
FILE_EXCEPTION_CLASSES = promotion.SAFE_EXCEPTION_CLASSES | {
    'IOException', 'MultipartException', 'MaxUploadSizeExceededException', 'ClientAbortException',
    'EOFException', 'SocketException', 'FileSystemException', 'ResponseStatusException',
    'MissingServletRequestParameterException', 'MethodArgumentTypeMismatchException',
}


def journal_timestamp(item):
    raw_time = str(item.get('__REALTIME_TIMESTAMP', ''))
    if re.fullmatch(r'[0-9]{1,18}', raw_time):
        try:
            return datetime.datetime.fromtimestamp(int(raw_time) / 1000000, datetime.timezone.utc)
        except (ValueError, OverflowError, OSError):
            pass
    return None


def timestamp_ranges(times):
    return {key: {'first': min(value).isoformat(), 'last': max(value).isoformat()} if value else None
            for key, value in times.items()}


def filtered_journal_entries(invocation, query):
    """Filter inside journalctl before its output bound; raw entries stay server-local."""
    require(re.fullmatch(r'[0-9a-f]{32}', invocation) and query in FILTERED_JOURNAL_QUERIES,
            'Invalid filtered journal query')
    since, pattern = FILTERED_JOURNAL_QUERIES[query]
    result = subprocess.run(['journalctl', '--unit=' + promotion.SERVICE, '--boot', '--since=' + since,
        '--output=json', '--output-fields=MESSAGE,PRIORITY,__REALTIME_TIMESTAMP', '--no-pager',
        '--grep=' + pattern, '--case-sensitive=yes', '--reverse', '--lines=' + str(FILTERED_JOURNAL_LIMIT + 1),
        '_SYSTEMD_INVOCATION_ID=' + invocation], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    # journalctl --grep uses exit 1 for no matches. Never suppress real failures
    # such as unsupported flags, inaccessible journals or truncated command errors.
    empty = result.stdout.strip() in (b'', b'-- No entries --')
    require(result.returncode == 0 or (result.returncode == 1 and empty and not result.stderr.strip()),
            'Filtered journal query failed')
    require(len(result.stdout) <= 16 * 1024 * 1024, 'Filtered journal response bound exceeded')
    entries = [] if empty else result.stdout.decode('utf-8').splitlines()
    # --reverse ensures the extra sentinel is the oldest match, not the newest.
    return entries[:FILTERED_JOURNAL_LIMIT], len(entries) > FILTERED_JOURNAL_LIMIT


def upload_journal_summary(entries):
    counts = {'r2BackupFailure': 0, 'r2RestoreFailure': 0, 'uploadFailure': 0, 'timeout': 0, 'permissionDenied': 0}
    times = {key: [] for key in counts}
    r2_errors = {'localFileMissing': 0, 'httpFailure': 0, 'unknown': 0}
    r2_times = {key: [] for key in r2_errors}
    r2_statuses = {}
    exceptions = {}
    related = malformed = 0
    for line in entries:
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            malformed += 1
            continue
        message = item.get('MESSAGE') if isinstance(item, dict) else None
        if not isinstance(message, str) or not re.search(UPLOAD_JOURNAL_PATTERN, message):
            continue
        related += 1
        lower = message.lower()
        matched = []
        for key, phrase in [('r2BackupFailure', 'cloudflare r2 backup failed'), ('r2RestoreFailure', 'cloudflare r2 restore failed'),
                            ('uploadFailure', 'file upload failed'), ('permissionDenied', 'permission denied')]:
            if phrase in lower:
                matched.append(key)
        if any(value in lower for value in ('timed out', 'timeoutexception', 'timeout')):
            matched.append('timeout')
        timestamp = journal_timestamp(item)
        for key in matched:
            counts[key] += 1
            if timestamp is not None:
                times[key].append(timestamp)
        if 'r2BackupFailure' in matched or 'r2RestoreFailure' in matched:
            # Only fixed exception text constructed by CloudflareR2StorageService.
            # Provider response bodies, object keys and resource paths are never returned.
            status = re.search(r': (?:upload|download) HTTP ([45][0-9]{2}):', message)
            category = 'localFileMissing' if message.endswith(': local file not found') else 'httpFailure' if status else 'unknown'
            r2_errors[category] += 1
            if timestamp is not None:
                r2_times[category].append(timestamp)
            if status:
                r2_statuses[status[1]] = r2_statuses.get(status[1], 0) + 1
        for name in set(re.findall(r'\b[A-Za-z][A-Za-z0-9]*(?:Exception|Error)\b', message)) & FILE_EXCEPTION_CLASSES:
            exceptions[name] = exceptions.get(name, 0) + 1
    return {'matchingEntries': related, 'categories': counts, 'timestampRangesUtc': timestamp_ranges(times),
            'r2FailureDetails': {'categories': r2_errors, 'timestampRangesUtc': timestamp_ranges(r2_times),
                                'httpStatusCounts': r2_statuses,
                                'scope': 'Fixed application-created failure text only; provider bodies and resource strings are not returned.'},
            'exceptionClasses': exceptions, 'unparsedEntries': malformed}


def public_file_incident_summary(entries, start, end):
    """Classify every line in one tiny incident window, including separated causes."""
    patterns = {
        'clientDisconnected': r'ClientAbortException|Broken pipe|Connection reset by peer',
        'fileMissing': r'FileNotFoundException|NoSuchFileException|local file not found',
        'permissionDenied': r'AccessDeniedException|[Pp]ermission denied',
        'timeout': r'SocketTimeoutException|[Rr]ead timed out|[Cc]onnection timed out',
        'r2Failure': r'Cloudflare R2 (?:backup|restore) failed',
        'publicFileError': r'ERROR.*(?:/api/public/files|TcmFileAccessController)',
        'businessError': r'TCM\u4e1a\u52a1\u5f02\u5e38:',
        'invalidRequestParameter': r'MissingServletRequestParameterException|MethodArgumentTypeMismatchException',
    }
    counts, times, exceptions = {key: 0 for key in patterns}, {key: [] for key in patterns}, {}
    examined = malformed = outside = 0
    for line in entries:
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            malformed += 1
            continue
        message = item.get('MESSAGE') if isinstance(item, dict) else None
        stamp = journal_timestamp(item) if isinstance(item, dict) else None
        if not isinstance(message, str) or stamp is None:
            malformed += 1
            continue
        if not start <= stamp <= end:
            outside += 1
            continue
        examined += 1
        for key, pattern in patterns.items():
            if re.search(pattern, message):
                counts[key] += 1
                times[key].append(stamp)
        for name in set(re.findall(r'\b[A-Za-z][A-Za-z0-9]*(?:Exception|Error)\b', message)) & FILE_EXCEPTION_CLASSES:
            exceptions[name] = exceptions.get(name, 0) + 1
    return {'entriesExamined': examined, 'categories': counts, 'timestampRangesUtc': timestamp_ranges(times),
            'exceptionClasses': exceptions, 'unparsedEntries': malformed, 'outsideWindowEntries': outside}


def public_file_incident_journal(http_summary, now=None):
    """Only a 20-second window derived from sanitized public-file 500 timestamps."""
    try:
        group = http_summary.get('serverErrorTimestampsByRouteGroup', {}).get('publicFiles', {}).get('500')
        if not group:
            return {'available': False, 'reason': 'no-public-file-500-window'}
        now = now or datetime.datetime.now(datetime.timezone.utc)
        first = datetime.datetime.fromisoformat(group['firstUtc'])
        last = datetime.datetime.fromisoformat(group['lastUtc'])
        require(first.utcoffset() == last.utcoffset() == datetime.timedelta(0) and first <= last,
                'Invalid public-file incident timestamps')
        require(datetime.timedelta(0) <= now - last <= datetime.timedelta(hours=48), 'Public-file incident outside current diagnostic horizon')
        # Include a compact group; if the tail spans unrelated events use only the latest.
        anchor = first if last - first <= datetime.timedelta(seconds=6) else last
        start = max(anchor - datetime.timedelta(seconds=7), now - datetime.timedelta(hours=48))
        end = min(start + datetime.timedelta(seconds=20), now)
        invocation = promotion.run(['systemctl', 'show', promotion.SERVICE, '--property=InvocationID', '--value'])
        require(re.fullmatch(r'[0-9a-f]{32}', invocation), 'Service invocation unavailable')
        limit = 2000
        result = subprocess.run(['journalctl', '--unit=' + promotion.SERVICE, '--boot',
            '--since=' + start.strftime('%Y-%m-%d %H:%M:%S UTC'), '--until=' + end.strftime('%Y-%m-%d %H:%M:%S UTC'),
            '--output=json', '--output-fields=MESSAGE,PRIORITY,__REALTIME_TIMESTAMP', '--no-pager', '--reverse',
            '--lines=' + str(limit + 1), '_SYSTEMD_INVOCATION_ID=' + invocation],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        require(result.returncode == 0, 'Public-file incident journal query failed')
        require(len(result.stdout) <= 4 * 1024 * 1024, 'Public-file incident response bound exceeded')
        empty = result.stdout.strip() in (b'', b'-- No entries --')
        entries = [] if empty else result.stdout.decode('utf-8').splitlines()
        require(promotion.run(['systemctl', 'show', promotion.SERVICE, '--property=InvocationID', '--value']) == invocation,
                'Service changed during public-file incident query')
        return {'available': True, 'readOnly': True, 'databaseWrites': 0, 'startUtc': start.isoformat(), 'endUtc': end.isoformat(),
                **public_file_incident_summary(entries[:limit], start, end), 'truncated': len(entries) > limit,
                'scope': 'At most 20 seconds and 2000 full journal lines around recent public-file 500 timestamps, current invocation only. '
                         'Counts are matching lines, not distinct failures; temporal proximity alone does not prove request association. No raw journal text returned.'}
    except Exception as error:
        return {'available': False, 'errorType': type(error).__name__, 'reason': 'bounded-public-file-incident-unavailable'}


def business_error_summary(entries):
    counts = {'invalidEmailValidation': 0, 'unclassified': 0}
    times = {key: [] for key in counts}
    malformed = 0
    for line in entries:
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            malformed += 1
            continue
        message = item.get('MESSAGE') if isinstance(item, dict) else None
        if not isinstance(message, str) or not (str(item.get('PRIORITY', '')) in ('0', '1', '2', '3')
                or re.search(r'\bERROR\b', message)):
            continue
        category = 'invalidEmailValidation' if 'TCM\u4e1a\u52a1\u5f02\u5e38: Enter a valid email address.' in message else 'unclassified'
        counts[category] += 1
        raw_time = str(item.get('__REALTIME_TIMESTAMP', ''))
        if re.fullmatch(r'[0-9]{1,18}', raw_time):
            try:
                times[category].append(datetime.datetime.fromtimestamp(int(raw_time) / 1000000, datetime.timezone.utc).isoformat())
            except (ValueError, OverflowError, OSError):
                pass
    return {'errorEntries': sum(counts.values()), 'categories': counts,
            'timestampRangesUtc': {key: {'first': min(value), 'last': max(value)} if value else None for key, value in times.items()},
            'unparsedEntries': malformed, 'scope': 'Only the fixed invalid-email business-validation marker is classified. Other errors remain unclassified; no raw messages returned.'}


def recent_upload_journal():
    try:
        invocation = promotion.run(['systemctl', 'show', promotion.SERVICE, '--property=InvocationID', '--value'])
        require(re.fullmatch(r'[0-9a-f]{32}', invocation), 'Service invocation unavailable')
        entries, truncated = filtered_journal_entries(invocation, 'uploads')
        return {'available': True, **upload_journal_summary(entries), 'truncated': truncated,
                'businessErrors': business_error_summary(entries), 'filteredBeforeLimit': True,
                'scope': 'Current invocation, last 48 hours. Fixed upload/public-file markers or ERROR text filtered before the entry bound; '
                         'only matching lines are classified, so separate stack-trace causes may be absent. No journal text returned.'}
    except Exception as error:
        return {'available': False, 'errorType': type(error).__name__}


def request_timing_summary(text, log_format):
    """Extract durations using the actual declared nginx format, never guessed columns."""
    tokens = re.split(r'(\$[a-zA-Z_][a-zA-Z0-9_]*)', log_format)
    pattern, fields = '', set()
    for token in tokens:
        if token.startswith('$'):
            name = token[1:]
            if name in ('request', 'request_time', 'upstream_response_time') and name not in fields:
                pattern += '(?P<' + name + '>.*?)'
                fields.add(name)
            else:
                pattern += '.*?'
        else:
            pattern += re.escape(token)
    if 'request' not in fields or not fields.intersection({'request_time', 'upstream_response_time'}):
        return {'available': False}
    values = {'request_time': [], 'upstream_response_time': []}
    for line in text.splitlines():
        match = re.fullmatch(pattern, line)
        if not match or not re.match(r'(?:POST|PUT) /api/files/upload(?:[?\s])', match.group('request')):
            continue
        for name in values:
            value = match.groupdict().get(name, '')
            # Multiple upstream attempts are aggregated as their total duration.
            if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?(?:\s*[, :]\s*[0-9]+(?:\.[0-9]+)?)*', value):
                values[name].append(sum(float(number) for number in re.findall(r'[0-9]+(?:\.[0-9]+)?', value)))
    result = {'available': True}
    for name, samples in values.items():
        result[name] = {'samples': len(samples), 'minSeconds': round(min(samples), 3) if samples else None,
                        'maxSeconds': round(max(samples), 3) if samples else None,
                        'meanSeconds': round(sum(samples) / len(samples), 3) if samples else None}
    return result


def http_status_summary(text):
    """Common nginx request/status pairs; output route groups, never raw paths."""
    counts, errors, server_times = {}, {}, {}
    parsed = unparsed = 0
    for line in text.splitlines():
        match = re.search(r'"(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS) (/[^\s"]*) HTTP/[^\s"]+"\s+([1-5][0-9]{2})\b', line)
        if not match:
            unparsed += 1
            continue
        parsed += 1
        status = match[2]
        counts[status] = counts.get(status, 0) + 1
        if status not in ('401', '403') and not status.startswith('5'):
            continue
        path = match[1].split('?', 1)[0]
        group = 'otherPage'
        for prefix, name in [('/api/public-booking', 'publicBooking'), ('/api/public/files', 'publicFiles'),
                ('/api/files', 'files'), ('/api/patients', 'patients'), ('/api/appointments', 'appointments'),
                ('/api/consultations', 'consultations'), ('/api/auth', 'authentication'),
                ('/api/inventory', 'inventory'), ('/api/settings', 'settings'), ('/api/email-logs', 'emailLogs'),
                ('/api/bootstrap', 'bootstrap'), ('/api/users', 'users'), ('/api/consent', 'consent'),
                ('/api/intake', 'intake'), ('/api/statistics', 'statistics'), ('/api/stripe', 'payments'),
                ('/api/suppliers', 'suppliers'), ('/api/formulas', 'formulas'), ('/api/herb-dict', 'herbDictionary'),
                ('/api/templates', 'templates'), ('/api/branches', 'branches'), ('/api/audit-logs', 'auditLogs'),
                ('/api/acupoints', 'acupoints'), ('/api/meridians', 'meridians'),
                ('/api/unit-conversions', 'unitConversions'), ('/api/ai', 'ai'), ('/api', 'otherApi')]:
            if path == prefix or path.startswith(prefix + '/'):
                group = name
                break
        if path in ('/login', '/logout', '/getInfo', '/captchaImage',
                    '/api/login', '/api/logout', '/api/getInfo', '/api/captchaImage'):
            group = 'authentication'
        entry = errors.setdefault(group, {})
        entry[status] = entry.get(status, 0) + 1
        if status.startswith('5'):
            timing = server_times.setdefault(group, {}).setdefault(status,
                    {'timestampSamples': 0, 'missingOrInvalidTimestamp': 0, 'firstUtc': None, 'lastUtc': None})
            # Only parse nginx's fixed time_local syntax before the request. Never
            # echo a date-looking value from a URL, query, referer or user agent.
            stamp = re.search(r'\[([0-9]{2}/[A-Za-z]{3}/[0-9]{4}:[0-9]{2}:[0-9]{2}:[0-9]{2} [+-][0-9]{4})\]', line[:match.start()])
            try:
                value = datetime.datetime.strptime(stamp[1], '%d/%b/%Y:%H:%M:%S %z').astimezone(datetime.timezone.utc).isoformat() if stamp else None
            except ValueError:
                value = None
            if value is None:
                timing['missingOrInvalidTimestamp'] += 1
            else:
                timing['timestampSamples'] += 1
                timing['firstUtc'] = min(timing['firstUtc'], value) if timing['firstUtc'] else value
                timing['lastUtc'] = max(timing['lastUtc'], value) if timing['lastUtc'] else value
    return {'parsedRequests': parsed, 'unparsedLines': unparsed, 'httpStatusCounts': counts,
            'authenticationAndServerErrorsByRouteGroup': errors,
            'serverErrorTimestampsByRouteGroup': server_times,
            'scope': 'Bounded configured OTCM access-log tails, not a complete time window. Only standard quoted request/status pairs parsed; no IPs, paths, query strings or user agents returned.'}


def upload_diagnostics(state):
    configs = [pathlib.Path('/www/server/nginx/conf/nginx.conf')]
    vhosts = pathlib.Path('/www/server/panel/vhost/nginx')
    if vhosts.is_dir():
        configs.extend(path for path in vhosts.glob('*.conf') if 'otcm.app' in path.name)
    limits, logs, formats = [], {}, {}
    for path in configs:
        if not path.is_file():
            continue
        content = path.read_text(errors='replace')
        for match in re.finditer(r'(?ms)^\s*log_format\s+(\w+)\s+((?:[^;\'\"]|\'[^\']*\'|\"[^\"]*\")*);', content):
            quoted = re.findall(r"'([^']*)'|\"([^\"]*)\"", match[2])
            if quoted:
                formats[match[1]] = ''.join(left or right for left, right in quoted)
        values = re.findall(r'(?m)^\s*client_max_body_size\s+([0-9]+[kKmMgG]?)\s*;', content)
        limits.append({'scope': 'global' if path.name == 'nginx.conf' else 'OTCM vhost', 'declaredBodyLimits': values})
        if path.name != 'nginx.conf':
            for match in re.finditer(r'(?m)^\s*(access_log|error_log)\s+([^;\s]+)(?:\s+([\w]+))?', content):
                if match[2].startswith('/www/wwwlogs/') and 'otcm.app' in match[2]:
                    logs[pathlib.Path(match[2])] = (match[3] or 'combined') if match[1] == 'access_log' else None
    text = ''
    access_text = ''
    timings = []
    for path, format_name in sorted(logs.items()):
        if path.is_file():
            with path.open('rb') as source:
                source.seek(max(0, path.stat().st_size - 2 * 1024 * 1024))
                log_text = source.read().decode('utf-8', errors='replace')
                text += log_text + '\n'
                if format_name:
                    access_text += log_text + '\n'
                    timings.append(request_timing_summary(log_text, formats.get(format_name, '')))
    storage = []
    for key in ('ruoyi.profile', 'tcm.file.storage-root'):
        value = state['properties'].get(key)
        if not value or not pathlib.Path(value).is_absolute():
            continue
        path = pathlib.Path(value)
        storage.append({'setting': key, 'exists': path.exists(), 'isDirectory': path.is_dir(),
                        'mode': oct(stat.S_IMODE(path.stat().st_mode)) if path.exists() else None})
    http_summary = http_status_summary(access_text)
    return {'nginx': limits, 'logsExamined': len(logs), 'recentLogTail': upload_log_summary(text),
            'storage': storage, 'r2': r2_configuration(state['properties']), 'recentBackend': recent_upload_journal(),
            'requestTimings': timings, 'httpStatusTail': http_summary, 'publicFileIncident': public_file_incident_journal(http_summary),
            'scope': 'Declared limits only; includes may override. Bounded log tails, no log text returned.'}


EMAIL_TYPES = frozenset({'appointment_confirmation', 'appointment_change', 'appointment_change_internal',
    'appointment_internal_new', 'appointment_cancel', 'appointment_cancel_internal', 'appointment_aftercare',
    'appointment_reminder', 'appointment_follow_up', 'consent', 'intake', 'invoice', 'consultation',
    'consultation_record', 'manual', 'general'})
EMAIL_TEMPLATES = frozenset({'appointmentConfirmation', 'appointmentCancellation', 'reminder', 'consent', 'intake',
    'consultationRecord', 'invoice', 'appointmentChange', 'aftercare', 'followUp', 'internalBooking',
    'internalAppointmentChange', 'internalAppointmentCancellation'})
EMAIL_ERROR_CATEGORIES = ('auth', 'quota', 'dailyLimit', 'rateLimit', 'recipientRejected', 'senderDomain',
                          'connectionTimeout', 'TLS', 'unknown')
SMTP_REPLY_CODES = frozenset({'421', '450', '451', '452', '454', '500', '501', '502', '503', '504',
                              '530', '534', '535', '538', '550', '551', '552', '553', '554'})
SMTP_ERROR_CODES = frozenset({'SMTP_AUTH_FAILED', 'SMTP_CONNECTION_FAILED', 'SMTP_NEW_PASSWORD_REQUIRED',
    'SMTP_TLS_REQUIRED', 'SMTP_SETTINGS_INVALID', 'SMTP_PASSWORD_INVALID', 'SMTP_SECRET_UNAVAILABLE_REENTER_KEY',
    'SMTP_HOST_INVALID', 'SMTP_PORT_INVALID', 'SMTP_USERNAME_INVALID', 'SMTP_FROM_INVALID', 'INVALID_RECIPIENT'})
MAX_EMAIL_DIAGNOSTIC_ROWS = 20000
EMAIL_EXCEPTION_CLASSES = frozenset({
    'MailSendException', 'MailAuthenticationException', 'AuthenticationFailedException',
    'MessagingException', 'SendFailedException', 'SocketTimeoutException', 'SSLHandshakeException',
    'MailConnectException', 'ServiceException', 'IllegalArgumentException', 'AddressException',
    'MailParseException', 'MailPreparationException', 'UnsupportedEncodingException',
    'IllegalStateException', 'NullPointerException', 'SMTPAddressFailedException',
    'SMTPSenderFailedException', 'SMTPSendFailedException', 'IOException', 'ConnectException',
    'UnknownHostException', 'NoSuchProviderException', 'SocketException', 'EOFException',
    'SSLException', 'FileNotFoundException', 'NoSuchFileException', 'AccessDeniedException',
})
RECIPIENT_FLAGS = ('empty', 'reservedTestDomain', 'hasWhitespace', 'hasComma', 'multipleAt',
                   'missingAt', 'invalidSimpleAddressShape')


def classify_email_failure(error, supplied_code):
    """Only fixed categories/codes leave this function, never provider text."""
    error = error if isinstance(error, str) else ''
    supplied_code = str(supplied_code) if isinstance(supplied_code, (str, int)) else ''
    code = supplied_code if supplied_code in SMTP_REPLY_CODES | SMTP_ERROR_CODES else 'unavailable'
    if code == 'INVALID_RECIPIENT' or error == 'INVALID_RECIPIENT':
        return 'recipientRejected', 'INVALID_RECIPIENT'
    if code == 'unavailable':
        matches = set(re.findall(r'\bSMTP_[A-Z_]+\b', error)) & SMTP_ERROR_CODES
        if len(matches) == 1:
            code = next(iter(matches))
    if code == 'unavailable':
        replies = set(re.findall(r'(?:^|[\s;:])([45][0-9]{2})(?=[\s-]|$)', error)) & SMTP_REPLY_CODES
        if len(replies) == 1:
            code = next(iter(replies))
    text = (error + ' ' + code).lower()
    patterns = (
        ('dailyLimit', r'daily.{0,40}(?:limit|quota)|(?:limit|quota).{0,40}(?:per day|daily)'),
        ('rateLimit', r'rate.?limit|too many requests|throttl'),
        ('quota', r'quota|credit.{0,20}(?:exhaust|limit)|monthly.{0,20}limit'),
        ('auth', r'authenticationfailed|mailauthentication|authentication (?:failed|required)|invalid credentials|smtp_auth_failed|smtp_new_password_required|smtp_password_invalid'),
        ('TLS', r'sslhandshake|certificate|starttls|tls (?:required|failed|error)|smtp_tls_required'),
        ('connectionTimeout', r'(?:connect|read|write|socket|connection).{0,24}(?:timed? out|timeout)|sockettimeoutexception'),
        ('senderDomain', r'(?:sender|from address|sending domain|domain).{0,45}(?:not verified|unverified|not authorized|not allowed|verification|required)'),
        ('recipientRejected', r'recipient.{0,30}(?:reject|invalid|unknown)|unknown user|user unknown|mailbox (?:unavailable|not found)|no such user'),
    )
    category = next((name for name, pattern in patterns if re.search(pattern, text)), 'unknown')
    if category == 'unknown' and code in ('530', '534', '535'):
        category = 'auth'
    return category, code


def summarize_email_rows(rows, service_uptime):
    require(len(rows) <= MAX_EMAIL_DIAGNOSTIC_ROWS, 'Email diagnostic row bound exceeded')
    windows = {'last1Hour': 3600, 'last24Hours': 86400, 'last7Days': 604800,
               'currentBackendInvocation': service_uptime, 'allRecordedHistory': None}
    result = {key: {'sent': 0, 'failed': 0, 'unknown': 0, 'failureCategories': {name: 0 for name in EMAIL_ERROR_CATEGORIES},
                    'smtpCodes': {}, 'deliveryErrorTypes': {}, 'deliveryCauseTypes': {}, 'byTemplateAndType': {}} for key in windows}
    latest = {'sent': None, 'failed': None}
    future = missing_time = generic_failures = 0
    for row in rows:
        require(isinstance(row, dict) and set(row) - {'deliveryErrorType', 'deliveryCauseType'} in ({'ageSeconds', 'delivery', 'emailType', 'template', 'error', 'smtpCode'},
                {'ageSeconds', 'delivery', 'emailType', 'template', 'error', 'smtpCode', 'failureDetail'}),
                'Unexpected email diagnostic shape')
        age, delivery = row['ageSeconds'], row['delivery']
        require(age is None or type(age) is int, 'Unexpected email age')
        require(delivery in ('sent', 'failed', 'unknown'), 'Unexpected email delivery state')
        email_type = row['emailType'] if row['emailType'] in EMAIL_TYPES else 'other'
        template = row['template'] if row['template'] in EMAIL_TEMPLATES else 'other'
        error_type = row.get('deliveryErrorType')
        cause_type = row.get('deliveryCauseType')
        error_type = error_type if isinstance(error_type, str) and error_type in EMAIL_EXCEPTION_CLASSES else 'unknown'
        cause_type = cause_type if isinstance(cause_type, str) and cause_type in EMAIL_EXCEPTION_CLASSES else 'unknown'
        error = row['error'] if isinstance(row['error'], str) else ''
        category, code = classify_email_failure(error, row['smtpCode']) if delivery == 'failed' else ('unknown', 'unavailable')
        if delivery == 'failed' and category == 'unknown':
            category = classify_email_failure(error_type + ' ' + cause_type, code)[0]
        generic_failures += int(delivery == 'failed' and row['error'] == 'SMTP delivery failed. Check the SMTP settings and connection test.')
        future += int(age is not None and age < 0)
        missing_time += int(age is None)
        if delivery in latest and age is not None and age >= 0:
            latest[delivery] = age if latest[delivery] is None else min(latest[delivery], age)
        for name, maximum in windows.items():
            if maximum is not None and (age is None or age < 0 or age > maximum):
                continue
            window = result[name]
            window[delivery] += 1
            key = template + '/' + email_type
            group = window['byTemplateAndType'].setdefault(key, {'template': template, 'emailType': email_type,
                                                               'sent': 0, 'failed': 0, 'unknown': 0})
            group[delivery] += 1
            if delivery == 'failed':
                window['failureCategories'][category] += 1
                window['smtpCodes'][code] = window['smtpCodes'].get(code, 0) + 1
                window['deliveryErrorTypes'][error_type] = window['deliveryErrorTypes'].get(error_type, 0) + 1
                window['deliveryCauseTypes'][cause_type] = window['deliveryCauseTypes'].get(cause_type, 0) + 1
    for window in result.values():
        window['byTemplateAndType'] = [value for _, value in sorted(window['byTemplateAndType'].items())]
    return {'windows': result, 'latestSuccessAgeSeconds': latest['sent'], 'latestFailureAgeSeconds': latest['failed'],
            'futureDatedRows': future, 'missingCreateTimeRows': missing_time, 'genericFailureMessageRows': generic_failures,
            'rowsExamined': len(rows)}


def recipient_flags(address):
    """Conservative simple-mailbox screen, never a deliverability assertion."""
    require(isinstance(address, str) and len(address) <= 1024, 'Invalid recipient diagnostic field')
    trimmed = address.strip()
    domain = trimmed.rsplit('@', 1)[1].lower() if trimmed.count('@') == 1 else ''
    reserved = any(domain == value or domain.endswith('.' + value) for value in
                   ('example.com', 'example.net', 'example.org', 'invalid', 'test'))
    local_chars = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
    label = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
    simple = bool(re.fullmatch(local_chars + r'(?:\.' + local_chars + ')*@' + label + r'(?:\.' + label + ')+', address))
    simple = simple and len(address) <= 254 and len(address.split('@', 1)[0]) <= 64
    return {'empty': not trimmed, 'reservedTestDomain': reserved, 'hasWhitespace': any(char.isspace() for char in address),
            'hasComma': ',' in address, 'multipleAt': address.count('@') > 1, 'missingAt': '@' not in address,
            'invalidSimpleAddressShape': not simple}


def summarize_failed_recipients(rows):
    groups = {}
    required = {'recipient', 'patientId', 'appointmentId', 'appointmentStartTime', 'appointmentEndTime'}
    for row in rows:
        age = row.get('ageSeconds')
        if row.get('delivery') != 'failed' or type(age) is not int or not 0 <= age <= 86400:
            continue
        detail = row.get('failureDetail')
        require(isinstance(detail, dict) and set(detail) == required
                and all(isinstance(value, str) and len(value) <= 1024 for value in detail.values()),
                'Missing bounded failed-recipient diagnostic')
        email_type = row['emailType'] if row['emailType'] in EMAIL_TYPES else 'other'
        template = row['template'] if row['template'] in EMAIL_TEMPLATES else 'other'
        for key in ('allFailures', template + '/' + email_type):
            group = groups.setdefault(key, {'rows': 0, 'recipients': set(), 'normalizedRecipients': set(),
                'patients': set(), 'appointments': set(), 'scheduleSignatures': set(), 'attemptsByRecipient': {},
                'patientIdPresentRows': 0, 'appointmentIdPresentRows': 0, 'appointmentSchedulePresentRows': 0,
                'recipientFlags': {name: 0 for name in RECIPIENT_FLAGS}, 'ages': []})
            group['rows'] += 1
            group['ages'].append(age)
            recipient = detail['recipient']
            normalized = recipient.strip().lower()
            if recipient:
                group['recipients'].add(recipient)
            if normalized:
                group['normalizedRecipients'].add(normalized)
                group['attemptsByRecipient'][normalized] = group['attemptsByRecipient'].get(normalized, 0) + 1
            for field, output in [('patientId', 'patients'), ('appointmentId', 'appointments')]:
                if detail[field].strip():
                    group[output].add(detail[field].strip())
                    group[field + 'PresentRows'] += 1
            if detail['patientId'].strip() and detail['appointmentStartTime'].strip():
                group['scheduleSignatures'].add(tuple(detail[name].strip() for name in
                    ('patientId', 'appointmentStartTime', 'appointmentEndTime')))
                group['appointmentSchedulePresentRows'] += 1
            for name, value in recipient_flags(recipient).items():
                group['recipientFlags'][name] += int(value)
    output = {}
    for key, group in groups.items():
        gaps = [right - left for left, right in zip(sorted(group['ages']), sorted(group['ages'])[1:])]
        output[key] = {'failedAttempts': group['rows'], 'distinctRawRecipients': len(group['recipients']),
            'distinctNormalizedRecipients': len(group['normalizedRecipients']), 'distinctPatientIds': len(group['patients']),
            'distinctExplicitAppointmentIds': len(group['appointments']),
            'distinctPatientAndAppointmentTimeSignatures': len(group['scheduleSignatures']),
            'patientIdPresentRows': group['patientIdPresentRows'], 'appointmentIdPresentRows': group['appointmentIdPresentRows'],
            'appointmentSchedulePresentRows': group['appointmentSchedulePresentRows'],
            'maximumAttemptsPerNormalizedRecipient': max(group['attemptsByRecipient'].values(), default=0),
            'recipientFlags': group['recipientFlags'], 'consecutiveAttemptGaps270to330Seconds': sum(270 <= gap <= 330 for gap in gaps),
            'consecutiveAttemptGapSamples': len(gaps)}
    return {'window': 'last24Hours', 'groups': output,
            'scope': 'Counts only. Recipient, patient and schedule strings stay in server memory; none returned.',
            'limitations': 'Appointment notifications currently persist variables.patientId and appointmentStartTime/EndTime, not appointmentId. Schedule signatures are not verified appointment identities. Simple-address screening is a heuristic, not RFC completeness or deliverability.'}


def email_service_clock():
    raw = promotion.run(['systemctl', 'show', promotion.SERVICE, '--property=InvocationID',
                         '--property=ActiveEnterTimestampMonotonic'])
    values = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
    invocation, started = values.get('InvocationID', ''), values.get('ActiveEnterTimestampMonotonic', '')
    require(re.fullmatch(r'[0-9a-f]{32}', invocation) and started.isdigit() and int(started) > 0,
            'Email diagnostic service clock unavailable')
    uptime = int(time.monotonic() - int(started) / 1000000)
    require(0 <= uptime <= 366 * 86400, 'Unexpected service uptime')
    return invocation, uptime


def email_journal_summary(raw):
    result = {'matchingFailureEntries': 0, 'exceptionClasses': {}, 'unparsedEntries': 0,
              'errorTypeFieldShape': {'recognized': 0, 'unrecognizedClass': 0, 'missingOrMalformed': 0}}
    allowed = {'MailSendException', 'MailAuthenticationException', 'AuthenticationFailedException',
               'MessagingException', 'SendFailedException', 'SocketTimeoutException', 'SSLHandshakeException',
               'MailConnectException', 'ServiceException', 'IllegalArgumentException', 'AddressException',
               'MailParseException', 'MailPreparationException', 'UnsupportedEncodingException',
               'IllegalStateException', 'NullPointerException', 'SMTPAddressFailedException',
               'SMTPSenderFailedException', 'SMTPSendFailedException', 'IOException', 'ConnectException',
               'UnknownHostException', 'NoSuchProviderException'}
    for line in raw.splitlines():
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            result['unparsedEntries'] += 1
            continue
        message = item.get('MESSAGE') if isinstance(item, dict) else None
        if not isinstance(message, str) or EMAIL_FAILURE_MARKER not in message:
            continue
        result['matchingFailureEntries'] += 1
        match = re.search(r'errorType\s*=\s*[\"\']?([A-Za-z][A-Za-z0-9_$.]*)', message)
        found = match[1].rsplit('.', 1)[-1] if match else None
        name = found if found in allowed else 'unknown'
        result['errorTypeFieldShape']['recognized' if name != 'unknown' else 'unrecognizedClass' if match else 'missingOrMalformed'] += 1
        result['exceptionClasses'][name] = result['exceptionClasses'].get(name, 0) + 1
    return result


BLOCKED_EMAIL_COUNT_KEYS = frozenset({'appointmentsExamined', 'anyBlockedAppointments', 'outboxAppointments',
                                     'reminderAppointments', 'aftercareAppointments', 'followUpAppointments'})


def blocked_email_count_sql():
    """Project only aggregate counts from fixed notification marker paths."""
    # JSON_SEARCH uses LIKE semantics: escape the underscore so other reasons do
    # not accidentally count as the exact INVALID_RECIPIENT application marker.
    checks = [('outboxAppointments', "JSON_SEARCH(j,'one','INVALID!_RECIPIENT','!',"
               "'$.notificationOutbox.*.deliveries[*].blockedReason') IS NOT NULL")]
    for name, key in [('reminderAppointments', 'reminderEmailSentAt'),
                      ('aftercareAppointments', 'aftercareEmailSentAt'),
                      ('followUpAppointments', 'followUpEmailSentAt')]:
        field = "JSON_EXTRACT(j,'$." + key + "BlockedReason')"
        checks.append((name, "JSON_TYPE(" + field + ")='STRING' AND BINARY JSON_UNQUOTE("
                       + field + ")=BINARY 'INVALID_RECIPIENT'"))
    fields = ["'appointmentsExamined',COUNT(*)"]
    fields.extend("'" + name + "',COALESCE(SUM(" + check + '),0)' for name, check in checks)
    any_blocked = ' OR '.join('COALESCE((' + check + '),FALSE)' for _, check in checks)
    fields.append("'anyBlockedAppointments',COALESCE(SUM(" + any_blocked + '),0)')
    return "SELECT JSON_OBJECT(" + ','.join(fields) + ") FROM (SELECT CASE WHEN JSON_VALID(payload) " \
           "THEN payload ELSE '{}' END AS j FROM tcm_appointment) appointment_markers"


def validate_blocked_email_counts(row):
    require(isinstance(row, dict) and set(row) == BLOCKED_EMAIL_COUNT_KEYS,
            'Unexpected blocked email aggregate shape')
    require(all(type(value) is int and value >= 0 for value in row.values()),
            'Invalid blocked email aggregate count')
    counts = [row[key] for key in BLOCKED_EMAIL_COUNT_KEYS - {'appointmentsExamined', 'anyBlockedAppointments'}]
    require(max(counts) <= row['anyBlockedAppointments'] <= min(row['appointmentsExamined'], sum(counts)),
            'Inconsistent blocked email aggregate counts')
    return {**row, 'scope': 'All appointment rows; counts of fixed INVALID_RECIPIENT markers only. '
            'An appointment can occur in multiple categories. No addresses, IDs or message content are selected.'}


def email_diagnostics(state):
    """Bounded server-local processing; raw provider replies never leave this process."""
    try:
        invocation, uptime = email_service_clock()
        source = "(SELECT email_type,to_email,create_time,sent_at,CASE WHEN JSON_VALID(payload) THEN payload ELSE '{}' END AS j FROM tcm_email_log) logs"
        value = lambda key: "JSON_UNQUOTE(JSON_EXTRACT(j,'$." + key + "'))"
        delivery = "CASE WHEN LOWER(" + value('sent') + ")='true' THEN 'sent' WHEN LOWER(" + value('sent') + ")='false' THEN 'failed' WHEN COALESCE(TRIM(sent_at),'')<>'' THEN 'sent' ELSE 'unknown' END"
        clock_sql = "SELECT JSON_OBJECT('databaseNow',DATE_FORMAT(NOW(),'%Y-%m-%d %H:%i:%s'),'databaseUtcNow',DATE_FORMAT(UTC_TIMESTAMP(),'%Y-%m-%d %H:%i:%s'),'databaseUtcOffsetSeconds',TIMESTAMPDIFF(SECOND,UTC_TIMESTAMP(),NOW()))"
        detail_fields = ["'recipient',LEFT(COALESCE(to_email,''),1024)"]
        for name in ('patientId', 'appointmentId', 'appointmentStartTime', 'appointmentEndTime'):
            field = "JSON_EXTRACT(j,'$.variables." + name + "')"
            detail_fields.append("'" + name + "',CASE WHEN JSON_TYPE(" + field + ")='STRING' THEN LEFT(JSON_UNQUOTE(" + field + "),128) ELSE '' END")
        detail = "CASE WHEN (" + delivery + ")='failed' AND TIMESTAMPDIFF(SECOND,create_time,NOW()) BETWEEN 0 AND 86400 THEN JSON_OBJECT(" + ','.join(detail_fields) + ') ELSE NULL END'
        sql = "SELECT JSON_OBJECT('ageSeconds',TIMESTAMPDIFF(SECOND,create_time,NOW()),'delivery'," + delivery + ", 'emailType',LEFT(COALESCE(email_type,''),128),'template',LEFT(COALESCE(" + value('templateKey') + ",''),128),'error',LEFT(COALESCE(" + value('deliveryError') + ",''),4096),'smtpCode',LEFT(COALESCE(" + value('smtpCode') + ',' + value('errorCode') + ",''),128),'deliveryErrorType',LEFT(COALESCE(" + value('deliveryErrorType') + ",''),128),'deliveryCauseType',LEFT(COALESCE(" + value('deliveryCauseType') + ",''),128),'failureDetail'," + detail + ') FROM ' + source + ' LIMIT ' + str(MAX_EMAIL_DIAGNOSTIC_ROWS + 1)
        database, env, options = promotion.mysql(state)
        raw = promotion.run(['mysql'] + options + ['--batch', '--raw', '--skip-column-names', '--default-character-set=utf8mb4', database],
                            input=('START TRANSACTION READ ONLY; ' + clock_sql + '; ' + blocked_email_count_sql()
                                   + '; ' + sql + '; ROLLBACK;').encode(), env=env)
        require(len(raw.encode()) <= 16 * 1024 * 1024, 'Email diagnostic response bound exceeded')
        lines = raw.splitlines()
        require(len(lines) >= 2, 'Email diagnostic clock or blocked aggregate missing')
        clock = json.loads(lines[0])
        require(isinstance(clock, dict) and set(clock) == {'databaseNow', 'databaseUtcNow', 'databaseUtcOffsetSeconds'}, 'Unexpected email clock shape')
        require(all(isinstance(clock[key], str) and re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}', clock[key])
                    for key in ('databaseNow', 'databaseUtcNow')) and type(clock['databaseUtcOffsetSeconds']) is int
                and abs(clock['databaseUtcOffsetSeconds']) <= 15 * 3600, 'Invalid email database clock')
        blocked = validate_blocked_email_counts(json.loads(lines[1]))
        rows = [json.loads(line) for line in lines[2:]]
        report = summarize_email_rows(rows, uptime)
        recipients = summarize_failed_recipients(rows)
        entries, truncated = filtered_journal_entries(invocation, 'email')
        journal = {**email_journal_summary('\n'.join(entries)), 'truncated': truncated, 'filteredBeforeLimit': True,
                   'scope': 'Current invocation within 24 hours; fixed failure marker filtered before the entry bound. '
                            'Only allowlisted exception classes from matching lines are returned.'}
        require(email_service_clock()[0] == invocation, 'Backend changed during email diagnostics')
        return {'available': True, 'readOnly': True, 'databaseWrites': 0, 'messagesSent': 0,
                **clock, 'backendUptimeSeconds': uptime, **report, 'failedRecipientPatterns': recipients,
                'blockedInvalidRecipients': blocked,
                'currentInvocationJournal': journal,
                'ageMethod': 'TIMESTAMPDIFF(SECOND,create_time,NOW()) in the database session; sent_at wall time is not used for age.',
                'limitations': 'Legacy send exceptions have only a generic deliveryError and remain unknown/unavailable. New structured exception fields are allowlisted; provider replies are not returned. Counts are log attempts, not distinct messages; resend source IDs are not persisted. SMTP AUTH success is not proof of delivery.'}
    except Exception as error:
        return {'available': False, 'readOnly': True, 'databaseWrites': 0, 'messagesSent': 0,
                'errorType': type(error).__name__, 'reason': 'bounded-email-diagnostics-unavailable'}


def invoice_incident_sql():
    # Project only diagnostic flags and server-local correlation keys. Never read
    # subject/body, attachment paths, or full SMTP settings into the probe.
    value = lambda key: "JSON_UNQUOTE(JSON_EXTRACT(j,'$." + key + "'))"
    source = "(SELECT to_email,create_time,sent_at,email_type,CASE WHEN JSON_VALID(payload) THEN payload ELSE '{}' END AS j FROM tcm_email_log) invoice_logs"
    fields = ["'ageSeconds',TIMESTAMPDIFF(SECOND,create_time,NOW())",
              "'createdUtc',DATE_FORMAT(TIMESTAMPADD(SECOND,TIMESTAMPDIFF(SECOND,NOW(),UTC_TIMESTAMP()),create_time),'%Y-%m-%dT%H:%i:%sZ')",
              "'delivery',CASE WHEN LOWER(" + value('sent') + ")='true' THEN 'sent' WHEN LOWER(" + value('sent') + ")='false' THEN 'failed' WHEN COALESCE(TRIM(sent_at),'')<>'' THEN 'sent' ELSE 'unknown' END",
              "'recipient',COALESCE(to_email,'')"]
    for name, path in [('patientId', 'variables.patientId'), ('consultationId', 'variables.consultationId'),
                       ('deliveryErrorType', 'deliveryErrorType'), ('deliveryCauseType', 'deliveryCauseType'),
                       ('smtpCode', 'smtpCode'), ('attachmentCount', 'attachmentCount'),
                       ('attachmentError', 'attachmentError'), ('invoiceGenerationFailed', 'invoiceGenerationFailed')]:
        fields.append("'" + name + "'," + value(path))
    return "SELECT JSON_OBJECT(" + ','.join(fields) + ') FROM ' + source \
        + " WHERE TIMESTAMPDIFF(SECOND,create_time,NOW()) BETWEEN 0 AND 172800 AND (email_type='invoice' OR " \
        + value('templateKey') + "='invoice') ORDER BY create_time DESC LIMIT " + str(MAX_EMAIL_DIAGNOSTIC_ROWS + 1)


def summarize_invoice_incident(rows):
    require(len(rows) <= MAX_EMAIL_DIAGNOSTIC_ROWS, 'Invoice diagnostic row bound exceeded')
    keys = {'ageSeconds', 'createdUtc', 'delivery', 'recipient', 'patientId', 'consultationId',
            'deliveryErrorType', 'deliveryCauseType', 'smtpCode', 'attachmentCount', 'attachmentError', 'invoiceGenerationFailed'}
    counts = {'sent': 0, 'failed': 0, 'unknown': 0}
    safe_rows = []
    success_ages = {}
    for row in rows:
        require(isinstance(row, dict) and set(row) == keys, 'Unexpected invoice projection')
        require(type(row['ageSeconds']) is int and 0 <= row['ageSeconds'] <= 172800, 'Invalid invoice age')
        stamp = row['createdUtc']
        require(isinstance(stamp, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', stamp), 'Invalid invoice time')
        datetime.datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')
        require(row['delivery'] in counts, 'Invalid invoice delivery')
        identity = []
        for field, maximum in [('recipient', 1024), ('patientId', 256), ('consultationId', 256)]:
            text = row[field] if row[field] is not None else ''
            require(isinstance(text, str) and len(text) <= maximum, 'Invalid invoice correlation key')
            identity.append(text.strip().lower() if field == 'recipient' else text.strip())
        identity = tuple(identity) if all(identity) else None
        counts[row['delivery']] += 1
        if row['delivery'] == 'sent' and identity:
            success_ages.setdefault(identity, []).append(row['ageSeconds'])
        safe = {'createdUtc': stamp, 'ageSeconds': row['ageSeconds']}
        for field in ['deliveryErrorType', 'deliveryCauseType']:
            safe[field] = row[field] if isinstance(row[field], str) and row[field] in EMAIL_EXCEPTION_CLASSES else 'unknown'
        safe['smtpCode'] = row['smtpCode'] if isinstance(row['smtpCode'], str) and row['smtpCode'] in SMTP_REPLY_CODES | SMTP_ERROR_CODES else 'unavailable'
        for field in ['attachmentError', 'invoiceGenerationFailed']:
            safe[field] = {'true': True, 'false': False}.get(str(row[field]).lower())
        count = str(row['attachmentCount'])
        safe['attachmentCount'] = int(count) if re.fullmatch(r'\d{1,3}', count) and int(count) <= 100 else None
        if row['delivery'] == 'failed':
            safe_rows.append((safe, identity))
    failures = []
    cause_counts = {}
    correlated = 0
    for safe, identity in sorted(safe_rows, key=lambda item: item[0]['ageSeconds']):
        later = [age for age in success_ages.get(identity, []) if age < safe['ageSeconds']]
        delay = safe['ageSeconds'] - max(later) if later else None
        correlated += int(delay is not None)
        cause_counts[safe['deliveryCauseType']] = cause_counts.get(safe['deliveryCauseType'], 0) + 1
        if len(failures) < 20:
            failures.append({**safe, 'laterSuccessSameInvoiceAndRecipient': delay is not None,
                             'secondsUntilFirstLaterSuccess': delay})
    return {'windowHours': 48, 'rowsExamined': len(rows), **counts, 'failureCauseTypes': cause_counts,
            'failedAttemptsWithLaterMatchingSuccess': correlated, 'failureSamples': failures,
            'failureSamplesTruncated': len(safe_rows) > 20,
            'correlation': 'Exact nonempty patient ID, consultation reference and normalized recipient; identifiers remain only in server memory. Later success is not proof of a resend of the identical attachment or inbox delivery.',
            'originLimitation': 'Existing email logs do not label automatic versus manual sends. This probe cannot prove which path produced an attempt.'}


def smtp_incident_summary(rows, properties):
    require(len(rows) <= 1, 'Unexpected SMTP setting count')
    saved = bool(rows)
    port, security, valid_object = None, 'unknown', None
    if saved:
        row = rows[0]
        require(isinstance(row, dict) and set(row) == {'validObject', 'port', 'security'}, 'Unexpected SMTP projection')
        valid_object = row['validObject'] == 1
        candidate = str(row['port'])
        port = int(candidate) if re.fullmatch(r'\d{1,5}', candidate) and 1 <= int(candidate) <= 65535 else None
        security = row['security'] if row['security'] in ('ssl', 'starttls') else 'unknown'
    effective = {}
    for field in ['connectiontimeout', 'timeout', 'writetimeout']:
        candidate = str(properties.get('spring.mail.properties.mail.smtp.' + field, ''))
        effective[field] = int(candidate) if re.fullmatch(r'\d{1,9}', candidate) else None
    # The currently reviewed artifact hardcodes 5s for admin settings. Never
    # silently infer that policy for a later, differently compiled release.
    reviewed = REQUEST.get('expectedBackendSha256') == 'a8a1b4efe4e8342d84854e147883ee1a81777e41042fdfc65ede60f4bf4d8380'
    return {'source': 'admin' if saved else 'environment', 'adminRecordPresent': saved,
            'adminJsonObject': valid_object, 'adminPort': port, 'adminSecurity': security,
            'environmentTimeoutsMs': effective,
            'adminTimeoutsMs': {key: 5000 for key in effective} if saved and reviewed else None,
            'adminTimeoutBasis': 'Reviewed pinned running artifact; no SMTP connection or credential decryption performed.' if saved and reviewed else 'Not inferred for this artifact.'}


def invoice_incident_diagnostics(state):
    try:
        invocation, _ = email_service_clock()
        setting_sql = "SELECT JSON_OBJECT('validObject',JSON_VALID(setting_value) AND JSON_TYPE(CASE WHEN JSON_VALID(setting_value) THEN setting_value ELSE '{}' END)='OBJECT','port',JSON_UNQUOTE(JSON_EXTRACT(CASE WHEN JSON_VALID(setting_value) THEN setting_value ELSE '{}' END,'$.port')),'security',JSON_UNQUOTE(JSON_EXTRACT(CASE WHEN JSON_VALID(setting_value) THEN setting_value ELSE '{}' END,'$.security'))) FROM tcm_clinic_setting WHERE setting_key='smtpSettings' LIMIT 2"
        database, env, options = promotion.mysql(state)
        command = ['mysql'] + options + ['--batch', '--raw', '--skip-column-names', '--default-character-set=utf8mb4', database]
        output = promotion.run(command, input=('START TRANSACTION READ ONLY; ' + invoice_incident_sql() + '; ROLLBACK;').encode(), env=env)
        require(len(output.encode()) <= 8 * 1024 * 1024, 'Invoice diagnostic response bound exceeded')
        invoices = summarize_invoice_incident([json.loads(line) for line in output.splitlines()])
        settings = promotion.run(command, input=('START TRANSACTION READ ONLY; ' + setting_sql + '; ROLLBACK;').encode(), env=env)
        require(len(settings.encode()) <= 4096, 'SMTP diagnostic response bound exceeded')
        smtp = smtp_incident_summary([json.loads(line) for line in settings.splitlines()], state.get('properties', {}))
        require(email_service_clock()[0] == invocation, 'Backend changed during invoice diagnostics')
        return {'available': True, 'readOnly': True, 'databaseWrites': 0, 'messagesSent': 0,
                'invoices': invoices, 'smtpConfiguration': smtp}
    except Exception as error:
        return {'available': False, 'readOnly': True, 'databaseWrites': 0, 'messagesSent': 0,
                'errorType': type(error).__name__, 'reason': 'bounded-invoice-diagnostics-unavailable'}


def stage(request, directory):
    import production_deploy as deploy
    archive_path = directory / 'artifact.zip'
    deploy.download_github_archive(request['artifactUrl'], archive_path)
    with zipfile.ZipFile(archive_path) as archive:
        require(sorted(archive.namelist()) == ['backend.jar', 'manifest.json'], 'Unexpected artifact contents')
        require(sum(item.file_size for item in archive.infolist()) <= deploy.MAX_ARTIFACT_BYTES, 'Expanded artifact too large')
        for name in ('backend.jar', 'manifest.json'):
            with archive.open(name) as source, (directory / name).open('xb') as target:
                shutil.copyfileobj(source, target)
    manifest = json.loads((directory / 'manifest.json').read_text())
    require(manifest == {'revision': request['revision'], 'sha256': request['sha256'], 'publicBaseUrl': 'https://www.otcm.app'},
            'Artifact identity mismatch')
    jar = directory / 'backend.jar'
    require(promotion.digest(jar) == request['sha256'], 'Artifact digest mismatch')
    with zipfile.ZipFile(jar) as archive:
        require('BOOT-INF/classes/com/ruoyi/RuoYiApplication.class' in archive.namelist(), 'Missing backend entrypoint')
        git = promotion.diagnostics.parse_config(archive.read('BOOT-INF/classes/git.properties').decode(), '.properties')
        require(git.get('git.commit.id') == request['revision'], 'Embedded backend revision mismatch')
    return jar


def dump_database(state, destination):
    database, environment, options = promotion.mysql(state)
    command = ['mysqldump'] + options + ['--no-tablespaces', '--single-transaction', '--quick', '--routines', '--triggers',
                                       '--events', '--hex-blob', '--default-character-set=utf8mb4', database]
    with tempfile.TemporaryFile() as errors, destination.open('xb') as raw:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, env=environment)
        try:
            with gzip.GzipFile(fileobj=raw, mode='wb', compresslevel=1) as compressed:
                shutil.copyfileobj(process.stdout, compressed)
            require(process.wait(timeout=120) == 0, 'Database backup failed')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    require(destination.stat().st_size > 100, 'Database backup is empty')
    with gzip.open(destination, 'rb') as verify:
        require(sum(len(block) for block in iter(lambda: verify.read(1024 * 1024), b'')) > 100, 'Invalid database backup')


def fingerprints(metadata):
    return {**session.config_fingerprints(metadata), str(session.PRESERVED): promotion.digest(session.PRESERVED)}


def publish(request, state, jar):
    metadata = session.service_metadata()
    config = fingerprints(metadata)
    web = frontend.tree_files(WEB)
    require(BACKUPS.resolve() == BACKUPS, 'Unexpected backup root')
    BACKUPS.mkdir(parents=True, mode=0o700, exist_ok=True)
    require(BACKUPS.stat().st_uid == os.geteuid() and stat.S_IMODE(BACKUPS.stat().st_mode) == 0o700, 'Backup root must be private')
    require(shutil.disk_usage(BACKUPS).free > 1024 * 1024 * 1024, 'Insufficient backup space')
    backup = BACKUPS / (datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + request['revision'][:12])
    backup.mkdir(mode=0o700)
    session.atomic_copy(state['jar'], backup / 'previous.jar')
    require(promotion.digest(backup / 'previous.jar') == request['expectedBackendSha256'], 'Backend backup mismatch')
    session.atomic_copy(session.PRESERVED, backup / 'application-otcm-preserved.properties')
    session.backup_smtp_key(backup)
    session.atomic_write(backup / 'startup-private.json', json.dumps({'metadata': metadata, 'config': config,
                         'args': state['args'], 'environment': state['environment']}).encode())
    # A consistent read-only snapshot is taken while the current process remains available.
    dump_database(state, backup / 'database.sql.gz')
    report = {'ok': False, 'mode': 'publish', 'revision': request['revision'], 'previousBackendSha256': request['expectedBackendSha256'],
              'backendSha256': request['sha256'], 'frontendRevision': request['expectedFrontendRevision'], 'backup': str(backup),
              'backupSha256': {name: promotion.digest(backup / name) for name in ('previous.jar', 'database.sql.gz')},
              'databaseWrites': 0, 'schemaChanges': 0, 'rollbackPerformed': False, 'serviceHealthy': False}
    jar_metadata = state['jar'].stat()
    touched = False
    try:
        require(promotion.digest(state['jar']) == request['expectedBackendSha256'] and promotion.digest(jar) == request['sha256'],
                'Backend changed during preparation')
        require(fingerprints(metadata) == config and session.service_metadata() == metadata, 'Configuration changed during preparation')
        require(frontend.tree_files(WEB) == web, 'Frontend changed during preparation')
        require(promotion.run(['systemctl', 'show', promotion.SERVICE, '--property=MainPID', '--value']) == str(state['pid']),
                'Backend process changed during preparation')
        touched = True
        promotion.run(['systemctl', 'stop', promotion.SERVICE])
        session.atomic_copy(jar, state['jar'], jar_metadata.st_uid, jar_metadata.st_gid, stat.S_IMODE(jar_metadata.st_mode))
        require(promotion.digest(state['jar']) == request['sha256'], 'Installed artifact mismatch')
        promotion.run(['systemctl', 'start', promotion.SERVICE])
        require(session.health(), 'New backend health check failed')
        after = promotion.runtime()
        require(after['cwd'] == state['cwd'] and after['jar'] == state['jar'], 'Service paths changed')
        require(after['properties'] == state['properties'], 'Effective configuration changed')
        require(promotion.digest(after['jar']) == request['sha256'], 'Running backend digest mismatch')
        require(fingerprints(metadata) == config and session.service_identity(session.service_metadata()) == session.service_identity(metadata),
                'Protected configuration changed')
        require(frontend.tree_files(WEB) == web, 'Frontend changed during backend release')
        report.update(ok=True, serviceHealthy=True, frontendUnchanged=True, configurationAndSecretsUnchanged=True)
    except Exception as error:
        report['errorType'] = type(error).__name__
        if isinstance(error, Guard):
            report['guard'] = str(error)
        if touched:
            try:
                promotion.run(['systemctl', 'stop', promotion.SERVICE])
                session.atomic_copy(backup / 'previous.jar', state['jar'], jar_metadata.st_uid, jar_metadata.st_gid, stat.S_IMODE(jar_metadata.st_mode))
                promotion.run(['systemctl', 'start', promotion.SERVICE])
                report['rollbackPerformed'] = True
                require(session.health(), 'Rollback service health check failed')
                require(promotion.digest(state['jar']) == request['expectedBackendSha256'], 'Rollback artifact mismatch')
                restored = promotion.runtime()
                require(restored['properties'] == state['properties'] and fingerprints(metadata) == config, 'Rollback configuration differs')
                report['serviceHealthy'] = True
            except Exception as rollback_error:
                report['rollbackErrorType'] = type(rollback_error).__name__
    session.atomic_write(backup / 'RESULT.json', json.dumps(report, indent=2).encode())
    return report


def main():
    os.umask(0o077)
    try:
        validate_request(REQUEST)
        require(os.geteuid() == 0, 'Root is required')
        import fcntl
        require(not LOCK.is_symlink() and LOCK.parent.is_dir(), 'Unexpected release lock')
        with LOCK.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = validate_current(REQUEST)
            if REQUEST['mode'] == 'inspect':
                result = {'ok': True, 'mode': 'inspect', 'readOnly': True, 'databaseWrites': 0,
                          'backendSha256': REQUEST['expectedBackendSha256'], 'frontendRevision': REQUEST['expectedFrontendRevision'],
                          'patients': patient_diagnostics(state), 'patientNameOrder': patient_order_diagnostics(state),
                          'uploads': upload_diagnostics(state),
                          'emailDelivery': email_diagnostics(state),
                          'mailInvoiceIncident': invoice_incident_diagnostics(state)}
            else:
                with tempfile.TemporaryDirectory(prefix='otcm-backend-') as temporary:
                    jar = stage(REQUEST, pathlib.Path(temporary))
                    result = publish(REQUEST, state, jar)
        print(json.dumps(result, indent=2))
        return 0 if result['ok'] else 1
    except Exception as error:
        result = {'ok': False, 'errorType': type(error).__name__}
        if isinstance(error, Guard):
            result['guard'] = str(error)
        print(json.dumps(result))
        return 1


if __name__ == '__main__':
    sys.exit(main())
