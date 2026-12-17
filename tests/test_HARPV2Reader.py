import unittest
from unittest.mock import patch
import datetime
import tempfile
import numpy as np
import xarray as xr
import pyaro
import pyaro.timeseries
import cf_units
import os
from pyaro_readers.harpv2reader.harpv2reader import (
    AeronetHARPV2Reader,
    _file_time_span,
    _revision_date,
    _station_name,
)
from pyaro_readers.harpv2reader.file_naming import (
    HARPReaderException,
    parse_file_name,
    resolve_templates,
)


class TestHARPReader(unittest.TestCase):
    engine = "harpv2"

    file = os.path.join(
        os.path.dirname(os.path.realpath(__file__)),
        "testdata",
        "sinca-surface-220-999999-001.nc",
    )

    testdata_dir = (
        "/lustre/storeB/project/aerocom/aerocom1/AEROCOM_OBSDATA/SINCA/aggregated/"
    )
    test_vars = ["PM10_density", "CO_volume_mixing_ratio", "PM2p5_density"]
    test_units = ["ug m-3", "ppm", "ug m-3"]

    def test_1read(self):
        with pyaro.open_timeseries(
            self.engine,
            self.file,
            vars_to_read=self.test_vars,
        ) as ts:
            for _v_idx, var in enumerate(self.test_vars):
                data = ts.data(var)
                self.assertGreater(len(data), 10000)
                assert isinstance(data.units, str)
                self.assertEqual(
                    data.units, str(cf_units.Unit(self.test_units[_v_idx]))
                )
                self.assertGreaterEqual(len(ts.variables()), 2)
                self.assertGreaterEqual(len(ts.stations()), 1)

                self.assertIn("revision", ts.metadata())
                self.assertGreaterEqual(int(ts.metadata()["revision"]), 240326150136)

    def test_2open_directory(self):
        if os.path.exists(self.testdata_dir):
            with pyaro.open_timeseries(
                self.engine, self.testdata_dir, filters=[], vars_to_read=self.test_vars
            ) as ts:
                for _v_idx, var in enumerate(self.test_vars):
                    data = ts.data(var)
                    assert isinstance(data.units, str)
                self.assertGreaterEqual(len(ts.variables()), 2)
                self.assertGreaterEqual(len(ts.stations()), 7)

                self.assertIn("revision", ts.metadata())

        else:
            pass


class TestHARPStationName(unittest.TestCase):
    """Station name from site_code, else from the file name template, else error."""

    TEMPLATES = resolve_templates(None)

    def _open(self, directory: str, name: str, site_code: bytes | None):
        ds = xr.Dataset({"x": ("time", np.zeros(2))})
        if site_code is not None:
            ds["site_code"] = ((), np.array(site_code, dtype="S9"))
        path = os.path.join(directory, name)
        ds.to_netcdf(path)
        return path

    def test_site_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._open(tmp, "airnow-1-202609-x.nc", b"220930002")
            with xr.open_dataset(path) as dt:
                self.assertEqual(_station_name(dt, path, self.TEMPLATES), "220930002")

    def test_unknown_name_without_site_code_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._open(tmp, "newnet-7-202611-20261201T123336.nc", None)
            with xr.open_dataset(path) as dt:
                with self.assertRaises(HARPReaderException):
                    _station_name(dt, path, self.TEMPLATES)

    def test_reader_fails_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._open(tmp, "newnet-7-202611-20261201T123336.nc", None)
            with self.assertRaises(HARPReaderException):
                AeronetHARPV2Reader(tmp, n_workers=1)
            reader = AeronetHARPV2Reader(
                tmp,
                n_workers=1,
                naming_scheme="newnet-{station}-{data_date:%Y%m}-{*}.nc",
            )
            self.assertEqual(len(reader._files), 1)


class TestHARPNamingSchemes(unittest.TestCase):
    """Real file names of each network against the registry."""

    CASES = [
        ("sinca-271-202611-20261201T123336.nc", "271", (2026, 11), (2026, 12, 1)),
        ("sinca-surface-220-999999-001.nc", "220", None, None),
        ("hkepd-KT-202511-20260112T165445.nc", "KT", (2025, 11), (2026, 1, 12)),
        ("twmoe-41-202508-20251014T173403.nc", "41", (2025, 8), (2025, 10, 14)),
        (
            "airnow-261630015-202611-20261130T210145.nc",
            "261630015",
            (2026, 11),
            (2026, 11, 30),
        ),
        (
            "mep-rd-3583A-202611-001-20261201T200056.nc",
            "3583A",
            (2026, 11),
            (2026, 12, 1),
        ),
        (
            "gaw-nrt-cmn-20251119T000000-20251119T000000-001-20251221T213005.nc",
            "cmn",
            (2025, 11, 19),
            (2025, 12, 21),
        ),
    ]

    def test_registry_names(self):
        templates = resolve_templates(None)
        for name, station, data, upload in self.CASES:
            with self.subTest(name=name):
                info = parse_file_name(name, templates)
                self.assertEqual(info.station, station)
                if data is None:
                    self.assertIsNone(info.data_date)
                    continue
                self.assertEqual(info.data_date.timetuple()[: len(data)], data)
                self.assertEqual(info.upload.timetuple()[:3], upload)

    def test_network_name_and_inline_template(self):
        self.assertEqual(
            parse_file_name(
                "hkepd-KT-202511-20260112T165445.nc", resolve_templates("hkepd")
            ).station,
            "KT",
        )
        self.assertIsNone(
            parse_file_name(
                "sinca-271-202611-20261201T123336.nc", resolve_templates("hkepd")
            )
        )
        inline = resolve_templates("x-{station}-{data_date:%Y%m%d}-{*}.nc")
        self.assertEqual(parse_file_name("x-AB-20250102-v1.nc", inline).station, "AB")

    def test_bad_templates(self):
        for bad in (
            "x-{station}-{station}.nc",
            "x-{data_date:%Y}.nc",
            "x-{station}-{foo}.nc",
            "x-{station}-{upload:%B}.nc",
            "x-{station}-{data_date}.nc",
        ):
            with self.subTest(template=bad):
                with self.assertRaises(HARPReaderException):
                    resolve_templates(bad)
        with self.assertRaises(HARPReaderException):
            resolve_templates("nosuchnetwork")

    def test_impossible_date_does_not_match(self):
        templates = resolve_templates("hkepd")
        self.assertIsNone(
            parse_file_name("hkepd-KT-202513-20260112T165445.nc", templates)
        )


class TestHARPStationPrefix(unittest.TestCase):
    """station_prefix is put in front of the station names."""

    def test_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            ds = xr.Dataset(
                {
                    "NO2_volume_mixing_ratio": ("time", np.ones(2), {"units": "ppb"}),
                    "datetime_start": ("time", np.array([0.0, 1.0])),
                    "datetime_stop": ("time", np.array([1.0, 2.0])),
                    "latitude": ("time", np.full(2, 10.0)),
                    "longitude": ("time", np.full(2, 20.0)),
                    "altitude": ("time", np.full(2, 5.0)),
                },
                attrs={"Conventions": "HARP-1.0"},
            )
            ds["datetime_start"].attrs["units"] = "days since 2000-01-01"
            ds["datetime_stop"].attrs["units"] = "days since 2000-01-01"
            ds.to_netcdf(os.path.join(tmp, "sinca-271-202611-20261201T123336.nc"))
            for prefix, expected in (("sinca", "sinca271"), ("", "271")):
                reader = AeronetHARPV2Reader(tmp, n_workers=1, station_prefix=prefix)
                self.assertEqual(list(reader.stations()), [expected])
                self.assertEqual(
                    set(reader.data("NO2_volume_mixing_ratio").stations), {expected}
                )


class TestHARPStorage(unittest.TestCase):
    """Preserve station identity and observation coordinates across files."""

    def _write(
        self, directory: str, name: str, altitude: float, extra: bool, history: str = ""
    ) -> None:
        """Write two hourly observations with optional second-variable coverage."""
        times = np.array(["2026-11-01T00", "2026-11-01T01"], dtype="datetime64[s]")
        ds = xr.Dataset(
            {
                "x": ("time", [1.0, np.nan]),
                "datetime_start": ("time", times),
                "datetime_stop": ("time", times + np.timedelta64(1, "h")),
                "latitude": 10.0,
                "longitude": 20.0,
                "altitude": altitude,
            },
            attrs={"Conventions": "HARP-1.0", "history": history},
        )
        if extra:
            ds["y"] = ("time", [3.0, 4.0])
        ds.to_netcdf(os.path.join(directory, name))

    def test_read_caches_latest_revision(self) -> None:
        """History takes priority over upload time, and metadata never reopens files."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(
                tmp,
                "sinca-1-202611-20261201T120000.nc",
                5.0,
                True,
                "Tue Mar 26 15:01:36 2024: processed",
            )
            self._write(tmp, "sinca-2-202611-20261130T120000.nc", 5.0, True)
            self._write(tmp, "sinca-surface-3-999999-001.nc", 5.0, False)
            reader = AeronetHARPV2Reader(tmp, n_workers=1)
            with patch.object(xr, "open_dataset", wraps=xr.open_dataset) as opened:
                reader.read()
                self.assertEqual(reader.metadata()["revision"], "261130120000")
                self.assertEqual(reader.metadata()["revision"], "261130120000")
                self.assertEqual(opened.call_count, 3)

    def test_shared_ids_with_partial_coverage(self) -> None:
        """A filtered variable can resolve IDs from a different variable."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "a-1.nc", 5.0, False)
            self._write(tmp, "b-1.nc", np.nan, True)
            self._write(tmp, "b-2.nc", np.nan, True)
            reader = AeronetHARPV2Reader(
                tmp,
                naming_scheme="{station}-{*}.nc",
                n_workers=1,
                station_prefix="net",
                filters={"stations": {"include": ["netb"]}},
            )
            x = reader.data("x")
            y = reader.data("y")
            self.assertIsInstance(x, pyaro.timeseries.DataStationIdStructured)
            self.assertEqual(len(np.unique(x.station_ids)), 1)
            np.testing.assert_array_equal(x.station_ids, y.station_ids)
            np.testing.assert_array_equal(
                y.stations_by_ids(x.station_ids), ["netb"] * 4
            )
            np.testing.assert_equal(x.values, [1.0, np.nan, 1.0, np.nan])
            np.testing.assert_equal(y.values, [3.0, 4.0, 3.0, 4.0])
            np.testing.assert_equal(y.altitudes, [np.nan] * 4)

    def test_changing_coordinates(self) -> None:
        """A return to a previous location reuses its ID across variables."""
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "a-1.nc", 5.0, False)
            self._write(tmp, "a-2.nc", 7.0, True)
            self._write(tmp, "a-3.nc", 5.0, True)
            self._write(tmp, "a-4.nc", 7.0, True)
            self._write(tmp, "b-1.nc", 5.0, True)
            reader = AeronetHARPV2Reader(
                tmp, naming_scheme="{station}-{*}.nc", n_workers=2
            )
            logger_name = AeronetHARPV2Reader.__module__
            with self.assertLogs(logger_name, level="WARNING") as logs:
                x = reader.data("x")
            self.assertEqual(len(logs.records), 1)
            self.assertIn("Station a", logs.output[0])
            self.assertIn("first (10.0, 20.0, 5.0)", logs.output[0])
            self.assertIn("new (10.0, 20.0, 7.0)", logs.output[0])
            y = reader.data("y")
            self.assertIsInstance(x, pyaro.timeseries.DataStationIdStructured)
            self.assertIsInstance(y, pyaro.timeseries.DataStationIdStructured)
            np.testing.assert_equal(x.altitudes, [5, 5, 7, 7, 5, 5, 7, 7, 5, 5])
            np.testing.assert_equal(y.altitudes, x.altitudes[2:])
            np.testing.assert_equal(y.station_ids, x.station_ids[2:])
            np.testing.assert_equal(x.station_ids[::2], [0, 1, 0, 1, 2])
            np.testing.assert_equal(
                y.stations_by_ids(x.station_ids), ["a"] * 8 + ["b"] * 2
            )
            self.assertEqual(list(reader.stations()), ["a", "b"])
            self.assertEqual(reader.stations()["a"].altitude, 5.0)


class TestHARPRevisionDate(unittest.TestCase):
    """metadata() revision from the history attribute or the file name."""

    def _write(self, directory: str, name: str, history: str | None) -> str:
        ds = xr.Dataset({"x": ("time", np.zeros(2))})
        if history is not None:
            ds.attrs["history"] = history
        path = os.path.join(directory, name)
        ds.to_netcdf(path)
        return path

    def test_metadata_first_caches_header_scan(self) -> None:
        """A metadata-only reader needs neither observations nor a second scan."""
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, "sinca-1-202611-20261201T120000.nc", None)
            reader = AeronetHARPV2Reader(path, n_workers=1)
            with patch.object(xr, "open_dataset", wraps=xr.open_dataset) as opened:
                reader.metadata()["revision"] = "changed by caller"
                self.assertEqual(reader.metadata()["revision"], "261201120000")
                self.assertEqual(opened.call_count, 1)

    def test_history_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                tmp, "a-b-c.nc", "Tue Mar 26 15:01:36 2024: ncks -O in.nc out.nc"
            )
            self.assertEqual(
                _revision_date(path), datetime.datetime(2024, 3, 26, 15, 1, 36)
            )

    def test_filename_date_for_gaw_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                tmp,
                "gaw-nrt-cmn-20261119T000000-20261119T000000-001-20261121T203033.nc",
                "downwork_crontab_GAW_convertTOharp.py 20261119",
            )
            self.assertEqual(
                _revision_date(path), datetime.datetime(2026, 11, 21, 20, 30, 33)
            )

    def test_no_date_and_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, "nodate.nc", None)
            self._write(tmp, "gaw-nrt-cmn-1-2-001-20261121T203033.nc", "script 1")
            self.assertIsNone(_revision_date(os.path.join(tmp, "nodate.nc")))
            reader = AeronetHARPV2Reader(
                tmp, naming_scheme=["{station}.nc", "gaw-nrt-{station}-{*}.nc"]
            )
            self.assertEqual(reader.metadata()["revision"], "261121203033")


class TestHARPFileDiscovery(unittest.TestCase):
    NAMES = [
        "2025/03/05/gaw-nrt-cmn-20250305T000000-20250305T000000-001-20250406T213003.nc",
        "2025/07/05/gaw-nrt-cmn-20250705T000000-20250705T000000-001-20250806T213003.nc",
        "2025/03/airnow-000010601-202503-20250331T210238.nc",
        "2025/07/airnow-000010601-202507-20250731T210238.nc",
        "2025/07/unknown_name.nc",
        "2025/03/mep-rd-1001A-202503-001-20250401220006.nc",
        "2025/07/mep-rd-1001A-202507-001-20250801220006.nc",
    ]

    def _make_tree(self, tmp: str) -> None:
        for name in self.NAMES:
            path = os.path.join(tmp, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()

    def test_file_time_span(self):
        span = _file_time_span(self.NAMES[2])
        self.assertEqual(span[0], np.datetime64("2025-02-28T00:00:00"))
        self.assertEqual(span[1], np.datetime64("2025-04-02T00:00:00"))
        self.assertIsNone(_file_time_span(self.NAMES[4]))
        self.assertEqual(_file_time_span(self.NAMES[5]), span)
        gaw = _file_time_span(self.NAMES[0])
        self.assertEqual(gaw[0], np.datetime64("2025-03-04T00:00:00"))
        self.assertEqual(gaw[1], np.datetime64("2025-03-07T00:00:00"))

    def test_recursive_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._make_tree(tmp)
            reader = AeronetHARPV2Reader(
                tmp,
                n_workers=1,
                naming_scheme=["{station}.nc"] + list(resolve_templates(None)),
            )
            self.assertEqual(len(reader._files), len(self.NAMES))

    def test_time_filter_skips_files(self):
        filters = {
            "time_bounds": {
                "startend_include": [("2025-03-01 00:00:00", "2025-03-31 23:00:00")]
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            self._make_tree(tmp)
            reader = AeronetHARPV2Reader(
                tmp,
                filters=filters,
                n_workers=1,
                naming_scheme=["{station}.nc"] + list(resolve_templates(None)),
            )
            names = sorted(os.path.basename(f) for f in reader._files)
            self.assertEqual(
                names,
                sorted(
                    os.path.basename(n)
                    for n in (
                        self.NAMES[0],
                        self.NAMES[2],
                        self.NAMES[5],
                    )
                ),
            )


if __name__ == "__main__":
    unittest.main()
