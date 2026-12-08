"""Ten-digit directory numbers, v2 cards and public directory lookups."""
import base64
import hashlib
import json
import sqlite3

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi.testclient import TestClient
import pytest

from astrbot_ex.core.chat.peer_relay import Mailbox, canonical, create_peer_app

PREFIX = '/api/v1/peer'


def b64(value):
    return base64.b64encode(value).decode()


def identity(name='Synthetic directory user', version=2, **extra):
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes_raw()
    card = {'v': version, 'id': hashlib.sha256(public).hexdigest(), 'name': name,
            'sign_key': b64(public),
            'box_key': b64(X25519PrivateKey.generate().public_key().public_bytes_raw()),
            'relay': 'https://relay.example'}
    if version == 2:
        card.update({k: v for k, v in extra.items() if v is not None})
    card['signature'] = b64(private.sign(canonical(card)))
    return private, card


def resign(person):
    private, card = person
    card = {k: v for k, v in card.items() if k != 'signature'}
    card['signature'] = b64(private.sign(canonical(card)))
    return private, card


def authenticate(client, person):
    private, card = person
    challenge = client.post(PREFIX + '/challenge', json={'id': card['id']}).json()
    proof = f"astrc-relay-auth-v1\n{challenge['challenge_id']}\n{challenge['challenge']}\n{card['id']}".encode()
    return client.post(PREFIX + '/session', json={
        'card': card, 'challenge_id': challenge['challenge_id'],
        'signature': b64(private.sign(proof))})


@pytest.fixture
def rig(tmp_path):
    store = Mailbox(tmp_path / 'relay.sqlite3')
    with TestClient(create_peer_app(store)) as client:
        yield store, client


def test_session_assigns_a_stable_ten_digit_number(rig):
    _, client = rig
    person = identity()
    first = authenticate(client, person)
    assert first.status_code == 200, first.text
    number = first.json()['uid']
    assert len(number) == 10 and number.isdigit()
    assert authenticate(client, person).json()['uid'] == number


def test_v2_card_carries_avatar_and_profile_into_the_directory(rig):
    _, client = rig
    avatar = b64(b'\xff\xd8\xff' + bytes(64))
    person = identity(avatar=avatar, bio='真人与 EX 都能被搜到', gender='f', region='大连',
                      birthday='03-14', homepage='https://example.org', status='在写代码')
    number = authenticate(client, person).json()['uid']
    found = client.get(PREFIX + '/directory/' + number)
    assert found.status_code == 200, found.text
    assert found.json()['uid'] == number
    assert found.json()['card']['avatar'] == avatar
    assert found.json()['card']['bio'] == '真人与 EX 都能被搜到'
    assert found.json()['card']['id'] == person[1]['id']


def test_directory_rejects_unknown_and_malformed_numbers(rig):
    _, client = rig
    assert client.get(PREFIX + '/directory/0000000001').status_code == 404
    assert client.get(PREFIX + '/directory/12345').status_code == 400
    assert client.get(PREFIX + '/directory/abcdefghij').status_code == 400


def test_batch_directory_returns_only_known_numbers(rig):
    _, client = rig
    first = authenticate(client, identity(name='甲')).json()['uid']
    second = authenticate(client, identity(name='乙')).json()['uid']
    response = client.post(PREFIX + '/directory', json={'uids': [first, '0000000009', second]})
    assert response.status_code == 200, response.text
    assert {item['uid'] for item in response.json()['items']} == {first, second}
    assert client.post(PREFIX + '/directory', json={'uids': ['bad']}).status_code == 400


def test_a_number_cannot_be_claimed_by_two_identities(rig):
    _, client = rig
    number = authenticate(client, identity(name='甲')).json()['uid']
    squatter = identity(name='乙', uid=number)
    response = authenticate(client, squatter)
    assert response.status_code == 409
    assert response.json()['error'] == 'uid_conflict'


def test_an_identity_cannot_switch_its_own_number(rig):
    _, client = rig
    person = identity(name='甲')
    number = authenticate(client, person).json()['uid']
    _, card = person
    card['uid'] = '0000000002'
    assert authenticate(client, resign((person[0], card))).status_code == 409
    card['uid'] = number
    assert authenticate(client, resign((person[0], card))).status_code == 200


def test_v2_cards_reject_oversized_avatars_and_unknown_fields(rig):
    _, client = rig
    big = identity(avatar=b64(b'\xff' * (16 * 1024 + 1)))
    assert authenticate(client, big).status_code == 400
    stranger = identity(nickname='unknown field')
    assert authenticate(client, stranger).status_code == 400


def test_legacy_v1_cards_still_register(rig):
    _, client = rig
    person = identity(version=1)
    response = authenticate(client, person)
    assert response.status_code == 200, response.text
    number = response.json()['uid']
    card = client.get(PREFIX + '/directory/' + number).json()['card']
    assert card['v'] == 1 and 'avatar' not in card


def test_identities_registered_before_the_revision_get_a_number(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    private, card = identity(version=1)
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE identities(id TEXT PRIMARY KEY, card TEXT NOT NULL);")
    db.execute('INSERT INTO identities VALUES (?,?)', (card['id'], canonical(card).decode()))
    db.commit()
    db.close()
    store = Mailbox(path)
    try:
        row = store.db.execute('SELECT uid FROM identities WHERE id=?', (card['id'],)).fetchone()
        assert row[0] and len(row[0]) == 10
    finally:
        store.close()


def test_friend_requests_accept_a_v2_sender_card(rig):
    store, client = rig
    recipient = identity(name='收件人')
    recipient_number = authenticate(client, recipient).json()['uid']
    sender = identity(name='发件人', bio='带资料的名片')
    headers = {'Authorization': 'Bearer ' + authenticate(client, sender).json()['access_token']}
    packet = {'v': 1, 'id': '6f9619ff-8b86-d011-b42d-00cf4fc964ff',
              'recipient': recipient[1]['id'], 'card': sender[1],
              'created_at': '2026-12-08T00:00:00Z', 'comment': '你好'}
    packet['signature'] = b64(sender[0].sign(canonical(packet)))
    assert client.post(PREFIX + '/friend-requests', json=packet, headers=headers).status_code == 201
    inbox = client.get(PREFIX + '/friend-requests', headers={
        'Authorization': 'Bearer ' + authenticate(client, recipient).json()['access_token']})
    assert inbox.json()['items'][0]['card']['bio'] == '带资料的名片'
    assert json.loads(store.db.execute('SELECT packet FROM friend_requests').fetchone()[0])['card']['v'] == 2
    assert recipient_number
