import inspect
from pyaro.timeseries import (
    AutoFilterReaderEngine,
    Station,
    Data,
    NpStructuredData,
    Flag,
)
import logging
import os
import fnmatch
import re
import xarray as xr
import numpy as np
from pathlib import Path
from tqdm import tqdm
import cf_units
from pyaro.timeseries.Filter import TimeBoundsFilter
from pyaro_readers.units_helpers import UALIASES
import datetime
from functools import cache
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@cache
def _cf_units(units: str) -> str:
    """Normalises a units string with cf_units (cached, since it is slow).

    Args:
        units: Units string as found in the file.

    Returns:
        The cf-units string, mapped through UALIASES if an alias exists.
    """
    # Units in pyaro are by definition strings, but this way
    # we can make sure that cfunits understands them
    unit = str(cf_units.Unit(units))
    return UALIASES.get(unit, unit)


COORD_NAMES = [
    "latitude",
    "longitude",
    "altitude",
    "datetime_start",
    "datetime_stop",
]
# upper limit on the default number of reader processes
MAX_DEFAULT_WORKERS = 8


@dataclass
class _FileContent:
    """Picklable content of one HARP file, as returned by _load_file."""

    station: str
    latitude: float
    longitude: float
    altitude: float
    start_time: np.ndarray
    stop_time: np.ndarray
    # variable name -> (units, values)
    variables: dict[str, tuple[str, np.ndarray]]


def _station_name(dt: xr.Dataset, file: str) -> str:
    """Returns the station name of a HARP file.

    Uses the `site_code` variable (e.g. ``CMN`` for GAW, ``220930002`` for
    AirNow). Files without it fall back to the file name: the first purely
    numeric ``-``-separated part after the network prefix (station id, e.g.
    ``271`` in ``sinca-271-202611-<upload>.nc`` or ``220`` in
    ``sinca-surface-220-999999-001.nc``), else the third part.

    Args:
        dt: Open HARP dataset.
        file: Path of the file, used for the fallback.

    Returns:
        The station name.
    """
    if "site_code" not in dt:
        parts = os.path.basename(file).split("-")
        return next((p for p in parts[1:] if p.isdigit()), parts[2])
    code = dt["site_code"].to_numpy().item()
    name = (code.decode() if isinstance(code, bytes) else str(code)).strip("\x00 ")
    assert name, f"{file}: empty site_code"
    return name


def _load_file(file: str, vars_to_read: list[str] | None) -> _FileContent:
    """Opens a HARP file once and extracts the requested time series.

    Module level function so that it can run in worker processes.

    Args:
        file: Path of the HARP netCDF file.
        vars_to_read: Variables to read, or None to read all time series.

    Returns:
        The content of the file.
    """
    # explicit engine avoids xarray guessing it by reading the file header
    # several times, which is slow on network file systems
    with xr.open_dataset(file, engine="netcdf4") as dt:
        if dt.attrs.get("Conventions", None) != "HARP-1.0":
            raise ValueError(f"File {file} is not a HARP file.")

        start_time = dt["datetime_start"].to_numpy()
        stop_time = dt["datetime_stop"].to_numpy()
        assert len(stop_time) == len(start_time), (
            f"{file}: datetime_start and datetime_stop differ in length"
        )
        # start and stop time have been the same in the 1st data revision
        # check that and assume hourly data if it's still the case
        if (stop_time - start_time).sum() == 0:
            stop_time = stop_time + np.timedelta64(1, "h")

        variables = {}
        for varname, var in dt.data_vars.items():
            if varname in COORD_NAMES:
                continue
            if vars_to_read is not None and varname not in vars_to_read:
                continue
            if var.dims != ("time",):
                logger.debug(f"Skipping {varname}: not a time series in {file}")
                continue
            units = var.attrs.get("units")
            if units is None:
                logger.debug(f"{varname} has no units in {file}, using dimensionless")
                units = "1"
            variables[varname] = (_cf_units(units), var.to_numpy())
        try:
            lat = float(dt["latitude"])
            lon = float(dt["longitude"])
            alt = float(dt["altitude"])
        except TypeError:
            # logger.warning(
            #     f"{file}: Extracting latitude, longitude, and altitude from array data"
            # )
            try:
                if np.unique(dt["latitude"].data).size == 1:
                    lat = float(dt["latitude"].data[0])
                    lon = float(dt["longitude"].data[0])
                    alt = float(dt["altitude"].data[0])
                else:
                    raise ValueError(
                        f"{file}: latitude, longitude, or altitude is not a valid float"
                    )
            except Exception as e:
                raise ValueError(
                    f"{file}: latitude, longitude, or altitude is not a valid float"
                )
        return _FileContent(
            station=_station_name(dt, file),
            latitude=lat,
            longitude=lon,
            altitude=alt,
            start_time=start_time,
            stop_time=stop_time,
            variables=variables,
        )


def _build_data(
    varname: str,
    units: str,
    chunks: list[tuple[_FileContent, np.ndarray]],
) -> NpStructuredData:
    """Builds the pyaro data of a variable from the values of all files at once.

    NpStructuredData.append copies all data collected so far on every call,
    which is quadratic in the total size, so the structured array is
    allocated once and passed to set_data.

    Args:
        varname: Variable name.
        units: Units of the variable.
        chunks: (file content, values) for each file with the variable.

    Returns:
        The data of the variable.
    """
    n_rows = sum(len(values) for _, values in chunks)
    # pyaro defines the columns of the structured array
    out = np.empty(n_rows, dtype=NpStructuredData._dtype)
    pos = 0
    for content, values in chunks:
        end = pos + len(values)
        assert len(content.start_time) == len(values), (
            f"{varname} at {content.station}: values and times differ in length"
        )
        out["values"][pos:end] = values
        out["stations"][pos:end] = content.station
        out["latitudes"][pos:end] = content.latitude
        out["longitudes"][pos:end] = content.longitude
        out["altitudes"][pos:end] = content.altitude
        out["start_times"][pos:end] = content.start_time
        out["end_times"][pos:end] = content.stop_time
        pos = end
    # TODO: Currently assuming that all observations are valid.
    out["flags"] = Flag.VALID
    out["standard_deviations"] = np.nan
    data = NpStructuredData(varname, units)
    data.set_data(varname, units, out)
    return data


HISTORY_DATE_FORMAT = "%a %b %d %H:%M:%S %Y"
FILENAME_DATE_FORMAT = "%Y%m%dT%H%M%S"
DATE_TOKEN_FORMATS = {14: "%Y%m%d%H%M%S", 8: "%Y%m%d", 6: "%Y%m"}
DATE_TOKEN_PATTERN = re.compile(r"\d{8}T\d{6}|\d{14}|\d{8}|\d{6}")
MIN_NAME_YEAR, MAX_NAME_YEAR = 1900, 2100
FILE_TIME_MARGIN = datetime.timedelta(days=1)
TIMESTAMP_FILE_SPAN = datetime.timedelta(days=1)


def _parse_date_token(token: str) -> tuple[datetime.datetime, str] | None:
    """Parses a file name token as yyyymm, yyyymmdd, yyyymmddThhmmss or yyyymmddhhmmss.

    Args:
        token: One ``-`` or ``.`` separated piece of a file name.

    Returns:
        The date and the granularity ("month", "day" or "time"), or None if the
        token is not a plausible date (e.g. a station id or a version number).
    """
    if not DATE_TOKEN_PATTERN.fullmatch(token):
        return None
    fmt = FILENAME_DATE_FORMAT if "T" in token else DATE_TOKEN_FORMATS[len(token)]
    granularity = {"%Y%m": "month", "%Y%m%d": "day"}.get(fmt, "time")
    try:
        date = datetime.datetime.strptime(token, fmt)
    except ValueError:
        return None
    if not MIN_NAME_YEAR <= date.year <= MAX_NAME_YEAR:
        return None
    return date, granularity


def _file_time_span(file: str) -> tuple[np.datetime64, np.datetime64] | None:
    """Conservative time span of the data in a file, from its name only.

    The name is split on ``-`` and ``.``. The first date-like token is the data
    date and the last one, if there are at least two, the upload date, e.g.
    ``gaw-nrt-cmn-<start>-<end>-001-<uploaded>.nc`` or
    ``airnow-<id>-<yyyymm>-<uploaded>.nc``. The span is a month for a yyyymm
    token and a day otherwise, extended to the second token if that one is
    later (GAW end time), and widened by FILE_TIME_MARGIN on both sides.

    Args:
        file: Path of the HARP netCDF file.

    Returns:
        (first, last) of the span, or None if the file name is not understood.
    """
    tokens = re.split(r"[-.]", os.path.basename(file))
    dates = [(i, p) for i, t in enumerate(tokens) if (p := _parse_date_token(t))]
    if len(dates) < 2:
        return None
    # the last date token is the upload date and does not describe the data
    data_dates = [p for _, p in dates[:-1]]
    first, granularity = data_dates[0]
    if granularity == "month":
        last = (first + datetime.timedelta(days=32)).replace(day=1)
    else:
        last = first + TIMESTAMP_FILE_SPAN
    last = max([last] + [date for date, _ in data_dates[1:]])
    return (
        np.datetime64(first - FILE_TIME_MARGIN),
        np.datetime64(last + FILE_TIME_MARGIN),
    )


def _dir_time_span(
    rel_parts: tuple[str, ...],
) -> tuple[np.datetime64, np.datetime64] | None:
    """Conservative time span of a ``<year>[/<month>[/<day>]]`` directory.

    Args:
        rel_parts: Directory names below the root directory.

    Returns:
        (first, last) widened by FILE_TIME_MARGIN, or None if the path does not
        start with year, month and day-like directory names.
    """
    numbers = []
    for part in rel_parts[:3]:
        if not (part.isdigit() and len(part) in (2, 4)):
            return None
        numbers.append(int(part))
    try:
        if len(numbers) == 1 and MIN_NAME_YEAR <= numbers[0] <= MAX_NAME_YEAR:
            first = datetime.datetime(numbers[0], 1, 1)
            last = datetime.datetime(numbers[0] + 1, 1, 1)
        elif len(numbers) == 2:
            first = datetime.datetime(numbers[0], numbers[1], 1)
            last = (first + datetime.timedelta(days=32)).replace(day=1)
        elif len(numbers) == 3:
            first = datetime.datetime(*numbers)
            last = first + TIMESTAMP_FILE_SPAN
        else:
            return None
    except ValueError:
        return None
    return (
        np.datetime64(first - FILE_TIME_MARGIN),
        np.datetime64(last + FILE_TIME_MARGIN),
    )


def _span_overlaps_time_filters(
    span: tuple[np.datetime64, np.datetime64] | None, filters: list
) -> bool:
    """Tells if a time span may hold data accepted by the include time bounds.

    Only the include lists of TimeBoundsFilter are used. A span of None (unknown)
    is always kept. Exact filtering is still done by pyaro.

    Args:
        span: (first, last) of the data, or None if unknown.
        filters: The pyaro filter objects of the reader.

    Returns:
        False only if the span certainly has no data inside the bounds.
    """
    if span is None:
        return True
    for filt in filters:
        if not isinstance(filt, TimeBoundsFilter):
            continue
        for bounds in (
            filt._start_include,
            filt._startend_include,
            filt._end_include,
        ):
            if bounds and not any(lo <= span[1] and hi >= span[0] for lo, hi in bounds):
                return False
    return True


def _discover_files(root: Path, mask: str, filters: list) -> tuple[list[str], int]:
    """Finds the files below root, skipping those outside the time filters.

    Directories named ``<year>/<month>/<day>`` outside the include time bounds
    are not entered at all, which matters on large network file systems; files
    are then judged by their names (_file_time_span).

    Args:
        root: Directory to search.
        mask: Glob pattern of the files, e.g. ``*.nc``.
        filters: The pyaro filter objects of the reader.

    Returns:
        The sorted selected files and the number of files seen in entered folders.
    """
    selected: list[str] = []
    n_seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel = Path(dirpath).relative_to(root).parts
        dirnames[:] = sorted(
            d
            for d in dirnames
            if _span_overlaps_time_filters(_dir_time_span(rel + (d,)), filters)
        )
        for name in sorted(fnmatch.filter(filenames, mask)):
            n_seen += 1
            if _span_overlaps_time_filters(_file_time_span(name), filters):
                selected.append(os.path.join(dirpath, name))
    return sorted(selected), n_seen


class HARPReaderException(Exception):
    """Raised when a HARP file or directory cannot be used."""


def _revision_date(file: str) -> datetime.datetime | None:
    """Finds the date at which a file was created/revised.

    Tries, in order, the date at the start of the `history` attribute
    (``HISTORY_DATE_FORMAT``) and the upload date, the last date-like token of
    the file name (see _file_time_span). Other `history` contents, such as
    ``<script> <data date>`` in the GAW files, hold no processing time.

    Args:
        file: Path of the HARP netCDF file.

    Returns:
        The revision date, or None if no known format matches.
    """
    with xr.open_dataset(file, engine="netcdf4", decode_cf=False) as d:
        hist = str(d.attrs.get("history", ""))
    try:
        return datetime.datetime.strptime(
            ":".join(hist.split(":")[:3]), HISTORY_DATE_FORMAT
        )
    except ValueError:
        pass
    parsed = _parse_date_token(re.split(r"[-.]", os.path.basename(file))[-2])
    if parsed is None or parsed[1] == "month":
        return None
    return parsed[0]


class AeronetHARPReader(AutoFilterReaderEngine.AutoFilterReader):
    """
    Reader for netCDF files which follow the HARP convention.
    """

    FILE_MASK = "*.nc"
    COORD_NAMES = COORD_NAMES

    def __init__(
        self,
        file: Path | str,
        filters=[],
        vars_to_read: list[str] = None,
        n_workers: int | None = None,
        station_prefix: str = "",
    ):
        """
        Args:
            file: HARP file or directory containing HARP files.
            filters: pyaro filters.
            vars_to_read: Variables to read, all time series if None.
            n_workers: Number of processes used to read files in parallel.
                Defaults to the number of CPUs, at most MAX_DEFAULT_WORKERS.
                1 reads serially in the current process.
            station_prefix: Text put in front of every station name, e.g.
                ``"sinca"`` gives ``sinca271`` for station 271.
        """
        self._station_prefix = station_prefix
        self._filters = filters
        realpath = Path(file).resolve()

        self._data = {}
        self._files = []
        self._stations = {}
        self._vars_to_read = vars_to_read
        if n_workers is None:
            n_workers = min(os.cpu_count() or 1, MAX_DEFAULT_WORKERS)
        assert n_workers >= 1, f"n_workers must be >= 1, got {n_workers}"
        self._n_workers = n_workers
        self._set_filters(filters)

        # variable include filter comes like this
        # {'variables': {'include': ['PM10_density']}}
        # test for variable filter
        if "variables" in filters:
            if "include" in filters["variables"]:
                vars_to_read = filters["variables"]["include"]
                self._vars_to_read = vars_to_read
                logger.info(f"applying variable include filter {vars_to_read}...")

        if os.path.isfile(realpath) or os.path.isdir(realpath):
            pass
        else:
            raise HARPReaderException(f"No such file or directory: {file}")

        if os.path.isdir(file):
            self._files, n_seen = _discover_files(
                Path(realpath), self.FILE_MASK, self._filters
            )
            logger.info(
                f"Found {n_seen} files below {file}, "
                f"{len(self._files)} within the time filters"
            )
            if not n_seen:
                logger.warning(f"No {self.FILE_MASK} files found below {file}")
        else:
            self._files.append(file)

    def read(self):
        """reading method"""
        # check if the data has been read already
        if len(self._data) != 0:
            return
        files = sorted(self._files)
        n_workers = min(self._n_workers, len(files))
        logger.info(f"Reading {len(files)} files with {n_workers} worker(s)")
        chunks: dict[str, list[tuple[_FileContent, np.ndarray]]] = {}
        units: dict[str, str] = {}
        if n_workers <= 1:
            loaded = (_load_file(f, self._vars_to_read) for f in files)
            for content in tqdm(loaded, total=len(files), disable=None):
                self._collect_file_content(content, chunks, units)
        else:
            # map() yields in input order, so the result is deterministic
            with ProcessPoolExecutor(max_workers=n_workers) as pool:
                loaded = pool.map(
                    _load_file,
                    files,
                    [self._vars_to_read] * len(files),
                    chunksize=max(1, len(files) // (n_workers * 4)),
                )
                for content in tqdm(loaded, total=len(files), disable=None):
                    self._collect_file_content(content, chunks, units)
        for varname, var_chunks in chunks.items():
            self._data[varname] = _build_data(varname, units[varname], var_chunks)
            logger.info(f"{varname}: {len(self._data[varname])} rows")

    def metadata(self):
        metadata = dict()
        date = datetime.datetime.min
        n_workers = min(self._n_workers, len(self._files))
        if n_workers <= 1:
            dates = [_revision_date(f) for f in self._files]
        else:
            with ProcessPoolExecutor(max_workers=n_workers) as pool:
                dates = list(
                    pool.map(
                        _revision_date,
                        self._files,
                        chunksize=max(1, len(self._files) // (n_workers * 4)),
                    )
                )
        for f, new_date in zip(self._files, dates):
            if new_date is None:
                logger.warning(f"No revision date found for {f}, ignoring it")
            elif new_date > date:
                date = new_date

        metadata["revision"] = datetime.datetime.strftime(date, "%y%m%d%H%M%S")

        return metadata

    def _collect_file_content(
        self,
        content: _FileContent,
        chunks: dict[str, list[tuple[_FileContent, np.ndarray]]],
        units: dict[str, str],
    ) -> None:
        """Collects the content of one file and registers its station.

        Args:
            content: Result of _load_file for one file.
            chunks: Per variable, the (file content, values) of all files so far.
            units: Units per variable, taken from the first file with the variable.
        """
        content.station = self._station_prefix + content.station
        for varname, (var_units, values) in content.variables.items():
            chunks.setdefault(varname, []).append((content, values))
            if units.setdefault(varname, var_units) != var_units:
                logger.warning(
                    f"{varname}: units {var_units} of station {content.station} "
                    f"differ from {units[varname]}, which is used"
                )

        # fill self._stations
        if content.station not in self._stations:
            self._stations[content.station] = Station(
                {
                    "station": content.station,
                    "longitude": content.longitude,
                    "latitude": content.latitude,
                    "altitude": content.altitude,
                    "country": "NN",
                    "url": "",
                    "long_name": content.station,
                }
            )

    def _unfiltered_variables(self) -> list[str]:
        """Returns a list of the variable names.

        Returns:
        list[str]
            The list of variable names.
        """
        self.read()
        return list(self._data.keys())

    def _unfiltered_data(self, varname) -> Data:
        self.read()
        return self._data[varname]

    def _unfiltered_stations(self) -> dict[str, Station]:
        self.read()
        return self._stations

    def close(self):
        pass


class AeronetHARPEngine(AutoFilterReaderEngine.AutoFilterEngine):
    def reader_class(self):
        return AeronetHARPReader

    def open(self, filename: str, *args, **kwargs) -> AeronetHARPReader:
        return self.reader_class()(filename, *args, **kwargs)

    def description(self):
        return inspect.doc(self)

    def url(self):
        return "https://github.com/metno/pyaro-readers"
