"""v61 gives the camera and screen Nos already on a desktop the meaning a
card's plain "Don't allow" has now: a No for one request.

Owner, 2026-12-08: "every new task that needs the camera sends one card,
even after an earlier No.  A No only stops repeat cards within that same
task", and the card gains "Never ask again for this agent", the per-agent
off that already exists.  ConsentService.decline writes a card's plain No
on a camera or screen ask with its stamp (reopened_at = revoked_at), so it
does not stand.  The Nos written before were all standing, so without this
step every agent once told "Don't allow" would never be asked again.

Only a card's No is taken back: one naming an agent, on an ask never
granted, with no "Allow ALL agents" standing when it was given (one given
later, standing or not, does not make it an off).  A No under allow-all is the deliberate off for
one agent (Admin's Off, the chat's Turn_Off_Permission) and stands, and so
do every other type's Nos, an unnamed agent's, and a turned-off grant.

The REAL run_migrations against a REAL sqlite file shaped like a v60
desktop's (its user_consents table as v60 left it), never a source grep.
"""
import os
import sys
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from integrations.social import migrations  # noqa: E402

OWNER = 'owner-1'

#: user_consents as a v60 desktop has it.
_V60_USER_CONSENTS = """
CREATE TABLE user_consents (
    id VARCHAR(64) NOT NULL PRIMARY KEY,
    user_id VARCHAR(64) NOT NULL,
    agent_id VARCHAR(64),
    consent_type VARCHAR(30) NOT NULL,
    scope VARCHAR(100) NOT NULL,
    granted BOOLEAN NOT NULL,
    granted_at DATETIME,
    revoked_at DATETIME,
    label VARCHAR(100),
    reopened_at DATETIME,
    paired_user_id VARCHAR(64),
    created_at DATETIME NOT NULL,
    updated_at DATETIME,
    CONSTRAINT uq_user_consent UNIQUE (user_id, agent_id, consent_type, scope)
)"""

T0 = datetime(2026, 12, 1, 9, 0, 0)


def _at(minutes):
    return T0 + timedelta(minutes=minutes)


#: (id, user, agent, type, granted_at, revoked_at, reopened_at), and whether
#: v61 takes its No back.
ROWS = [
    # A card's plain No to agent 54's camera ask, nothing else on file.
    (('cam-card-no', OWNER, '54', 'camera_capture', None, _at(10), None), True),
    # The same for the screen.
    (('screen-card-no', OWNER, '54', 'screen_capture', None, _at(11), None), True),
    # Another person's card No: theirs to have taken back too.
    (('cam-card-no-2', 'owner-2', '54', 'camera_capture', None, _at(12), None), True),
    # "Allow ALL agents" for the screen of owner-3 stands; its agent 55 was
    # turned off under it (Admin's Off): stays off.
    (('screen-all-3', 'owner-3', None, 'screen_capture', _at(1), None, None), False),
    (('screen-admin-off', 'owner-3', '55', 'screen_capture', None, _at(20), None), False),
    # Agent 56 turned off while owner-4's allow-all stood, then allow-all
    # was revoked on the privacy page: still the per-agent off.
    (('cam-all-4', 'owner-4', None, 'camera_capture', _at(1), _at(30), None), False),
    (('cam-off-under-all', 'owner-4', '56', 'camera_capture', None, _at(20), None), False),
    # A No for an agent that asked before any allow-all: owner-5 allowed
    # all agents later, and revoked that too.  Nothing stood at the No.
    (('cam-no-before-all', 'owner-5', '57', 'camera_capture', None, _at(5), None), True),
    (('cam-all-5', 'owner-5', None, 'camera_capture', _at(40), _at(50), None), False),
    # The same, with that later allow-all still standing (rv_cam2 N3): no
    # allow-all stood at the No, so it is a card's No.  Left standing, the
    # agent would be refused for good once the allow-all is revoked.
    (('cam-no-before-standing-all', 'owner-10', '61', 'camera_capture', None, _at(5), None), True),
    (('cam-all-10', 'owner-10', None, 'camera_capture', _at(40), None, None), False),
    # Another type's No stands: a polling gate's card would ask every tick.
    (('cc-no', OWNER, '54', 'computer_control', None, _at(10), None), False),
    # The screen loop's ask names no agent: its No stands.
    (('screen-unnamed-no', 'owner-6', None, 'screen_capture', None, _at(10), None), False),
    # An agent's own grant, turned off: a No to what was allowed stands.
    (('cam-grant-off', 'owner-7', '58', 'camera_capture', _at(2), _at(10), None), False),
    # A No already taken back ("Allow asking again") is left as it is.
    (('cam-reopened', 'owner-8', '59', 'camera_capture', None, _at(10), _at(15)), False),
    # An ask with no answer is not a No.
    (('cam-open-ask', 'owner-9', '60', 'camera_capture', None, None, None), False),
]


@pytest.fixture
def v60_desktop(tmp_path, monkeypatch):
    engine = create_engine(
        'sqlite:///' + str(tmp_path / 'hevolve_database.db').replace('\\', '/'))
    with engine.begin() as conn:
        conn.execute(text(_V60_USER_CONSENTS))
        conn.execute(text(
            "CREATE TABLE social_meta (key TEXT PRIMARY KEY, value TEXT)"))
        conn.execute(text(
            "INSERT INTO social_meta (key, value) VALUES ('schema_version', '60')"))
        for (rid, user, agent, ctype, granted_at, revoked_at, reopened_at), _ in ROWS:
            conn.execute(text(
                "INSERT INTO user_consents (id, user_id, agent_id, consent_type, "
                "scope, granted, granted_at, revoked_at, reopened_at, created_at, "
                "updated_at) VALUES (:id, :u, :a, :t, '*', :g, :ga, :ra, :oa, :c, :c)"),
                {'id': rid, 'u': user, 'a': agent, 't': ctype,
                 'g': 1 if granted_at is not None and revoked_at is None else 0,
                 'ga': granted_at, 'ra': revoked_at, 'oa': reopened_at, 'c': T0})
    monkeypatch.setattr(migrations, 'get_engine', lambda: engine)
    yield engine
    engine.dispose()


def _stamped(engine):
    """Row id -> whether its No is for one request (the tie decline writes)."""
    with engine.connect() as conn:
        return {rid: (revoked is not None and reopened == revoked)
                for rid, revoked, reopened in conn.execute(text(
                    "SELECT id, revoked_at, reopened_at FROM user_consents"))}


def test_v61_takes_back_only_a_cards_no_for_an_agent(v60_desktop):
    engine = v60_desktop
    migrations.run_migrations()
    assert migrations.get_schema_version(engine) == 61
    assert _stamped(engine) == {row[0]: taken for row, taken in ROWS}


def test_after_v61_the_agent_is_asked_and_admin_offs_still_refuse(v60_desktop):
    """Read through the rule the tools and the ask read
    (consent_service.standing_revocation, via ConsentService.declined)."""
    from sqlalchemy.orm import sessionmaker
    from integrations.social.consent_service import ConsentService
    engine = v60_desktop
    migrations.run_migrations()
    db = sessionmaker(bind=engine)()
    try:
        assert not ConsentService.declined(db, OWNER, 'camera_capture', agent_id='54')
        assert not ConsentService.declined(db, OWNER, 'screen_capture', agent_id='54')
        assert ConsentService.declined(db, 'owner-3', 'screen_capture', agent_id='55')
        assert ConsentService.declined(db, 'owner-4', 'camera_capture', agent_id='56')
        assert ConsentService.declined(db, OWNER, 'computer_control', agent_id='54')
    finally:
        db.close()


def test_v61_is_idempotent(v60_desktop):
    engine = v60_desktop
    migrations.run_migrations()
    first = _stamped(engine)
    migrations.set_schema_version(engine, 60)
    migrations.run_migrations()
    assert _stamped(engine) == first
    assert migrations.get_schema_version(engine) == 61


def test_a_failed_pass_is_not_stamped(v60_desktop, monkeypatch):
    """Stamped only once the rows are written, so a pass that could not
    write them (the desktop's database locked, #71) is retried on the next
    boot instead of being recorded as done."""
    engine = v60_desktop
    monkeypatch.setattr(migrations, '_v61_feed_nos_for_one_request',
                        lambda _engine: False)
    migrations.run_migrations()
    assert migrations.get_schema_version(engine) == 60
    assert not any(_stamped(engine).values())
