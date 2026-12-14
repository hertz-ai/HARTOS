"""A phone's banner and card say the whole ask, cut only where Firebase's size
limit makes it, and visibly.

Measured 2026-12-10 on central's relay log: three credential asks went out cut
mid-word at 240 characters ("...Bots > Tokens > Copy ", "...under Bot Tokens >
Create Ne", "...open the bot sett"), losing the steps that say where to get the
token.  The phone builds a closed app's card from the push alone.

The limit that is real: Firebase refuses a message over 4096 bytes, and the
relay carries the body four times (banner, data.body, response, notificationJson;
chatbot_pipeline confirmation.py).  A relayed consent push measured 1,901
characters with a 240-character body.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

# The Teams ask's reason as the agent wrote it (central log, 2026-12-10), with
# the steps the 240 cut dropped written out the way the other two read.
TEAMS = ("Teams Bot Token is needed for Teams agent. Token needed to authenticate "
         "the bot in your Teams channel Service: Microsoft Teams. Where to get it: "
         "Go to your Teams app, open the bot settings in the Developer Portal, "
         "choose your bot, then Client secrets > New client secret, and copy the "
         "value shown once.")


def _credential_push(reason):
    from integrations.social.consent_service import consent_prompt_push
    return consent_prompt_push({'user_id': '10202', 'agent_name': 'Teams agent',
                                'consent_type': 'credential', 'reason': reason}, 'r1')


def test_a_credential_ask_push_says_its_whole_reason():
    push = _credential_push(TEAMS)
    assert push['body'].endswith('copy the value shown once.'), push['body']
    assert push['data']['body'] == push['body']


def test_a_reason_too_long_for_firebase_is_cut_at_a_word_and_says_so():
    from core.fcm_sync import PUSH_BODY_MAX_BYTES
    push = _credential_push(TEAMS * 6)
    body = push['body']
    assert len(body.encode('utf-8')) <= PUSH_BODY_MAX_BYTES
    assert body.endswith('…')
    # cut where a word ends, not inside one
    assert body[:-1] == body[:-1].rstrip()
    assert body[:-1].split()[-1] in (TEAMS * 6).split()


def test_a_cut_in_another_script_stays_whole_characters():
    from core.fcm_sync import PUSH_BODY_MAX_BYTES, fit_push_body
    tamil = 'கடவுச்சொல் தேவை ' * 80
    cut = fit_push_body(tamil)
    assert len(cut.encode('utf-8')) <= PUSH_BODY_MAX_BYTES
    assert cut.endswith('…')
    cut.encode('utf-8').decode('utf-8')   # whole characters only


def test_text_that_fits_is_unchanged():
    from core.fcm_sync import fit_push_body
    assert fit_push_body('Agent Vijai asks for camera.') == 'Agent Vijai asks for camera.'
    assert fit_push_body('') == ''
    assert fit_push_body(None) == ''


def test_an_agents_question_push_says_the_whole_question():
    from integrations.agent_engine.person_ask import ask_push
    push = ask_push('a1', '10202', 'text', 'Teams agent asks', TEAMS)
    assert push['body'].endswith('copy the value shown once.'), push['body']
    assert push['data']['body'] == push['body']


def test_four_copies_of_the_longest_body_fit_firebase_with_the_measured_rest():
    """The arithmetic the limit stands on: 1,901 measured characters held three
    240-character copies in the data; the banner holds a fourth."""
    from core.fcm_sync import PUSH_BODY_MAX_BYTES
    rest_of_the_data = 1901 - 3 * 240
    title = 80
    assert rest_of_the_data + title + 4 * PUSH_BODY_MAX_BYTES <= 4096 - 512
