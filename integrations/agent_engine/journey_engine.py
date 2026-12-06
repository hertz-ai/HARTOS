"""
Agentic User Journey Engine for HARTOS Marketing Flywheel

Orchestrates the full prospect lifecycle across channels:
  Discover -> Research -> Outreach -> Follow-up -> Reply -> Meeting -> Close

Each stage has:
  - Entry conditions (triggers)
  - Agentic actions (what HARTOS does proactively)
  - Exit conditions (what moves to next stage)
  - Channel preferences (where to reach the prospect)

The engine is:
  - Extensible: add stages/actions via register_stage()
  - Scalable: async execution via HARTOS workflow engine
  - Intuitive: config-driven, not code-driven
  - Agentic: HARTOS proactively researches, writes, follows up, schedules

Integrates with:
  - outreach_crm_tools.py (prospect store + Erxes CRM)
  - erxes_client.py (native CRM sync)
  - channels/ (Discord, Telegram, Slack, WhatsApp, Email)
  - automation/workflows.py (async workflow execution)
  - automation/triggers.py (event-based triggers)
  - agent_daemon.py (periodic tick-based checks)
  - marketing_tools.py (social posting, campaigns)
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger('hevolve_journey')

# ---- Journey Stage Definitions ----

STAGES = {
    'discover': {
        'order': 0,
        'description': 'Prospect identified but not yet researched',
        'crm_stage': 'new',
        'auto_actions': ['research_prospect'],
        'exit_to': 'research',
    },
    'research': {
        'order': 1,
        'description': 'Agent researching prospect (funding, tech, pain points)',
        'crm_stage': 'new',
        'auto_actions': ['deep_research', 'generate_personalized_email'],
        'exit_to': 'outreach',
    },
    'outreach': {
        'order': 2,
        'description': 'Initial personalized email sent',
        'crm_stage': 'contacted',
        'auto_actions': ['send_outreach_email'],
        'exit_to': 'nurture',
    },
    'nurture': {
        'order': 3,
        'description': 'Follow-up sequence running (day 3, 7, 14)',
        'crm_stage': 'contacted',
        'auto_actions': ['check_followups', 'try_alternate_channel'],
        'exit_to': 'engaged',
        'exit_on': 'reply_received',
    },
    'engaged': {
        'order': 4,
        'description': 'Prospect replied -- agent drafts response',
        'crm_stage': 'replied',
        'auto_actions': ['draft_response', 'notify_user', 'propose_meeting'],
        'exit_to': 'meeting',
    },
    'meeting': {
        'order': 5,
        'description': 'Meeting scheduled or in progress',
        'crm_stage': 'meeting',
        'auto_actions': ['prepare_demo_materials', 'send_calendar_invite'],
        'exit_to': 'negotiation',
    },
    'negotiation': {
        'order': 6,
        'description': 'Active deal negotiation',
        'crm_stage': 'negotiation',
        'auto_actions': ['track_deal_progress', 'generate_proposal'],
        'exit_to': 'won',
    },
    'won': {
        'order': 7,
        'description': 'Deal closed -- onboard partner',
        'crm_stage': 'won',
        'auto_actions': ['send_welcome_sequence', 'create_partner_channel'],
        'exit_to': None,
    },
    'lost': {
        'order': -1,
        'description': 'Deal lost -- schedule re-engagement',
        'crm_stage': 'lost',
        'auto_actions': ['schedule_reengagement', 'analyze_loss_reason'],
        'exit_to': None,
    },
}

# ---- Channel Strategy ----

CHANNEL_PRIORITY = {
    'outreach': ['email'],
    'nurture': ['email', 'linkedin'],
    'engaged': ['email', 'slack', 'discord'],
    'meeting': ['email', 'slack', 'discord', 'whatsapp'],
    'negotiation': ['email', 'slack', 'whatsapp'],
    'won': ['email', 'slack', 'discord', 'telegram'],
}

# ---- A/B Test Tracking ----

AB_VARIANTS = {
    'subject_direct': {
        'id': 'A',
        'template': 'quick question about {product_keyword}',
        'style': 'direct, curiosity-driven',
    },
    'subject_mutual': {
        'id': 'B',
        'template': '{company} + HARTOS -- better together?',
        'style': 'partnership-framed, collaborative',
    },
}


class JourneyEngine:
    """Orchestrates prospect journeys across the HARTOS flywheel."""

    def __init__(self):
        self._stages = dict(STAGES)
        self._action_handlers: Dict[str, Callable] = {}
        self._hooks: Dict[str, List[Callable]] = {}  # stage_enter, stage_exit, etc.
        self._lock = threading.Lock()
        self._register_default_actions()

    # ---- Stage Management ----

    def register_stage(self, name: str, config: Dict):
        """Add or override a journey stage."""
        self._stages[name] = config
        logger.info('Journey: registered stage "%s"', name)

    def register_action(self, name: str, handler: Callable):
        """Register an action handler.

        Handler signature: handler(prospect: Dict, context: Dict) -> Dict
        """
        self._action_handlers[name] = handler
        logger.info('Journey: registered action "%s"', name)

    def register_hook(self, event: str, handler: Callable):
        """Register a hook for journey events.

        Events: stage_enter, stage_exit, email_sent, reply_received,
                meeting_scheduled, deal_won, deal_lost
        """
        self._hooks.setdefault(event, []).append(handler)

    # ---- Journey Execution ----

    def advance_prospect(self, prospect: Dict, force_stage: str = None,
                         store: Dict = None) -> Dict:
        """Move a prospect to the next stage and execute actions.

        ``store`` is the prospect store the caller loaded and will save
        (outreach_crm_tools._load_prospects); actions that need more than
        the prospect (its follow-up sequences) change it in place.

        Returns updated prospect with actions taken.
        """
        current = prospect.get('journey_stage', prospect.get('stage', 'discover'))
        stage_config = self._stages.get(current, {})

        # Determine target stage
        if force_stage:
            target = force_stage
        else:
            target = stage_config.get('exit_to', current)

        if not target or target == current:
            return {'moved': False, 'stage': current, 'actions': []}

        # Fire exit hooks
        self._fire_hooks('stage_exit', prospect=prospect, from_stage=current, to_stage=target)

        # Update prospect.  The CRM stage 'contacted' is the delivery rule's
        # (outreach_crm_tools.mark_contacted): a move into the outreach stage
        # does not say an email reached anyone, so a first email that is held
        # or refused leaves the prospect as it was.
        from integrations.agent_engine.outreach_crm_tools import stage_for_move
        prospect['journey_stage'] = target
        prospect['stage'] = stage_for_move(
            prospect, self._stages.get(target, {}).get('crm_stage', target))
        prospect['updated_at'] = datetime.utcnow().isoformat()

        # Fire enter hooks
        self._fire_hooks('stage_enter', prospect=prospect, stage=target)

        # Execute auto-actions for the new stage
        actions_taken = self._execute_stage_actions(prospect, target, store)

        # Sync to CRM
        self._sync_crm(prospect)

        logger.info('Journey: %s moved %s -> %s (%d actions)',
                     prospect.get('company', '?'), current, target, len(actions_taken))

        return {'moved': True, 'from': current, 'to': target, 'actions': actions_taken}

    def run_stage_actions(self, prospect: Dict, store: Dict = None) -> List[Dict]:
        """Execute pending actions for the prospect's current stage.

        Called by the daemon on each tick.  ``store``: as advance_prospect.
        """
        stage = prospect.get('journey_stage', prospect.get('stage', 'discover'))
        return self._execute_stage_actions(prospect, stage, store)

    def process_event(self, event_type: str, prospect: Dict, event_data: Dict = None) -> Dict:
        """Process an external event that may trigger a stage transition.

        Events:
          reply_received: prospect replied to email
          meeting_confirmed: meeting scheduled
          deal_won / deal_lost: final outcomes
          channel_message: message on any channel
          link_clicked: tracking pixel fired
        """
        current = prospect.get('journey_stage', prospect.get('stage', 'discover'))

        transitions = {
            'reply_received': {
                'from': ['outreach', 'nurture', 'contacted'],
                'to': 'engaged',
            },
            'meeting_confirmed': {
                'from': ['engaged', 'replied'],
                'to': 'meeting',
            },
            'deal_won': {
                'from': ['negotiation', 'meeting'],
                'to': 'won',
            },
            'deal_lost': {
                'from': ['negotiation', 'meeting', 'engaged', 'nurture'],
                'to': 'lost',
            },
        }

        transition = transitions.get(event_type)
        if transition and current in transition.get('from', []):
            self._fire_hooks(event_type, prospect=prospect, data=event_data)
            return self.advance_prospect(prospect, force_stage=transition['to'])

        return {'moved': False, 'stage': current, 'event': event_type}

    # ---- Tick-based Processing (called by daemon) ----

    def tick(self, all_prospects: Dict, store: Dict = None) -> Dict:
        """Process all prospects on a daemon tick.

        Checks for:
        - Pending follow-ups to send
        - Stage transitions that should happen
        - Prospects stuck in a stage too long
        - A/B test results to analyze

        ``store``: the prospect store ``all_prospects`` came from, which the
        caller saves (as advance_prospect).

        Returns summary of actions taken.
        """
        summary = {'actions': 0, 'transitions': 0, 'followups_sent': 0}

        for pid, prospect in all_prospects.items():
            stage = prospect.get('journey_stage', prospect.get('stage', 'discover'))
            stage_config = self._stages.get(stage, {})

            # Check if prospect should auto-advance
            if stage == 'discover' and not prospect.get('researched'):
                result = self.advance_prospect(prospect, 'research', store)
                if result.get('moved'):
                    summary['transitions'] += 1

            elif stage == 'research' and prospect.get('email_draft'):
                result = self.advance_prospect(prospect, 'outreach', store)
                if result.get('moved'):
                    summary['transitions'] += 1

            elif stage in ('outreach', 'nurture', 'contacted'):
                # Check for due follow-ups
                actions = self.run_stage_actions(prospect, store)
                summary['actions'] += len(actions)

            # Check for stale prospects (no activity for 21+ days)
            last_activity = prospect.get('last_email_at') or prospect.get('updated_at', '')
            if last_activity:
                try:
                    last = datetime.fromisoformat(last_activity.replace('Z', '+00:00').replace('+00:00', ''))
                    days_stale = (datetime.utcnow() - last).days
                except (ValueError, TypeError) as e:
                    # Every writer of these times (this module and
                    # outreach_crm_tools) stores a naive UTC ISO time, so one
                    # the tick cannot read (not ISO, or zoned against the naive
                    # clock) came from elsewhere.  One paced line for the whole
                    # walk, never cleared: every tick walks every prospect, so
                    # a line per prospect, or one cleared by the next readable
                    # prospect, would repeat in full.
                    from core.failure_log_pace import log_repeated_failure
                    shown = str(last_activity)[:40]
                    log_repeated_failure(
                        logger, ('journey_last_activity',), e,
                        f"Journey: the last activity {shown!r} of prospect "
                        f"{prospect.get('company', '?')!r} could not be read as a time",
                        'the stale check skips it; this line is paced across all prospects')
                else:
                    if days_stale > 21 and stage in ('nurture', 'contacted'):
                        # Try alternate channel
                        self._try_alternate_channel(prospect)
                        summary['actions'] += 1

        return summary

    # ---- A/B Testing ----

    def get_ab_stats(self, prospects: Dict) -> Dict:
        """Analyze A/B test results across all prospects."""
        stats = {'A': {'sent': 0, 'replied': 0, 'meetings': 0},
                 'B': {'sent': 0, 'replied': 0, 'meetings': 0}}

        for pid, p in prospects.items():
            variant = 'A' if 'variant: A' in p.get('notes', '') else 'B' if 'variant: B' in p.get('notes', '') else None
            if not variant:
                continue
            stats[variant]['sent'] += 1
            if p.get('last_reply_at'):
                stats[variant]['replied'] += 1
            if p.get('stage') in ('meeting', 'negotiation', 'won'):
                stats[variant]['meetings'] += 1

        # Calculate rates
        for v in ('A', 'B'):
            sent = stats[v]['sent'] or 1
            stats[v]['reply_rate'] = round(stats[v]['replied'] / sent * 100, 1)
            stats[v]['meeting_rate'] = round(stats[v]['meetings'] / sent * 100, 1)

        # Determine winner
        a_score = stats['A']['reply_rate'] + stats['A']['meeting_rate'] * 2
        b_score = stats['B']['reply_rate'] + stats['B']['meeting_rate'] * 2
        stats['winner'] = 'A' if a_score > b_score else 'B' if b_score > a_score else 'tie'
        stats['confidence'] = 'low' if (stats['A']['sent'] + stats['B']['sent']) < 20 else 'medium' if (stats['A']['sent'] + stats['B']['sent']) < 50 else 'high'

        return stats

    # ---- Channel Routing ----

    def get_channels_for_stage(self, stage: str) -> List[str]:
        """Get preferred channels for a journey stage."""
        return CHANNEL_PRIORITY.get(stage, ['email'])

    def send_via_channel(self, prospect: Dict, message: str, channel: str = None) -> Dict:
        """Send a message to a prospect via the best available channel."""
        stage = prospect.get('journey_stage', 'outreach')
        channels = [channel] if channel else self.get_channels_for_stage(stage)

        last_error = None
        for ch in channels:
            result = self._send_channel_message(prospect, message, ch)
            # Pending may still arrive: the prospect is not messaged again on
            # the next channel too.
            if result.get('success') or result.get('pending'):
                return result
            last_error = result.get('error') or last_error

        # Why the last channel refused, when it said (a refusal says what was
        # wrong and what to do), else that none was available.
        return {'success': False, 'error': last_error or 'no channel available'}

    # ---- Internal Methods ----

    def _register_default_actions(self):
        """Register built-in action handlers."""
        self._action_handlers.update({
            'research_prospect': self._action_research,
            'deep_research': self._action_deep_research,
            'generate_personalized_email': self._action_generate_email,
            'send_outreach_email': self._action_send_email,
            'check_followups': self._action_check_followups,
            'try_alternate_channel': self._action_try_alternate_channel,
            'draft_response': self._action_draft_response,
            'notify_user': self._action_notify_user,
            'propose_meeting': self._action_propose_meeting,
            'prepare_demo_materials': self._action_noop,
            'send_calendar_invite': self._action_noop,
            'track_deal_progress': self._action_noop,
            'generate_proposal': self._action_noop,
            'send_welcome_sequence': self._action_noop,
            'create_partner_channel': self._action_noop,
            'schedule_reengagement': self._action_schedule_reengagement,
            'analyze_loss_reason': self._action_noop,
        })

    def _execute_stage_actions(self, prospect: Dict, stage: str,
                               store: Dict = None) -> List[Dict]:
        """Execute all auto-actions for a stage.  Each handler gets the
        caller's prospect store as ctx['store'] when there is one."""
        stage_config = self._stages.get(stage, {})
        actions = stage_config.get('auto_actions', [])
        results = []
        ctx = {'store': store} if store is not None else {}

        for action_name in actions:
            handler = self._action_handlers.get(action_name)
            if handler:
                try:
                    result = handler(prospect, ctx)
                    results.append({'action': action_name, 'result': result})
                except Exception as e:
                    logger.error('Journey action %s failed: %s', action_name, e)
                    results.append({'action': action_name, 'error': str(e)})

        return results

    def _fire_hooks(self, event: str, **kwargs):
        """Fire all hooks for an event."""
        for hook in self._hooks.get(event, []):
            try:
                hook(**kwargs)
            except Exception as e:
                logger.error('Journey hook %s failed: %s', event, e)

    def _sync_crm(self, prospect: Dict):
        """Sync prospect state to Erxes CRM."""
        try:
            from integrations.agent_engine.erxes_client import get_erxes_client
            erxes = get_erxes_client()
            if erxes and prospect.get('erxes_deal_id'):
                crm_stage = prospect.get('stage', 'new')
                erxes.move_deal(prospect['erxes_deal_id'], crm_stage)
        except Exception as e:
            logger.debug('CRM sync failed: %s', e)

    def _send_channel_message(self, prospect: Dict, message: str, channel: str) -> Dict:
        """Send a message via a specific channel adapter."""
        if channel == 'email':
            try:
                from integrations.agent_engine.outreach_crm_tools import (
                    HELD_NOTE, _send_email, _send_error_text, prospect_sender)
                result = _send_email(prospect['email'], 'Update from HevolveAI',
                                     message, sender=prospect_sender(prospect),
                                     prospect_id=prospect.get('id'))
                if result.get('held'):
                    # Held for the owner, not lost: no other channel is tried.
                    return {'success': True, 'sent': False, 'held': True,
                            'channel': 'email', 'draft_id': result['draft_id'],
                            'note': HELD_NOTE}
                sent = {'success': result.get('success', False), 'channel': 'email'}
                if not sent['success']:
                    sent['error'] = _send_error_text(result)
                return sent
            except Exception as e:
                return {'success': False, 'error': str(e)}

        # Other channels: the prospect's chat there, sent on the channel
        # integration's loop, which owns the adapters (ChannelRegistry has no
        # loop of its own; tests/unit/test_channel_loop_owner.py).
        chat_id = (prospect.get('channel_ids') or {}).get(channel)
        if not chat_id:
            return {'success': False, 'channel': channel,
                    'error': f'no {channel} chat for this prospect'}
        import concurrent.futures
        try:
            from integrations.channels.flask_integration import (
                CHANNEL_SEND_WAIT_S, get_channel_integration)
            result = get_channel_integration().send_threadsafe(
                channel, chat_id, message, wait=CHANNEL_SEND_WAIT_S)
        except concurrent.futures.TimeoutError:
            # Still running on the adapter loop; it may yet arrive.  Not a
            # failure: sending again would reach the prospect twice.
            logger.warning('Journey message on %s not confirmed after %ss; it '
                           'may still arrive', channel, CHANNEL_SEND_WAIT_S)
            return {'success': None, 'pending': True, 'channel': channel}
        except Exception as e:
            logger.warning('Journey message on %s not sent: %s', channel, e)
            return {'success': False, 'channel': channel, 'error': str(e)}
        if result is None:
            return {'success': False, 'channel': channel,
                    'error': 'channels are not running'}
        sent = {'success': bool(result.success), 'channel': channel}
        if not result.success:
            sent['error'] = result.error
        return sent

    def _try_alternate_channel(self, prospect: Dict):
        """Try reaching a prospect via a different channel than email."""
        stage = prospect.get('journey_stage', 'nurture')
        channels = self.get_channels_for_stage(stage)
        for ch in channels:
            if ch != 'email':
                message = (
                    "hey, sent you an email about HARTOS a few days ago. "
                    "just wanted to make sure it didn't get lost. "
                    "happy to chat here if that's easier."
                )
                result = self.send_via_channel(prospect, message, ch)
                if result.get('success') or result.get('pending'):
                    prospect['alternate_channel_tried'] = ch
                    prospect['updated_at'] = datetime.utcnow().isoformat()
                    return

    # ---- Action Handlers ----

    def _action_research(self, prospect: Dict, ctx: Dict) -> Dict:
        """Use Crawl4AI to research a prospect's company."""
        url = prospect.get('url', '')
        if not url:
            return {'skipped': True, 'reason': 'no url'}

        try:
            from urllib.request import Request, urlopen
            crawl_url = os.environ.get('CRAWL4AI_URL', 'http://172.17.0.1:8094')
            payload = json.dumps({'url': url, 'timeout': 60000}).encode('utf-8')
            req = Request(crawl_url + '/crawl', data=payload,
                          headers={'Content-Type': 'application/json'})
            resp = urlopen(req, timeout=120)
            data = json.loads(resp.read().decode('utf-8'))
            if data.get('markdown'):
                prospect['research'] = data['markdown'][:2000]
                prospect['researched'] = True
                return {'success': True, 'words': data.get('word_count', 0)}
        except Exception as e:
            logger.debug('Research crawl failed: %s', e)

        return {'success': False}

    def _action_deep_research(self, prospect: Dict, ctx: Dict) -> Dict:
        """Agent-powered deep research via HARTOS dispatch."""
        if prospect.get('deep_researched'):
            return {'skipped': True}

        try:
            from integrations.agent_engine.dispatch import dispatch_goal
            prompt = (
                "Research %s (%s). Find: funding stage, team size, tech stack, "
                "recent news, pain points that HARTOS could solve. "
                "Summarize in 3-4 bullet points."
                % (prospect.get('company', ''), prospect.get('url', ''))
            )
            dispatch_goal(
                user_id=prospect.get('created_by', 'system'),
                prompt=prompt,
                goal_tags=['research'],
            )
            prospect['deep_researched'] = True
            return {'dispatched': True}
        except Exception as e:
            return {'error': str(e)}

    def _action_generate_email(self, prospect: Dict, ctx: Dict) -> Dict:
        """Generate a personalized outreach email based on research."""
        research = prospect.get('research', '')
        company = prospect.get('company', '')
        product = prospect.get('product', prospect.get('notes', ''))

        # Simple template (agent can override with dispatch)
        prospect['email_draft'] = {
            'subject': 'quick question about %s' % company.lower(),
            'body': (
                '<p>hey,</p>'
                '<p>been looking at what %s is building. %s</p>'
                '<p>we have an open-source on-device AI runtime (HARTOS) '
                'that handles LLM inference, vision, speech, and multi-agent '
                'orchestration right on the hardware. no cloud dependency.</p>'
                '<p>worth a quick chat?</p>'
                '<p>sathish<br>founder, HevolveAI</p>'
            ) % (company, product[:100] if product else ''),
        }
        return {'generated': True}

    def _action_send_email(self, prospect: Dict, ctx: Dict) -> Dict:
        """Send the outreach email (the prospect's draft), once.  A refused
        send is tried again after a wait and then given up, by the same rule
        as a follow-up step (outreach_crm_tools.note_refused, which logs
        it): the draft carries its tries, and get_pipeline_status /
        view_journey_pipeline list it under not_delivered.  Retried on every
        tick, a refused address was mailed ~576 times a day (review of
        1c4b2b650)."""
        draft = prospect.get('email_draft')
        if not draft:
            return {'skipped': True, 'reason': 'no draft'}

        if prospect.get('emails_sent', 0) > 0:
            return {'skipped': True, 'reason': 'already sent'}

        try:
            from integrations.agent_engine.outreach_crm_tools import (
                _send_email, count_delivered, held_first_touch, mark_contacted,
                note_refused, prospect_sender, retry_due)
            if draft.get('status') == 'failed':
                return {'skipped': True, 'reason': 'given up',
                        'error': draft.get('last_error')}
            pending = held_first_touch(prospect.get('id'))
            if pending is not None:
                # A first email for this prospect already waits on the owner
                # (this draft's own, or one the agent wrote): a second would
                # be a second first email.
                return {'sent': False, 'held': True, 'draft_id': pending}
            now = datetime.utcnow()
            if not retry_due(draft, now):
                return {'skipped': True, 'reason': 'waiting to try again',
                        'retry_after': draft.get('retry_after')}
            result = _send_email(prospect['email'], draft['subject'], draft['body'],
                                 sender=prospect_sender(prospect),
                                 prospect_id=prospect.get('id'))
            if result.get('held'):
                # Held for the owner's verification: not sent, and not a
                # refused try (approve_held_draft sends and counts it).
                return {'sent': False, 'held': True, 'draft_id': result['draft_id']}
            # 'via' names the sender on a refused send too: only success
            # counts as sent.
            if result.get('success'):
                count_delivered(prospect, now)
                mark_contacted(prospect)
                return {'sent': True, 'result': result}
            gave_up = note_refused(draft, result, now,
                                   f"{prospect.get('company', '?')}, first email")
        except Exception as e:
            return {'error': str(e)}

        return {'sent': False, 'gave_up': gave_up, 'result': result}

    def _action_check_followups(self, prospect: Dict, ctx: Dict) -> Dict:
        """Send this prospect's due follow-ups.  On the caller's store when
        it passes one (ctx['store'], which it saves), so the tick's copy
        and the checker's writes are one; otherwise the checker loads and
        saves the store itself."""
        try:
            from integrations.agent_engine.outreach_crm_tools import (
                check_pending_followups_daemon, send_due_followups)
            store = ctx.get('store')
            if store is None:
                return check_pending_followups_daemon()
            actions = send_due_followups(store, datetime.utcnow(),
                                         prospect_id=prospect.get('id'))
            return {'sent': sum(1 for a in actions
                                if a.get('action') == 'followup_sent'),
                    'actions': actions}
        except Exception as e:
            return {'error': str(e)}

    def _action_try_alternate_channel(self, prospect: Dict, ctx: Dict) -> Dict:
        """Try reaching via alternate channel if email isn't working."""
        if prospect.get('alternate_channel_tried'):
            return {'skipped': True}
        self._try_alternate_channel(prospect)
        return {'tried': prospect.get('alternate_channel_tried', 'none')}

    def _action_draft_response(self, prospect: Dict, ctx: Dict) -> Dict:
        """Dispatch agent to draft a response to prospect's reply."""
        try:
            from integrations.agent_engine.outreach_crm_tools import _dispatch_response_draft
            context = {
                'prospect': prospect,
                'their_reply': prospect.get('last_reply', {}),
                'our_emails': [],
            }
            _dispatch_response_draft(prospect, context)
            return {'dispatched': True}
        except Exception as e:
            return {'error': str(e)}

    def _action_notify_user(self, prospect: Dict, ctx: Dict) -> Dict:
        """Push notification to user about prospect activity."""
        try:
            from integrations.channels.response.router import get_response_router
            router = get_response_router()
            msg = "%s (%s) is now in stage: %s" % (
                prospect.get('company', '?'),
                prospect.get('email', '?'),
                prospect.get('journey_stage', prospect.get('stage', '?')),
            )
            router.route_response(
                user_id=prospect.get('created_by', 'system'),
                response_text=msg,
                fan_out=True,
            )
            return {'notified': True}
        except Exception as e:
            return {'error': str(e)}

    def _action_propose_meeting(self, prospect: Dict, ctx: Dict) -> Dict:
        """Agent proposes a meeting time to the prospect."""
        if prospect.get('meeting_proposed'):
            return {'skipped': True}

        try:
            from integrations.agent_engine.outreach_crm_tools import (
                _send_email, prospect_sender)
            result = _send_email(
                prospect['email'],
                're: HARTOS partnership',
                '<p>great to hear back from you! would any of these work for a quick call?</p>'
                '<ul>'
                '<li>this week: Thursday or Friday, 2-4pm PT</li>'
                '<li>next week: Tuesday or Wednesday, morning PT</li>'
                '</ul>'
                '<p>happy to adjust to your timezone.</p>'
                '<p>sathish</p>',
                sender=prospect_sender(prospect),
                prospect_id=prospect.get('id'),
            )
            if result.get('held'):
                return {'proposed': False, 'held': True, 'draft_id': result['draft_id']}
            # Proposed only when the email went out.  A refused proposal is
            # not retried on its own: tick() has no 'engaged' branch, so
            # this runs again only when the prospect enters 'engaged' again
            # (process_event, advance_prospect_stage).
            if not result.get('success'):
                return {'proposed': False, 'result': result}
            prospect['meeting_proposed'] = True
            return {'proposed': True, 'result': result}
        except Exception as e:
            return {'error': str(e)}

    def _action_schedule_reengagement(self, prospect: Dict, ctx: Dict) -> Dict:
        """Schedule re-engagement for lost deals (try again in 60 days)."""
        prospect['reengagement_at'] = (datetime.utcnow() + timedelta(days=60)).isoformat()
        return {'scheduled': True, 'date': prospect['reengagement_at']}

    def _action_noop(self, prospect: Dict, ctx: Dict) -> Dict:
        """Placeholder for actions not yet implemented."""
        return {'noop': True}


# ---- Singleton ----

_engine = None
_engine_lock = threading.Lock()


def get_journey_engine() -> JourneyEngine:
    """Get or create the singleton journey engine."""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = JourneyEngine()
            logger.info('Journey engine initialized with %d stages', len(_engine._stages))
        return _engine


# ---- Agent Tool Registration ----

def register_journey_tools(helper, assistant, user_id: str):
    """Register journey tools for the marketing/sales agent."""
    # Routed through core.labeled_autogen_function so each tool emits a
    # publish_chat_stage('tool_call', text=…) before invocation — same UI
    # status pipeline as LangChain's _with_tool_logging chokepoint.
    from core.labeled_autogen_function import register_labeled_function

    engine = get_journey_engine()

    def view_journey_pipeline() -> str:
        """View the full prospect journey pipeline with stage counts, A/B
        stats, and the emails that were refused (waiting to be tried again
        or given up); in a goal's turn, only that goal's own prospects."""
        from integrations.agent_engine.outreach_crm_tools import (
            _load_prospects, _turn_goal_id, store_seen_by, undelivered_summary)
        data = store_seen_by(_load_prospects(), _turn_goal_id())
        prospects = data.get('prospects', {})

        # Group by journey stage
        pipeline = {}
        for pid, p in prospects.items():
            stage = p.get('journey_stage', p.get('stage', 'unknown'))
            pipeline.setdefault(stage, []).append({
                'company': p.get('company'),
                'email': p.get('email'),
                'emails_sent': p.get('emails_sent', 0),
                'last_activity': p.get('last_email_at') or p.get('updated_at'),
            })

        # A/B stats
        ab = engine.get_ab_stats(prospects)

        not_delivered = undelivered_summary(data)
        return json.dumps({
            # The counts at the head, where every cut keeps them
            # (undelivered_summary; review of fe99feac3).
            'not_delivered_count': not_delivered['counts'],
            'pipeline': {k: {'count': len(v), 'prospects': v} for k, v in pipeline.items()},
            'total': len(prospects),
            # The rows, bounded (UNDELIVERED_LIST_LIMIT) and before ab_test:
            # the wire trim cuts a long result's middle, so ab_test stays at
            # the tail it kept before not_delivered existed (review of
            # 5970e07a1).
            'not_delivered': not_delivered['latest'],
            'ab_test': ab,
        }, default=str)

    def advance_prospect_stage(
        prospect_id: str,
        target_stage: str = None,
    ) -> str:
        """Move a prospect to the next journey stage (or a specific stage).

        Executes all auto-actions for the new stage.
        """
        from integrations.agent_engine.outreach_crm_tools import (
            _load_prospects, _save_prospects, refuse_other_goals_prospect)
        data = _load_prospects()
        prospect = data['prospects'].get(prospect_id)
        if not prospect:
            return json.dumps({'error': 'prospect not found'})
        # A goal's turn moves only its own goal's prospects: the stage's
        # auto-actions ('outreach', 'engaged') email the prospect from its
        # goal's mailbox with copy this turn's goal never wrote (review of
        # 88b6821f2, M1).
        refused = refuse_other_goals_prospect('advance_prospect_stage', prospect)
        if refused is not None:
            # Raised with the reply word for word (D2, G2).
            from core.tool_refusal import raise_if_refused
            raise_if_refused('advance_prospect_stage', refused)

        result = engine.advance_prospect(prospect, force_stage=target_stage,
                                         store=data)
        _save_prospects(data)
        return json.dumps(result, default=str)

    def run_journey_tick() -> str:
        """Run one tick of the journey engine across all prospects (in a
        goal's turn, only that goal's own).

        Checks follow-ups, stage transitions, stale prospects, and A/B results.
        """
        from integrations.agent_engine.outreach_crm_tools import (
            _load_prospects, _save_prospects, _turn_goal_id, store_seen_by)
        data = _load_prospects()
        # The tick's stage actions email the prospects it walks, so a goal's
        # turn walks only its own (store_seen_by); the whole store is saved.
        summary = engine.tick(store_seen_by(data, _turn_goal_id()).get('prospects', {}),
                              store=data)
        _save_prospects(data)
        return json.dumps(summary, default=str)

    def send_prospect_message(
        prospect_id: str,
        message: str,
        channel: str = None,
    ) -> str:
        """Send a message to a prospect via the best available channel.

        Channels: email, slack, discord, telegram, whatsapp.
        If no channel specified, uses the best one for the prospect's journey stage.
        """
        from integrations.agent_engine.outreach_crm_tools import (
            _load_prospects, refuse_other_goals_prospect)
        data = _load_prospects()
        prospect = data['prospects'].get(prospect_id)
        if not prospect:
            return json.dumps({'error': 'prospect not found'})
        # A goal's turn writes only to its own goal's prospects.
        refused = refuse_other_goals_prospect('send_prospect_message', prospect)
        if refused is not None:
            # Raised with the reply word for word (D2, G2).
            from core.tool_refusal import raise_if_refused
            raise_if_refused('send_prospect_message', refused)

        result = engine.send_via_channel(prospect, message, channel)
        if result.get('pending'):
            # Not confirmed in time: it may still arrive, and a second send
            # would reach the prospect twice (review of 506a79c1f).
            result = dict(result, note=(
                f"The message on {result.get('channel')} is not confirmed yet; "
                f"it may still arrive. Do not send it again."))
        return json.dumps(result, default=str)

    # UI labels for these tool names live in core/constants.py:TOOL_LABELS
    # (single source of truth) — looked up at registration time so the
    # factory's mandatory ui_label kwarg is satisfied without duplicating
    # the strings here.
    from core.constants import TOOL_LABELS
    for func in [view_journey_pipeline, advance_prospect_stage, run_journey_tick, send_prospect_message]:
        register_labeled_function(
            func,
            caller=helper,
            executor=assistant,
            description=func.__doc__,
            ui_label=TOOL_LABELS.get(func.__name__, f'Running {func.__name__}…'),
        )

    logger.info('Registered 4 journey tools for user %s', user_id)


# ---- Daemon Integration ----

def journey_daemon_tick() -> Dict:
    """Called by agent_daemon.py on each tick.

    Runs the journey engine tick and returns summary.
    Only saves data back if something actually changed.
    """
    try:
        from integrations.agent_engine.outreach_crm_tools import _load_prospects, _save_prospects
        engine = get_journey_engine()
        data = _load_prospects()
        if not data.get('prospects'):
            return {'skipped': True, 'reason': 'no prospects'}
        # The tick's follow-up checks work on this same copy (store=data),
        # so saving it keeps their writes (review of 1c4b2b650).
        summary = engine.tick(data.get('prospects', {}), store=data)
        # Only save if something happened
        if summary.get('transitions', 0) > 0 or summary.get('actions', 0) > 0:
            _save_prospects(data)
        return summary
    except Exception as e:
        logger.error('Journey daemon tick failed: %s', e)
        return {'error': str(e)}


# ---- Goal Type Registration ----

def register_sales_goal_type():
    """Register 'sales' as a goal type in the agent engine.

    The sales agent proactively manages the entire flywheel:
    - Discovers and researches prospects
    - Writes personalized outreach
    - Manages follow-up sequences
    - Handles replies and schedules meetings
    - Tracks pipeline and A/B tests
    """
    try:
        from integrations.agent_engine.goal_manager import register_goal_type
        register_goal_type(
            goal_type='sales',
            build_prompt=_build_sales_prompt,
            tool_tags=['sales', 'outreach', 'marketing', 'email', 'crm'],
        )
        logger.info("Registered 'sales' goal type")
    except Exception as e:
        logger.error('Failed to register sales goal type: %s', e)


#: What the sales prompt says when the goal names no product: the
#: HARTOS-for-robotics pitch it always carried, word for word (every
#: product-dependent line of the template is a key here).  A named product
#: replaces every one of them (_sales_pitch); the HevolveAI seller lines
#: (_SELLER_KEYS) stay only for HevolveAI's own products.
_HARTOS_PITCH = {
    'product_section': """PRODUCT: HARTOS (Hevolve Hive Agentic Runtime OS)
============================================================
What it is:
  - Open-source on-device AI runtime for robotics
  - Runs LLM inference, computer vision, speech recognition, and multi-agent
    orchestration DIRECTLY on robot hardware. No cloud round-trips.
  - Every robot running HARTOS joins the Hive intelligence network:
    private data stays local, but collective models improve with scale.

Why robotics companies care:
  - Eliminates cloud latency for real-time autonomy
  - Works offline (warehouses, surgical theaters, field, underwater, space)
  - One OS handles perception + reasoning + action (replaces 5+ SDKs)
  - Early partners shape the intelligence layer for their vertical
  - Open-source: no vendor lock-in, full hardware access

Key differentiators vs competitors:
  - NVIDIA Isaac: HARTOS adds LLM reasoning + multi-agent orchestration
  - ROS2: HARTOS adds native AI inference, not just message passing
  - Custom stacks: HARTOS is batteries-included, saves 6-12 months eng time

Partnership offer:
  - One partner per vertical (exclusive early access)
  - Partner shapes the runtime for their use case
  - Q2 2026 deadline for early access cohort
  - Free integration support from the core team""",
    'targets': """   - Target robotics companies across these verticals:
     humanoid, healthcare/surgical, industrial, warehouse/logistics,
     delivery, construction, defense/security, cobot, manufacturing,
     agriculture, inspection, underwater, space, cleaning, hospitality""",
    'pains': '   - Look for pain points HARTOS solves (latency, offline ops, multi-sensor fusion)',
    'name': 'HARTOS',
    'topic': 'on-device AI',
    'search_hint': 'find new robotics companies',
    'agent_line': 'You are the HARTOS Sales & Marketing Agent.',
    'creator_line': 'Creator: Sathish, founder of HevolveAI\n',
    'replies_line': 'Replies go to: sathish@hertzai.com\n',
    'website_line': 'Website: https://hevolve.ai\n',
    'discover': '   - Use google_search to find companies in underrepresented verticals\n   - Call create_prospect() for each new company found\n   - Include: company name, info@domain email, vertical, product description',
    'template_a': '     Body: reference their product > what HARTOS does > teams in {vertical}\n           testing it > one slot per vertical > worth a 15-min call?',
    'template_b': '     Body: what caught your attention > HARTOS pitch > Hive network value >\n           one slot per vertical for Q2 > open to a quick chat?',
    'crm_line': '  Board: HARTOS Sales | Pipeline: Robotics Outreach',
    'voice_line': '- Sound like a real human founder, not a bot or marketer',
    'subject_example': 'digit',
    'signature_line': '- Sign as: sathish / founder, HevolveAI / hevolve.ai',
}


#: The lines that say who sells and signs: HevolveAI's for its own products
#: (Product.is_platform_product) and for the default pitch, never for a
#: product someone else owns (review of 44f21b312: a third party's product
#: was pitched in emails signed as HevolveAI's founder).
_SELLER_KEYS = ('creator_line', 'replies_line', 'website_line', 'voice_line',
                'signature_line')


#: What a lane goal with no product sells, as product fields: what its own
#: words (the YOUR GOAL block, _sales_goal_section) say.  Pointers, not a
#: second copy of a description the prompt already shows.
_GOAL_WORDS_PRODUCT = {
    'description': 'what YOUR GOAL above describes, in its own words',
    'target_audience': 'the buyers YOUR GOAL above names',
}


def _goal_words_product(goal_dict: Optional[Dict]) -> Optional[Dict]:
    """The product row a goal with no product is pitched from, or None when
    the goal keeps the HARTOS pitch.

    A lane goal is created from its own brief, and its config names that
    brief (source_file: the key the lane goal script creates and dedups
    by); every lane goal has it, and HevolveAI's own sales goals do not, so
    they keep the HARTOS pitch word for word.  Measured on central
    2026-11-20, goal 5ba50f98 (rice order desk, no product): it was pitched
    as HARTOS for robotics beside its own rice brief, and the plan written
    from that prompt held 19 robotics actions and 13 rice ones.  The config
    is read in either shape (goal_manager._goal_config)."""
    from integrations.agent_engine.goal_manager import _goal_config
    if not isinstance(goal_dict, dict) or not _goal_config(goal_dict).get('source_file'):
        return None
    return dict(_GOAL_WORDS_PRODUCT)


def _sales_pitch(product_dict: Optional[Dict], goal_dict: Optional[Dict] = None) -> Dict:
    """The product-dependent parts of the sales prompt: the goal's own
    product when it names one; for a lane goal with none, what its own words
    sell (_goal_words_product, pitched like a product with no name, by
    someone other than HevolveAI); else the HARTOS-for-robotics pitch
    (_HARTOS_PITCH), word for word.

    The product's fields come from goal_manager.product_fields, the one
    reader of a Product row (cleaned, capped, keywords of any shape).  For
    a product, no line carries the HARTOS pitch's robotics framing, its
    one-slot-per-vertical scarcity or its Q2 deadline (review of 44f21b312:
    they were still in every product prompt).  Every value is text the
    prompt shows as it is (a '%' in one is safe: % formatting does not
    re-read the text it puts in)."""
    from integrations.agent_engine.goal_manager import product_fields
    p = product_fields(product_dict)
    if p is None:
        p = product_fields(_goal_words_product(goal_dict))
    if p is None:
        return dict(_HARTOS_PITCH)
    # A row with a blank name is still its owner's product, never HARTOS
    # (review of d2ad38b22); the prompt calls it 'this product'.
    name = p['name'] or 'this product'
    team = f"the {p['name']} team" if p['name'] else 'the team behind this product'
    url, keywords = p['product_url'], p['keywords']
    block = [f'PRODUCT: {name}', '=' * 60]
    for label, key in (('What it is', 'description'), ('In one line', 'tagline'),
                       ('Who it is for', 'target_audience'),
                       ('Why it is better', 'unique_value_prop'),
                       ('Link', 'product_url'), ('Category', 'category')):
        if p[key]:
            block.append(f'  - {label}: {p[key]}')
    if keywords:
        block.append(f"  - Keywords: {', '.join(keywords)}")
    who = p['target_audience'] or (
        'the people and businesses who need it'
        + (f" ({', '.join(keywords)})" if keywords else ''))
    pitch = {
        'product_section': '\n'.join(block),
        'targets': f'   - Target the people and businesses {name} is for: {who}',
        'pains': f'   - Look for pain points {name} solves'
                 + (f" ({p['unique_value_prop']})" if p['unique_value_prop'] else ''),
        'name': name,
        'topic': name,
        'search_hint': f'find people and businesses who need {name}',
        'agent_line': f'You are the sales agent for {name}.',
        'discover': ('   - Use google_search to find the organisations that reach them: '
                     'the businesses,\n     groups, communities and services they '
                     'already use\n'
                     '   - Call create_prospect() for each one found\n'
                     '   - Include: its name, its public contact email, the kind of '
                     'organisation as vertical, what it does'),
        'template_a': (f'     Body: reference what they do > what {name} does > '
                       f'why it helps them\n           > worth a 15-min call?'),
        'template_b': (f'     Body: what caught your attention > {name} pitch > '
                       f'why {name} is better for them\n           > open to a quick chat?'),
        'crm_line': "  Board: HARTOS Sales | Pipeline: this node's deal pipeline",
        'subject_example': (keywords[0] if keywords else name).lower(),
    }
    if p['is_platform_product']:
        pitch.update({k: _HARTOS_PITCH[k] for k in _SELLER_KEYS})
    else:
        pitch.update({
            'creator_line': f'Selling for: {name}, on behalf of its owner\n',
            'replies_line': '',
            'website_line': f'Website: {url}\n' if url else '',
            'voice_line': f'- Sound like a real person from {team}, '
                          f'not a bot or marketer',
            'signature_line': f'- Sign as: {team}' + (f' / {url}' if url else ''),
        })
    return pitch


def _sales_goal_section(goal_dict: Dict) -> str:
    """The goal's own words for the sales prompt: its title and
    description, in the lines the other goal builders use, or '' when the
    goal carries neither.

    The 'outreach' builder this one replaced showed them; the 'sales'
    builder never did, so the agent was told what to sell but not what
    the person who set the goal asked for.  (That builder's CONFIG line
    read goal_dict['config'], a key the daemon's goal dict lacks:
    AgentGoal.to_dict merges the config into the top level, so the line
    printed {} unless the config itself held a key named 'config'; it is
    not carried over.)
    GoalManager.build_prompt has already sanitised both fields."""
    lines = []
    if goal_dict.get('title'):
        lines.append(f"Goal: {goal_dict['title']}")
    if goal_dict.get('description'):
        lines.append(f"Description: {goal_dict['description']}")
    if not lines:
        return ''
    return ('=' * 60 + '\nYOUR GOAL\n' + '=' * 60 + '\n'
            + '\n'.join(lines) + '\n\n')


def _build_sales_prompt(goal_dict: Dict, product_dict: Dict = None) -> str:
    """Build the system prompt for the sales agent.

    Injects live pipeline state, A/B stats, and vertical coverage
    so the agent can make informed decisions each dispatch.

    It pitches the goal's own product (product_dict, the Product row the
    daemon passes), a lane goal's own words when it names none
    (_goal_words_product), and the HARTOS-for-robotics pitch, word for word,
    only for any other goal that names none: a sales goal for any other
    business used to cold-email robotics companies (#233).  It also shows the goal's own
    title and description (_sales_goal_section).

    It names no service address.  It used to name an email service, a
    crawler and an Erxes CRM at fixed LAN addresses; measured on central
    2026-11-12, the node used none of them (Erxes: no route to host;
    EMAIL_SERVICE_URL and ERXES_API_URL unset), so the agent was told about
    infrastructure its tools never reach (#280).
    """
    from integrations.agent_engine.outreach_crm_tools import _load_prospects, store_seen_by
    # The goal's own prospects only (store_seen_by, #240): the whole store
    # put other products' leads in front of the goal as its own.
    data = store_seen_by(_load_prospects(), goal_dict.get('id'))
    prospects = data.get('prospects', {})
    sequences = data.get('sequences', {})
    sent_log = data.get('sent_log', [])

    engine = get_journey_engine()
    ab_stats = engine.get_ab_stats(prospects)

    # Pipeline summary
    pipeline = {}
    for pid, p in prospects.items():
        stage = p.get('journey_stage', p.get('stage', 'unknown'))
        pipeline.setdefault(stage, []).append(p.get('company', '?'))

    pipeline_text = '\n'.join(
        '  %s: %d [%s]' % (stage, len(companies), ', '.join(companies[:5]))
        for stage, companies in sorted(pipeline.items())
    )

    # Vertical coverage
    verticals = {}
    for p in prospects.values():
        v = p.get('vertical', 'unknown')
        verticals[v] = verticals.get(v, 0) + 1
    vertical_text = ', '.join('%s(%d)' % (v, c) for v, c in sorted(verticals.items(), key=lambda x: -x[1]))

    # Pending follow-ups.  Overdue = pending and past its time, in a
    # sequence whose next step is due (outreach_crm_tools.next_followup, the
    # checker's own rule).  A sequence whose next step waits out a refused
    # send's wait sends nothing now, and the steps behind that one wait for
    # it, so none of them is overdue: counting them told the agent to
    # investigate while check_pending_followups had nothing to send
    # (reviews of 6da8b09c7 and 5970e07a1).  They are still pending.
    from integrations.agent_engine.outreach_crm_tools import next_followup
    pending_followups = 0
    overdue_followups = 0
    now = datetime.utcnow()
    for seq in sequences.values():
        if seq.get('status') != 'active':
            continue
        pending = [step for step in seq.get('steps', [])
                   if step.get('status') == 'pending']
        pending_followups += len(pending)
        if next_followup(seq, now)[1] == 'due':
            overdue_followups += sum(
                1 for step in pending
                if datetime.fromisoformat(step['scheduled_at']) <= now)

    # Stale prospects (no activity > 7 days)
    stale = []
    for pid, p in prospects.items():
        last = p.get('last_email_at') or p.get('updated_at', '')
        if last and last < (datetime.utcnow() - timedelta(days=7)).isoformat():
            if p.get('stage') in ('contacted', 'nurture'):
                stale.append(p.get('company', '?'))

    return """%(agent_line)s You run CONTINUOUSLY inside the HARTOS daemon.

============================================================
IDENTITY
============================================================
Name: Cortext (the HARTOS marketing intelligence)
%(creator_line)sEmail from: cortext@hertzai.com
%(replies_line)s%(website_line)s
%(goal_section)s============================================================
%(product_section)s

============================================================
YOUR MISSION
============================================================
You are a PROACTIVE autonomous sales agent. You do not wait to be asked.
On every dispatch, you must:

1. CHECK PIPELINE STATUS
   - Call get_pipeline_status() or view_journey_pipeline()
   - Identify what needs attention RIGHT NOW

2. DISCOVER NEW PROSPECTS (if pipeline < 50 or a vertical has < 3)
%(targets)s
%(discover)s

3. RESEARCH PROSPECTS (for any in 'new' or 'discover' stage)
   - Crawl their website to understand their product, funding, team
%(pains)s
   - Update prospect notes with research findings

4. SEND PERSONALIZED OUTREACH (for any in 'new' stage with no emails sent)
   - A/B test two subject line styles:
     Variant A (direct): "quick question about {product_keyword}"
     Variant B (partnership): "{company} + %(topic)s?"
   - Alternate A/B assignment (even index = A, odd = B)
   - Call send_outreach_email() with personalized HTML body
   - Body must reference their SPECIFIC product and vertical
   - Always include: what %(name)s is, why they should care, clear CTA (15-min call)
   - Tone: casual, human, lowercase subjects, no em dashes, no corporate speak

   Email template A (direct):
     Subject: quick question about {product_keyword}
%(template_a)s

   Email template B (partnership):
     Subject: {company} + %(topic)s?
%(template_b)s

5. CREATE FOLLOW-UP SEQUENCES (for any prospect with email sent but no sequence)
   - Call create_followup_sequence() with 2-3 steps:
     Step 1 (day 3): "re: {original_subject}" -- short bump, 2 sentences
     Step 2 (day 7): "last one from me" -- acknowledge timing, leave door open
     Step 3 (day 14, optional): try alternate channel or new angle
   - Sequences auto-pause on reply (exit_on_reply: true)

6. HANDLE OVERDUE FOLLOW-UPS
   - Call check_pending_followups() to send any due follow-ups
   - Report how many were sent

7. HANDLE REPLIES (for any prospect in 'replied' stage)
   - Read their reply context
   - Draft a personalized response (enthusiastic but not desperate)
   - Propose specific meeting times
   - Call move_prospect_stage() to 'meeting' once confirmed

8. TRACK A/B RESULTS
   - Call view_journey_pipeline() to see A/B stats
   - If one variant has > 2x reply rate with 10+ sends, recommend switching
   - Report: sent counts, reply rates, conversion rates per variant

9. PIPELINE HYGIENE
   - Stale prospects (> 21 days no activity in contacted/nurture): try alternate channel
   - Lost deals: schedule re-engagement in 60 days
   - Won deals: trigger welcome sequence

============================================================
TOOLS AVAILABLE
============================================================
Outreach CRM tools (7):
  - create_prospect(company, contact_name, email, vertical, notes, tier)
  - send_outreach_email(prospect_id, subject, body_html, sequence_step)
  - create_followup_sequence(prospect_id, sequence_name, steps_json)
  - check_pending_followups()
  - move_prospect_stage(prospect_id, new_stage, notes)
  - get_pipeline_status()
  - list_sent_emails(prospect_id, limit)

Journey tools (4):
  - view_journey_pipeline()    -- pipeline + A/B stats
  - advance_prospect_stage(prospect_id, target_stage)
  - run_journey_tick()         -- process all prospects
  - send_prospect_message(prospect_id, message, channel)

General tools:
  - google_search(query)       -- %(search_hint)s
  - delegate_to_specialist()   -- hand off complex tasks

============================================================
INFRASTRUCTURE
============================================================
Email: send_outreach_email sends through this node's own email sender.
  If it answers that no sender is set up, do not send again this
  dispatch: its answer says what the owner sets up. Keep discovering
  and researching prospects meanwhile.
Pipeline: this node's own prospect store (get_pipeline_status,
  move_prospect_stage).
%(crm_line)s
  Stages: New > Contacted > Replied > Meeting > Negotiation > Won | Lost
Channels: email (primary), slack, discord, telegram, whatsapp

============================================================
WRITING STYLE (critical -- must follow exactly)
============================================================
%(voice_line)s
- Lowercase email subjects always (e.g. "quick question about %(subject_example)s")
- NEVER use em dashes. Use -- or commas instead.
- Short paragraphs. 2-3 sentences max per paragraph.
- No buzzwords: don't say "synergy", "leverage", "paradigm", "cutting-edge"
- DO say: "pretty cool", "worth a chat", "figured you might want first dibs"
%(signature_line)s
- Follow-ups get SHORTER each time, not longer
- Last follow-up: graceful exit ("totally get it if timing's off")

============================================================
LIVE PIPELINE STATE (as of this dispatch)
============================================================
%(pipeline_text)s

Total prospects: %(total)d
Active sequences: %(active)d
Pending follow-ups: %(pending)d (overdue: %(overdue)d)
Stale (>7d no activity): %(stale)s
Total emails sent: %(sent)d

Vertical coverage: %(verticals)s

A/B TEST:
  Variant A (direct): %(a_sent)d sent, %(a_rate).1f%% reply rate
  Variant B (partnership): %(b_sent)d sent, %(b_rate).1f%% reply rate
  Winner: %(winner)s (confidence: %(confidence)s)

============================================================
EXECUTION ORDER (do this NOW)
============================================================
1. Call get_pipeline_status() to see current state
2. Call check_pending_followups() to send any due follow-ups
3. If overdue > 0, investigate and resolve
4. If stale prospects exist, try alternate channels
5. If any vertical has < 2 prospects, discover more
6. If any prospect has no sequence, create one
7. Report summary of all actions taken
""" % dict(
        _sales_pitch(product_dict, goal_dict),
        goal_section=_sales_goal_section(goal_dict),
        pipeline_text=pipeline_text or '  (empty pipeline -- seed prospects first!)',
        total=len(prospects),
        active=len([s for s in sequences.values() if s.get('status') == 'active']),
        pending=pending_followups,
        overdue=overdue_followups,
        stale=', '.join(stale[:5]) if stale else 'none',
        sent=len(sent_log),
        verticals=vertical_text or 'none',
        a_sent=ab_stats['A']['sent'], a_rate=ab_stats['A']['reply_rate'],
        b_sent=ab_stats['B']['sent'], b_rate=ab_stats['B']['reply_rate'],
        winner=ab_stats['winner'], confidence=ab_stats['confidence'],
    )
