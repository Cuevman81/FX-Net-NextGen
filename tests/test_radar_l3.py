"""Pure-function tests for api/radar-l3.py: NEXRAD 16-bit floats, the Level III
special products, GRIB2 sign-magnitude ints, and the Mercator row map used to
line MRMS swaths up with the radar. Run: python3 -m unittest tests/test_radar_l3.py"""
import importlib.util, math, os, struct, unittest
import numpy as np

_p = os.path.join(os.path.dirname(__file__), '..', 'api', 'radar-l3.py')
_spec = importlib.util.spec_from_file_location('radar_l3', _p)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)


class TestSpecial(unittest.TestCase):
    # Threshold halfwords from a live KGWX DVL product, 2026-12-06.
    DVL_TH = [22955, 17408, 20, 21724, 22846] + [0] * 11

    def test_f16(self):
        self.assertAlmostEqual(R.nexrad_f16(17408), 2.0)
        self.assertAlmostEqual(R.nexrad_f16(22955), 90.6875)
        self.assertAlmostEqual(R.nexrad_f16(0x8000 | 17408), -2.0)

    def test_dvl_segments_meet_and_top_out_near_80(self):
        c = np.array([[0, 1, 2, 19, 20, 254]], np.uint8)
        v = R.special_values('dvl', c, self.DVL_TH)[0]
        self.assertTrue(np.isnan(v[0]) and np.isnan(v[1]))
        self.assertAlmostEqual(v[2], 0.0)
        lin20 = (20 - 2.0) / 90.6875
        self.assertLess(abs(v[4] - lin20), 0.01)          # log segment starts where linear ends
        self.assertTrue(75 < v[5] < 85)

    def test_eet_mask_offset_and_topped_flag(self):
        th = [127, 1, 2, 128] + [0] * 12
        v = R.special_values('eet', np.array([[0, 1, 27, 128 + 27]], np.uint8), th)[0]
        self.assertTrue(np.isnan(v[0]) and np.isnan(v[1]))
        self.assertEqual(v[2], 25.0)
        self.assertEqual(v[3], 25.0)                       # topped flag does not change the height

    def test_accumulation_hundredths(self):
        hi, lo = struct.unpack('>HH', struct.pack('>f', 0.5))
        v = R.special_values('acc', np.array([[0, 50, 254]], np.uint8), [hi, lo, 0, 0] + [0] * 12)[0]
        self.assertTrue(np.isnan(v[0]))
        self.assertAlmostEqual(v[1], 1.0)
        self.assertAlmostEqual(v[2], 5.08, places=5)

    def test_hydro_class_legend_and_buckets(self):
        leg = R.legend_for('N0H')
        self.assertEqual(leg[0][0], 'Biological')
        self.assertIn('Large hail', [l[0] for l in leg])
        thr = np.array([v for v, _ in R.product_stops('NAH')])
        self.assertEqual(int(np.digitize(100, thr)), [c for c, _, _ in R.HC_CLASSES].index(100) + 1)

    def test_every_offered_product_has_a_legend(self):
        for p in ['N0B', 'NAG', 'N0S', 'N0C', 'N0H', 'HHC', 'DVL', 'EET', 'DAA', 'DTA']:
            self.assertTrue(R.legend_for(p), p)


class TestMrms(unittest.TestCase):
    def test_sign_magnitude(self):
        self.assertEqual(R._sign_mag16(b'\x00\x01'), 1)
        self.assertEqual(R._sign_mag16(b'\x80\x01'), -1)

    def test_mercator_rows_are_monotonic_and_bend_toward_the_pole(self):
        rows = R.mercator_rows(40.0, 30.0, 1001, 1200)
        self.assertEqual(rows[0], 0)
        self.assertEqual(rows[-1], 1000)
        self.assertTrue(np.all(np.diff(rows) >= 0))
        # Mercator stretches the north: the middle output row is north of 35 N.
        mid_lat = 40.0 - rows[600] * 0.01
        my = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))
        want = math.degrees(2 * math.atan(math.exp((my(40) + my(30)) / 2)) - math.pi / 2)
        self.assertLess(abs(mid_lat - want), 0.02)
        self.assertGreater(mid_lat, 35.0)

    def test_region_crop_scales_and_georeferences(self):
        grid = dict(lat1=55.0, lon1=-130.0, dlat=0.5, dlon=0.5, ni=141, nj=71)
        X = np.arange(71 * 141, dtype=np.uint16).reshape(71, 141)
        vals, n, s, w, e = R.mrms_region(X, (-30.0, 0, 1), grid, 33.0, -90.0)
        self.assertEqual((n, s, w, e), (38.5, 27.5, -98.0, -82.0))
        self.assertAlmostEqual(vals[0, 0], (-30 + int(X[33, 64])) / 10.0, places=4)
        with self.assertRaises(ValueError):
            R.mrms_region(X, (0, 0, 0), grid, 33.0, 10.0)


class TestPolarGeometry(unittest.TestCase):
    def _dec(self, lat, maxr, gate=0.25):
        n = int(maxr / gate)
        return dict(lat=lat, lon=-90.0, max_range=maxr, gate_km=gate, num_bins=n,
                    az=np.arange(0, 360, 1.0), first_bin=0)

    def test_radar_lands_on_its_true_latitude_in_mercator(self):
        for lat, maxr in ((32.3, 300.0), (45.0, 460.0)):
            d = self._dec(lat, maxr)
            size, ri, gi, inside, coords = R._resample_polar(d)
            r, c = np.unravel_index(np.argmin(np.where(inside, gi, 10 ** 6)), gi.shape)
            my = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))
            n, s = coords[0][1], coords[2][1]
            y = my(n) + (my(s) - my(n)) * (r + 0.5) / size          # where MapLibre draws that row
            drawn = math.degrees(2 * math.atan(math.exp(y)) - math.pi / 2)
            self.assertLess(abs(drawn - lat) * 111.32, 0.5, (lat, maxr))   # was 4.5 km and 16 km
            self.assertLess(abs(c + 0.5 - size / 2), 2)

    def test_azimuth_follows_start_angles_even_with_a_missing_radial(self):
        d = self._dec(35.0, 50.0)
        d['az'] = np.array([a for a in range(360) if a != 90], float)   # radial at 90 deg dropped
        size, ri, gi, inside, coords = R._resample_polar(d)
        mid = size // 2
        east = ri[mid, mid + size // 4]                              # due east of the radar
        self.assertEqual(d['az'][east], 89.0)                        # covered by the 89 deg radial
        north = ri[mid - size // 4, mid]
        self.assertIn(d['az'][north], (0.0, 359.0))


class TestLevel2Live(unittest.TestCase):
    def test_newest_volume_wraps_at_999(self):
        # KDGX on 2026-12-06: 463..999 then 1..86, plus an orphan 242.
        vols = list(range(463, 1000)) + list(range(1, 87)) + [242]
        self.assertEqual(R._l2_newest_volume(vols), 86)
        self.assertEqual(R._l2_newest_volume([5, 6, 7]), 7)
        self.assertIsNone(R._l2_newest_volume([]))

    @staticmethod
    def _cut(eln, el, n, t, moment=True):
        v = np.ones(4, np.float32) if moment else None
        return [(eln, el, i * 360.0 / n, v, 2000, 250, (20793, t)) for i in range(n)]

    def test_picks_newest_whole_cut_not_the_one_still_scanning(self):
        rads = (self._cut(1, 0.48, 720, 1) + self._cut(2, 0.9, 720, 2) +
                self._cut(3, 0.48, 720, 3) + self._cut(4, 1.3, 360, 4) +
                self._cut(5, 0.48, 200, 5))        # SAILS cut still being scanned
        c = R._l2_cut_from(rads, 0.5, pick_last=True)
        self.assertEqual(c['time'], (20793, 3))
        self.assertEqual(len(c['radials']), 720)
        self.assertEqual(R._l2_cut_from(rads, 0.5)['time'], (20793, 1))   # archive: first cut

    def test_a_read_that_starts_mid_cut_cannot_use_that_cut(self):
        rads = self._cut(3, 0.48, 400, 3) + self._cut(4, 1.3, 360, 4)
        self.assertIsNone(R._l2_cut_from(rads, 0.5, pick_last=True, need_start=True))
        self.assertIsNotNone(R._l2_cut_from(rads, 0.5, pick_last=True, need_start=False))

    def test_cut_without_the_moment_is_skipped(self):
        rads = self._cut(1, 0.48, 720, 1, moment=False) + self._cut(2, 0.9, 720, 2)
        self.assertIsNone(R._l2_cut_from(rads, 0.5))


if __name__ == '__main__':
    unittest.main()
