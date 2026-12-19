import unittest
from unittest.mock import patch
import widget as w


def rows(n):
    return [dict(sig=i, name=f"{i}.pdf", path=str(i), size=0, mtime=1700000000,
                 ext="pdf") for i in range(n)]


class MotionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        w.gdiplus_start()

    def settle(self, view):
        for _ in range(120):
            if not view.tick(1 / 60):
                return
        self.fail("Animation failed to settle")

    def test_long_list(self):
        files = rows(10000)
        v = w.View({"PDF": files}, 1)
        v.toggle("PDF")
        self.assertLess(len(v.file_in), 20)
        self.settle(v)
        v.scroll = v.scroll_target = v.layout.max_scroll()
        drawn = []
        draw = v._draw_file

        def track(p, theme, item, idx, *args):
            drawn.append(idx)
            draw(p, theme, item, idx, *args)

        v._draw_file = track
        v.render()
        self.assertLess(len(drawn), 16)
        self.assertEqual(drawn[-1], 9999)
        y = w.F_PAD_TOP + w.F_HEADER_H + v.layout.rows_view_h - 24
        self.assertEqual(v.hit(120, y), ("file", "PDF", 9999))
        v.set_groups({"PDF": files, "PPT": rows(1)})
        self.assertFalse(v.file_in)

    def test_switch_mid_expansion(self):
        v = w.View({"PDF": rows(20), "PPT": rows(2)}, 1)
        v.toggle("PDF")
        v.tick(0.025)
        y = w.F_PAD_TOP + w.F_HEADER_H + v.layout.item("PPT")["y"] + 22
        self.assertEqual(v.hit(120, y), ("row", "PPT"))
        v.toggle("PPT")
        self.settle(v)
        self.assertIsNone(v.layout.item("PDF")["list_y"])
        self.assertEqual(v.expanded, "PPT")
        self.assertFalse(v.file_in)

    def test_long_list_paths_stay_inside_overscan(self):
        v = w.View({"PDF": rows(10000)}, 1.5)
        v.toggle("PDF")
        self.settle(v)
        original = w.make_smooth_rr

        def check(x, y, width, height, radius):
            self.assertLessEqual(height, (w.F_MAX_CARD_H + 100) * v.s)
            self.assertLess(abs(y), 2000)
            return original(x, y, width, height, radius)

        with patch.object(w, "make_smooth_rr", side_effect=check):
            for ratio in (0.0, 0.5, 1.0):
                v.scroll = v.scroll_target = v.layout.max_scroll() * ratio
                v.render()
        v.release_frames()

    def test_reduced_motion_and_dib_recreation(self):
        v = w.View({"PDF": rows(40)}, 1)
        v.screen = True
        v.reduced = True
        v.toggle("PDF")
        self.assertFalse(v.tick(.016))
        self.assertEqual(v.progress(), {"PDF": 1})
        self.assertFalse(v.file_in)
        self.assertFalse(v.set_pointer(80, 180))
        first = v.render()
        self.assertTrue(first.dib[0])
        self.assertIs(first, v.render())
        v.release_frames()
        self.assertIsNone(first.dib)
        self.assertIsNone(v._static)
        self.assertIsNot(first, v.render())
        v.release_frames()


def solid(rgb, width=240, height=160):
    cv = w.Canvas(width, height)
    mv = memoryview(cv.buf).cast("B")
    mv[:] = bytes((rgb[2], rgb[1], rgb[0], 255)) * (width * height)
    return cv


def rgb_at(cv, x, y):
    mv = memoryview(cv.buf).cast("B")
    i = (y * cv.w + x) * 4
    return mv[i + 2], mv[i + 1], mv[i]


class ColorTests(unittest.TestCase):
    """Regression tests for the pink underlay / mosaic color bug.

    The old backdrop path used a transposed saturation matrix (neutral grey became
    magenta) and a nearest-neighbour downscale followed by a 16x24 upscale (large
    square blocks).  These tests pin down correct colour and smooth averaging.
    """

    @classmethod
    def setUpClass(cls):
        w.gdiplus_start()

    def test_neutral_backdrop_stays_neutral(self):
        for value in (0, 64, 128, 192, 255):
            out, _sig = w.blur_soft(solid((value, value, value)), 240, 160)
            for x, y in ((0, 0), (239, 0), (120, 80), (239, 159)):
                r, g, b = rgb_at(out, x, y)
                self.assertLessEqual(max(abs(r - value), abs(g - value), abs(b - value)), 1,
                                     "grey %d became (%d,%d,%d)" % (value, r, g, b))

    def test_saturation_uses_original_channels(self):
        # Correct luminance-preserving saturation at 1.55 for RGB (200,150,120):
        # every output channel must be derived from the original, unmodified RGB.
        out, _sig = w.blur_soft(solid((200, 150, 120)), 240, 160)
        self.assertEqual(rgb_at(out, 120, 80), (223, 145, 99))
        out, _sig = w.blur_soft(solid((230, 70, 210)), 240, 160)
        self.assertEqual(rgb_at(out, 120, 80), (255, 46, 255))

    def test_blur_averages_instead_of_point_sampling(self):
        # A 1px checkerboard has mean 140.  Point-sampling/nearest-neighbour keeps
        # 40 and 240 blocks; a proper area-averaging blur settles on the mean.
        width, height = 240, 160
        cv = w.Canvas(width, height)
        mv = memoryview(cv.buf).cast("B")
        for y in range(height):
            for x in range(width):
                v = 240 if (x + y) % 2 == 0 else 40
                i = (y * width + x) * 4
                mv[i:i + 4] = bytes((v, v, v, 255))
        out, _sig = w.blur_soft(cv, width, height)
        for x, y in ((0, 0), (24, 40), (120, 80), (200, 120), (239, 159)):
            for c in rgb_at(out, x, y):
                self.assertLessEqual(abs(c - 140), 2, "checker block %d at (%d,%d)" % (c, x, y))

    def test_blur_has_no_visible_mosaic(self):
        # A smooth horizontal gradient must stay smooth after blur + upscale: a
        # coarse bilinear/nearest upscale leaves periodic steps or plateaus.
        width, height = 480, 160
        cv = w.Canvas(width, height)
        mv = memoryview(cv.buf).cast("B")
        for y in range(height):
            for x in range(width):
                i = (y * width + x) * 4
                mv[i:i + 4] = bytes((100, 100, 10 + int(220 * x / (width - 1)), 255))
        out, _sig = w.blur_soft(cv, width, height)
        row = [rgb_at(out, x, height // 2)[0] for x in range(width)]
        self.assertLessEqual(max(abs(row[i + 1] - row[i]) for i in range(width - 1)), 2)
        self.assertLessEqual(max(abs(row[i + 1] - 2 * row[i] + row[i - 1])
                                 for i in range(1, width - 1)), 2)
