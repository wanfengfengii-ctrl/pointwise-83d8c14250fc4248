"""雨损封袋的登记、补证与领件。

全服务固定使用 ``protect_named`` 口径：登记时已存在的具名待领保留所有仍可能
兑现的未交袋，补证后只保留对应袋；没有具名冲突的未交袋仍可先行交付。
"""
import json
from dataclasses import dataclass

from cutter.outcomes import resolve_output
from desk_common import DeskError, PIECES, fields, identifier


POLICY = 'protect_named'


@dataclass(frozen=True)
class BagClaimRequest:
    claim_id: str
    bag_id: str


@dataclass(frozen=True)
class BagProofRequest:
    proof_id: str
    bag_id: str
    occurrence_id: str


def _id_pair(value, field):
    if not isinstance(value, list) or len(value) != 2:
        raise DeskError('invalid_id_pair', 400, details={'field': field})
    ids = tuple(identifier(item, field) for item in value)
    if ids[0] == ids[1]:
        raise DeskError('distinct_ids_required', 400, details={'field': field})
    return ids


class BagDesk:
    def __init__(self, counter, production, sheets, jobs, releases, journal, clock):
        self.counter = counter
        self.production = production
        self.sheets = sheets
        self.jobs = jobs
        self.releases = releases
        self.journal = journal
        self.clock = clock

    def initialize(self, connection):
        connection.execute('''
            CREATE TABLE IF NOT EXISTS bag_groups (
                group_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                release_id TEXT NOT NULL,
                basis_proof_id TEXT,
                basis_bag_id TEXT,
                basis_occurrence_id TEXT
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS bag_group_sheets (
                group_id TEXT NOT NULL REFERENCES bag_groups(group_id),
                sheet_id TEXT NOT NULL PRIMARY KEY,
                sheet_index INTEGER NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS bag_group_bags (
                group_id TEXT NOT NULL REFERENCES bag_groups(group_id),
                bag_id TEXT NOT NULL PRIMARY KEY,
                bag_index INTEGER NOT NULL,
                attribution_sheet_id TEXT,
                art_occurrence_id TEXT,
                card_occurrence_id TEXT
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS bag_proofs (
                proof_id TEXT PRIMARY KEY,
                group_id TEXT NOT NULL REFERENCES bag_groups(group_id),
                bag_id TEXT NOT NULL,
                occurrence_id TEXT NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS bag_receipts (
                bag_id TEXT NOT NULL PRIMARY KEY REFERENCES bag_group_bags(bag_id),
                receipt_id TEXT NOT NULL UNIQUE,
                first_claim_id TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                package_json TEXT NOT NULL
            )
        ''')
        connection.execute('''
            CREATE TABLE IF NOT EXISTS bag_claims (
                claim_id TEXT PRIMARY KEY,
                bag_id TEXT NOT NULL REFERENCES bag_group_bags(bag_id),
                receipt_id TEXT REFERENCES bag_receipts(receipt_id)
            )
        ''')

    # ------------------------------------------------------------------ reads

    def _load_group(self, connection, group_id):
        group = connection.execute(
            'SELECT * FROM bag_groups WHERE group_id = ?', (group_id,)
        ).fetchone()
        if group is None:
            return None
        sheet_rows = connection.execute('''
            SELECT * FROM bag_group_sheets WHERE group_id = ? ORDER BY sheet_index
        ''', (group_id,)).fetchall()
        bag_rows = connection.execute('''
            SELECT * FROM bag_group_bags WHERE group_id = ? ORDER BY bag_index
        ''', (group_id,)).fetchall()
        return {'group': group, 'sheets': sheet_rows, 'bags': bag_rows}

    def _group_for_sheet(self, connection, sheet_id):
        row = connection.execute(
            'SELECT group_id FROM bag_group_sheets WHERE sheet_id = ?', (sheet_id,)
        ).fetchone()
        if row is None:
            return None
        return self._load_group(connection, row['group_id'])

    def _bag(self, loaded, bag_id):
        for row in loaded['bags']:
            if row['bag_id'] == bag_id:
                return row
        return None

    def _attribution(self, bag_row, group_row):
        sheet_id = bag_row['attribution_sheet_id']
        if sheet_id is None:
            return None
        return {
            'sheet_id': sheet_id,
            'occurrence_ids': {
                'art': bag_row['art_occurrence_id'],
                'card': bag_row['card_occurrence_id'],
            },
            'basis': {
                'proof_id': group_row['basis_proof_id'],
                'bag_id': group_row['basis_bag_id'],
                'occurrence_id': group_row['basis_occurrence_id'],
            },
        }

    def _candidate_sheets(self, loaded, bag_row):
        if bag_row['attribution_sheet_id'] is not None:
            return [bag_row['attribution_sheet_id']]
        return [row['sheet_id'] for row in loaded['sheets']]

    def _attributions_view(self, loaded):
        return {
            row['bag_id']: self._attribution(row, loaded['group'])
            for row in loaded['bags']
        }

    def _group_view(self, connection, loaded):
        group = loaded['group']
        bags = {}
        for bag_row in loaded['bags']:
            receipt = connection.execute('''
                SELECT receipt_id FROM bag_receipts WHERE bag_id = ?
            ''', (bag_row['bag_id'],)).fetchone()
            bags[bag_row['bag_id']] = {
                'candidate_sheet_ids': self._candidate_sheets(loaded, bag_row),
                'attribution': self._attribution(bag_row, group),
                'receipt_id': None if receipt is None else receipt['receipt_id'],
            }
        return {
            'group_id': group['group_id'],
            'job_id': group['job_id'],
            'release_id': group['release_id'],
            'sheet_ids': [row['sheet_id'] for row in loaded['sheets']],
            'bag_ids': [row['bag_id'] for row in loaded['bags']],
            'policy': POLICY,
            'bags': bags,
        }

    def _registration_view(self, loaded):
        group = loaded['group']
        return {
            'group_id': group['group_id'],
            'job_id': group['job_id'],
            'release_id': group['release_id'],
            'sheet_ids': [row['sheet_id'] for row in loaded['sheets']],
            'bag_ids': [row['bag_id'] for row in loaded['bags']],
        }

    def _receipt(self, row):
        return {
            'receipt_id': row['receipt_id'],
            'first_claim_id': row['first_claim_id'],
            'issued_at': row['issued_at'],
            'package': json.loads(row['package_json']),
        }

    def _receipt_for_bag(self, connection, bag_id):
        row = connection.execute(
            'SELECT * FROM bag_receipts WHERE bag_id = ?', (bag_id,)
        ).fetchone()
        return None if row is None else self._receipt(row)

    # ------------------------------------------------------------ registration

    def _production_facts(self, sheet_ids):
        facts = {}
        with self.production.session() as connection:
            common_job = None
            release_id = None
            for sheet_id in sheet_ids:
                registration = self.sheets.find(connection, sheet_id)
                if registration is None:
                    raise DeskError('unknown_sheet', 404)
                if common_job is None:
                    common_job = registration.job_id
                    release_id = registration.release_id
                elif registration.job_id != common_job:
                    raise DeskError('bag_sheet_job_conflict')
                occurrences = self.journal.read_occurrences(connection, sheet_id=sheet_id)
                facts[sheet_id] = (registration, occurrences)
        return common_job, release_id, facts

    def register_group(self, body, checkpoint=None):
        data = fields(body, ('group_id', 'sheet_ids', 'bag_ids'))
        group_id = identifier(data['group_id'], 'group_id')
        sheet_ids = _id_pair(data['sheet_ids'], 'sheet_ids')
        bag_ids = _id_pair(data['bag_ids'], 'bag_ids')

        with self.counter.session(write=True) as connection:
            existing = self._load_group(connection, group_id)
            if existing is not None:
                if (set(sheet_ids) != {row['sheet_id'] for row in existing['sheets']}
                        or set(bag_ids) != {row['bag_id'] for row in existing['bags']}):
                    raise DeskError('group_id_conflict')
                return self._registration_view(existing)

            for sheet_id in sheet_ids:
                if connection.execute(
                    'SELECT 1 FROM bag_group_sheets WHERE sheet_id = ?', (sheet_id,)
                ).fetchone() is not None:
                    raise DeskError('bag_sheet_already_grouped', details={'sheet_id': sheet_id})
            for bag_id in bag_ids:
                if connection.execute(
                    'SELECT 1 FROM bag_group_bags WHERE bag_id = ?', (bag_id,)
                ).fetchone() is not None:
                    raise DeskError('bag_id_conflict', details={'bag_id': bag_id})

            job_id, release_id, facts = self._production_facts(sheet_ids)
            for sheet_id in sheet_ids:
                _, occurrences = facts[sheet_id]
                if len(occurrences) != len(PIECES) or {item.kind for item in occurrences} != set(PIECES):
                    raise DeskError('bag_pieces_not_ejected', details={'sheet_id': sheet_id})
                if self._has_intake(connection, sheet_id):
                    raise DeskError('bag_intake_exists', details={'sheet_id': sheet_id})

            connection.execute('''
                INSERT INTO bag_groups (group_id, job_id, release_id) VALUES (?, ?, ?)
            ''', (group_id, job_id, release_id))
            connection.executemany('''
                INSERT INTO bag_group_sheets (group_id, sheet_id, sheet_index) VALUES (?, ?, ?)
            ''', ((group_id, sheet_id, index) for index, sheet_id in enumerate(sheet_ids)))
            connection.executemany('''
                INSERT INTO bag_group_bags (group_id, bag_id, bag_index) VALUES (?, ?, ?)
            ''', ((group_id, bag_id, index) for index, bag_id in enumerate(bag_ids)))
            if checkpoint is not None:
                checkpoint('before_commit')
            loaded = self._load_group(connection, group_id)
        if checkpoint is not None:
            checkpoint('after_commit')
        return self._registration_view(loaded)

    @staticmethod
    def _has_intake(connection, sheet_id):
        return connection.execute('''
            SELECT 1 FROM intake_facts WHERE sheet_id = ? LIMIT 1
        ''', (sheet_id,)).fetchone() is not None

    def ensure_intake_allowed(self, connection, sheet_id):
        if connection.execute(
            'SELECT 1 FROM bag_group_sheets WHERE sheet_id = ?', (sheet_id,)
        ).fetchone() is not None:
            raise DeskError('bag_group_intake_blocked')

    # ------------------------------------------------------------------ proofs

    def add_proof(self, body, checkpoint=None):
        data = fields(body, ('proof_id', 'bag_id', 'occurrence_id'))
        request = BagProofRequest(**{
            name: identifier(data[name], name)
            for name in ('proof_id', 'bag_id', 'occurrence_id')
        })

        with self.counter.session(write=True) as connection:
            recorded = connection.execute(
                'SELECT * FROM bag_proofs WHERE proof_id = ?', (request.proof_id,)
            ).fetchone()
            if recorded is not None and (
                recorded['bag_id'] != request.bag_id
                or recorded['occurrence_id'] != request.occurrence_id
            ):
                raise DeskError('proof_id_conflict')

            bag_row = connection.execute('''
                SELECT b.* FROM bag_group_bags AS b WHERE b.bag_id = ?
            ''', (request.bag_id,)).fetchone()
            if bag_row is None:
                raise DeskError('unknown_bag', 404)
            loaded = self._load_group(connection, bag_row['group_id'])
            group = loaded['group']
            group_sheets = {row['sheet_id'] for row in loaded['sheets']}

            with self.production.session() as production_connection:
                evidence = resolve_output(production_connection, self.journal, request.occurrence_id)
            if evidence is None:
                raise DeskError('unknown_occurrence', 404)
            target_sheet = evidence.sheet_id
            if target_sheet not in group_sheets:
                raise DeskError('occurrence_outside_group')

            current = self._bag(loaded, request.bag_id)
            if current['attribution_sheet_id'] is not None:
                if current['attribution_sheet_id'] != target_sheet:
                    raise DeskError('attribution_conflict')
            else:
                owner = connection.execute('''
                    SELECT * FROM bag_group_bags
                    WHERE group_id = ? AND attribution_sheet_id = ?
                ''', (group['group_id'], target_sheet)).fetchone()
                if owner is not None:
                    raise DeskError('attribution_conflict')
                self._commit_attribution(connection, loaded, request.bag_id, target_sheet)
                connection.execute('''
                    UPDATE bag_groups SET basis_proof_id = ?, basis_bag_id = ?, basis_occurrence_id = ?
                    WHERE group_id = ?
                ''', (request.proof_id, request.bag_id, request.occurrence_id, group['group_id']))

            if recorded is None:
                connection.execute('''
                    INSERT INTO bag_proofs (proof_id, group_id, bag_id, occurrence_id)
                    VALUES (?, ?, ?, ?)
                ''', (request.proof_id, group['group_id'], request.bag_id, request.occurrence_id))
            if checkpoint is not None:
                checkpoint('before_commit')
            refreshed = self._load_group(connection, group['group_id'])
        if checkpoint is not None:
            checkpoint('after_commit')
        return {
            'proof_id': request.proof_id,
            'group_id': refreshed['group']['group_id'],
            'attributions': self._attributions_view(refreshed),
        }

    def _commit_attribution(self, connection, loaded, proven_bag_id, target_sheet):
        occurrences = {}
        with self.production.session() as production_connection:
            for sheet_row in loaded['sheets']:
                occurrences[sheet_row['sheet_id']] = {
                    item.kind: item.occurrence_id
                    for item in self.journal.read_occurrences(
                        production_connection, sheet_id=sheet_row['sheet_id']
                    )
                }
        other_sheet = next(
            sheet_id for sheet_id in occurrences if sheet_id != target_sheet
        )
        mapping = {proven_bag_id: target_sheet}
        for bag_row in loaded['bags']:
            if bag_row['bag_id'] != proven_bag_id:
                mapping[bag_row['bag_id']] = other_sheet
        for bag_id, sheet_id in mapping.items():
            ids = occurrences[sheet_id]
            connection.execute('''
                UPDATE bag_group_bags
                SET attribution_sheet_id = ?, art_occurrence_id = ?, card_occurrence_id = ?
                WHERE bag_id = ?
            ''', (sheet_id, ids['art'], ids['card'], bag_id))

    # ------------------------------------------------------------------ claims

    def _waiting_named_sheets(self, connection, loaded):
        placeholders = ','.join('?' for _ in loaded['sheets'])
        rows = connection.execute(f'''
            SELECT DISTINCT c.sheet_id FROM claims AS c
            LEFT JOIN bag_group_bags AS b
                ON b.group_id = ? AND b.attribution_sheet_id = c.sheet_id
            LEFT JOIN bag_receipts AS r ON r.bag_id = b.bag_id
            WHERE c.receipt_id IS NULL
              AND c.sheet_id IN ({placeholders})
              AND r.receipt_id IS NULL
        ''', [loaded['group']['group_id']] + [row['sheet_id'] for row in loaded['sheets']]).fetchall()
        return {row['sheet_id'] for row in rows}

    def _is_reserved(self, connection, loaded, bag_row):
        waiting_sheets = self._waiting_named_sheets(connection, loaded)
        if not waiting_sheets:
            return False
        attributed = bag_row['attribution_sheet_id']
        if attributed is None:
            return True
        return attributed in waiting_sheets

    def _release_texts(self, release_id):
        with self.production.session() as connection:
            release = self.releases.find(connection, release_id)
        if release is None:
            raise DeskError('unknown_release', 404)
        return {kind: {'text': release.pieces[kind].text} for kind in PIECES}

    def _issue_bag_receipt(self, connection, loaded, bag_row, claim_id):
        existing = connection.execute(
            'SELECT * FROM bag_receipts WHERE bag_id = ?', (bag_row['bag_id'],)
        ).fetchone()
        if existing is not None:
            return self._receipt(existing)
        group = loaded['group']
        package = {
            'group_id': group['group_id'],
            'bag_id': bag_row['bag_id'],
            'job_id': group['job_id'],
            'release_id': group['release_id'],
            'pieces': self._release_texts(group['release_id']),
            'origin_at_issue': {
                'candidate_sheet_ids': self._candidate_sheets(loaded, bag_row),
                'attribution': self._attribution(bag_row, group),
            },
        }
        receipt_id = f'PB-{bag_row["bag_id"]}'
        connection.execute('''
            INSERT INTO bag_receipts (bag_id, receipt_id, first_claim_id, issued_at, package_json)
            VALUES (?, ?, ?, ?, ?)
        ''', (
            bag_row['bag_id'], receipt_id, claim_id, self.clock(),
            json.dumps(package, ensure_ascii=False),
        ))
        return self._receipt(
            connection.execute(
                'SELECT * FROM bag_receipts WHERE bag_id = ?', (bag_row['bag_id'],)
            ).fetchone()
        )

    def _bag_claim_view(self, connection, claim_id, bag_id, receipt):
        if receipt is None:
            state = 'waiting'
        else:
            state = 'issued' if receipt['first_claim_id'] == claim_id else 'already_delivered'
        return {'claim_id': claim_id, 'bag_id': bag_id, 'state': state, 'receipt': receipt}

    def bag_claim(self, body, checkpoint=None):
        data = fields(body, ('claim_id', 'bag_id'))
        request = BagClaimRequest(**{
            name: identifier(data[name], name) for name in ('claim_id', 'bag_id')
        })

        with self.counter.session(write=True) as connection:
            if connection.execute(
                'SELECT 1 FROM claims WHERE claim_id = ?', (request.claim_id,)
            ).fetchone() is not None:
                raise DeskError('claim_id_conflict')

            bag_row = connection.execute(
                'SELECT * FROM bag_group_bags WHERE bag_id = ?', (request.bag_id,)
            ).fetchone()
            if bag_row is None:
                raise DeskError('unknown_bag', 404)
            loaded = self._load_group(connection, bag_row['group_id'])

            bound = connection.execute(
                'SELECT * FROM bag_claims WHERE claim_id = ?', (request.claim_id,)
            ).fetchone()
            if bound is not None and bound['bag_id'] != request.bag_id:
                raise DeskError('bag_claim_id_conflict')

            receipt = self._receipt_for_bag(connection, request.bag_id)
            if bound is None:
                if receipt is None and not self._is_reserved(connection, loaded, bag_row):
                    receipt = self._issue_bag_receipt(connection, loaded, bag_row, request.claim_id)
                connection.execute('''
                    INSERT INTO bag_claims (claim_id, bag_id, receipt_id)
                    VALUES (?, ?, ?)
                ''', (request.claim_id, request.bag_id, None if receipt is None else receipt['receipt_id']))
                status = 202 if receipt is None else 200
            elif bound['receipt_id'] is not None:
                receipt = self._receipt(connection.execute(
                    'SELECT * FROM bag_receipts WHERE receipt_id = ?', (bound['receipt_id'],)
                ).fetchone())
                status = 200
            else:
                # 待办重投：保护解除即首交，袋若已由具名入口交过则查回原首执。
                if receipt is None and not self._is_reserved(connection, loaded, bag_row):
                    receipt = self._issue_bag_receipt(connection, loaded, bag_row, request.claim_id)
                if receipt is not None:
                    connection.execute(
                        'UPDATE bag_claims SET receipt_id = ? WHERE claim_id = ?',
                        (receipt['receipt_id'], request.claim_id),
                    )
                status = 202 if receipt is None else 200
            if checkpoint is not None:
                checkpoint('before_commit')
            view = self._bag_claim_view(connection, request.claim_id, request.bag_id, receipt)
        if checkpoint is not None:
            checkpoint('after_commit')
        return status, view

    def read_bag_claim(self, claim_id):
        with self.counter.session() as connection:
            bound = connection.execute(
                'SELECT * FROM bag_claims WHERE claim_id = ?', (claim_id,)
            ).fetchone()
            if bound is None:
                raise DeskError('unknown_bag_claim', 404)
            receipt = None
            if bound['receipt_id'] is not None:
                receipt = self._receipt(connection.execute(
                    'SELECT * FROM bag_receipts WHERE receipt_id = ?', (bound['receipt_id'],)
                ).fetchone())
            return self._bag_claim_view(connection, claim_id, bound['bag_id'], receipt)

    # ----------------------------------------------------------- named claims

    def handle_named_claim(self, request, checkpoint=None):
        """组内原张走封袋口径；非组内原张返回 None 由普通首执流程办理。"""
        with self.counter.session(write=True) as connection:
            if connection.execute(
                'SELECT 1 FROM bag_claims WHERE claim_id = ?', (request.claim_id,)
            ).fetchone() is not None:
                raise DeskError('claim_id_conflict')

            loaded = self._group_for_sheet(connection, request.sheet_id)
            if loaded is None:
                return None

            existing = connection.execute(
                'SELECT * FROM claims WHERE claim_id = ?', (request.claim_id,)
            ).fetchone()
            if existing is not None and existing['sheet_id'] != request.sheet_id:
                raise DeskError('claim_id_conflict')
            if existing is None:
                connection.execute(
                    'INSERT INTO claims (claim_id, sheet_id) VALUES (?, ?)',
                    (request.claim_id, request.sheet_id),
                )

            bag_row = connection.execute('''
                SELECT * FROM bag_group_bags
                WHERE group_id = ? AND attribution_sheet_id = ?
            ''', (loaded['group']['group_id'], request.sheet_id)).fetchone()
            bag_id = None if bag_row is None else bag_row['bag_id']
            attribution = None if bag_row is None else self._attribution(
                bag_row, loaded['group']
            )
            receipt = None
            if bag_row is not None:
                receipt = self._receipt_for_bag(connection, bag_row['bag_id'])
                if receipt is None:
                    receipt = self._issue_bag_receipt(connection, loaded, bag_row, request.claim_id)
            if checkpoint is not None:
                checkpoint('before_commit')
            if receipt is None:
                result = {
                    'claim_id': request.claim_id,
                    'sheet_id': request.sheet_id,
                    'state': 'waiting',
                    'receipt': None,
                    'bag_id': bag_id,
                    'attribution': attribution,
                }
            else:
                state = 'issued' if receipt['first_claim_id'] == request.claim_id else 'already_delivered'
                result = {
                    'claim_id': request.claim_id,
                    'sheet_id': request.sheet_id,
                    'state': state,
                    'receipt': receipt,
                    'bag_id': bag_id,
                    'attribution': attribution,
                }
        if checkpoint is not None:
            checkpoint('after_commit')
        return result

    def read_named_claim(self, claim_id, sheet_id):
        with self.counter.session() as connection:
            loaded = self._group_for_sheet(connection, sheet_id)
            if loaded is None:
                return None
            bag_row = connection.execute('''
                SELECT * FROM bag_group_bags
                WHERE group_id = ? AND attribution_sheet_id = ?
            ''', (loaded['group']['group_id'], sheet_id)).fetchone()
            bag_id = None if bag_row is None else bag_row['bag_id']
            attribution = None if bag_row is None else self._attribution(
                bag_row, loaded['group']
            )
            receipt = None
            if bag_row is not None:
                receipt = self._receipt_for_bag(connection, bag_row['bag_id'])
            if receipt is None:
                return {
                    'claim_id': claim_id,
                    'sheet_id': sheet_id,
                    'state': 'waiting',
                    'receipt': None,
                    'bag_id': bag_id,
                    'attribution': attribution,
                }
            state = 'issued' if receipt['first_claim_id'] == claim_id else 'already_delivered'
            return {
                'claim_id': claim_id,
                'sheet_id': sheet_id,
                'state': state,
                'receipt': receipt,
                'bag_id': bag_id,
                'attribution': attribution,
            }

    # ------------------------------------------------------------------- views

    def read_group(self, group_id):
        with self.counter.session() as connection:
            loaded = self._load_group(connection, group_id)
            if loaded is None:
                raise DeskError('unknown_bag_group', 404)
            return self._group_view(connection, loaded)
