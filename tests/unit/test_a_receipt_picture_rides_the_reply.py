"""A picture generate_receipt drew reaches the person with the agent's reply.

Live on build #52 (2026-12-16, turn msg_1797403308246_h94r): the tool drew the
receipt and handed the model a [[MEDIA:<path>]] marker to pass on.  The model's
next message left the marker out and said the picture was sent; a later one gave
the person a storage.googleapis.com link it had made up.  So the tool puts its
picture in the turn's outbox itself, and the reply carries it as ``media``
(_chat_reply, core.chat_attachments.take_outbound; that half is pinned by
test_chat_reply_carries_media.py), whatever the model writes.

A channel turn reads the same reply (test_a_channel_reply_carries_its_files.py).

The store and the tool are the real ones on a throwaway data folder.
"""
import hashlib
import json
import re
import time
from unittest.mock import Mock

import pytest

from core.agent_tools import build_core_tool_closures
from core.chat_attachments import take_outbound
from core.llm_outbound_logger import request_id_context

USER, AGENT = '1', '990019'


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A throwaway data folder: uploads/, the person's file store, and the
    receipt tool of one session whose newest recorded turn is 'turn-newest'."""
    pytest.importorskip('PIL')
    from PIL import ImageFont
    from core import user_file_store as ufs
    # Drawn for real, in Pillow's built-in font.  The test environment's
    # Pillow (9.5.0 on Python 3.12) dies inside FreeType on the TrueType ones:
    # 20 of 20 processes, 2026-12-16.  The app ships 12.1.1, which does not.
    monkeypatch.setattr('integrations.service_tools.receipt_image._font_cached',
                        lambda size, bold=False: ImageFont.load_default())
    monkeypatch.setattr('core.platform_paths.get_data_dir', lambda: str(tmp_path))
    monkeypatch.setattr(ufs, '_STORE', ufs.UserFileStore(
        str(tmp_path / 'user_files'), disk_free=lambda _p: 1 << 40))
    tools = build_core_tool_closures({
        'user_id': USER, 'prompt_id': AGENT, 'agent_data': {}, 'helper_fun': Mock(),
        'user_prompt': f'{USER}_{AGENT}',
        'request_id_list': {f'{USER}_{AGENT}': 'turn-newest'},
        'recent_file_id': None, 'scheduler': None,
        'send_message_to_user1': lambda *a, **k: None,
        'retrieve_json': json.loads, 'strip_json_values': lambda d: d,
        'save_conversation_db': lambda *a, **k: None})
    receipt = next(func for name, _desc, func in tools if name == 'generate_receipt')

    def make(turn, service='Bridal makeup'):
        with request_id_context(turn):
            return receipt(service=service, amount='12000', advance='5000',
                           event_timing='7pm', client_name='Meena', render='image')

    return Mock(make=make, store=ufs._STORE, root=tmp_path)


def _bytes_behind(item):
    from integrations.learning.book_pipeline import resolve_upload_url
    path = resolve_upload_url(item['url'])
    assert path is not None, f"nothing is behind {item['url']!r}"
    return path.read_bytes()


class TestTheReplyCarriesThePicture:

    def test_the_turns_reply_has_it_whatever_the_model_writes(self, desk):
        desk.make('turn-1')

        [item] = take_outbound(USER, AGENT, 'turn-1')
        assert item['kind'] == 'image' and item['mime'] == 'image/png'
        drawn = _bytes_behind(item)
        assert drawn.startswith(b'\x89PNG')
        assert item['xid'] == hashlib.sha256(drawn).hexdigest()

    def test_the_model_is_given_no_path_to_copy(self, desk):
        """What it left out or made up live was an address, so it gets none."""
        said = desk.make('turn-1')

        assert 'Bridal makeup' in said and '7,000' in said, 'the receipt in words'
        for address in ('[[MEDIA', '/uploads/', '.png', str(desk.root)):
            assert address not in said, f'{address!r} is in the answer: {said!r}'

    def test_it_is_on_the_turn_that_drew_it_not_the_sessions_newest(self, desk):
        """Two turns of one agent can run at once (#183), and the session's
        list names only the newest."""
        desk.make('turn-1')

        assert take_outbound(USER, AGENT, 'turn-newest') == []
        assert len(take_outbound(USER, AGENT, 'turn-1')) == 1

    def test_two_receipts_of_one_second_are_two_files_nobody_can_guess(self, desk, monkeypatch):
        """The desktop serves uploads/ to everyone signed in on it."""
        monkeypatch.setattr(time, 'strftime', lambda *_a: 'R20261216-122500')
        desk.make('turn-1', service='Bridal makeup')
        desk.make('turn-1', service='Hair')

        items = take_outbound(USER, AGENT, 'turn-1')
        assert len({i['url'] for i in items}) == 2
        assert len({_bytes_behind(i) for i in items}) == 2
        for item in items:
            assert re.search(r'_[0-9a-f]{12}\.png$', item['url']), item['url']

    def test_a_run_with_no_reply_is_told_how_to_show_it(self, desk):
        """A scheduled run has no /chat reply.  Its message carries files by
        the ``media`` key every prompt shows (response_format_template), and
        media_items_for takes a /uploads path a tool gave."""
        from hartos.helper import MEDIA_REPLY_KEY, media_items_for
        said = desk.make('')

        url = re.search(r'/uploads/receipts/\S+?\.png', said)
        assert url and f'"{MEDIA_REPLY_KEY}"' in said, said
        [item] = media_items_for(USER, [{'type': 'image', 'url': url.group(0)}],
                                 prompt_id=AGENT, request_id='r')
        assert _bytes_behind(item).startswith(b'\x89PNG')

    def test_a_full_disk_is_said_and_costs_only_the_picture(self, desk, monkeypatch):
        def full(*_a, **_k):
            raise OSError(28, 'No space left on device')
        monkeypatch.setattr(desk.store, 'offer_to_device', full)

        said = desk.make('turn-1')

        assert 'Bridal makeup' in said
        assert 'could not' in said, f'the model is not told the picture is missing: {said!r}'
        assert take_outbound(USER, AGENT, 'turn-1') == []
