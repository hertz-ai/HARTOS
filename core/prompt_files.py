"""Which files in the prompts dir are agents, and which are plans awaiting
review: ONE naming contract for the writer and every reader.

The CREATE path (``hart_intelligence_entry._autonomous_gather_info``) stages
each proposed plan in the prompts dir, beside the agents:

    {prompt_id}.proposed.r{n}.json   one per auto-review round
    {prompt_id}.proposed.json        the plan handed to a peer reviewer

Those names come from ``proposed_plan_filename`` below, and
``is_proposed_plan_filename`` recognises exactly what it writes.  The agent
listings (GET /prompts, GET /prompts/public) read through
``local_agent_prompts``, so a staged plan is never listed as an agent.
Measured 2026-09-26: before this, the listings' ``'_' not in fname`` filter
let the plans through and the owner's agent list grew from 20 to 26
(``79991757345.proposed.r0`` and the like); the live prompts dir held 503
plan files beside 852 agents.
"""
import json
import logging
import os
import re

from core.failure_log_pace import failure_cleared, log_repeated_failure

logger = logging.getLogger(__name__)

PROPOSED_PLAN_MARKER = '.proposed'
_ROUND_PREFIX = '.r'
_PROPOSED_PLAN_RE = re.compile(
    r'.+' + re.escape(PROPOSED_PLAN_MARKER)
    + r'(?:' + re.escape(_ROUND_PREFIX) + r'\d+)?\.json')


def proposed_plan_filename(prompt_id, review_round=None):
    """The file name a proposed plan for ``prompt_id`` is staged under.

    ``review_round`` names one auto-review round's plan; None names the plan
    handed to a peer reviewer.
    """
    name = f'{prompt_id}{PROPOSED_PLAN_MARKER}'
    if review_round is not None:
        name += f'{_ROUND_PREFIX}{int(review_round)}'
    return name + '.json'


def staged_plan(prompts_dir, prompt_id):
    """The plan staged for review of ``prompt_id`` ({prompt_id}.proposed.json),
    as the CREATE path wrote it, or None.  The one reader of that file."""
    path = os.path.join(prompts_dir, proposed_plan_filename(prompt_id))
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.warning('staged plan %s could not be read: %s', path, e)
        return None
    return data if isinstance(data, dict) else None


# A person's plan that waits on their approval card: one per creating person.
# The person paths mint a new prompt id on every create, so a hold kept only
# under the plan's id would never be found again (hartos-16, 11-07).  Keyed by
# the user who CREATES, never by whom the card goes to.
def _hold_path(user_id):
    from core.platform_paths import get_data_dir
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', str(user_id))
    return os.path.join(get_data_dir(), 'plan_holds', f'{safe}.json')


def hold_plan(user_id, prompt_id):
    """Keep that ``user_id``'s plan ``prompt_id`` waits on their card."""
    from core.file_cache import atomic_json_write
    path = _hold_path(user_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_json_write(path, {'prompt_id': prompt_id})


def held_plan(user_id):
    """The prompt id of ``user_id``'s plan waiting on their card (as it was
    given: the creating path's own type), or None."""
    try:
        with open(_hold_path(user_id), 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.warning('plan hold of %s could not be read: %s', user_id, e)
        return None
    return data.get('prompt_id') if isinstance(data, dict) and data.get('prompt_id') else None


def clear_held_plan(user_id):
    try:
        os.remove(_hold_path(user_id))
    except FileNotFoundError:
        pass


def is_proposed_plan_filename(fname):
    """True for exactly the names ``proposed_plan_filename`` makes."""
    return _PROPOSED_PLAN_RE.fullmatch(fname) is not None


def local_agent_prompts(prompts_dir):
    """``[(prompt_id, record)]`` for every agent record in ``prompts_dir``.

    An agent record is ``{prompt_id}.json`` with no second name component
    (``_`` joins the flow / action / recipe / personality files) and is not
    a staged plan.  Unreadable or non-object records are skipped, as the
    listings always did, with a debug line naming the file.
    """
    if not os.path.isdir(prompts_dir):
        return []
    out = []
    for fname in os.listdir(prompts_dir):
        if (not fname.endswith('.json') or '_' in fname
                or is_proposed_plan_filename(fname)):
            continue
        try:
            with open(os.path.join(prompts_dir, fname), 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as e:
            logger.debug('local_agent_prompts: skipped %s: %s', fname, e)
            continue
        if not isinstance(data, dict):
            logger.debug('local_agent_prompts: skipped %s: not an object',
                         fname)
            continue
        out.append((fname[:-len('.json')], data))
    return out


def agent_account(record):
    """The account an agent record belongs to: the account that adopted it
    (``adopted_by``, written by integrations.social.sync_engine.adopt_agent
    on the desktop owner's word), else the account that built it
    (``creator_user_id``); '' when it names neither.  An adoption never
    changes creator_user_id, so who built the agent stays on file.

    The one rule for whose agent this is wherever an agent is listed for an
    account (GET /prompts) or sent to its central list
    (sync_engine.resend_unsettled_agents, sync_agent_to_parent)."""
    record = record or {}
    return str(record.get('adopted_by') or record.get('creator_user_id') or '')


def record_made_private(record):
    """True when an agent record (already read) says its creator made it private: ``is_public``
    False.  The record-level half of made_private, for a caller that holds the record (peer_reuse's
    export gate)."""
    return isinstance(record, dict) and record.get('is_public') is False


def record_made_public(record):
    """True when an agent record (already read) says its creator made it public: ``is_public`` True,
    the create form's tick (hart_intelligence_entry _stamp_agent_public).  A record that names no
    choice is not: only the tick lets central serve an owned agent's bundle to other accounts
    (hart_intelligence_entry download_recipe_bundle; owner 12-04 "created locally + public selected
    then just sync to central")."""
    return isinstance(record, dict) and record.get('is_public') is True


def hidden_from(record, person_id):
    """True when an agent record (already read) is another account's private agent: made private
    (record_made_private) and not ``person_id``'s (agent_account).  The one rule for which agents a
    person on this node never reaches: the agents an agent of theirs may ask
    (agentic_router._agents_a_person_may_ask), the agents an @mention of theirs is answered by
    (social.mention_service MentionService.parse_and_record) and the agents their @ list shows
    (social api autocomplete_users)."""
    return record_made_private(record) and agent_account(record) != str(person_id)


def agent_hidden_from(prompts_dir, prompt_id, person_id):
    """hidden_from for agent ``prompt_id``'s record in ``prompts_dir``.  A record this node does not
    hold or cannot read hides nothing, as made_private."""
    return hidden_from(_agent_record(prompts_dir, prompt_id), person_id)


def _agent_record(prompts_dir, prompt_id):
    """Agent ``prompt_id``'s record in ``prompts_dir``, or None: no id, no such file, or one that
    cannot be read.  No such file is a debug line.  One that cannot be read is a warning with its
    traceback, paced per file (core.failure_log_pace): every listing and send of the agent reads it
    again, and it then reads as no record, so as an agent that is not private and with no face of
    its own (agent_face: the turn speaks as the avatar its client names).  One warning names both,
    because whichever caller fails first writes it for all of them.  After a good read its next
    failure is warned in full again."""
    if prompt_id in (None, ''):
        return None
    path = os.path.join(prompts_dir, f'{prompt_id}.json')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            record = json.load(f)
    except FileNotFoundError:
        logger.debug('No record of agent %s on this node (%s)', prompt_id, path)
        return None
    except (OSError, ValueError) as e:
        log_repeated_failure(logger, ('agent_record', path), e,
                             f'Agent record {path} could not be read',
                             'it is read as no record, so as an agent that is not private '
                             'and with no face of its own')
        return None
    failure_cleared(('agent_record', path))
    return record


def agent_face(prompts_dir, prompt_id, no_record=None):
    """The avatar agent ``prompt_id``'s record on this node names as its face (teacher_avatar_id,
    stamped from its creation turn by hart_intelligence_entry._stamp_agent_face), or None: no such
    record, one that names no face, or one that cannot be read.  The one read wherever a turn to an
    agent should speak as the agent's own face rather than the avatar its client names
    (core.phone_chat.custom_gpt_turn).  The record is read by _agent_record, which says why there is
    none: a missing record at debug, one that cannot be read as a paced warning.

    ``no_record``: returned instead of None when there is no record to read (none here, or one
    that cannot be read), for a caller that must not take "not known" as "no face" (#195:
    opening an agent this node holds no record of never ends the face's keep)."""
    record = _agent_record(prompts_dir, prompt_id)
    if not isinstance(record, dict):
        return no_record
    from core.teacher_avatar import avatar_id_from
    return avatar_id_from(record.get('teacher_avatar_id'))


def made_private(prompts_dir, prompt_id):
    """True when agent ``prompt_id``'s record on this node says its creator
    made it private (``is_public`` False, written by hart_intelligence_entry
    _stamp_agent_public from Nunba's create form).  A record that names no
    choice, a record this node does not hold, or one that cannot be read is
    not private: it is shared as before.  The one rule wherever an agent is
    offered beyond its creator (sync_engine._agent_gate; peer_reuse.export_allowed
    and build_agent_directory; the A2A agent card)."""
    return record_made_private(_agent_record(prompts_dir, prompt_id))
