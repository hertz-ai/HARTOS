"""
ResonanceIdentifier — Thin proxy for biometric operations.

All biometric ML (face embedding extraction, voice embedding extraction,
cosine similarity matching) lives in the HevolveAI sibling repo, or runs as
a model tool (hear_voice, integrations/audio/voiceprint.py).

HARTOS dispatches voice enrollment samples (audio bytes) to HevolveAI via
WorldModelBridge.  When HevolveAI is unavailable, enrollment returns False.
Faces are never enrolled: detection only, no recognition, no stored
biometrics (owner 2026-11-29).  Who the person is comes from the channel identity (user_id from
API/WebSocket); which voice spoke is a hint from hear_voice, never a gate.
"""

import base64
import logging

logger = logging.getLogger(__name__)


class ResonanceIdentifier:
    """Dispatch biometric operations to HevolveAI. No local ML."""

    def hear_voice(self, user_id: str, audio_path, words: str = '', voiced=None):
        """Which voice on ``user_id``'s device said ``words`` (the audio file
        the device sent): {'voice': 'A', 'score': .., 'new': ..} or None.

        ``voiced``: the speech labelled in that audio, which the voiceprint
        is taken from (an open mic's final; C8, identity design 12-03, review
        F2: it comes through here, never to voiceprint directly).  None hears
        the whole audio, as the phone's clip is heard.

        The one place speaker identity is asked for (hartos-52's review of V1:
        the diarization sidecar and the transcribe route both come here, no
        second pipeline).  Owner 2026-11-19: "HARTOS can use models as tools,
        don't bundle is the only rule", so this runs the speaker model as a
        tool (integrations/audio/voiceprint.py) whose weights model setup
        fetches on need; voiceprints stay in memory (session consent covers
        it).  A hint for the agent's turn only: nothing may gate on it.

        The person's current agent goes with it: the prompt_id their own
        latest turn was with (phonetic_tool.current_agent, which both hearing
        routes read here; S0, identity design 12-03, review F1), or None
        before any turn.  It says whose persona voice profiles the voice may
        match, and authorises nothing."""
        person = str(user_id or '')
        agent = None
        try:
            from integrations.service_tools.phonetic_tool import current_agent
            agent = current_agent(person) if person else None
        except Exception as e:
            logger.warning(f"The person's current agent could not be read: {e}")
        try:
            from integrations.audio import voiceprint
            return voiceprint.hear(person, audio_path, words, voiced=voiced, agent=agent)
        except Exception as e:
            logger.warning(f"Voice could not be told apart: {e}")
            return None

    def enroll_voice(self, user_id: str, audio_bytes: bytes,
                     base_dir: str = None) -> bool:
        """Dispatch voice enrollment to HevolveAI."""
        return self._dispatch_enrollment('voice', user_id, audio_bytes)

    def _dispatch_enrollment(self, modality: str, user_id: str,
                              raw_bytes: bytes) -> bool:
        """Send biometric data to HevolveAI for enrollment."""
        try:
            from integrations.agent_engine.world_model_bridge import get_world_model_bridge
            bridge = get_world_model_bridge()
            bridge.record_interaction(
                user_id=user_id,
                prompt_id='biometric_enrollment',
                prompt=base64.b64encode(raw_bytes[:4096]).decode('ascii'),
                response='',
                model_id=f'biometric_{modality}_enroll',
            )
            return True
        except ImportError:
            return False
        except Exception as e:
            logger.debug(f"Biometric enrollment dispatch failed: {e}")
            return False
