"""
Environment checks for the candidate's camera feed (advisory, additive).

Two features, both computed on the 320x240 frames the server already receives:

1. LOW-LIGHT HANDLING ("dark background challenges")
   A dim room or a dark screen makes the pulse (rPPG), sensor-noise (PRNU) and
   face tracking unreliable. That must never look like fraud. This module
     * classifies the lighting on the candidate's FACE as ok / dim / dark
       (smoothed, with hysteresis, so a passing shadow does not flip it),
     * produces a brightened copy of the frame for face *detection only*,
     * says what to tell the candidate, and
     * offers a conservative fix for the pulse score (see light_adjusted_snr).
   A dark background with a well-lit face is fine: only the face matters.

2. FAKE-BACKGROUND RECOGNITION
   Looks at the area behind the person (outside a head-and-shoulders region
   built from the face landmarks) and reports one of:
     real      - behaves like a camera looking at a room
     blurred   - background noise/detail far below the face (blur or a
                 "studio effect"); common and often innocent
     replaced  - the background is frozen: pixel-identical frame to frame
                 while the same camera's face is noisy (a still image)
     looped    - the background moves but repeats exactly (a recorded loop)
     unknown   - not enough evidence (too dark, no face, warming up)

Nothing here changes the trust score by itself. The caller publishes the
alerts this module returns and shows the tips to the candidate.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

import cv2
import numpy as np

# ── Lighting (mean grey level of the face region, 0-255) ──────────────────
LIGHT_DARK_BELOW = 45.0     # below this the face is too dark to verify
LIGHT_DIM_BELOW = 75.0      # below this: usable but low confidence
LIGHT_HYSTERESIS = 8.0      # must clear a threshold by this much to go back up
LIGHT_DWELL_S = 3.0         # a new state must hold this long before it applies
# Webcams auto-expose: a few seconds after the room light goes off the face is
# bright again, so face brightness alone cannot see a dark room. The scene's
# highlights (95th percentile of grey) and overall mean still drop, so lighting
# is also judged against what THIS session looked like when it was well lit.
HIGHLIGHT_ABS_DIM = 110.0   # scene highlights below this: dim whatever the baseline
HIGHLIGHT_ABS_OK = 125.0
DROP_RATIO_DIM = 0.72       # highlights AND mean both below this share of the baseline: dim
DROP_RATIO_OK = 0.85        # ...back above this share (both): ok again
DROP_MIN_ABS = 35.0         # ignore small absolute changes (a saturated 255 baseline)

# ── Background evaluation ─────────────────────────────────────────────────
EVAL_EVERY_S = 0.5          # light + background are evaluated twice a second
MIN_BG_PIXELS = 900         # of 76,800; fewer valid pixels = cannot judge
MIN_FACE_PIXELS = 400
FACE_NOISE_MIN = 0.4        # face noise below this: camera too clean to compare
BLUR_NOISE_RATIO = 0.45     # background noise / face noise below this...
BLUR_DETAIL_MAX = 0.70      # ...AND background fine detail (mean |Laplacian|) below this = blurred.
                            # Real rooms measured 1.0-1.7 (lit or dim); strong blur 0.3-0.4. Noise alone
                            # cannot tell a dim real room (webcam denoising) from a blur.
BLUR_NEEDS_OK_S = 10.0      # lighting must have been ok this long (auto-exposure has settled)
FROZEN_TEMPORAL_RATIO = 0.12  # background frame-to-frame change vs expected noise
FROZEN_ABS_DIFF = 0.25      # ...and under this many grey levels in absolute terms
EVIDENCE_NEEDED = 6         # consecutive evaluations (~3 s) before a verdict
LOOP_MIN_LAG_S = 4.0
LOOP_MAX_HISTORY_S = 90.0
LOOP_MATCH_DIFF = 0.10      # mean abs difference counted as "the same picture"
LOOP_MOTION_DIFF = 1.0      # the background must actually move to be a loop
LOOP_EVIDENCE_NEEDED = 3    # consecutive confirmations (~6 s)

_SIG_W, _SIG_H = 32, 24
# Loop detection looks only at fixed outer strips (top and the upper left/right
# sides), where the person rarely is, so their movement cannot break a match.
_SIG_MASK = np.zeros((_SIG_H, _SIG_W), bool)
_SIG_MASK[:5, :] = True
_SIG_MASK[:16, :5] = True
_SIG_MASK[:16, -5:] = True

TIPS = {
    'dark': ("It is too dark for us to verify you reliably. Turn on a light in front of "
             "you (not behind you) and raise your screen brightness."),
    'dim': ("Your lighting is low. For the smoothest check, add a lamp facing you "
            "or brighten your screen."),
    'blurred': ("A blurred or studio-effect background is on. If you can, turn off camera "
                "background effects so the check can run fully."),
    'replaced': ("Your background looks like a still image. Please turn off any virtual "
                 "background and show your real surroundings."),
    'looped': ("Your background looks like a repeating video. Please turn off any virtual "
               "background and show your real surroundings."),
}


def light_adjusted_snr(snr_db: float, light_state: str) -> float:
    """Pulse SNR to feed the trust score when the room is dim or dark.

    In low light the pulse signal is buried in sensor noise, so a bad reading
    says nothing about whether the person is real. Clamp a *negative* SNR to 0
    (the score's existing "no usable signal" level: partial points, no
    CRITICAL alert). A good reading is never changed. Deliberately NOT a free
    pass: it can lift the pulse score to at most the neutral level.
    """
    if light_state in ('dim', 'dark'):
        return max(float(snr_db), 0.0)
    return float(snr_db)


def enhance_for_detection(frame_bgr: np.ndarray) -> np.ndarray:
    """Brightened copy of the frame for face DETECTION only.

    Adaptive gamma (brings the mean toward ~110) followed by CLAHE on the
    luminance channel. Colour channels are never used for the pulse from this
    copy; landmarks found on it apply unchanged to the original frame because
    geometry is not altered.
    """
    gray_mean = float(cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY).mean())
    gamma = 1.0
    if gray_mean < 105.0:
        gamma = float(np.clip(np.log(110.0 / 255.0) / np.log(max(gray_mean, 8.0) / 255.0), 0.35, 1.0))
    lut = (np.power(np.arange(256, dtype=np.float32) / 255.0, gamma) * 255.0).astype(np.uint8)
    out = cv2.LUT(frame_bgr, lut)
    lab = cv2.cvtColor(out, cv2.COLOR_BGR2LAB)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    lab[:, :, 0] = clahe.apply(lab[:, :, 0])
    return cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)


def _face_box(landmarks, w: int, h: int) -> Optional[Tuple[int, int, int, int]]:
    if not landmarks:
        return None
    try:
        xs = [float(p.x) for p in landmarks]
        ys = [float(p.y) for p in landmarks]
    except Exception:
        return None
    x0, x1 = int(max(0.0, min(xs)) * w), int(min(1.0, max(xs)) * w)
    y0, y1 = int(max(0.0, min(ys)) * h), int(min(1.0, max(ys)) * h)
    if x1 - x0 < 16 or y1 - y0 < 16:
        return None
    return x0, y0, x1, y1


def _person_mask(shape: Tuple[int, int], box: Tuple[int, int, int, int]) -> np.ndarray:
    """255 where the PERSON may be: head (with hair) and shoulders/torso."""
    h, w = shape
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    cx, cy = (x0 + x1) // 2, (y0 + y1) // 2
    m = np.zeros((h, w), np.uint8)
    cv2.ellipse(m, (cx, cy - int(0.10 * bh)), (int(0.95 * bw), int(1.0 * bh)), 0, 0, 360, 255, -1)
    neck_top = y1 - int(0.1 * bh)
    pts = np.array([[cx - int(0.55 * bw), neck_top], [cx + int(0.55 * bw), neck_top],
                    [cx + int(2.1 * bw), h - 1], [cx - int(2.1 * bw), h - 1]], np.int32)
    cv2.fillPoly(m, [pts], 255)
    return m


def _flat_valid(gray: np.ndarray) -> np.ndarray:
    """Pixels fit for noise measurement: not clipped, not on strong edges."""
    g = gray.astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    grad = np.abs(gx) + np.abs(gy)
    return (gray >= 12) & (gray <= 245) & (grad < 60.0)


def _noise_sigma(gray: np.ndarray, region: np.ndarray) -> Tuple[float, int]:
    """Robust sensor-noise estimate (MAD of the high-pass residual) over `region`."""
    if region.sum() == 0:
        return 0.0, 0
    g = gray.astype(np.float32)
    resid = g - cv2.GaussianBlur(g, (0, 0), 1.2)
    vals = resid[region]
    sigma = 1.4826 * float(np.median(np.abs(vals - np.median(vals))))
    return sigma, int(region.sum())


class EnvironmentAnalyzer:
    """Per-session low-light and background analysis. Safe to call every frame."""

    def __init__(self) -> None:
        self.light: str = 'ok'
        self.background: str = 'unknown'
        self.light_value: float = 255.0
        self._base_s: Optional[float] = None    # baseline scene highlights (p95 grey)
        self._base_m: Optional[float] = None    # baseline overall mean
        self._pending: Optional[Tuple[str, float]] = None   # (state, since)
        self._ok_since: Optional[float] = None
        self._last_eval: float = 0.0
        self._prev_gray: Optional[np.ndarray] = None
        self._prev_t: float = 0.0
        self._sigs: Deque[Tuple[float, np.ndarray]] = deque()
        self._ev: Dict[str, int] = {'blurred': 0, 'replaced': 0, 'looped': 0}
        self._clean: int = 0
        self.metrics: Dict[str, float] = {}

    # -- light -----------------------------------------------------------
    def _classify_light(self, value: float, s95: float = 255.0, mean: float = 255.0) -> str:
        cur = self.light
        up = LIGHT_HYSTERESIS
        bs, bm = self._base_s, self._base_m
        dropped = (bs is not None and s95 < DROP_RATIO_DIM * bs and bs - s95 > DROP_MIN_ABS
                   and bm is not None and mean < DROP_RATIO_DIM * bm and bm - mean > DROP_MIN_ABS * 0.5)
        recovered = (bs is None or (s95 >= DROP_RATIO_OK * bs or bs - s95 <= DROP_MIN_ABS)
                     or (bm is not None and mean >= DROP_RATIO_OK * bm))
        if value < LIGHT_DARK_BELOW or mean < LIGHT_DARK_BELOW - 5:
            return 'dark'
        dim_now = value < LIGHT_DIM_BELOW or s95 < HIGHLIGHT_ABS_DIM or dropped
        if cur == 'ok':
            return 'dim' if dim_now else 'ok'
        ok_back = (value >= LIGHT_DIM_BELOW + up and s95 >= HIGHLIGHT_ABS_OK and recovered and not dropped)
        if cur == 'dim':
            return 'ok' if ok_back else 'dim'
        # dark: leave only once clearly above the dark band
        if value >= LIGHT_DARK_BELOW + up and mean >= LIGHT_DARK_BELOW + 5:
            return 'ok' if ok_back else 'dim'
        return 'dark'

    def _update_baseline(self, s95: float, mean: float) -> None:
        """Remember how bright the scene is when the lighting is fine (frozen while dim/dark)."""
        if self.light != 'ok' or self._pending is not None:
            return
        if self._base_s is None:
            self._base_s, self._base_m = s95, mean
            return
        a = 0.3 if s95 > self._base_s else 0.01          # rises fast, falls slowly
        self._base_s += a * (s95 - self._base_s)
        a = 0.3 if mean > self._base_m else 0.01
        self._base_m += a * (mean - self._base_m)

    def _update_light(self, value: float, now: float, s95: float = 255.0, mean: float = 255.0) -> None:
        self.light_value = value
        target = self._classify_light(value, s95, mean)
        if target == self.light:
            self._pending = None
            self._update_baseline(s95, mean)
            return
        if self._pending is None or self._pending[0] != target:
            self._pending = (target, now)
            return
        if now - self._pending[1] >= LIGHT_DWELL_S:
            self.light = target
            self._pending = None
            self._ok_since = now if target == 'ok' else None

    # -- main entry ------------------------------------------------------
    def update(self, frame_bgr: np.ndarray, landmarks=None, now: Optional[float] = None) -> Optional[Dict]:
        """Feed one frame. Returns a status dict about twice a second, else None."""
        now = time.time() if now is None else now
        h, w = frame_bgr.shape[:2]
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        box = _face_box(landmarks, w, h)
        # Every frame goes into the loop buffer (cheap): a repeating video only
        # matches itself on the exact same frame, so sampling must not skip any.
        if self.light != 'dark':
            self._push_signature(gray, now)
        if now - self._last_eval < EVAL_EVERY_S:
            return None
        self._last_eval = now

        # lighting on the face (or the middle of the frame when no face)
        if box:
            x0, y0, x1, y1 = box
            px, py = int(0.2 * (x1 - x0)), int(0.2 * (y1 - y0))
            roi = gray[y0 + py:y1 - py, x0 + px:x1 - px]
        else:
            roi = gray[h // 4: 3 * h // 4, w // 4: 3 * w // 4]
        if self.light == 'ok' and self._ok_since is None:
            self._ok_since = now
        s95 = float(np.percentile(gray, 95))
        mean = float(gray.mean())
        self._update_light(float(roi.mean()) if roi.size else mean, now, s95, mean)

        prev_light = self.light
        verdict_changed = self._update_background(gray, box, now)
        self.metrics.update({'S': round(s95, 1), 'M': round(mean, 1),
                             'B': round(self._base_s, 1) if self._base_s is not None else -1.0})
        return self.snapshot(changed=verdict_changed or prev_light != self.light)

    # -- background ------------------------------------------------------
    def _update_background(self, gray: np.ndarray, box, now: float) -> bool:
        before = self.background
        prev, prev_t = self._prev_gray, self._prev_t
        self._prev_gray, self._prev_t = gray, now

        if box is None or self.light == 'dark':
            self._reset_evidence()
            self.background = 'unknown'
            return self.background != before

        h, w = gray.shape
        person = _person_mask(gray.shape, box)
        bg_region = (person == 0)
        bg_region[:4, :] = bg_region[-4:, :] = False
        bg_region[:, :4] = bg_region[:, -4:] = False
        x0, y0, x1, y1 = box
        face_region = np.zeros_like(bg_region)
        face_region[y0:y1, x0:x1] = True

        valid = _flat_valid(gray)
        bg_v, face_v = bg_region & valid, face_region & valid
        bg_sigma, n_bg = _noise_sigma(gray, bg_v)
        face_sigma, n_face = _noise_sigma(gray, face_v)

        tdiff = None
        if prev is not None and now - prev_t < 2.0:
            both = bg_v & _flat_valid(prev)
            if both.sum() >= MIN_BG_PIXELS:
                tdiff = float(np.mean(np.abs(gray.astype(np.float32) - prev.astype(np.float32))[both]))

        detail = None
        if int(bg_region.sum()) >= MIN_BG_PIXELS:
            lap = np.abs(cv2.Laplacian(cv2.GaussianBlur(gray.astype(np.float32), (0, 0), 0.8), cv2.CV_32F))
            detail = float(lap[bg_region].mean())
        self.metrics = {'bg_sigma': round(bg_sigma, 3), 'face_sigma': round(face_sigma, 3),
                        'bg_detail': round(detail, 3) if detail is not None else -1.0,
                        'bg_tdiff': round(tdiff, 3) if tdiff is not None else -1.0,
                        'light': round(self.light_value, 1)}

        usable = n_bg >= MIN_BG_PIXELS and n_face >= MIN_FACE_PIXELS and face_sigma >= FACE_NOISE_MIN
        blurred = replaced = False
        if usable:
            ratio = bg_sigma / max(face_sigma, 1e-3)
            self.metrics['noise_ratio'] = round(ratio, 3)
            expected = 1.128 * face_sigma            # mean |a-b| of two noise draws
            if tdiff is not None:
                t_ratio = tdiff / expected
                self.metrics['temporal_ratio'] = round(t_ratio, 3)
                replaced = t_ratio < FROZEN_TEMPORAL_RATIO and tdiff < FROZEN_ABS_DIFF
            settled = self.light == 'ok' and self._ok_since is not None and now - self._ok_since >= BLUR_NEEDS_OK_S
            blurred = (ratio < BLUR_NOISE_RATIO and detail is not None and detail < BLUR_DETAIL_MAX
                       and settled and not replaced)

        looped = self._loop_detected(now)
        self._ev['replaced'] = self._ev['replaced'] + 1 if replaced else 0
        self._ev['blurred'] = self._ev['blurred'] + 1 if blurred else 0
        self._ev['looped'] = self._ev['looped'] + 1 if looped else 0

        clean = usable and not (replaced or blurred or looped)
        self._clean = self._clean + 1 if clean else 0
        if self._ev['looped'] >= LOOP_EVIDENCE_NEEDED:
            self.background = 'looped'
        elif self._ev['replaced'] >= EVIDENCE_NEEDED:
            self.background = 'replaced'
        elif self._ev['blurred'] >= EVIDENCE_NEEDED:
            self.background = 'blurred'
        elif self._clean >= 3:
            self.background = 'real'
        # otherwise keep the current verdict: one unclear frame never flips it
        return self.background != before

    def _reset_evidence(self) -> None:
        for k in self._ev:
            self._ev[k] = 0
        self._clean = 0

    def _push_signature(self, gray: np.ndarray, now: float) -> None:
        small = cv2.resize(gray, (_SIG_W, _SIG_H), interpolation=cv2.INTER_AREA).astype(np.float32)
        self._sigs.append((now, small[_SIG_MASK]))
        while self._sigs and now - self._sigs[0][0] > LOOP_MAX_HISTORY_S:
            self._sigs.popleft()

    def _loop_detected(self, now: float) -> bool:
        if len(self._sigs) < 60:
            return False
        times = np.array([t for t, _ in self._sigs])
        sigs = np.stack([s for _, s in self._sigs])
        cur = sigs[-1]
        ok = (now - times) >= LOOP_MIN_LAG_S
        if ok.sum() < 30:
            return False
        d = np.mean(np.abs(sigs[ok] - cur), axis=1)
        d_min, d_med = float(d.min()), float(np.median(d))
        if not (d_min < LOOP_MATCH_DIFF and d_med > LOOP_MOTION_DIFF and d_min < 0.2 * d_med):
            return False
        # A loop matches itself at every multiple of its period. Take the most
        # recent match (the shortest period), then check it repeats one period
        # earlier again when the history is long enough to show that.
        idx = np.where(d < LOOP_MATCH_DIFF)[0]
        t_ok = times[ok]
        lag = now - float(t_ok[idx[-1]])
        t_prev = now - 2.0 * lag
        if t_prev < times[0] - EVAL_EVERY_S:
            return True
        j = int(np.argmin(np.abs(times - t_prev)))
        return float(np.mean(np.abs(sigs[j] - cur))) < LOOP_MATCH_DIFF * 2.0

    # -- output ----------------------------------------------------------
    def snapshot(self, changed: bool = False) -> Dict:
        alerts: List[Dict] = []
        if self.light in ('dim', 'dark'):
            alerts.append({'alert_type': 'LOW_LIGHT', 'severity': 'LOW', 'module': 'ENVIRONMENT',
                           'text': ('Low lighting on the candidate: pulse and camera-fingerprint checks are '
                                    'less reliable, so their results carry reduced confidence. This is not '
                                    'treated as fraud.'), 'value': round(self.light_value, 1)})
        if self.background == 'looped':
            alerts.append({'alert_type': 'BACKGROUND_LOOP', 'severity': 'HIGH', 'module': 'ENVIRONMENT',
                           'text': 'Background repeats exactly: it looks like a recorded loop, not a live room.',
                           'value': 1.0})
        elif self.background == 'replaced':
            alerts.append({'alert_type': 'FAKE_BACKGROUND', 'severity': 'MEDIUM', 'module': 'ENVIRONMENT',
                           'text': 'Background is frozen while the face is live: it looks like a still image '
                                   '(virtual background).', 'value': 1.0})
        elif self.background == 'blurred':
            alerts.append({'alert_type': 'BACKGROUND_EFFECT', 'severity': 'LOW', 'module': 'ENVIRONMENT',
                           'text': 'Background is blurred or heavily filtered (camera or OS effect). Often '
                                   'innocent; the room cannot be checked.', 'value': 1.0})
        tips = []
        if self.light in ('dim', 'dark'):
            tips.append(TIPS[self.light])
        if self.background in ('blurred', 'replaced', 'looped'):
            tips.append(TIPS[self.background])
        return {'light': self.light, 'light_value': round(self.light_value, 1),
                'background': self.background, 'tips': tips, 'alerts': alerts,
                'metrics': dict(self.metrics), 'changed': changed}
