"""File name templates for HARP files.

A template describes how the file names of a network are built, e.g.
``hkepd-{station}-{data_date:%Y%m}-{upload:%Y%m%dT%H%M%S}.nc``.

Fields:
    ``{station}``           station name (anything but ``-``), required
    ``{data_date:FORMAT}``  first date of the data in the file, optional
    ``{upload:FORMAT}``     time the file was created, optional
    ``{*}``                 anything, ignored

FORMAT uses the strptime directives %Y %m %d %H %M %S. Everything else in the
template is literal text. The templates of known networks are in
``harp_naming_schemes.json`` next to this file.
"""

import datetime
import json
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

REGISTRY_FILE = Path(__file__).with_name("harp_naming_schemes.json")
FIELD_PATTERN = re.compile(r"\{([^{}]*)\}")
DATE_FIELDS = ("data_date", "upload")
# regular expression of each supported strptime directive
DIRECTIVE_PATTERNS = {
    "%Y": r"\d{4}",
    "%m": r"\d{2}",
    "%d": r"\d{2}",
    "%H": r"\d{2}",
    "%M": r"\d{2}",
    "%S": r"\d{2}",
}
STATION_PATTERN = r"[^-]+"
IGNORED_PATTERN = r".*?"


class HARPReaderException(Exception):
    """Raised when a HARP file or directory cannot be used."""


@dataclass(frozen=True)
class FileNameInfo:
    """What a file name says about its file."""

    station: str
    data_date: datetime.datetime | None
    # "month", "day" or "time", from the format of data_date
    data_granularity: str | None
    upload: datetime.datetime | None


def _format_pattern(date_format: str, template: str) -> str:
    """Translates a strptime format to a regular expression.

    Args:
        date_format: Format such as ``%Y%m%dT%H%M%S``.
        template: The whole template, for error messages.

    Returns:
        The regular expression matching text of that format.
    """
    parts = []
    i = 0
    while i < len(date_format):
        if date_format[i] == "%":
            directive = date_format[i : i + 2]
            if directive not in DIRECTIVE_PATTERNS:
                raise HARPReaderException(
                    f"Unsupported date directive {directive!r} in template "
                    f"{template!r}; use {sorted(DIRECTIVE_PATTERNS)}"
                )
            parts.append(DIRECTIVE_PATTERNS[directive])
            i += 2
        else:
            parts.append(re.escape(date_format[i]))
            i += 1
    return "".join(parts)


@cache
def compile_template(template: str) -> tuple[re.Pattern, dict[str, str]]:
    """Turns a template into a regular expression.

    Args:
        template: File name template.

    Returns:
        The compiled expression (named groups ``station``, ``data_date`` and
        ``upload``) and the date format of each date field present.
    """
    formats: dict[str, str] = {}
    seen: set[str] = set()
    regex = []
    pos = 0
    for field in FIELD_PATTERN.finditer(template):
        regex.append(re.escape(template[pos : field.start()]))
        pos = field.end()
        name, _, date_format = field.group(1).partition(":")
        if name != "*" and name in seen:
            raise HARPReaderException(
                f"Field {{{name}}} twice in template {template!r}"
            )
        seen.add(name)
        if name == "station" and not date_format:
            regex.append(f"(?P<station>{STATION_PATTERN})")
        elif name == "*" and not date_format:
            regex.append(IGNORED_PATTERN)
        elif name in DATE_FIELDS and date_format:
            formats[name] = date_format
            regex.append(f"(?P<{name}>{_format_pattern(date_format, template)})")
        else:
            raise HARPReaderException(
                f"Bad field {field.group(0)!r} in template {template!r}: use "
                "{station}, {data_date:FORMAT}, {upload:FORMAT} or {*}"
            )
    regex.append(re.escape(template[pos:]))
    if "station" not in seen:
        raise HARPReaderException(f"Template {template!r} has no {{station}} field")
    return re.compile("".join(regex)), formats


def _granularity(date_format: str) -> str:
    """Tells the resolution of a date format: month, day or time."""
    if "%d" not in date_format:
        return "month"
    return "day" if "%H" not in date_format else "time"


def parse_file_name(file: str, templates: tuple[str, ...]) -> FileNameInfo | None:
    """Reads station and dates from a file name.

    Args:
        file: Path or name of the file.
        templates: Templates to try in order.

    Returns:
        What the first matching template gives, or None if none matches (also
        if a matched date is not a real date).
    """
    name = Path(file).name
    for template in templates:
        regex, formats = compile_template(template)
        match = regex.fullmatch(name)
        if match is None:
            continue
        try:
            dates = {
                f: datetime.datetime.strptime(match.group(f), fmt)
                for f, fmt in formats.items()
            }
        except ValueError:
            continue
        return FileNameInfo(
            station=match.group("station"),
            data_date=dates.get("data_date"),
            data_granularity=(
                _granularity(formats["data_date"]) if "data_date" in formats else None
            ),
            upload=dates.get("upload"),
        )
    return None


def load_registry(path: Path = REGISTRY_FILE) -> dict[str, tuple[str, ...]]:
    """Loads and validates the file name templates of the known networks.

    Args:
        path: JSON file ``{network: {"templates": [...]}}``.

    Returns:
        The templates of each network.
    """
    registry = {}
    for network, entry in json.loads(path.read_text()).items():
        templates = tuple(entry["templates"])
        assert templates, f"{path}: network {network} has no templates"
        for template in templates:
            compile_template(template)
        registry[network] = templates
    return registry


def resolve_templates(naming_scheme: str | list[str] | dict | None) -> tuple[str, ...]:
    """Finds the templates to use for the file names.

    Args:
        naming_scheme: None to try the templates of all known networks, a
            network name from the registry (e.g. ``"hkepd"``), a template
            (any string with ``{``), a list of templates, or a dict
            ``{"templates": [...]}`` (``"template"`` for a single one).

    Returns:
        The templates, tried in order.
    """
    registry = load_registry()
    if naming_scheme is None:
        return tuple(t for templates in registry.values() for t in templates)
    if isinstance(naming_scheme, dict):
        naming_scheme = naming_scheme.get("templates", naming_scheme.get("template"))
        if naming_scheme is None:
            raise HARPReaderException("naming_scheme dict needs 'template(s)'")
    if isinstance(naming_scheme, str):
        if "{" in naming_scheme:
            naming_scheme = [naming_scheme]
        elif naming_scheme in registry:
            return registry[naming_scheme]
        else:
            raise HARPReaderException(
                f"Unknown naming_scheme {naming_scheme!r}; known: {sorted(registry)}"
            )
    templates = tuple(naming_scheme)
    for template in templates:
        compile_template(template)
    return templates
