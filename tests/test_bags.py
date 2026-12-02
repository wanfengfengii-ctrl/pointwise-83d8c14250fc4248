from http.client import RemoteDisconnected

import bag_fixture
from tests.support import NEXT_TIME
from tests.support import DeskCase


class BagDeskCase(DeskCase):
    def seed(self):
        return bag_fixture.seed_pair(self.url)

    def register(self, group_id='G1', sheet_ids=('S1', 'S2'), bag_ids=('P', 'Q'), expected=200):
        return self.post('/bag-groups', {
            'group_id': group_id,
            'sheet_ids': list(sheet_ids),
            'bag_ids': list(bag_ids),
        }, expected)

    def proof(self, proof_id, bag_id, occurrence_id, expected=200):
        return self.post('/bag-proofs', {
            'proof_id': proof_id, 'bag_id': bag_id, 'occurrence_id': occurrence_id,
        }, expected)

    def bag_claim(self, claim_id, bag_id, expected=200):
        return self.post('/bag-claims', {'claim_id': claim_id, 'bag_id': bag_id}, expected)

    def named(self, claim_id, sheet_id, expected=200):
        return self.claim(claim_id, sheet_id, expected)

    def group(self, group_id='G1', expected=200):
        return self.get(f'/bag-groups/{group_id}', expected)

    def bag_claim_view(self, claim_id, expected=200):
        return self.get(f'/bag-claims/{claim_id}', expected)


class BagRegistrationTests(BagDeskCase):
    def test_registration_views_policy_candidates_and_attribution_slots(self):
        self.seed()
        registration = self.register()
        self.assertEqual(registration, {
            'group_id': 'G1', 'job_id': 'J1', 'release_id': 'R1',
            'sheet_ids': ['S1', 'S2'], 'bag_ids': ['P', 'Q'],
        })
        view = self.group()
        self.assertEqual(view['policy'], 'protect_named')
        self.assertEqual(set(view['bags']), {'P', 'Q'})
        for bag_id in ('P', 'Q'):
            self.assertEqual(view['bags'][bag_id], {
                'candidate_sheet_ids': ['S1', 'S2'],
                'attribution': None,
                'receipt_id': None,
            })

    def test_invalid_payloads_return_400(self):
        self.seed()
        for body in (
            {'group_id': 'G1', 'sheet_ids': ['S1'], 'bag_ids': ['P', 'Q']},
            {'group_id': 'G1', 'sheet_ids': ['S1', 'S1'], 'bag_ids': ['P', 'Q']},
            {'group_id': 'G1', 'sheet_ids': ['S1', 'S2'], 'bag_ids': ['P', 'P']},
            {'group_id': '-G1', 'sheet_ids': ['S1', 'S2'], 'bag_ids': ['P', 'Q']},
            {'group_id': 'G1', 'sheet_ids': 'S1', 'bag_ids': ['P', 'Q']},
            {'group_id': 'G1', 'sheet_ids': ['S1', 'S2']},
            {'group_id': 'G1', 'sheet_ids': ['S1', 'S2'], 'bag_ids': ['P', 'Q'], 'extra': 1},
        ):
            with self.subTest(body=body):
                self.post('/bag-groups', body, 400)

    def test_unknown_sheet_404_cross_job_and_not_ejected_409(self):
        self.seed()
        self.assertEqual(self.register(sheet_ids=('S1', 'SX'), expected=404)['error'], 'unknown_sheet')
        self.get('/bag-groups/G1', 404)
        # 同作业加一张缺联原张：四联未齐不可登记。
        self.post('/jobs', {'job_id': 'J3', 'release_id': 'R1', 'sheets': ['S3']}, 201)
        self.clamp('J3', 'S3', slot='L2')
        self.cut('C3', 'J3', 'S3')
        self.advance('C3', 'art')
        self.assertEqual(
            self.register('Gx', ('S1', 'S3'), ('R', 'T'), 409)['error'],
            'bag_sheet_job_conflict',
        )
        # 同作业三联：S1、S2 已齐，S3 缺卡，整组仍不可登记。
        self.post('/jobs', {'job_id': 'J9', 'release_id': 'R1', 'sheets': ['T1', 'T2', 'T3']}, 201)
        for sheet, action, slot in (('T1', 'D1', 'L4'), ('T2', 'D2', 'L5'), ('T3', 'D3', 'L6')):
            self.clamp('J9', sheet, slot=slot)
            self.cut(action, 'J9', sheet)
        for action, kind in (
            ('D1', 'art'), ('D1', 'card'), ('D2', 'art'), ('D2', 'card'), ('D3', 'art'),
        ):
            self.advance(action, kind)
        self.assertEqual(
            self.register('G2', ('T1', 'T3'), ('R', 'T'), 409)['error'],
            'bag_pieces_not_ejected',
        )
        self.assertEqual(
            self.register('G3', ('T1', 'T2'), ('U', 'V'))['job_id'],
            'J9',
        )

    def test_ordinary_intake_first_blocks_the_whole_group(self):
        self.seed()
        self.receive('I1', {'occurrence_id': 'art-1', 'sheet_id': 'S1', 'kind': 'art'})
        self.assertEqual(self.register(expected=409)['error'], 'bag_intake_exists')
        # 拒收账不记录封袋拦截。
        self.assertEqual(self.get('/rejections')['rejections'], [])

    def test_group_registration_blocks_piecewise_intake_without_facts(self):
        self.seed()
        self.register()
        blocked = self.receive(
            'I1', {'occurrence_id': 'art-1', 'sheet_id': 'S1', 'kind': 'art'}, expected=409
        )
        self.assertEqual(blocked['error'], 'bag_group_intake_blocked')
        # 原参重投仍是 409，且不产生有效实收或拒收。
        self.receive(
            'I1', {'occurrence_id': 'art-1', 'sheet_id': 'S1', 'kind': 'art'}, expected=409
        )
        self.assertEqual(self.intake_count(), 0)
        self.assertEqual(self.get('/rejections')['rejections'], [])
        pending = self.get('/sheets/S1/pending')
        self.assertEqual(pending['received']['missing'], ['art', 'card'])
        self.assertEqual(
            {piece['kind']: piece['state'] for piece in pending['pending']},
            {'art': 'awaiting_intake', 'card': 'awaiting_intake'},
        )

    def test_replay_and_binding_conflicts(self):
        self.seed()
        first = self.register()
        # 数组顺序无配对含义：同号同集合重投复领。
        again = self.register(sheet_ids=('S2', 'S1'), bag_ids=('Q', 'P'))
        self.assertEqual(again, first)
        self.assertEqual(self.register(bag_ids=('P', 'R'), expected=409)['error'], 'group_id_conflict')
        self.assertEqual(
            self.register('G2', ('S1', 'S2'), ('R', 'T'), 409)['error'],
            'bag_sheet_already_grouped',
        )


class BagProofTests(BagDeskCase):
    def test_one_proof_attributes_both_bags_and_freezes_first_basis(self):
        self.seed()
        self.register()
        result = self.proof('E1', 'P', 'card-1')
        self.assertEqual(result['proof_id'], 'E1')
        self.assertEqual(result['group_id'], 'G1')
        self.assertEqual(result['attributions']['P'], {
            'sheet_id': 'S2',
            'occurrence_ids': {'art': 'art-2', 'card': 'card-1'},
            'basis': {'proof_id': 'E1', 'bag_id': 'P', 'occurrence_id': 'card-1'},
        })
        self.assertEqual(result['attributions']['Q']['sheet_id'], 'S1')
        self.assertEqual(result['attributions']['Q']['occurrence_ids'], {
            'art': 'art-1', 'card': 'card-2',
        })
        view = self.group()
        self.assertEqual(view['bags']['P']['candidate_sheet_ids'], ['S2'])
        self.assertEqual(view['bags']['Q']['candidate_sheet_ids'], ['S1'])
        # 相符补报核回同一归属与首次依据。
        follow = self.proof('E2', 'Q', 'art-1')
        self.assertEqual(follow['attributions']['Q']['basis'], result['attributions']['Q']['basis'])

    def test_proof_conflicts_unknowns_and_replays(self):
        self.seed()
        self.register()
        self.assertEqual(self.proof('E0', 'Z', 'art-1', 404)['error'], 'unknown_bag')
        self.assertEqual(self.proof('E0', 'P', 'art-99', 404)['error'], 'unknown_occurrence')
        self.proof('E1', 'P', 'card-1')
        self.assertEqual(self.proof('E2', 'P', 'card-2', 409)['error'], 'attribution_conflict')
        self.assertEqual(
            self.proof('E1', 'Q', 'art-1', 409)['error'], 'proof_id_conflict'
        )
        # 同号原参重投成功。
        replayed = self.proof('E1', 'P', 'card-1')
        self.assertEqual(replayed['attributions']['P']['sheet_id'], 'S2')

    def test_proof_recovers_after_reply_loss_and_reopen(self):
        self.seed()
        self.register()
        self.desk.faults.arm('bag_proof', 'E1', 'before_commit')
        with self.assertRaises(RemoteDisconnected):
            self.proof('E1', 'P', 'card-1')
        self.reopen()
        self.assertIsNone(self.group()['bags']['P']['attribution'])
        self.proof('E1', 'P', 'card-1')
        self.assertEqual(self.group()['bags']['P']['attribution']['sheet_id'], 'S2')


class BagFirstClaimTests(BagDeskCase):
    def test_bag_can_lead_with_candidates_and_origin_freezes_at_issue(self):
        self.seed()
        self.register()
        issued = self.bag_claim('B1', 'P')
        self.assertEqual(issued['state'], 'issued')
        receipt = issued['receipt']
        self.assertEqual(receipt['receipt_id'], 'PB-P')
        self.assertEqual(receipt['first_claim_id'], 'B1')
        package = receipt['package']
        self.assertEqual(package['group_id'], 'G1')
        self.assertEqual(package['bag_id'], 'P')
        self.assertEqual(package['job_id'], 'J1')
        self.assertEqual(package['release_id'], 'R1')
        self.assertEqual(package['pieces'], {
            'art': {'text': '潮线'}, 'card': {'text': '作者 A'},
        })
        self.assertEqual(package['origin_at_issue'], {
            'candidate_sheet_ids': ['S1', 'S2'], 'attribution': None,
        })
        # 补证后原首执不变，查组显示新事实。
        self.proof('E1', 'P', 'card-1')
        replayed = self.bag_claim('B1', 'P')
        self.assertEqual(replayed['receipt'], receipt)
        self.assertEqual(self.bag_claim_view('B1')['receipt'], receipt)
        self.assertEqual(self.group()['bags']['P']['attribution']['sheet_id'], 'S2')
        self.assertEqual(
            self.bag_claim_view('B1')['receipt']['package']['origin_at_issue']['attribution'],
            None,
        )

    def test_each_bag_delivers_once_and_unknown_routes_404(self):
        self.seed()
        self.register()
        first = self.bag_claim('B1', 'P')
        second = self.bag_claim('B2', 'P')
        self.assertEqual(second['state'], 'already_delivered')
        self.assertEqual(second['receipt'], first['receipt'])
        self.bag_claim('B3', 'Q')
        self.assertEqual(self.group()['bags']['P']['receipt_id'], 'PB-P')
        self.assertEqual(self.group()['bags']['Q']['receipt_id'], 'PB-Q')
        self.bag_claim_view('missing', 404)
        self.get('/bag-groups/missing', 404)
        self.assertEqual(
            self.bag_claim('B4', 'Z', 404)['error'], 'unknown_bag'
        )

    def test_bound_claim_numbers_cannot_change_target_and_share_namespace(self):
        self.seed()
        self.register()
        self.bag_claim('B1', 'P')
        self.assertEqual(self.bag_claim('B1', 'Q', 409)['error'], 'bag_claim_id_conflict')
        self.assertEqual(self.named('B1', 'S1', 409)['error'], 'claim_id_conflict')
        self.named('N1', 'S1')
        self.assertEqual(self.bag_claim('N1', 'Q', 409)['error'], 'claim_id_conflict')


class ProtectNamedTests(BagDeskCase):
    def test_named_claim_registered_before_group_reserves_all_candidates(self):
        self.seed()
        early = self.named('N1', 'S1')
        self.assertEqual(early['state'], 'waiting')
        self.assertIsNone(early['receipt'])
        self.register()
        waiting = self.bag_claim('B1', 'P', 202)
        self.assertEqual(waiting['state'], 'waiting')
        self.assertIsNone(waiting['receipt'])
        # 查询不交件，待办以同参 POST 续办。
        self.assertEqual(self.bag_claim_view('B1')['state'], 'waiting')
        self.proof('E1', 'P', 'card-2')  # P 属 S1，Q 属 S2
        # P 仍为 S1 的具名待领保留；Q 没有具名冲突，可先交。
        self.assertEqual(self.bag_claim('B1', 'P', 202)['state'], 'waiting')
        q_receipt = self.bag_claim('B2', 'Q')['receipt']
        self.assertEqual(q_receipt['receipt_id'], 'PB-Q')
        # 具名入口兑现保留袋，首执归具名号。
        delivered = self.named('N1', 'S1')
        self.assertEqual(delivered['state'], 'issued')
        self.assertEqual(delivered['bag_id'], 'P')
        self.assertEqual(delivered['receipt']['first_claim_id'], 'N1')
        self.assertEqual(delivered['attribution']['sheet_id'], 'S1')
        # 袋领随后查回同一次实交。
        after = self.bag_claim('B1', 'P')
        self.assertEqual(after['state'], 'already_delivered')
        self.assertEqual(after['receipt'], delivered['receipt'])

    def test_proof_releases_non_matching_bag_from_reservation(self):
        self.seed()
        self.named('N1', 'S1')
        self.register()
        self.bag_claim('B1', 'P', 202)
        # P 核实为 S2：具名待领只保留对应的 Q，P 随即可以交。
        self.proof('E1', 'P', 'card-1')
        issued = self.bag_claim('B1', 'P')
        self.assertEqual(issued['state'], 'issued')
        self.assertEqual(issued['receipt']['package']['origin_at_issue']['candidate_sheet_ids'], ['S2'])
        self.assertEqual(self.group()['bags']['Q']['receipt_id'], None)

    def test_named_claim_opened_after_registration_is_protected_the_same_way(self):
        self.seed()
        self.register()
        self.named('N1', 'S2')
        self.assertEqual(self.bag_claim('B1', 'P', 202)['state'], 'waiting')
        self.proof('E1', 'P', 'card-2')  # P 属 S1，与 S2 待领无关
        self.assertEqual(self.bag_claim('B1', 'P')['state'], 'issued')

    def test_named_claims_keep_envelope_and_replay_through_reopen(self):
        self.seed()
        self.register()
        waiting = self.named('N1', 'S1')
        self.assertEqual(waiting['bag_id'], None)
        self.assertEqual(waiting['attribution'], None)
        self.proof('E1', 'Q', 'art-1')  # Q 属 S1
        view = self.get('/claims/N1')
        self.assertEqual(view['state'], 'waiting')
        self.assertEqual(view['bag_id'], 'Q')
        self.assertEqual(view['attribution']['sheet_id'], 'S1')
        self.reopen(NEXT_TIME)
        delivered = self.named('N1', 'S1')
        self.assertEqual(delivered['state'], 'issued')
        self.assertEqual(delivered['receipt']['issued_at'], NEXT_TIME)
        self.assertEqual(delivered['receipt']['package']['pieces']['card']['text'], '作者 A')
        # 同张另一具名号查回原首执。
        other = self.named('N2', 'S1')
        self.assertEqual(other['state'], 'already_delivered')
        self.assertEqual(other['receipt'], delivered['receipt'])
        self.assertEqual(self.get('/claims/N2'), other)


class BagPersistenceTests(BagDeskCase):
    def test_full_state_and_lost_responses_survive_reopen(self):
        self.seed()
        self.register()
        self.desk.faults.arm('bag_claim', 'B1', 'after_commit')
        with self.assertRaises(RemoteDisconnected):
            self.bag_claim('B1', 'P')
        self.reopen()
        committed = self.bag_claim_view('B1')
        self.assertEqual(committed['state'], 'issued')
        self.proof('E1', 'P', 'card-1')
        self.reopen()
        view = self.group()
        self.assertEqual(view['policy'], 'protect_named')
        self.assertEqual(view['bags']['P']['attribution']['sheet_id'], 'S2')
        self.assertEqual(view['bags']['P']['receipt_id'], 'PB-P')
        self.assertEqual(self.bag_claim('B1', 'P')['receipt'], committed['receipt'])
        self.assertEqual(
            self.group()['bags']['P']['attribution']['basis'],
            {'proof_id': 'E1', 'bag_id': 'P', 'occurrence_id': 'card-1'},
        )

    def test_ordinary_sheets_and_claims_still_follow_original_rules(self):
        self.seed()
        self.register()
        # 组外没有其他张：用普通逐联流程另起一张单联作业验证旧流程未受影响。
        self.release('R2', '作者 B')
        self.load('J2', 'R2', ('S3',))
        self.clamp('J2', 'S3', slot='L2')
        self.cut('C3', 'J2', 'S3')
        art = self.advance('C3', 'art')
        card = self.advance('C3', 'card')
        self.receive('I-art3', art)
        self.receive('I-card3', card)
        issued = self.claim('Q3', 'S3')
        self.assertEqual(issued['state'], 'issued')
        self.assertNotIn('bag_id', issued)
        self.assertEqual(issued['receipt']['receipt_id'], 'P-S3')
        self.assertEqual(self.get('/claims/Q3'), issued)
        # 旧首执与封袋首执号互不冲突。
        self.bag_claim('B1', 'P')
        self.assertEqual(self.bag_claim_view('B1')['receipt']['receipt_id'], 'PB-P')
