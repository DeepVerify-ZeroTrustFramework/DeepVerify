"""Tests for modules/environment.py on synthetic frames (no camera, no server).

Frames mimic what the server receives: 320x240, JPEG-compressed at quality 85.
"""
import unittest

import cv2
import numpy as np

from modules.environment import (EnvironmentAnalyzer, enhance_for_detection,
                                 light_adjusted_snr)

W, H = 320, 240
FACE = (130, 50, 190, 130)   # x0, y0, x1, y1 in pixels


class _P:   # minimal stand-in for a MediaPipe landmark
    def __init__(self, x, y):
        self.x, self.y = x, y


LANDMARKS = [_P(FACE[0] / W, FACE[1] / H), _P(FACE[2] / W, FACE[3] / H),
             _P(FACE[0] / W, FACE[3] / H), _P(FACE[2] / W, FACE[1] / H)]


def _texture(seed, blur=0):
    rng = np.random.default_rng(seed)
    t = cv2.resize(rng.uniform(60, 200, (12, 16)).astype(np.float32), (W, H), interpolation=cv2.INTER_CUBIC)
    t += cv2.GaussianBlur(rng.normal(0, 18, (H, W)).astype(np.float32), (0, 0), 3)
    if blur:
        t = cv2.GaussianBlur(t, (0, 0), blur)
    return t


def _jpeg(img):
    ok, buf = cv2.imencode('.jpg', np.clip(img, 0, 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def _compose(bg_gray, rng, scale=1.0, bg_noise=3.0, face_noise=3.0):
    """BGR frame: given background + skin-coloured face; noise per region."""
    bg = bg_gray + (rng.normal(0, bg_noise, (H, W)) if bg_noise else 0)
    img = np.dstack([bg, bg, bg]).astype(np.float32)
    x0, y0, x1, y1 = FACE
    face = np.zeros((y1 - y0, x1 - x0, 3), np.float32) + np.array([120, 150, 200], np.float32)
    face += rng.normal(0, face_noise, face.shape)
    img[y0:y1, x0:x1] = face
    return _jpeg(img * scale)


def _run(frames_fn, seconds, light_start=0.0):
    an, now, snap = EnvironmentAnalyzer(), light_start, None
    for i in range(int(seconds * 10)):
        now += 0.1
        s = an.update(frames_fn(i), LANDMARKS, now=now)
        snap = s or snap
    return an, snap


def _compose_ae(bg_gray, rng, bg_scale, face_scale=1.0):
    """Like _compose, but background and face are scaled separately: an auto-exposing camera
    keeps the FACE at a normal level while the room (the rest of the picture) gets darker."""
    img = np.dstack([bg_gray * bg_scale + rng.normal(0, 3, (H, W))] * 3).astype(np.float32)
    x0, y0, x1, y1 = FACE
    face = np.zeros((y1 - y0, x1 - x0, 3), np.float32) + np.array([120, 150, 200], np.float32) * face_scale
    img[y0:y1, x0:x1] = face + rng.normal(0, 3, face.shape)
    return _jpeg(img)


class LightTests(unittest.TestCase):
    def test_well_lit_is_ok(self):
        rng = np.random.default_rng(1)
        bg = _texture(1)
        an, _ = _run(lambda i: _compose(bg, rng), 8)
        self.assertEqual(an.light, 'ok')

    def test_dark_room_is_dark_and_background_unknown(self):
        rng = np.random.default_rng(2)
        bg = _texture(2)
        an, snap = _run(lambda i: _compose(bg, rng, scale=0.15), 8)
        self.assertEqual(an.light, 'dark')
        self.assertEqual(an.background, 'unknown')      # never accused while dark
        self.assertTrue(any(a['alert_type'] == 'LOW_LIGHT' for a in snap['alerts']))
        self.assertTrue(snap['tips'])

    def test_dim_room_is_dim(self):
        rng = np.random.default_rng(3)
        bg = _texture(3)
        an, _ = _run(lambda i: _compose(bg, rng, scale=0.45), 8)
        self.assertEqual(an.light, 'dim')

    def test_brief_shadow_does_not_flip_state(self):
        rng = np.random.default_rng(4)
        bg = _texture(4)
        # lit, but frames 30-39 (1 s) go dark: shorter than the 3 s dwell
        an, _ = _run(lambda i: _compose(bg, rng, scale=0.15 if 30 <= i < 40 else 1.0), 8)
        self.assertEqual(an.light, 'ok')

    def test_recovers_when_light_returns(self):
        rng = np.random.default_rng(5)
        bg = _texture(5)
        an, _ = _run(lambda i: _compose(bg, rng, scale=0.15 if i < 60 else 1.0), 16)
        self.assertEqual(an.light, 'ok')

    def test_throttled_to_twice_a_second(self):
        an, rng, bg = EnvironmentAnalyzer(), np.random.default_rng(6), _texture(6)
        results = [an.update(_compose(bg, rng), LANDMARKS, now=0.1 * (i + 1)) for i in range(20)]
        self.assertLessEqual(sum(r is not None for r in results), 5)

    def test_enhance_brightens_dark_frame_without_changing_size(self):
        rng = np.random.default_rng(7)
        dark = _compose(_texture(7), rng, scale=0.15)
        out = enhance_for_detection(dark)
        self.assertEqual(out.shape, dark.shape)
        self.assertGreater(out.mean(), dark.mean() * 2.0)

    def test_light_adjusted_snr(self):
        self.assertEqual(light_adjusted_snr(-4.0, 'dark'), 0.0)
        self.assertEqual(light_adjusted_snr(-4.0, 'dim'), 0.0)
        self.assertEqual(light_adjusted_snr(5.2, 'dark'), 5.2)    # good readings untouched
        self.assertEqual(light_adjusted_snr(-4.0, 'ok'), -4.0)    # normal light: unchanged


class AutoExposureTests(unittest.TestCase):
    def test_dim_is_kept_after_the_camera_auto_exposes_and_clears_when_light_returns(self):
        rng = np.random.default_rng(31)
        bg = _texture(31)
        def f(i):
            t = i / 10.0
            if t < 15:   return _compose_ae(bg, rng, 1.35, 1.0)    # lit room: bright scene, face ~145
            if t < 40:   return _compose_ae(bg, rng, 0.62, 1.0)    # light off, auto-exposure has raised the face again
            return _compose_ae(bg, rng, 1.35, 1.0)                 # light back on
        an, now = EnvironmentAnalyzer(), 0.0
        seen = {}
        for i in range(600):
            now += 0.1
            an.update(f(i), LANDMARKS, now=now)
            seen[int(now)] = an.light
        self.assertEqual(seen[14], 'ok')
        self.assertEqual(seen[25], 'dim')       # still dim although the face looks normally exposed
        self.assertEqual(seen[39], 'dim')
        self.assertEqual(seen[55], 'ok')


class BackgroundTests(unittest.TestCase):
    def test_real_static_room_is_real(self):
        rng = np.random.default_rng(10)
        bg = _texture(10)
        an, _ = _run(lambda i: _compose(bg, rng), 12)
        self.assertEqual(an.background, 'real')

    def test_real_room_with_movement_is_real(self):
        rng = np.random.default_rng(11)
        base = _texture(11)

        def f(i):
            b = base.copy()
            cx = int(40 + 30 * np.sin(i / 17.0 + rng.uniform(0, 6)))   # irregular, never repeats
            cv2.circle(b, (cx, 60), 14, 230, -1)
            return _compose(b, rng)
        an, _ = _run(f, 60)
        self.assertEqual(an.background, 'real')

    def test_still_image_background_is_replaced(self):
        rng = np.random.default_rng(12)
        still = _jpeg(np.dstack([_texture(12)] * 3))[:, :, 0].astype(np.float32)
        an, snap = _run(lambda i: _compose(still, rng, bg_noise=0), 12)
        self.assertEqual(an.background, 'replaced')
        self.assertTrue(any(a['alert_type'] == 'FAKE_BACKGROUND' and a['severity'] == 'MEDIUM'
                            for a in snap['alerts']))

    def test_real_textured_background_with_low_noise_is_not_called_blurred(self):
        # A dim, denoised camera has little noise in the background, but a real room keeps its detail.
        rng = np.random.default_rng(21)
        tex = _texture(21)
        an, _ = _run(lambda i: _compose(tex, rng, bg_noise=0.3), 20)
        self.assertNotEqual(an.background, 'blurred')

    def test_blurred_background_is_blurred_and_low_severity(self):
        rng = np.random.default_rng(13)
        soft = _texture(13, blur=14)
        an, snap = _run(lambda i: _compose(soft, rng, bg_noise=0.3), 18)
        self.assertEqual(an.background, 'blurred')
        self.assertTrue(any(a['alert_type'] == 'BACKGROUND_EFFECT' and a['severity'] == 'LOW'
                            for a in snap['alerts']))

    def test_looped_video_background_is_looped(self):
        rng = np.random.default_rng(14)
        base = _texture(14)
        period = 50                         # 5 s loop at 10 fps
        loop = []
        for k in range(period):
            b = base.copy()
            cv2.circle(b, (30 + 4 * k, 70), 16, 235, -1)
            cv2.circle(b, (290 - 3 * k, 40), 10, 20, -1)
            loop.append(_jpeg(np.dstack([b] * 3))[:, :, 0].astype(np.float32))
        an, snap = _run(lambda i: _compose(loop[i % period], rng, bg_noise=0), 45)
        self.assertEqual(an.background, 'looped')
        self.assertTrue(any(a['severity'] == 'HIGH' for a in snap['alerts']))

    def test_no_face_means_unknown_not_accusation(self):
        rng = np.random.default_rng(15)
        still = _texture(15)
        an, now = EnvironmentAnalyzer(), 0.0
        for i in range(150):
            now += 0.1
            an.update(_compose(still, rng, bg_noise=0), None, now=now)
        self.assertEqual(an.background, 'unknown')

    def test_fake_verdict_clears_when_background_becomes_real(self):
        rng = np.random.default_rng(16)
        still = _jpeg(np.dstack([_texture(16)] * 3))[:, :, 0].astype(np.float32)
        real = _texture(17)
        an, now = EnvironmentAnalyzer(), 0.0
        for i in range(150):
            now += 0.1
            bg, n = (still, 0) if i < 80 else (real, 3.0)
            an.update(_compose(bg, rng, bg_noise=n), LANDMARKS, now=now)
            if i == 79:
                self.assertEqual(an.background, 'replaced')
        self.assertEqual(an.background, 'real')


if __name__ == '__main__':
    unittest.main()
