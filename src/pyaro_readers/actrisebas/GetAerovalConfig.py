import abc
import logging
import re
from copy import deepcopy
from pathlib import Path

import yaml


# the following is to remove the default interpretation of yes/no as booleans in YAML
# Invented by AI


class _StrictBoolLoader(yaml.SafeLoader):
    """SafeLoader that only treats true/false as booleans (so NO, no, yes, on stay
    strings)"""


_StrictBoolLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_StrictBoolLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


# Class to create an aeroval configuration for ACTRIS-EBAS
# one obs network per variable because the reader has some problems with more than one \
# variable at a time
class AerovalConfig(abc.ABC):
    DEFAULT_OMIT_STATIONS_DATA = {}
    """Small helper class to get a working Aeroval configuration"""
    DEFAULT_WEB_NAME = "ACTRIS-EBAS-d"
    DEFAULT_TS_TYPE = "daily"
    DEFAULT_VERT_TYPE = "Surface"
    DEFAULT_CONF_BASE_NAME = "ACTRIS-EBAS-d-tc"
    DEFAULT_OBS_ID_BASE_NAME = "ACTRIS-EBAS-d"
    DEFAULT_READER_ID = "actrisebas"
    DEFAULT_START_YEAR = 1990
    DEFAULT_END_YEAR = 2030
    DEFAULT_TIME_FILTER = {
        "time_bounds": {
            "startend_include": [
                ("1990-01-01 00:00:00", "2030-12-31 23:59:59"),
            ],
        },
    }

    def __init__(self):
        self.omit_def_data = self.get_omit_stations_names()
        self.start_year = self.DEFAULT_START_YEAR
        self.end_year = self.DEFAULT_END_YEAR
        self.default_time_filter = {
            "time_bounds": {
                "startend_include": [
                    (
                        f"{self.start_year}-01-01 00:00:00",
                        f"{self.end_year}-01-01 00:00:00",
                    ),
                ],
            },
        }

    @staticmethod
    def get_actris_ebas_config(
        vars: list,
        web_name: str = DEFAULT_WEB_NAME,
        ts_type: str = DEFAULT_TS_TYPE,
        obs_vert_type: str = DEFAULT_VERT_TYPE,
        conf_base_name: str = DEFAULT_CONF_BASE_NAME,
        obs_id_base_name: str = DEFAULT_OBS_ID_BASE_NAME,
        time_filter: dict = DEFAULT_TIME_FILTER,
        start_year: int = DEFAULT_START_YEAR,
        end_year: int = DEFAULT_END_YEAR,
        omit_stations_data: dict | None = None,
    ) -> dict:
        """create ACTRIS-EBAS configuration from list of variables"""
        obs_config_dict = {}
        if start_year != AerovalConfig.DEFAULT_START_YEAR:
            end_year = start_year + 1
        for _idx, _var in enumerate(vars):
            _omit_stations_data = (
                omit_stations_data
                if omit_stations_data is not None
                else AerovalConfig.DEFAULT_OMIT_STATIONS_DATA
            )

            _obs_dict = {}
            conf_name = f"{conf_base_name}-{_var}"
            pyaro_name = f"{obs_id_base_name}-{_idx}"
            var_filter = {"variables": {"include": [_var]}}
            time_filter = {
                "time_bounds": {
                    "startend_include": [
                        (f"{start_year}-01-01 00:00:00", f"{end_year}-01-01 00:00:00")
                    ],
                },
            }
            if _omit_stations_data is not None:
                if start_year in _omit_stations_data:
                    if _var in _omit_stations_data[start_year]:
                        _year_omit_stations = _omit_stations_data[start_year][_var]
                        station_filter = {"stations": {"exclude": _year_omit_stations}}
            pyaro_config_dict = dict(
                name=conf_name,
                reader_id=AerovalConfig.DEFAULT_READER_ID,
                filename_or_obj_or_url="",
                filters={
                    **var_filter,
                    **time_filter,
                    **(station_filter if "station_filter" in locals() else {}),
                },
            )

            _obs_dict = dict(
                obs_id=conf_name,
                obs_name=pyaro_name,
                web_interface_name=web_name,
                pyaro_config=pyaro_config_dict,
                obs_vert_type=obs_vert_type,
                ts_type=ts_type,
                obs_vars=[_var],
            )
            obs_config_dict[conf_name] = deepcopy(_obs_dict)

        return obs_config_dict

    @staticmethod
    def get_omit_stations_names(
        filename: str = "omit_stations_names.yaml",
    ) -> dict:
        """read the omit-stations YAML file located next to this module"""
        path = Path(__file__).resolve().parent / filename
        with open(path, encoding="utf-8") as f:
            yaml_data = yaml.load(f, Loader=_StrictBoolLoader) or {}
        ret_data = {}
        height_ignore_names = AerovalConfig.get_height_ignore_names()
        var_data = yaml_data.pop("variables")
        for year in yaml_data:
            year_dict = {}
            for alias in yaml_data[year]:
                if year not in year_dict:
                    year_dict[year] = {}
                if alias == "ALL":
                    continue
                vars = var_data[alias]

                for var in vars:
                    _year_stations = yaml_data[year][alias]
                    _year_stations.extend(yaml_data[year]["ALL"])
                    _year_stations.extend(
                        [s for s in height_ignore_names if s not in _year_stations]
                    )
                    year_dict[year][var] = sorted(_year_stations)
            year_dict[year]["ALL"] = yaml_data[year]["ALL"]
            try:
                ret_data[year] = year_dict[year]
            except KeyError:
                pass
        return ret_data

    @staticmethod
    def get_height_ignore_names(
        filename: str = "height_ignore_ebas_names.csv",
    ) -> list[str]:
        """read height-ignore station names, excluding the CSV header"""
        path = Path(__file__).resolve().parent / filename
        with open(path, encoding="utf-8") as f:
            return f.read().splitlines()[1:]

    @staticmethod
    def get_time_filter_str(start_year: int, end_year: int) -> dict:
        """small helper method to create the dictionary for a time filer"""
        time_str = {
            "time_bounds": {
                "startend_include": [
                    (f"{start_year}-01-01 00:00:00", f"{end_year}-12-31 23:59:59"),
                ],
            },
        }
        return time_str


AerovalConfig.DEFAULT_OMIT_STATIONS_DATA = AerovalConfig.get_omit_stations_names()
