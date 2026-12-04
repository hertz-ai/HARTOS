"""
ResonanceIdentifier — Thin proxy for biometric operations.

All biometric ML (voice embedding extraction, cosine similarity matching)
lives in the HevolveAI sibling repo, or runs as a model tool (hear_voice,
integrations/audio/voiceprint.py).

HARTOS dispatches voice enrollment samples (audio bytes) to HevolveAI via
WorldModelBridge.  When HevolveAI is unavailable, enrollment returns False.
Faces are never enrolled: detection only, no recognition, no stored
biometrics (owner 2026-11-29).  Who the person is comes from the channel
identity (user_id from API/WebSocket); which voice spoke is a hint from
hear_voice, never a gate.  A persona's first voice profile is bound by sight
once (bind_by_sight): the camera is asked who is talking, never who someone
is, and no face is kept.
"""

import base64
import logging
from typing import Optional

logger = logging.getLogger(__name__)

#: The one question bind_by_sight asks about a frame (C11, identity design
#: 12-03).  It lists the agent's personas and names no person: asked what
#: "the user" is doing, the caption model put a person into 12 of 26 pictures
#: that show nobody (measured 11-29, vision_service._describe_frame).
WHO_IS_TALKING_PROMPT = (
    'This is one frame from a camera. Names, each with a description, of who may '
    'be seen in it:\n{personas}\n'
    'Answer with ONLY this JSON object and nothing else:\n'
    '{{"someone_in_view": <true or false>, "talking": "<yes, no or unsure>", '
    '"who": "<one of the names above, none or unsure>"}}\n'
    'someone_in_view is true when anyone can be seen. talking is yes when someone '
    'seen is speaking in this frame (lips apart mid-word), no when nobody seen is, '
    'and unsure when the frame cannot show it. who is the name whose description '
    'fits whoever is speaking; none when no name fits; unsure when more than one '
    'name could fit or it cannot be told.')


def who_is_talking(vision, frame_bytes: bytes, personas) -> Optional[dict]:
    """Who in one camera frame is talking, among the agent's ``personas``
    ([{'name', 'description'}, ...]), asked once of the running vision
    service ``vision`` (VisionService.ask_frame: temperature 0, no server
    started, nothing captioned or kept).  {'someone_in_view': bool,
    'talking': 'yes' | 'no' | 'unsure', 'who': a persona's name as the agent
    spells it, or what the model wrote ('none', 'unsure', another name)}, or
    None with no usable answer (C11, identity design 12-03)."""
    from core.flow_progress import persona_named
    from integrations.vlm.parser import extract_json
    listed = '\n'.join('- %s: %s' % (p['name'].strip(), str(p.get('description') or '').strip())
                       for p in personas)
    answer = vision.ask_frame(frame_bytes, WHO_IS_TALKING_PROMPT.format(personas=listed))
    got = extract_json(answer) if answer else None
    if not isinstance(got, dict):
        return None
    talking = str(got.get('talking') or '').strip().lower()
    said = str(got.get('who') or '').strip()
    return {'someone_in_view': got.get('someone_in_view') is True,
            'talking': talking if talking in ('yes', 'no') else 'unsure',
            'who': persona_named(said, [p['name'] for p in personas]) or said.lower() or 'unsure'}


class ResonanceIdentifier:
    """Dispatch biometric operations to HevolveAI. No local ML."""

    def hear_voice(self, user_id: str, audio_path, words: str = '', voiced=None,
                   emb=None):
        """Which voice on ``user_id``'s device said ``words`` (the audio file
        the device sent): {'voice': 'A', 'score': .., 'new': ..} or None.

        ``voiced``: the speech labelled in that audio, which the voiceprint
        is taken from (an open mic's final; C8, identity design 12-03, review
        F2: it comes through here, never to voiceprint directly).  None hears
        the whole audio, as the phone's clip is heard.  ``emb``: that
        voiceprint, when persona_voice already took it before the final's
        decode (C12), so CAM++ runs once per final.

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
            return voiceprint.hear(person, audio_path, words, voiced=voiced, agent=agent,
                                   **({'emb': emb} if emb else {}))
        except Exception as e:
            logger.warning(f"Voice could not be told apart: {e}")
            return None

    def persona_voice(self, user_id: str, audio) -> Optional[dict]:
        """Which persona of the person's current agent speaks in ``audio``
        (PCM16 of one open-mic final's labelled speech), asked BEFORE that
        final is decoded (C12, identity design 12-03, review F5): {'agent':
        prompt_id, 'persona': a persona's name or None, 'emb': CAM++'s
        voiceprint or None}, or None with no current agent.  Any persona of
        the agent counts (owner 12-01: "a device's signed-in persona never
        decides whose a clip is").  Nothing moves: the voiceprint goes back
        to hear_voice after the send (its ``emb``)."""
        person = str(user_id or '')
        try:
            from integrations.service_tools.phonetic_tool import current_agent
            agent = current_agent(person) if person else None
        except Exception as e:
            logger.warning(f"The person's current agent could not be read: {e}")
            return None
        if not agent:
            return None
        try:
            from integrations.audio import voiceprint
            persona, emb = voiceprint.persona_of(person, agent, audio)
        except Exception as e:
            logger.warning(f"The voice could not be matched to a persona: {e}")
            return None
        return {'agent': agent, 'persona': persona, 'emb': emb}

    def bind_by_sight(self, user_id: str, voiced: bytes, seen_from: float,
                      seen_to: float) -> Optional[str]:
        """The first voice signature of one of the person's current agent's
        personas, acquired by sight, once (C11, identity design 12-03; owner
        12-03: "if you see and localise the audio then we are good , one off ,
        leverage vision service for first voice signature acquisition").

        ``voiced``: the labelled speech of one open-mic final whose one voice
        no persona profile named (C8's audio); ``seen_from``..``seen_to``: the
        final's longest labelled span on the camera's clock (time.monotonic).
        When the agent has a persona with no voice profile yet, the speech is
        at least voiceprint.MIN_SECONDS, the camera is not turned off for the
        agent (consent_service.turned_off_for), and a running VisionService
        holds a camera frame of this person from that span (its
        FrameStore.frames_between, through the sense gate), the frame nearest
        the span's middle is asked who_is_talking, once.  talking 'yes' and a
        persona with no profile yet binds that persona's profile from
        ``voiced`` (voiceprint.bind), kept on the device with the person's mic
        consent (C10).  'unsure' (the camera cannot tell two personas apart),
        'no', another name or no answer binds nothing.

        Only frames an agent's camera already sent are read: it never wakes or
        holds the camera.  Nothing is captioned, stored or posted, and the
        frame is not kept; one line is logged, never the image.  Returns the
        persona bound, or None."""
        person = str(user_id or '')
        try:
            from integrations.service_tools.phonetic_tool import current_agent
            agent = current_agent(person) if person else None
        except Exception as e:
            logger.warning(f"The person's current agent could not be read: {e}")
            return None
        if not agent:
            return None
        from core.flow_progress import agent_personas
        from integrations.audio import voiceprint
        personas = agent_personas(agent)
        held = voiceprint.bound(person, agent)
        unbound = [p['name'] for p in personas if p['name'] not in held]
        if (not unbound or len(voiced or b'') // 2
                < voiceprint.MIN_SECONDS * voiceprint.SAMPLE_RATE):
            return None
        asked = self._asked_by_sight(person, agent, personas, seen_from, seen_to)
        if asked is None:
            return None
        seen, n_frames = asked
        from core.flow_progress import persona_named
        persona = (persona_named(seen['who'], unbound)
                   if seen and seen['talking'] == 'yes' else None)
        bound = bool(persona) and voiceprint.bind(person, agent, persona, voiced)
        logger.info("Voice identity by sight: agent %s, %d frame(s) in the span, answer %s, "
                    "bound %s", agent, n_frames, seen, persona if bound else 'none')
        return persona if bound else None

    def talking_by_sight(self, user_id: str, seen_from: float,
                         seen_to: float) -> Optional[str]:
        """What the camera saw while Whisper wrote words NeMo's labels left
        undecided (C13, identity design 12-03, review F6: the camera teaches
        speech_confidence and never decides a final): 'real' when one of the
        person's current agent's personas is seen talking, 'generated' when
        someone is seen and nobody is talking, None otherwise: nobody in
        view (never a lesson, owner 11-24), unsure, a talker who is none of
        the personas (a TV), no agent or personas, the camera off, no frame.
        ``seen_from``..``seen_to``: the words' time on the camera's clock
        (time.monotonic).  One question about one frame (_asked_by_sight);
        one line is logged, never the image."""
        person = str(user_id or '')
        try:
            from integrations.service_tools.phonetic_tool import current_agent
            agent = current_agent(person) if person else None
        except Exception as e:
            logger.warning(f"The person's current agent could not be read: {e}")
            return None
        if not agent:
            return None
        from core.flow_progress import agent_personas, persona_named
        personas = agent_personas(agent)
        if not personas:
            return None
        asked = self._asked_by_sight(person, agent, personas, seen_from, seen_to)
        if asked is None:
            return None
        seen, n_frames = asked
        taught = None
        if seen and seen['talking'] == 'yes' and persona_named(
                seen['who'], [p['name'] for p in personas]):
            taught = 'real'
        elif seen and seen['someone_in_view'] and seen['talking'] == 'no':
            taught = 'generated'
        logger.info("Speech or not by sight: agent %s, %d frame(s) in the span, answer %s, "
                    "taught %s", agent, n_frames, seen, taught or 'nothing')
        return taught

    def _asked_by_sight(self, person: str, agent, personas, seen_from: float,
                        seen_to: float):
        """ONE question to the running vision model about ONE camera frame of
        ``person`` taken in ``seen_from``..``seen_to`` (time.monotonic), the
        frame nearest the middle: who_is_talking among ``personas``.  (its
        answer, how many frames lay in the span), or None: the camera is
        turned off for ``agent``, no vision service runs, or no frame lies in
        the span.  Only frames an agent's camera already sent are read: it
        never wakes or holds the camera.  The one asking place of
        bind_by_sight (C11) and talking_by_sight (C13)."""
        try:
            from integrations.social.consent_service import turned_off_for
            if turned_off_for('camera_capture', agent):
                return None
            from integrations.vision.vision_service import running_vision_services
            running = running_vision_services()
        except Exception as e:
            logger.warning(f"The camera could not be asked about a voice: {e}")
            return None
        frames, vision = [], None
        for vision in running:
            frames = vision.store.frames_between(person, seen_from, seen_to)
            if frames:
                break
        if not frames:
            return None
        middle = (seen_from + seen_to) / 2.0
        frame = min(frames, key=lambda taken: abs(taken[0] - middle))[1]
        return who_is_talking(vision, frame, personas), len(frames)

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
