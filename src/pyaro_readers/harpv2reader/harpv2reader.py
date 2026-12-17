import inspect
from collections.abc import Iterator
from pyaro.timeseries import (
    AutoFilterReaderEngine,
    Station,
    Data,
    DataStationIdStructured,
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
from pyaro_readers.harpv2reader.file_naming import (
    HARPReaderException,
    parse_file_name,
    resolve_templates,
)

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
    revision: datetime.datetime | None
    latitude: float
    longitude: float
    altitude: float
    start_time: np.ndarray
    stop_time: np.ndarray
    # variable name -> (units, values)
    variables: dict[str, tuple[str, np.ndarray]]
    station_id: int = -1


def _station_name(dt: xr.Dataset, file: str, templates: tuple[str, ...]) -> str:
    """Returns the station name of a HARP file.

    Uses the `site_code` variable (e.g. ``CMN`` for GAW, ``220930002`` for
    AirNow) if the file has it, else the ``{station}`` of the file name
    template. Nothing else is tried: a wrong name is worse than an error.

    Args:
        dt: Open HARP dataset.
        file: Path of the file.
        templates: File name templates, see file_naming.

    Returns:
        The station name.

    Raises:
        HARPReaderException: If the file has no `site_code` and its name matches
            none of the templates.
    """
    if "site_code" not in dt:
        info = parse_file_name(file, templates)
        if info is None:
            raise HARPReaderException(
                f"{file}: no site_code in the file and the name matches no "
                "naming scheme, so the station is unknown (see naming_scheme)"
            )
        return info.station
    code = dt["site_code"].to_numpy().item()
    name = (code.decode() if isinstance(code, bytes) else str(code)).strip("\x00 ")
    assert name, f"{file}: empty site_code"
    return name


def _load_file(
    file: str, vars_to_read: list[str] | None, templates: tuple[str, ...]
) -> _FileContent:
    """Opens a HARP file once and extracts the requested time series.

    Module level function so that it can run in worker processes.

    Args:
        file: Path of the HARP netCDF file.
        vars_to_read: Variables to read, or None to read all time series.
        templates: File name templates, see file_naming.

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
            station=_station_name(dt, file, templates),
            revision=_parse_revision(file, str(dt.attrs.get("history", "")), templates),
            latitude=lat,
            longitude=lon,
            altitude=alt,
            start_time=start_time,
            stop_time=stop_time,
            variables=variables,
        )


def _station_key(content: _FileContent) -> tuple[str, float, float, float]:
    """Reuse the same NaN object so missing coordinates compare equal in dict keys."""
    lat, lon, alt = content.latitude, content.longitude, content.altitude
    return (
        content.station,
        np.nan if np.isnan(lat) else lat,
        np.nan if np.isnan(lon) else lon,
        np.nan if np.isnan(alt) else alt,
    )


def _build_data(
    varname: str,
    units: str,
    chunks: list[_FileContent],
    station_table: np.ndarray,
    first_ids: dict[str, int],
) -> Data:
    """Builds the pyaro data of a variable from the values of all files at once.

    Appending per file copies all data collected so far on every call,
    which is quadratic in the total size, so the structured array is
    allocated once and passed to set_data.

    Args:
        varname: Variable name.
        units: Units of the variable.
        chunks: Files containing this variable. Its values are consumed here.
        station_table: Shared rows for all station locations.
        first_ids: Pyaro's name lookup, matching the first location in stations().

    Returns:
        The data of the variable.
    """
    n_rows = sum(len(content.start_time) for content in chunks)
    out = np.empty(n_rows, dtype=DataStationIdStructured._dtype)
    pos = 0
    for content in chunks:
        _, values = content.variables.pop(varname)
        end = pos + len(values)
        assert len(content.start_time) == len(values), (
            f"{varname} at {content.station}: values and times differ in length"
        )
        out["values"][pos:end] = values
        out["station_ids"][pos:end] = content.station_id
        out["start_times"][pos:end] = content.start_time
        out["end_times"][pos:end] = content.stop_time
        pos = end
    # TODO: Currently assuming that all observations are valid.
    out["flags"] = Flag.VALID
    out["standard_deviations"] = np.nan
    data = DataStationIdStructured()
    data.set_data(varname, units, out, station_table, first_ids)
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


def _file_time_span(
    file: str, templates: tuple[str, ...] = ()
) -> tuple[np.datetime64, np.datetime64] | None:
    """Conservative time span of the data in a file, from its name only.

    The name is split on ``-`` and ``.``. The first date-like token is the data
    date and the last one, if there are at least two, the upload date, e.g.
    ``gaw-nrt-cmn-<start>-<end>-001-<uploaded>.nc`` or
    ``airnow-<id>-<yyyymm>-<uploaded>.nc``. The span is a month for a yyyymm
    token and a day otherwise, extended to the second token if that one is
    later (GAW end time), and widened by FILE_TIME_MARGIN on both sides.

    A ``{data_date}`` from a matching file name template is used instead of
    the guess from the tokens.

    Args:
        file: Path of the HARP netCDF file.
        templates: File name templates, see file_naming.

    Returns:
        (first, last) of the span, or None if the file name is not understood.
    """
    info = parse_file_name(file, templates)
    if info is not None and info.data_date is not None:
        data_dates = [(info.data_date, info.data_granularity)]
    else:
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


def _discover_files(
    root: Path, mask: str, filters: list, templates: tuple[str, ...] = ()
) -> tuple[list[str], int]:
    """Finds the files below root, skipping those outside the time filters.

    Directories named ``<year>/<month>/<day>`` outside the include time bounds
    are not entered at all, which matters on large network file systems; files
    are then judged by their names (_file_time_span).

    Args:
        root: Directory to search.
        mask: Glob pattern of the files, e.g. ``*.nc``.
        filters: The pyaro filter objects of the reader.
        templates: File name templates, see file_naming.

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
            if _span_overlaps_time_filters(
                _file_time_span(name, templates), filters
            ):
                selected.append(os.path.join(dirpath, name))
    return sorted(selected), n_seen


def _revision_date(
    file: str, templates: tuple[str, ...] = ()
) -> datetime.datetime | None:
    """Read only the header when metadata is requested before observations."""
    with xr.open_dataset(file, engine="netcdf4", decode_cf=False) as dataset:
        return _parse_revision(file, str(dataset.attrs.get("history", "")), templates)


def _parse_revision(
    file: str, history: str, templates: tuple[str, ...]
) -> datetime.datetime | None:
    """Finds the date at which a file was created/revised.

    Tries, in order, the date at the start of the `history` attribute
    (``HISTORY_DATE_FORMAT``) and the upload date, the ``{upload}`` of a
    matching file name template or else the last date-like token of the file
    name (see _file_time_span). Other `history` contents, such as
    ``<script> <data date>`` in the GAW files, hold no processing time.

    Args:
        file: Path of the HARP netCDF file.
        history: Global history attribute, or an empty string.
        templates: File name templates, see file_naming.

    Returns:
        The revision date, or None if no known format matches.
    """
    try:
        return datetime.datetime.strptime(
            ":".join(history.split(":")[:3]), HISTORY_DATE_FORMAT
        )
    except ValueError:
        pass
    info = parse_file_name(file, templates)
    if info is not None and info.upload is not None:
        return info.upload
    tokens = re.split(r"[-.]", os.path.basename(file))
    parsed = _parse_date_token(tokens[-2]) if len(tokens) >= 2 else None
    if parsed is None or parsed[1] == "month":
        logger.warning("No revision date found for %s, ignoring it", file)
        return None
    return parsed[0]


class AeronetHARPV2Reader(AutoFilterReaderEngine.AutoFilterReader):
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
        naming_scheme: str | list[str] | dict | None = None,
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
            naming_scheme: How the file names are built, see file_naming: a
                network name from ``harp_naming_schemes.json`` (``"hkepd"``), a
                template such as ``"net-{station}-{data_date:%Y%m}-{*}.nc"``, a
                list of templates, or None to try all known networks. Files
                with a `site_code` variable use that as station instead.

        Raises:
            HARPReaderException: If the station of some files cannot be found,
                before any data is read.
        """
        self._station_prefix = station_prefix
        self._templates = resolve_templates(naming_scheme)
        self._filters = filters
        realpath = Path(file).resolve()

        self._data: dict[str, Data] = {}
        self._files = []
        self._stations: dict[str, Station] = {}
        self._revision: datetime.datetime | None = None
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
                Path(realpath), self.FILE_MASK, self._filters, self._templates
            )
            logger.info(
                f"Found {n_seen} files below {file}, "
                f"{len(self._files)} within the time filters"
            )
            if not n_seen:
                logger.warning(f"No {self.FILE_MASK} files found below {file}")
        else:
            self._files.append(file)
        self._check_station_names()

    def _check_station_names(self) -> None:
        """Fails early if the station of the files cannot be determined.

        Files whose name matches no template must have a `site_code` variable;
        this is checked on the first such file only, without reading the rest.

        Raises:
            HARPReaderException: If that file has no `site_code`.
        """
        unmatched = [
            f for f in self._files if parse_file_name(f, self._templates) is None
        ]
        if not unmatched:
            return
        try:
            with xr.open_dataset(unmatched[0], engine="netcdf4", decode_cf=False) as dt:
                has_site_code = "site_code" in dt
        except OSError as err:
            raise HARPReaderException(
                f"Cannot open {unmatched[0]} to find its station: {err}"
            ) from err
        if has_site_code:
            logger.info(
                f"{len(unmatched)} file names match no naming scheme; "
                "their stations come from site_code"
            )
            return
        raise HARPReaderException(
            f"Station unknown for {len(unmatched)} of {len(self._files)} files: "
            f"no site_code in the file and the name matches no naming scheme, "
            f"e.g. {[os.path.basename(f) for f in unmatched[:3]]}. Pass "
            "naming_scheme (network name or template such as "
            "'net-{station}-{data_date:%Y%m}-{*}.nc') or add the network to "
            "harp_naming_schemes.json"
        )

    def _load_files(self) -> Iterator[_FileContent]:
        """Yield files in deterministic order for both serial and parallel reads."""
        files = sorted(self._files)
        n_workers = min(self._n_workers, len(files))
        logger.info(f"Reading {len(files)} files with {n_workers} worker(s)")
        if n_workers <= 1:
            for file in tqdm(files, disable=None):
                yield _load_file(file, self._vars_to_read, self._templates)
        else:
            # map() yields in input order, so the result is deterministic
            with ProcessPoolExecutor(max_workers=n_workers) as pool:
                loaded = pool.map(
                    _load_file,
                    files,
                    [self._vars_to_read] * len(files),
                    [self._templates] * len(files),
                    chunksize=max(1, len(files) // (n_workers * 4)),
                )
                yield from tqdm(loaded, total=len(files), disable=None)

    def read(self) -> None:
        """Read observations and collect the latest revision in the same pass."""
        if self._data:
            return
        chunks: dict[str, list[_FileContent]] = {}
        units: dict[str, str] = {}
        locations: dict[tuple[str, float, float, float], int] = {}
        first_ids: dict[str, int] = {}
        latest = datetime.datetime.min
        for content in self._load_files():
            if content.revision is not None:
                latest = max(latest, content.revision)
            content.station = self._station_prefix + content.station
            key = _station_key(content)
            if key not in locations and content.station in self._stations:
                first = self._stations[content.station]
                logger.warning(
                    "Station %s has a new location (latitude, longitude, altitude): "
                    "first %s, new %s; keeping both locations",
                    content.station,
                    (first.latitude, first.longitude, first.altitude),
                    key[1:],
                )
            content.station_id = locations.setdefault(key, len(locations))
            first_ids.setdefault(content.station, content.station_id)
            self._collect_file_content(content, chunks, units)
        table = np.array(list(locations), dtype=DataStationIdStructured._dtype_station)
        for varname, unit in units.items():
            self._data[varname] = _build_data(
                varname, unit, chunks.pop(varname), table, first_ids
            )
            logger.info(f"{varname}: {len(self._data[varname])} rows")
        self._revision = latest

    def _read_revision(self) -> datetime.datetime:
        """Scan headers without loading observations or retaining per-file dates."""
        n_workers = min(self._n_workers, len(self._files))
        if n_workers <= 1:
            dates = (_revision_date(f, self._templates) for f in self._files)
            return max(filter(None, dates), default=datetime.datetime.min)
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            revisions = pool.map(
                _revision_date,
                self._files,
                [self._templates] * len(self._files),
                chunksize=max(1, len(self._files) // (n_workers * 4)),
            )
            return max(filter(None, revisions), default=datetime.datetime.min)

    def metadata(self) -> dict[str, str]:
        """Return the latest revision, scanning headers only if needed."""
        if self._revision is None:
            self._revision = self._read_revision()
        return {"revision": self._revision.strftime("%y%m%d%H%M%S")}

    def _collect_file_content(
        self,
        content: _FileContent,
        chunks: dict[str, list[_FileContent]],
        units: dict[str, str],
    ) -> None:
        """Collects the content of one file and registers its station.

        Args:
            content: Result of _load_file for one file.
            chunks: Files containing each variable, in read order.
            units: Units per variable, taken from the first file with the variable.
        """
        for varname, (var_units, _) in content.variables.items():
            chunks.setdefault(varname, []).append(content)
            if units.setdefault(varname, var_units) != var_units:
                logger.warning(
                    f"{varname}: units {var_units} of station {content.station} "
                    f"differ from {units[varname]}, which is used"
                )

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


class AeronetHARPV2Engine(AutoFilterReaderEngine.AutoFilterEngine):
    def reader_class(self):
        return AeronetHARPV2Reader

    def open(self, filename: str, *args, **kwargs) -> AeronetHARPV2Reader:
        return self.reader_class()(filename, *args, **kwargs)

    def description(self):
        return inspect.doc(self)

    def url(self):
        return "https://github.com/metno/pyaro-readers"
