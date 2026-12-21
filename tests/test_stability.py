"""Synthetic 30 Hz Logitech frames, with the Pi clock controlled by the test."""

import base64
import io
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageChops, ImageFilter

from tuco.link import Simulation


def jpeg(image):
    out = io.BytesIO()
    image.save(out, "JPEG")
    return out.getvalue()


class Settling(unittest.TestCase):
    def setUp(self):
        rig = Simulation()
        self.pi = rig.session
        self.camera = self.pi.camera = Mock()
        self.original = rig.jpeg
        with Image.open(io.BytesIO(self.original)) as image:
            self.shifted = jpeg(ImageChops.offset(image, 48, 0))
            self.blurred = jpeg(image.filter(ImageFilter.GaussianBlur(10)))
            brighter = image.convert("L").point(lambda v: 0.7 * v + 60)
            self.brighter = jpeg(brighter)
            self.shifted_brighter = jpeg(ImageChops.offset(brighter, 48, 0))
        self.now = 100.0
        self.clock = self.enterContext(patch("tuco.pi_session.time"))
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.sleep.side_effect = self.advance
        self.pi.handle("stop")
        self.camera.latest = self.pi.stopped, self.original

    def advance(self, seconds):
        self.now += seconds
        while self.frames and self.frames[0][0] <= self.now:
            self.camera.latest = self.frames.pop(0)

    def sample(self, *images):
        self.frames = [(self.pi.stopped + i / 30, data) for i, data in enumerate(images, 1)]
        for _ in range(24):
            reply = self.pi.handle("sample", settle=True)
            if not reply.get("pending"):
                return reply
            self.assertIsNone(self.pi.latest)
            self.assertNotIn("jpeg", reply)
        self.fail("unbounded settling")

    def test_first_sharp_pair_returns_early(self):
        result = self.sample(self.original, self.original)
        self.assertTrue(result["visual_stability_confirmed"])
        self.assertEqual(result["frames_checked"], 2)
        self.assertAlmostEqual(result["settle_ms"], 2000 / 30, delta=2)
        self.assertEqual(result["captured"], self.pi.stopped + 2 / 30)

    def test_exposure_change_alone_does_not_delay_a_sharp_pair(self):
        result = self.sample(self.original, self.brighter)
        self.assertTrue(result["visual_stability_confirmed"])
        first, second = result["settle_trace"]
        self.assertIsNone(first["changed"])
        self.assertGreater(second["mean"] - first["mean"], 20)
        self.assertLess(second["contrast"], first["contrast"])
        self.assertLessEqual(second["changed"], 40)
        self.assertGreaterEqual(second["edges"], 10)
        self.assertEqual(base64.b64decode(result["jpeg"]), self.brighter)

    def test_motion_with_exposure_changes_can_settle_after_150_ms(self):
        result = self.sample(*([self.original, self.shifted_brighter] * 2), self.shifted, self.original)
        self.assertTrue(result["visual_stability_confirmed"])
        self.assertAlmostEqual(result["settle_ms"], 5000 / 30, delta=2)
        trace = result["settle_trace"]
        self.assertEqual([s["ms"] for s in trace], [33.33, 66.67, 100, 133.33, 166.67])
        for score in trace[1:-1]:
            self.assertGreater(score["changed"], 40)
        self.assertLessEqual(trace[-1]["changed"], 40)
        self.assertEqual(base64.b64decode(result["jpeg"]), self.shifted)

    def test_waits_through_motion_and_returns_original_resolution(self):
        result = self.sample(self.original, self.shifted, self.shifted)
        self.assertTrue(result["visual_stability_confirmed"])
        self.assertEqual(result["frames_checked"], 3)
        self.assertAlmostEqual(result["settle_ms"], 100, delta=2)
        self.assertEqual(base64.b64decode(result["jpeg"]), self.shifted)

    def test_identical_blur_does_not_pass(self):
        result = self.sample(self.blurred, self.blurred, self.original, self.original)
        self.assertTrue(result["visual_stability_confirmed"])
        self.assertEqual(result["frames_checked"], 4)
        self.assertEqual(result["settle_trace"][1]["changed"], 0)
        self.assertLess(result["settle_trace"][1]["edges"], 10)
        self.assertEqual(base64.b64decode(result["jpeg"]), self.original)

    def test_late_sharp_pair_returns_before_deadline(self):
        result = self.sample(*([self.blurred] * 16), self.original, self.original)
        self.assertTrue(result["visual_stability_confirmed"])
        self.assertEqual(result["frames_checked"], 18)
        self.assertAlmostEqual(result["settle_ms"], 600, delta=2)

    def test_motion_or_blur_returns_latest_uncertain_frame_at_limit(self):
        for frames in [(self.original, self.shifted) * 10 + (self.original,), (self.blurred,) * 21]:
            self.pi.handle("stop")
            result = self.sample(*frames, self.original)
            self.assertFalse(result["visual_stability_confirmed"])
            self.assertEqual(result["frames_checked"], 21)
            self.assertEqual(len(result["settle_trace"]), 21)
            self.assertAlmostEqual(result["settle_ms"], 700, delta=2)
            self.assertEqual(result["captured"], self.pi.stopped + 21 / 30)
            self.assertEqual(base64.b64decode(result["jpeg"]), frames[-1])

    def test_one_recent_timestamp_is_never_a_pair(self):
        self.now += 0.5
        self.camera.latest = self.now, self.original
        result = self.sample()
        self.assertFalse(result["visual_stability_confirmed"])
        self.assertEqual(result["frames_checked"], 1)
        self.assertEqual(len(result["settle_trace"]), 1)
        self.assertAlmostEqual(result["settle_ms"], 700, delta=2)

    def test_stalled_camera_cannot_return_an_expired_frame_at_timeout(self):
        with self.assertRaisesRegex(RuntimeError, "stale camera"):
            self.sample(self.original)
        self.assertIsNone(self.pi.latest)

    def test_no_post_brake_frame_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "no new Logitech"):
            self.sample()
        self.assertIsNone(self.pi.latest)
