"""A file an agent shows beside its reply reaches the person on their channel too.

The /chat reply lists the turn's files as ``media`` (_chat_reply,
core.chat_attachments.take_outbound).  The desktop page draws them; a channel
turn read the words alone, so on WhatsApp or Discord the picture never came.

The files become attachments on the message's own channel by the [[MEDIA:]]
marker the registry already turns into one, written here from the store's
record for that person and not by a model.

The words are never the price of a file: a channel that refuses the file
(WhatsApp's gateway answers 413 over 5 MB of request) gets the words alone.

The store, the channel handler, self-chat and the registry are the real ones on
a throwaway data folder; only the /chat post and the channel's wire are faked.
"""
import asyncio
import hashlib
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from integrations.channels.base import Message, SendResult
from integrations.channels.registry import ChannelRegistry
from tests.unit.test_channel_inbound_contract import _bare_integration
from tests.unit.test_declined_message_is_silent import _Adapter

USER, AGENT = '1', '990019'
PNG = b'\x89PNG the receipt'


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A throwaway data folder with one picture a tool wrote in uploads/."""
    from core import user_file_store as ufs
    monkeypatch.setattr('core.platform_paths.get_data_dir', lambda: str(tmp_path))
    monkeypatch.setattr(ufs, '_STORE', ufs.UserFileStore(
        str(tmp_path / 'user_files'), disk_free=lambda _p: 1 << 40))
    (tmp_path / 'uploads').mkdir()
    (tmp_path / 'uploads' / 'receipt.png').write_bytes(PNG)
    return tmp_path


def _shown_to(user_id):
    """The reply ``media`` of a turn in which an agent showed ``user_id`` the picture."""
    from hartos.helper import media_items_for
    [item] = media_items_for(user_id, [{'type': 'image', 'url': '/uploads/receipt.png'}],
                             prompt_id=AGENT, request_id='turn-1')
    return [item]


class _Wire(_Adapter):
    """A started channel whose wire records what it is given.  It refuses a
    message with a file when ``takes_files`` is False, and every message when
    ``takes_words`` is False too, as a closed connection does."""

    def __init__(self, takes_files=True, takes_words=True):
        super().__init__()
        self.sent, self.takes_files, self.takes_words = [], takes_files, takes_words

    async def send_message(self, chat_id, text, reply_to=None, media=None, buttons=None):
        self.sent.append((text, media))
        if not (self.takes_files if media else self.takes_words):
            return SendResult(success=False, error='request entity too large')
        return SendResult(success=True, message_id='1')


def _by_the_channel(wire, body):
    """One message through the real handler and registry, /chat answering ``body``."""
    fi, registry = _bare_integration(), ChannelRegistry()
    registry.register(wire)
    registry.set_agent_handler(fi._handle_message)

    async def _run():
        await wire.start()
        await registry._route_to_agent(Message(
            id='m1', channel='discord', sender_id='s1', chat_id='c1', text='receipt please'))

    with patch('integrations.channels.flask_integration.pooled_post',
               lambda *a, **k: Mock(status_code=200, json=lambda: body, text='')):
        asyncio.run(_run())
    return fi


def _by_the_owners_self_chat(wire, body):
    """The owner's note to themselves, answered in its own thread."""
    from integrations.channels.self_chat import SelfChatHandler
    registry = ChannelRegistry()
    registry.register(wire)
    asyncio.run(wire.start())
    handler = SelfChatHandler(
        agent_api_url='http://test-local/chat', owner_user_id=USER, owner_prompt_id=AGENT,
        device_id='d', session_manager=MagicMock(), response_router=MagicMock(),
        registry=registry, get_loop=lambda: None)
    note = Mock(channel='discord', sender_id='s', sender_name='Owner', chat_id='c1',
                is_group=False, content='receipt please', id='m1')
    with patch('integrations.channels.self_chat.pooled_post',
               lambda *a, **k: Mock(status_code=200, json=lambda: body)), \
            patch.object(handler, '_persist_note'):
        assert handler.handle(note, None) == body['response'], 'the caller gets the words'


EITHER_WAY = pytest.mark.parametrize('answer', [_by_the_channel, _by_the_owners_self_chat])


@EITHER_WAY
def test_the_picture_goes_out_on_the_messages_own_channel(desk, answer):
    wire, media = _Wire(), _shown_to(USER)

    answer(wire, {'response': 'Here is the receipt.', 'media': media})

    [(text, files)] = wire.sent
    assert text == 'Here is the receipt.', 'the person reads words, never a marker'
    [attachment] = files or [None]
    assert attachment is not None, 'the picture on the reply was not sent'
    assert attachment.mime_type == 'image/png'
    with open(attachment.file_path, 'rb') as f:
        assert hashlib.sha256(f.read()).hexdigest() == media[0]['xid']


def test_their_other_channels_and_their_log_get_the_words_alone(desk):
    fi = _by_the_channel(_Wire(), {'response': 'Here is the receipt.', 'media': _shown_to(USER)})

    assert fi._response_router.route_response.call_args.kwargs['response_text'] == \
        'Here is the receipt.'


@EITHER_WAY
def test_a_file_the_person_does_not_hold_is_not_sent(desk, answer):
    """The reply names a file; the store's record for THIS person decides."""
    wire = _Wire()

    answer(wire, {'response': 'Here you go.', 'media': [
        *_shown_to('someone-else'), {'kind': 'image'}, 'not an item']})

    assert wire.sent == [('Here you go.', None)]


@EITHER_WAY
@pytest.mark.parametrize('media', [{}, {'media': None}, {'media': []}, {'media': 'x'}],
                         ids=['absent', 'null', 'empty', 'not-a-list'])
def test_a_reply_with_no_files_is_unchanged(desk, answer, media):
    wire = _Wire()
    answer(wire, {'response': 'pong', **media})
    assert wire.sent == [('pong', None)]


@EITHER_WAY
def test_a_refused_file_never_costs_the_words(desk, answer):
    wire = _Wire(takes_files=False)

    answer(wire, {'response': 'Here is the receipt.', 'media': _shown_to(USER)})

    (first, files), *rest = wire.sent
    assert first == 'Here is the receipt.' and files, 'the file was offered first'
    assert rest == [('Here is the receipt.', None)], 'then the words alone, once'


@EITHER_WAY
def test_a_refused_reply_with_no_file_is_not_sent_again(desk, answer):
    wire = _Wire(takes_words=False)
    answer(wire, {'response': 'pong'})
    assert wire.sent == [('pong', None)]


# Two adapters said "sent" for a message whose words they had dropped.

class _Posts:
    """An aiohttp session whose JSON posts are recorded.  A post ``refuses``
    is true of gets the service's own error."""

    def __init__(self, ok, refused=None, refuses=lambda payload: False):
        self.payloads, self._ok, self._refused, self._refuses = [], ok, refused, refuses

    def post(self, url, json=None, data=None, headers=None):
        if json is not None:
            self.payloads.append(json)
        body = self._refused if json is not None and self._refuses(json) else self._ok
        response = MagicMock()
        response.__aenter__ = AsyncMock(return_value=Mock(json=AsyncMock(return_value=body)))
        response.__aexit__ = AsyncMock(return_value=False)
        return response


def _wechat():
    """WeChat takes the file itself, and its picture message has no caption."""
    from integrations.channels.extensions.wechat_adapter import WeChatAdapter, WeChatConfig
    adapter = WeChatAdapter(WeChatConfig())
    adapter._access_token, adapter._token_expires_at = 't', float('inf')
    adapter._session = _Posts({'errcode': 0, 'media_id': 'm1'})
    return adapter, lambda p: p.get('text', {}).get('content')


def _zalo():
    """Zalo fetches a picture by its address; a file on this desktop has none."""
    from integrations.channels.extensions.zalo_adapter import ZaloAdapter, ZaloConfig
    adapter = ZaloAdapter(ZaloConfig())
    adapter._session = _Posts({'error': 0}, {'error': -1, 'message': 'no such address'},
                              refuses=lambda p: 'attachment' in p['message'])
    return adapter, lambda p: p.get('message', {}).get('text')


@pytest.mark.parametrize('channel, file_arrives', [(_wechat, True), (_zalo, False)])
@pytest.mark.parametrize('name', ['receipt.png', 'reel.mp4'])
def test_the_words_arrive_where_a_file_has_no_caption(desk, channel, file_arrives, name):
    pytest.importorskip('aiohttp')
    adapter, words_of = channel()
    path = desk / 'uploads' / name
    path.write_bytes(PNG)
    registry = ChannelRegistry()
    registry.register(adapter)
    registry.set_agent_handler(lambda _m: f'Here it is.\n[[MEDIA:{path}]]')

    asyncio.run(registry._route_to_agent(Message(
        id='m1', channel=adapter.name, sender_id='s1', chat_id='c1', text='receipt please')))

    posts = adapter._session.payloads
    assert [w for w in map(words_of, posts) if w] == ['Here it is.'], posts
    if file_arrives:
        assert any('m1' in str(p) for p in posts), f'the file went too: {posts}'
