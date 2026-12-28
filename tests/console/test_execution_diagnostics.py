import asyncio
import json
from spark_console.execution_diagnostics import structural_evidence, encode, decode


def test_diagnostic_evidence_discards_text_input_values_and_urls():
    class Page:
        async def evaluate(self,script):
            assert 'innerText' not in script and '.value' not in script
            return {'editor':True,'password':False,'challenge':True,'dom_ready':True,
                    'cookie':'secret','url':'private','editor_value':'password'}
    value=asyncio.run(structural_evidence(Page()))
    assert value=={'editor':True,'password':False,'challenge':True,'dom_ready':True}
    assert json.loads(encode({**value,'arbitrary':'private'}))==value
    assert decode('{"editor":true,"cookie":"secret"}')=={'editor':True}
    assert decode('broken-json')=={}


def test_sticker_diagnostics_fit_event_detail_and_exclude_private_values():
    facts = {
        'ambiguous_media': True, 'dom_ready': True, 'editor': True, 'password': False,
        'challenge': False, 'sticker_peak': 99, 'sticker_last': 1,
        'sticker_conflict': 'multiple_clients',
        'sticker_states': ['overlap', 'settling', 'pending', 'conflict'],
    }
    encoded = encode({**facts, 'client': 'private', 'messageId': 'private',
                      'sticker_states': ['private', *facts['sticker_states']]})
    assert len(encoded) <= 240 and 'private' not in encoded
    assert decode(encoded) == facts
    assert decode(encode({'sticker_last': True, 'sticker_peak': 12345,
                          'sticker_conflict': ['bad'], 'sticker_states': [[], 'private', {}]})) == {}
    assert decode('{"sticker_conflict":"chat text","sticker_states":"private"}') == {}
    oversized = encode({**facts, 'click_uncertain': True, 'not_armed': True, 'no_new_media': True,
                        'no_outgoing_media': True, 'pending_row': True})
    assert len(oversized) <= 240 and decode(oversized)['sticker_conflict'] == 'multiple_clients'
    assert decode(encode({'sticker_peak': -1, 'sticker_last': 0})) == {'sticker_last': 0}


def test_zero_candidate_diagnostics_keep_existing_flags_and_exclude_identifiers():
    facts = {
        'sticker_peak': 0, 'sticker_last': 0, 'sticker_states': ['waiting'],
        'list_replaced': True, 'dom_ready': True, 'editor': True, 'password': False,
        'challenge': False, 'sticker_raw': 99, 'sticker_filter': 'anchor_missing',
    }
    encoded = encode({**facts, 'client': 'private', 'messageId': 'private'})
    assert len(encoded) <= 240 and 'private' not in encoded
    assert decode(encoded) == facts
    for value in (-1, 100, 'private', True, {}, []):
        assert decode(encode({'sticker_raw': value, 'sticker_filter': value})) == {}
    crowded = {**facts, 'sticker_states': ['overlap', 'settling', 'pending', 'conflict'],
               'sticker_conflict': 'multiple_clients'}
    compact = decode(encode(crowded))
    assert compact['challenge'] is False and compact['password'] is False
    assert compact['sticker_conflict'] == 'multiple_clients'


def test_classified_sticker_counts_are_bounded_and_fit_conflict_events():
    facts = dict(sticker_peak=5, sticker_last=5, sticker_exact=2, sticker_conflict='multiple_ids',
                 sticker_states=['waiting', 'conflict'], ambiguous_media=True,
                 dom_ready=True, editor=True, password=False, challenge=False)
    encoded = encode(dict(facts, message_id='private', target='private'))
    assert len(encoded) <= 240 and 'private' not in encoded and decode(encoded) == facts
    for invalid in [True, 1.5, 'private', [], {}, -1, 100]:
        assert decode(encode({'sticker_exact':invalid})) == {}
    assert decode(encode({'sticker_exact':0})) == {'sticker_exact':0}


def test_multi_reason_sticker_diagnostics_fit_complete_event():
    from spark_console.execution_diagnostics import _STATS, _FLAGS
    facts = dict(sticker_peak=99, sticker_last=99, sticker_raw=99, sticker_exact=99,
                 sticker_ack='unavailable', sticker_conflict='multiple_clients',
                 sticker_states=['conflict'] * 4, sticker_filter='anchor_missing',
                 sticker_stats=dict.fromkeys(_STATS, 99), **dict.fromkeys(_FLAGS, True))
    encoded = encode(facts)
    assert len(encoded) <= 240 and decode(encoded) == facts
    assert decode(encode({'sticker_ack': 'private', 'sticker_stats': {'private': 1, 'self': True}})) == {}
    assert decode('{"v1": [1]}') == {}
