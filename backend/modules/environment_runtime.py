"""
Glue between the frames pipeline and modules/environment.py.

Kept in its own file so routes/frames.py needs only three one-line hooks.
Every entry point is guarded: a failure here is logged and ignored, it can
never break the trust-score pipeline.

Switch everything off with the environment variable DV_ENV_CHECKS=0.
Demo pages (uploaded videos / live demo) are left exactly as they were.
"""
from __future__ import annotations

import os
import time

from modules.environment import EnvironmentAnalyzer, enhance_for_detection, light_adjusted_snr

ENABLED = os.getenv('DV_ENV_CHECKS', '1').strip() != '0'
ALERT_COOLDOWN_S = 180.0      # a condition that just continues: remind at most every 3 minutes
REALERT_MIN_GAP_S = 15.0      # a condition that went away and came back: tell the interviewer again
STATUS_REFRESH_S = 5.0        # candidate banner is refreshed at least this often
# Temporary calibration aid: saves the first ~90 s of frames of each candidate session under
# backend/uploads/env_debug/<session>/ so thresholds can be tuned on real webcam data. Switch off with DV_ENV_DEBUG=0.
DEBUG = os.getenv('DV_ENV_DEBUG', '1').strip() != '0'
DEBUG_MAX_FRAMES = 450      # saved frames per session (every 3rd frame, ~2 min)
DEBUG_EVERY = 3


def _env(analyzers: dict):
    """The session's analyzer, created on first use. None when switched off / demo."""
    if not ENABLED or analyzers.get('is_demo'):
        return None
    env = analyzers.get('env')
    if env is None:
        env = analyzers['env'] = EnvironmentAnalyzer()
    return env


def detection_frame(frame, analyzers: dict):
    """Frame to run FACE DETECTION on: brightened in a dim/dark room, else as is.

    Only landmark positions come from this copy; pulse colours are always read
    from the original frame.
    """
    try:
        env = analyzers.get('env') if ENABLED else None
        if env is not None and env.light in ('dim', 'dark'):
            return enhance_for_detection(frame)
    except Exception as e:  # pragma: no cover - defensive
        print(f"[Env] enhance failed: {e!r}")
    return frame


def adjust_snr(snr_db: float, analyzers: dict) -> float:
    """Pulse SNR for the trust score: a bad reading in a dim room is not fraud."""
    try:
        env = analyzers.get('env') if ENABLED else None
        if env is not None:
            return light_adjusted_snr(snr_db, env.light)
    except Exception as e:  # pragma: no cover - defensive
        print(f"[Env] snr adjust failed: {e!r}")
    return snr_db


async def step(session_id: str, frame, landmarks, analyzers: dict, websocket,
               publish_once, make_alert) -> None:
    """Analyse one frame; publish alerts and tell the candidate when needed."""
    try:
        env = _env(analyzers)
        if env is None:
            return
        now = time.time()
        telemetry = None
        try:
            from api.routes.ws_handlers import _get_telemetry   # lazy: avoids an import cycle
            telemetry = _get_telemetry(session_id)
        except Exception:
            pass
        if telemetry is not None and landmarks:
            # The server can see a face even if the browser tracker lost it in the dark
            telemetry['env_face_seen_at'] = now

        snap = env.update(frame, landmarks, now=now)
        if DEBUG:
            _dump(session_id, frame, landmarks, analyzers, env, now)
        if snap is None:
            return
        if telemetry is not None:
            telemetry['env_light'] = snap['light']

        # A condition that ends and later returns is a NEW episode: the interviewer is told again
        # (after a short gap). A condition that simply continues is only repeated every few minutes.
        active_before = analyzers.get('_env_active', set())
        active_now = set()
        for a in snap['alerts']:
            active_now.add(a['alert_type'])
            cooldown = ALERT_COOLDOWN_S if a['alert_type'] in active_before else REALERT_MIN_GAP_S
            await publish_once(session_id, analyzers,
                               make_alert(a['alert_type'], a['severity'], a['module'], a['text'], a['value']),
                               cooldown=cooldown)
        analyzers['_env_active'] = active_now

        if websocket is not None and (snap['changed'] or now - analyzers.get('_env_status_at', 0.0) >= STATUS_REFRESH_S):
            analyzers['_env_status_at'] = now
            await websocket.send_json({'type': 'ENV_STATUS', 'light': snap['light'],
                                       'background': snap['background'], 'tips': snap['tips']})
    except Exception as e:
        print(f"[Env] step failed (ignored): {e!r}")


def _dump(session_id, frame, landmarks, analyzers, env, now) -> None:
    """Calibration aid (see DEBUG): frame + face box + current state, capped per session."""
    try:
        import json
        import cv2
        from modules.environment import _face_box
        n = analyzers.get('_env_dbg_n', 0)
        if n >= DEBUG_MAX_FRAMES:
            return
        analyzers['_env_dbg_seen'] = analyzers.get('_env_dbg_seen', 0) + 1
        if analyzers['_env_dbg_seen'] % DEBUG_EVERY:
            return
        d = os.path.join('uploads', 'env_debug', ''.join(c for c in session_id if c.isalnum() or c in '-_'))
        os.makedirs(d, exist_ok=True)
        h, w = frame.shape[:2]
        box = _face_box(landmarks, w, h) if landmarks else None
        cv2.imwrite(os.path.join(d, f'{n:05d}.jpg'), frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
        with open(os.path.join(d, 'meta.jsonl'), 'a') as f:
            f.write(json.dumps({'i': n, 't': round(now, 3), 'box': list(box) if box else None,
                                'light': env.light, 'light_value': round(env.light_value, 1),
                                'bg': env.background, 'm': env.metrics,
                                'lm': len(landmarks) if landmarks else 0, 'yaw': analyzers.get('_last_yaw'),
                                'err': analyzers.get('_fm_err'), 'seen': analyzers['_env_dbg_seen']}) + '\n')
        analyzers['_env_dbg_n'] = n + 1
    except Exception:
        analyzers['_env_dbg_n'] = DEBUG_MAX_FRAMES   # never retry a failing dump
