"""The EX bot can rename itself and replace its avatar from the backend."""
import base64
import json

import httpx
import pytest

from astrbot_ex.core.chat.lifecycle import ChatLifecycle
from astrbot_ex.core.chat.models import ChatError
from astrbot_ex.core.chat.onebot11.actions import ActionDispatcher
from astrbot_ex.core.chat.peer_account import PeerAccount, PeerRelayClient
from astrbot_ex.core.chat.peer_identity import PeerIdentity
from astrbot_ex.core.chat.peer_relay import Mailbox, canonical, create_peer_app
from astrbot_ex.core.chat.repository import ChatRepository
from astrbot_ex.core.chat.service import ChatService

RELAY = 'http://127.0.0.1:8781'
AVATAR = base64.b64encode(b'\xff\xd8\xff' + bytes(256)).decode()


def setup(tmp_path):
    store = Mailbox(tmp_path/'relay.sqlite3')
    app = create_peer_app(store, allow_loopback=True)
    repo = ChatRepository(tmp_path/'chat.sqlite3')
    service = ChatService(repo)
    bot = int(service.create_user('bot', 'synthetic-bot-password', 'EX 测试 bot', 'bot')['user_id'])
    def client():
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), follow_redirects=False)
    account = PeerAccount(service, bot, tmp_path, RELAY, 'EX 测试 bot', auto_accept=True, allow_loopback=True, client=client())
    service.peer_account = account
    return store, repo, service, account


def directory(store, number):
    row = store.db.execute('SELECT card FROM identities WHERE uid=?', (number,)).fetchone()
    return json.loads(row[0]) if row else None


def test_sync_publishes_a_directory_number_and_avatar(tmp_path):
    async def run():
        store, repo, service, account = setup(tmp_path)
        try:
            await account.sync_once()
            assert len(account.identity.uid) == 10 and account.identity.uid.isdigit()
            assert directory(store, account.identity.uid)['id'] == account.identity.id
            account.update_profile({'avatar': AVATAR, 'bio': 'EX 自己的签名'})
            await account.sync_once()
            card = directory(store, account.identity.uid)
            assert card['v'] == 2 and card['avatar'] == AVATAR and card['bio'] == 'EX 自己的签名'
        finally:
            await account.client.close()
            repo.close()
    import asyncio
    asyncio.run(run())


def test_profile_changes_are_signed_and_bounded(tmp_path):
    async def run():
        store, repo, service, account = setup(tmp_path)
        try:
            await account.sync_once()
            before = account.identity.card(RELAY)
            account.update_profile({'name': '新的 EX 名字', 'status': '正在待命'})
            after = account.identity.card(RELAY)
            assert after['name'] == '新的 EX 名字' and after['status'] == '正在待命'
            assert after['signature'] != before['signature']
            for bad in ({'bio': 'x' * 121}, {'gender': 'x'}, {'birthday': '13-40'},
                        {'homepage': 'http://example.org'}, {'avatar': 'not base64'},
                        {'unknown': 'field'}):
                with pytest.raises(ChatError):
                    account.update_profile(bad)
        finally:
            await account.client.close()
            repo.close()
    import asyncio
    asyncio.run(run())


def test_onebot_action_sets_the_profile(tmp_path):
    async def run():
        store, repo, service, account = setup(tmp_path)
        try:
            await account.sync_once()
            dispatcher = ActionDispatcher(service, account.bot_id)
            result = dispatcher.dispatch({'action': 'set_self_profile',
                                          'params': {'name': 'OneBot 改的名字', 'avatar': AVATAR}})
            assert result['status'] == 'ok', result
            assert result['data']['name'] == 'OneBot 改的名字'
            assert result['data']['profile']['avatar'] == AVATAR
            empty = dispatcher.dispatch({'action': 'set_self_profile', 'params': {}})
            assert empty['retcode'] == 1400
        finally:
            await account.client.close()
            repo.close()
    import asyncio
    asyncio.run(run())


def test_api_changed_name_survives_a_restart(tmp_path):
    lifecycle = ChatLifecycle(tmp_path, peer_relay='https://relay.example', peer_name='部署环境里的名字')
    try:
        assert lifecycle.peer_account.identity.name == '部署环境里的名字'
        lifecycle.peer_account.update_profile({'name': '后端改过的名字'})
    finally:
        lifecycle.repository.close()
    again = ChatLifecycle(tmp_path, peer_relay='https://relay.example', peer_name='部署环境里的名字')
    try:
        assert again.peer_account.identity.name == '后端改过的名字'
    finally:
        again.repository.close()


def test_contact_cards_refresh_from_the_directory(tmp_path):
    async def run():
        store, repo, service, account = setup(tmp_path)
        human_identity = PeerIdentity.load_or_create(tmp_path/'human.json', '真人甲')
        human = PeerRelayClient(human_identity, RELAY, allow_loopback=True,
                                client=httpx.AsyncClient(transport=httpx.ASGITransport(app=create_peer_app(store, allow_loopback=True)), follow_redirects=False))
        try:
            await account.sync_once()
            human_identity.uid = ''
            await human.authenticate(RELAY)
            request = human.identity.friend_request(RELAY, account.identity.id)
            await human.request(RELAY, '/friend-requests', 'POST', request)
            await account.sync_once()
            human_identity.update(profile={'bio': '改了签名'})
            human.tokens.clear()
            await human.authenticate(RELAY)
            await account.refresh_contacts()
            contact = account.contacts()[0]
            assert json.loads(contact['card'])['bio'] == '改了签名'
        finally:
            await human.close()
            await account.client.close()
            repo.close()
    import asyncio
    asyncio.run(run())
