"""
Definitions related to :term:`STAC` representation of :term:`Job` results as a static *Collection Output*.

The generated documents are written next to the :term:`Job` outputs and :term:`Provenance` directories as::

    {WPS_OUTPUT_DIR}[/{CONTEXT}]/{JOB_UUID}-collection/collection.json
    {WPS_OUTPUT_DIR}[/{CONTEXT}]/{JOB_UUID}-collection/items/index.json
    {WPS_OUTPUT_DIR}[/{CONTEXT}]/{JOB_UUID}-collection/items/{itemID}.json

The ``items`` sub-directory mimics the ``/collections/{collectionID}/items`` and
``/collections/{collectionID}/items/{itemID}`` endpoints of the :term:`STAC` API.

.. seealso::
    - https://github.com/crim-ca/weaver/issues/683 (Collection Output)
    - https://github.com/crim-ca/weaver/issues/103 (STAC metadata)
    - https://github.com/crim-ca/weaver/issues/910 (``file:checksum`` and ``file:byte_order``)
    - `STAC Processing Extension <https://github.com/stac-extensions/processing>`_
    - `STAC Application Extension <https://github.com/stac-extensions/application>`_
    - `STAC File Extension <https://github.com/stac-extensions/file>`_
    - `STAC VCS Extension <https://github.com/stac-extensions/vcs>`_
"""
import json
import logging
import os
import re
import shutil
import tempfile
from copy import deepcopy
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING
from urllib.parse import quote, urlparse

from pyramid.settings import asbool

from weaver import ogc_definitions as ogc_def
from weaver.__meta__ import __title__, __version__
from weaver.collections.utils import collection_api_url, collection_enabled
from weaver.execute import ExecuteCollectionFormat
from weaver.formats import ContentType, clean_media_type_format, get_content_type
from weaver.processes.constants import CWL_REQUIREMENT_APP_DOCKER, JobInputsOutputsSchema
from weaver.processes.convert import convert_input_values_schema, get_field
from weaver.provenance import ProvenanceFormat, ProvenancePathType
from weaver.transform.tiff import Tiff
from weaver.utils import (
    compute_file_checksum,
    datetime_rfc3339,
    find_datetimes,
    get_any_id,
    get_any_value,
    get_bbox_geometry,
    get_path_kvp,
    get_settings,
    get_value_bbox,
    get_weaver_url,
    load_file,
    make_dirs,
    make_link_json,
    merge_bbox,
    now,
    parse_datetime,
    request_extra
)
from weaver.wps.utils import get_wps_output_dir, get_wps_output_url, map_wps_output_location
from weaver.wps_restapi import swagger_definitions as sd

if TYPE_CHECKING:
    from typing import Any, Dict, List, Optional, Tuple

    from weaver.datatype import Job, Process
    from weaver.typedefs import URL, AnySettingsContainer, CWL, ExecutionResults, JSON, Link, Path

LOGGER = logging.getLogger(__name__)

STAC_VERSION = "1.1.0"
STAC_SCHEMAS_URL = f"https://schemas.stacspec.org/v{STAC_VERSION}"
STAC_COLLECTION_SCHEMA_URL = f"{STAC_SCHEMAS_URL}/collection-spec/json-schema/collection.json"
STAC_ITEM_SCHEMA_URL = f"{STAC_SCHEMAS_URL}/item-spec/json-schema/item.json"
STAC_COLLECTION_PROFILES = [
    "stac", ExecuteCollectionFormat.STAC, STAC_COLLECTION_SCHEMA_URL,
    ogc_def.normalize(sd.OGC_API_PROC_FORMAT_STAC_URI, version="0"),
]
STAC_API_DATA_ACCESS = [
    "https://api.stacspec.org/v1.0.0/collections",
    "https://api.stacspec.org/v1.0.0/ogcapi-features",
]
STAC_EXT_PROCESSING = "https://stac-extensions.github.io/processing/v1.2.0/schema.json"
STAC_EXT_APPLICATION = "https://stac-extensions.github.io/application/v0.1.0/schema.json"
STAC_EXT_FILE = "https://stac-extensions.github.io/file/v2.1.0/schema.json"
STAC_EXT_VCS = "https://stac-extensions.github.io/vcs/v0.1.0/schema.json"

STAC_COLLECTION_SUFFIX = "-collection"
STAC_COLLECTION_FILE = "collection.json"
STAC_ITEMS_DIR = "items"
STAC_ITEMS_FILE = f"{STAC_ITEMS_DIR}/index.json"
# STAC 1.1 uses 'other' because no SPDX license is known for the job results.
STAC_LICENSE = "other"
# Local publication record containing the remote Collection URL. Avoids reposting an existing STAC API Collection.
STAC_API_MARKER = ".stac-api"
# Treat process-derived job results as L4 products rather than raw observations.
STAC_PROCESSING_LEVEL = "L4"
# Limit JSON metadata inspection to 10 MiB to bound memory and parsing costs during Collection generation.
STAC_MAX_PARSE_SIZE = 10 * 1024 * 1024
# Required Collection spatial extent fallback when no result provides a usable geographic bounding box.
STAC_WORLD_BBOX = [-180.0, -90.0, 180.0, 90.0]

PROV_REL = "https://www.w3.org/ns/prov"
FILE_LOCAL_PATH_REGEX = re.compile(r"^[^\r\n\t\\:'\"/]+(/[^\r\n\t\\:'\"/]+)*/?$")


class AmbiguousCollectionItems(ValueError):
    """
    Indicates that geo-like output arrays cannot be unambiguously aligned into :term:`STAC` :term:`Items <Item>`.
    """


def get_item_path(item_id):
    # type: (str) -> str
    """
    Obtains the path of a :term:`STAC` :term:`Item` relative to the :term:`Collection` directory, according to its ID.

    The path follows the ``items/{itemID}`` convention of the :term:`STAC` API, with an explicit file extension.
    """
    item_key = quote(str(item_id), safe="")
    return f"{STAC_ITEMS_DIR}/{item_key}.json"


def get_collection_api_path(extra_path=None):
    # type: (Optional[str]) -> str
    """
    Converts a path relative to the static :term:`Collection` directory into the equivalent :term:`STAC` API sub-path.
    """
    if not extra_path or extra_path == STAC_COLLECTION_FILE:
        return ""
    if extra_path == STAC_ITEMS_FILE:
        return f"/{STAC_ITEMS_DIR}"
    prefix = f"{STAC_ITEMS_DIR}/"
    if extra_path.startswith(prefix) and extra_path.endswith(".json"):
        return f"/{STAC_ITEMS_DIR}/{extra_path[len(prefix):-len('.json')]}"
    return f"/{extra_path}"


def get_software_versions(docker_image=None):
    # type: (Optional[str]) -> Dict[str, str]
    """
    Obtains the image name and version of the :term:`CWL` application's Docker software, if provided.
    """
    software = {}  # type: Dict[str, str]
    if docker_image:
        image, _, tag = docker_image.rpartition(":")
        if not image or "/" in tag:  # no tag, ':' belongs to a registry port
            image, tag = docker_image, "latest"
        software[image] = tag
    return software


def get_package_entrypoint(package):
    # type: (Optional[CWL]) -> Optional[str]
    """
    Obtains the base command of the :term:`CWL` package if any.
    """
    if not isinstance(package, dict):
        return None
    command = package.get("baseCommand")
    if isinstance(command, list):
        command = " ".join(str(cmd) for cmd in command)
    return str(command) if command else None


def get_package_source_urls(package):
    # type: (Optional[CWL]) -> List[str]
    """
    Obtains the source code references embedded in the metadata of the :term:`CWL` package if any.
    """
    urls = []  # type: List[str]
    if not isinstance(package, dict):
        return urls
    for key, value in package.items():
        if not isinstance(key, str) or not key.endswith("codeRepository"):
            continue
        for item in value if isinstance(value, list) else [value]:
            url = item.get("id") or item.get("@id") if isinstance(item, dict) else item
            if isinstance(url, str) and url and url not in urls:
                urls.append(url)
    return urls


def load_json_file(file_path, media_type):
    # type: (Path, Optional[str]) -> Any
    """
    Loads the :term:`JSON` contents of a file, if it is of a :term:`JSON`-like type and of reasonable size.
    """
    media_type = clean_media_type_format(media_type, suffix_subtype=True, strip_parameters=True)
    file_type = get_content_type(os.path.splitext(file_path)[-1].lower())
    file_type = clean_media_type_format(file_type, suffix_subtype=True, strip_parameters=True)
    is_json = ContentType.APP_JSON in (media_type, file_type)
    if not is_json or os.path.getsize(file_path) > STAC_MAX_PARSE_SIZE:
        return None
    try:
        return json.loads(load_file(file_path, text=True))
    except (OSError, ValueError):
        return None


def get_file_bbox(file_path, media_type=None):
    # type: (Path, Optional[str]) -> Optional[List[float]]
    """
    Obtains the bounding box of a file from its contents, if the format is a known source of spatial extents.
    """
    content = load_json_file(file_path, media_type)
    if content is not None:
        return get_value_bbox(content)
    media_type = clean_media_type_format(media_type, strip_parameters=True)
    file_type = get_content_type(os.path.splitext(file_path)[-1].lower())
    if media_type in ContentType.ANY_TIFF or file_type in ContentType.ANY_TIFF:
        try:
            with Tiff(file_path) as tiff:
                return tiff.get_bbox()
        except Exception:  # noqa: W0703  # many format-specific errors, any failure simply means no spatial extent
            return None
    return None


class JobCollection(object):
    """
    Builder of the :term:`STAC` :term:`Collection` and :term:`Items <Item>` that represent the results of a :term:`Job`.
    """

    def __init__(self, job, settings, results, process=None):
        # type: (Job, AnySettingsContainer, ExecutionResults, Optional[Process]) -> None
        """
        Initialize the builder.

        :param job: Successful :term:`Job` which generated the results.
        :param settings: Application settings to resolve server endpoints and output locations.
        :param results: Results of the :term:`Job` using the :term:`OGC` mapping with resolved ``href`` values.
        :param process: :term:`Process` definition from which the results were generated, if available.
        """
        self.job = job
        self.settings = get_settings(settings)
        self.results = results
        self.process = process
        self.package = process.package if process is not None else None
        # Delay this dependency to avoid the datatype -> collections -> wps_package import cycle.
        from weaver.processes.wps_package import get_application_requirement, mask_process_inputs

        job_inputs = job.inputs or []
        inputs = mask_process_inputs(self.package, job_inputs)
        requirement = get_application_requirement(
            self.package, search=CWL_REQUIREMENT_APP_DOCKER, validate=False, required=False
        ) if isinstance(self.package, dict) else {}
        self.software = get_software_versions(requirement.get("dockerPull"))
        if process is not None and isinstance(self.package, dict) and process.version:
            self.software[process.id] = str(process.version)
        # List-to-mapping conversion removes input IDs and may extend nested value lists.
        if isinstance(inputs, list) and inputs is job_inputs:
            inputs = deepcopy(inputs)
        self.inputs = convert_input_values_schema(inputs, JobInputsOutputsSchema.OGC)
        self.input_values = [
            (in_id, in_item)
            for in_id, in_val in self.inputs.items()
            for in_item in (in_val if isinstance(in_val, list) else [in_val])
        ]
        self.out_dir = get_wps_output_dir(self.settings)
        self.out_url = get_wps_output_url(self.settings).rstrip("/")
        self.collection_url = job.collection_url(self.settings)
        self.collection_dir = job.collection_path(self.settings)
        self.job_url = job.job_url(self.settings)
        self.process_url = job.process_url(self.settings)
        self.weaver_url = get_weaver_url(self.settings)
        self.prov_enabled = asbool(self.settings.get("weaver.cwl_prov", True))
        self.finished = datetime_rfc3339(job.finished or now())
        self.started = datetime_rfc3339(job.started or job.created)
        self.created = datetime_rfc3339(job.created)
        self.asset_documents = {}  # type: Dict[str, JSON]

    def item_url(self, item_id):
        # type: (str) -> URL
        return self.job.collection_url(self.settings, get_item_path(item_id))

    def output_definition(self, output_id):
        # type: (str) -> JSON
        """
        Obtains the :term:`Process` description of the output ID if available.
        """
        outputs = self.process.outputs if self.process is not None else None
        for output in outputs or []:
            if isinstance(output, dict) and get_any_id(output) == output_id:
                return output
        return {}

    def result_local_path(self, href):
        # type: (str) -> Optional[Path]
        if not isinstance(href, str):
            return None
        if href.startswith("file://"):
            href = href[7:]
        if href.startswith(self.out_url):
            return map_wps_output_location(href, self.settings, exists=False)
        if href.startswith(self.out_dir):
            return href
        return None

    def get_result_extent(self, result):
        # type: (Any) -> Tuple[Optional[List[float]], List[datetime]]
        """
        Obtains the largest spatial extent and all temporal references that can be found from the values of a result.

        Both inline values and contents of local files of known formats are considered.
        """
        boxes = []  # type: List[Optional[List[float]]]
        times = []  # type: List[datetime]
        for item in result if isinstance(result, list) else [result]:
            if isinstance(item, dict) and "href" in item:
                local = self.result_local_path(item["href"])
                if not local or not os.path.isfile(local):
                    continue
                media_type = self.get_media_type(item)
                boxes.append(get_file_bbox(local, media_type))
                content = load_json_file(local, media_type)
                if content is not None:
                    times.extend(find_datetimes(content))
            else:
                boxes.append(get_value_bbox(item))
                times.extend(find_datetimes(item))
        return merge_bbox(boxes), times

    @staticmethod
    def get_media_type(value):
        # type: (Any) -> Optional[str]
        """
        Obtains a media type from a result or format definition.
        """
        if not isinstance(value, dict):
            return None
        fmt = value.get("format") or {}
        if isinstance(fmt, str):
            return fmt
        value_type = value.get("type")
        if isinstance(value_type, str) and "/" in value_type:
            return value_type
        return (
            get_field(value, "mime_type", search_variations=True, default=None) or
            get_field(fmt, "mime_type", search_variations=True, default=None)
        )

    def output_format(self, output_id, result=None):
        # type: (str, Any) -> JSON
        """
        Resolves the applicable output format from the result or :term:`Process` description.
        """
        if isinstance(result, dict) and isinstance(result.get("format"), dict):
            return result["format"]
        out_def = self.output_definition(output_id)
        fmt = out_def.get("format")
        if isinstance(fmt, dict):
            return fmt
        formats = out_def.get("formats") or []
        for fmt in formats:
            if isinstance(fmt, dict) and fmt.get("default"):
                return fmt
        return formats[0] if formats and isinstance(formats[0], dict) else {}

    def output_media_type(self, output_id, result=None):
        # type: (str, Any) -> Optional[str]
        result_type = self.get_media_type(result)
        if result_type:
            return result_type
        out_def = self.output_definition(output_id)
        out_type = self.get_media_type(out_def)
        if out_type:
            return out_type
        return self.get_media_type(self.output_format(output_id, result))

    def is_geospatial_result(self, output_id, result):
        # type: (str, Any) -> bool
        """
        Identifies outputs whose arrays can determine the spatial itemization of the :term:`Collection`.
        """
        media_type = clean_media_type_format(self.output_media_type(output_id), strip_parameters=True)
        media_type = media_type.lower() if media_type else None
        geo_media_types = {
            clean_media_type_format(ctype, strip_parameters=True).lower() for ctype in [
                *ContentType.ANY_GEOJSON, *ContentType.ANY_NETCDF, *ContentType.ANY_TIFF,
                "image/vnd.stac.geotiff", "application/geopackage+sqlite3",
                "application/vnd.google-earth.kml+xml", "application/vnd.google-earth.kmz",
                "application/gml+xml", "application/vnd.las", "application/vnd.laszip",
            ]
        }
        if media_type in geo_media_types:
            return True
        if not isinstance(result, list):
            return False
        for item in result:
            item_type = clean_media_type_format(self.get_media_type(item), strip_parameters=True)
            item_type = item_type.lower() if item_type else None
            href = item.get("href") if isinstance(item, dict) else None
            if item_type in geo_media_types:
                return True
            if isinstance(href, str):
                extension = os.path.splitext(urlparse(href).path)[-1].lower()
                file_type = get_content_type(extension)
                file_type = clean_media_type_format(file_type, strip_parameters=True)
                if file_type in geo_media_types or extension in (
                    ".cog", ".gpkg", ".nc", ".kml", ".kmz", ".gml", ".las"
                ):
                    return True
                if file_type == ContentType.APP_JSON:
                    local = self.result_local_path(href)
                    content = load_json_file(local, item_type) if local and os.path.isfile(local) else None
                    if content is not None and get_value_bbox(content) is not None:
                        return True
            if get_value_bbox(item) is not None:
                return True
        return False

    @cached_property
    def item_count(self):
        # type: () -> int
        """
        Resolves a shared :term:`Item` count from geo-like output arrays, rejecting ambiguous cardinalities.
        """
        array_lengths = {
            out_id: len(result)
            for out_id, result in self.results.items() if isinstance(result, list)
        }
        geo_lengths = {
            out_id: length for out_id, length in array_lengths.items()
            if self.is_geospatial_result(out_id, self.results[out_id])
        }
        if not geo_lengths:
            return 1
        length_matches = {
            length: sum(1 for other_length in array_lengths.values() if other_length == length)
            for length in geo_lengths.values()
        }
        best_match_count = max(length_matches.values())
        best_lengths = [length for length, count in length_matches.items() if count == best_match_count]
        if len(best_lengths) != 1:
            candidates = ", ".join(f"{out_id}={length}" for out_id, length in geo_lengths.items())
            raise AmbiguousCollectionItems(
                "Geo-like output arrays have ambiguous cardinalities and cannot be aligned: "
                f"{candidates}. Provide output arrays with a unique most-common geo-like length."
            )
        item_count = best_lengths[0]
        if item_count < 1:
            candidates = ", ".join(f"{out_id}={length}" for out_id, length in geo_lengths.items())
            raise AmbiguousCollectionItems(
                f"Geo-like output arrays contain no items: {candidates}."
            )
        return item_count

    @cached_property
    def result_extents(self):
        # type: () -> Dict[str, List[Tuple[Optional[List[float]], List[datetime]]]]
        """
        Resolves spatial and temporal extents from every :term:`Job` result.
        """
        return {
            out_id: [self.get_result_extent(item) for item in result]
            if isinstance(result, list) else [self.get_result_extent(result)]
            for out_id, result in self.results.items()
        }

    @cached_property
    def input_output_datetimes(self):
        # type: () -> List[datetime]
        """
        Obtains datetimes from :term:`Job` inputs and results for items without their own temporal references.
        """
        times = [dt for extents in self.result_extents.values() for _, out_times in extents for dt in out_times]
        for _, in_val in self.input_values:
            times.extend(find_datetimes(in_val))
        return times

    def _make_datetime_properties(self, item_index):
        # type: (int) -> JSON
        """
        Generates the :term:`STAC` :term:`Item` temporal properties from the references found, or the :term:`Job` time.
        """
        times = [
            dt
            for output_id, result in self.results.items()
            if not isinstance(result, list) or len(result) == self.item_count
            for extents in [self.result_extents[output_id]]
            if item_index < len(extents)
            for dt in extents[item_index][1]
        ] or self.input_output_datetimes
        if not times:
            return {"datetime": self.finished}
        start, end = min(times), max(times)
        if start == end:
            return {"datetime": datetime_rfc3339(start)}
        return {"datetime": None, "start_datetime": datetime_rfc3339(start), "end_datetime": datetime_rfc3339(end)}

    @cached_property
    def processing_properties(self):
        # type: () -> JSON
        """
        Generates the fields of the :term:`STAC` Processing Extension.

        .. seealso::
            `STAC Processing Extension <https://github.com/stac-extensions/processing>`_
        """
        proc_id = self.job.process
        provider = self.job.service
        lineage = f"Result generated by Job [{self.job.id}] of Process [{proc_id}]"
        if provider:
            lineage += f" from Provider [{provider}]"
        lineage += f" executed on [{self.weaver_url or __title__}]."
        props = {
            "processing:lineage": lineage,
            "processing:facility": self.settings.get("weaver.wps_metadata_provider_name") or
            self.weaver_url or __title__,
            "processing:datetime": self.finished,
            "processing:level": STAC_PROCESSING_LEVEL,
        }  # type: JSON
        if self.software:
            props["processing:software"] = self.software
        version = self.process.version if self.process is not None else None
        if version:
            props["processing:version"] = str(version)
        return props

    def _make_processing_properties(self, output_ids):
        # type: (Any) -> JSON
        """
        Adds output-specific lineage to the shared :term:`STAC` Processing Extension properties.

        .. seealso::
            `STAC Processing Extension <https://github.com/stac-extensions/processing>`_
        """
        props = self.processing_properties.copy()
        if output_ids:
            output_ids = output_ids if isinstance(output_ids, list) else [output_ids]
            lineage = props["processing:lineage"]
            props["processing:lineage"] = f"Outputs [{', '.join(str(out_id) for out_id in output_ids)}]. {lineage}"
        return props

    @cached_property
    def processing_parameters(self):
        # type: () -> JSON
        """
        Resolves named execution inputs for the :term:`STAC` Processing Extension expression parameters.

        .. seealso::
            `STAC Processing Extension <https://github.com/stac-extensions/processing>`_
        """
        parameters = {}  # type: JSON
        for in_id, in_val in self.inputs.items():
            if not in_id:
                continue
            if isinstance(in_val, dict):
                value = get_any_value(in_val, file=False)
                if value is None:
                    href = get_any_value(in_val, file=True, data=False)
                    value = {"href": href} if href else None
            else:
                value = in_val
            if value is None:
                continue
            parameters[in_id] = value
        return parameters

    @cached_property
    def processing_expression(self):
        # type: () -> Optional[JSON]
        """
        Generates the :term:`STAC` Processing Extension expression using the :term:`Process` description and submitted
        inputs.

        .. seealso::
            `STAC Processing Extension <https://github.com/stac-extensions/processing>`_
        """
        if self.process is None:
            return None
        try:
            description = self.process.offering(request=self.settings)
        except Exception as exc:  # noqa: W0703
            LOGGER.warning("Failed to resolve process description of [%s] for STAC expression: [%s]",
                           self.process.id, exc, exc_info=exc)
            return None
        return {
            "format": sd.OGC_API_PROC_PROFILE_PROC_DESC_URI,
            "expression": description,
            "parameters": {"inputs": self.processing_parameters},
        }

    @cached_property
    def application_properties(self):
        # type: () -> JSON
        """
        Generates the fields of the :term:`STAC` Application Extension.

        .. seealso::
            `STAC Application Extension <https://github.com/stac-extensions/application>`_
        """
        if not isinstance(self.package, dict):
            return {}
        props = {"application:languages": ["CWL"]}  # type: JSON
        entrypoint = get_package_entrypoint(self.package)
        if entrypoint:
            props["application:entrypoint"] = entrypoint
        return props

    @cached_property
    def links(self):
        # type: () -> List[Link]
        """
        Generates links to the :term:`Job`, :term:`Process`, server and :term:`Provenance` references.
        """
        job_url = self.job_url
        links = [
            make_link_json(job_url, "processing-execution", "Job status.", ContentType.APP_JSON),
            make_link_json(f"{job_url}/results", sd.OGC_API_PROC_REL_JOB_RESULTS_URI,
                           "Job results.", ContentType.APP_JSON, profile=sd.OGC_API_PROC_PROFILE_RESULTS_URI),
            make_link_json(f"{job_url}/outputs", "outputs",
                           "Job outputs with extended metadata.", ContentType.APP_JSON),
            make_link_json(f"{job_url}/definition", "definition",
                           "Job definition with the submitted inputs and outputs.", ContentType.APP_JSON),
            make_link_json(f"{job_url}/logs", sd.OGC_API_PROC_REL_JOB_LOG_URI,
                           "Job execution logs.", ContentType.APP_JSON),
            make_link_json(self.process_url, "processing-expression", "Process description that produced the results.",
                           ContentType.APP_JSON, profile=sd.OGC_API_PROC_PROFILE_PROC_DESC_URI),
            make_link_json(f"{job_url}/inputs", "application-input", "Job inputs submitted to the process.",
                           ContentType.APP_JSON),
            make_link_json(self.weaver_url or self.out_url, "application-platform",
                           "Server that executed the process.", ContentType.APP_JSON, **{"vcs:tag": __version__}),
        ]
        if isinstance(self.package, dict):
            package_url = f"{self.process_url}/package"
            app_props = self.application_properties
            links.extend(
                make_link_json(get_path_kvp(package_url, f=fmt), "application",
                               f"Application Package (CWL) of the process in {fmt.upper()} representation.",
                               media_type, **app_props)
                for fmt, media_type in [("json", ContentType.APP_CWL_JSON), ("yaml", ContentType.APP_CWL_YAML)]
            )
            links.append(make_link_json(
                package_url, "processing-software", "CWL application that produced the results.",
                ContentType.APP_CWL_JSON, **app_props
            ))
        if self.prov_enabled:
            links.extend(
                make_link_json(get_path_kvp(f"{job_url}/prov", f=fmt), PROV_REL, "Job provenance.",
                               ProvenanceFormat.as_media_type(fmt))
                for fmt in ProvenanceFormat.formats()
            )
        for src_url in get_package_source_urls(self.package):
            links.append(make_link_json(src_url, "vcs", "Source code repository of the application package."))
        for in_id, in_val in self.input_values:
            href = get_any_value(in_val, data=False, file=True) if isinstance(in_val, dict) else None
            if isinstance(href, str) and href:
                link = make_link_json(href, "derived_from", f"Job input [{in_id}].", id=str(in_id))
                if isinstance(in_val, dict):
                    media_type = self.get_media_type(in_val)
                    if media_type:
                        link["type"] = media_type
                links.append(link)
        return links

    def collection_asset_url(self, path):
        # type: (str) -> URL
        """
        Resolves a public static URL for an :term:`Asset` stored alongside the :term:`Collection`.
        """
        rel_path = os.path.join(os.path.dirname(self.job.result_path()), self.job.collection_dir_name())
        rel_path = f"{rel_path}/{path}".replace(os.sep, "/")
        rel_path = quote(rel_path, safe="/")
        return f"{self.out_url}/{rel_path}"

    def make_reference_asset(self, item, title, output_id=None):
        # type: (JSON, str, Optional[str]) -> JSON
        """
        Generates a referenced :term:`Asset` with the corresponding :term:`STAC` Processing and File Extension metadata.

        .. seealso::
            - `STAC Processing Extension <https://github.com/stac-extensions/processing>`_
            - `STAC File Extension <https://github.com/stac-extensions/file>`_
        """
        href = get_any_value(item, data=False)
        media_type = self.get_media_type(item)
        if not media_type and output_id:
            media_type = self.output_media_type(output_id, item)
        if not media_type and isinstance(href, str):
            media_type = get_content_type(
                os.path.splitext(urlparse(href).path)[-1].lower(), default=ContentType.TEXT_PLAIN
            )
        asset = {
            "href": href,
            "type": media_type or ContentType.APP_JSON,
            "title": title,
            "roles": ["data"],
        }  # type: JSON
        fmt = self.output_format(output_id, item) if output_id else item.get("format") or {}
        profile = (fmt.get("profile") if isinstance(fmt, dict) else None) or item.get("profile")
        if profile:
            asset["profile"] = profile
        if output_id:
            out_def = self.output_definition(output_id)
            if out_def.get("description"):
                asset["description"] = out_def["description"]
            asset.update(self._make_processing_properties(output_id))
        local = self.result_local_path(href)
        if local and os.path.isfile(local):
            stat = os.stat(local)
            asset["file:size"] = stat.st_size
            asset["file:checksum"] = compute_file_checksum(local)
            byte_order = Tiff.get_byte_order(local)
            if byte_order:
                asset["file:byte_order"] = byte_order
            rel_path = os.path.relpath(local, self.out_dir)
            job_rel = rel_path.split(os.sep, 1)[-1] if rel_path.startswith(str(self.job.id)) else rel_path
            if FILE_LOCAL_PATH_REGEX.match(job_rel):
                asset["file:local_path"] = job_rel
        if item.get("digestMultibase"):
            asset["digestMultibase"] = item["digestMultibase"]
        return asset

    def item_output_value(self, result, item_index):
        # type: (Any, int) -> Any
        """
        Obtains an output value aligned to the :term:`Item`, or the scalar value shared by all :term:`Items <Item>`.
        """
        if not isinstance(result, list):
            return result
        if len(result) != self.item_count:
            return None
        return result[item_index]

    def _make_item_assets(self, item_index):
        # type: (int) -> Tuple[Dict[str, JSON], JSON]
        """
        Generates the :term:`STAC` :term:`Assets <Asset>` and literal values of outputs aligned to an :term:`Item`.
        """
        assets = {}  # type: Dict[str, JSON]
        values = {}  # type: JSON
        for output_id, result in self.results.items():
            item = self.item_output_value(result, item_index)
            if item is None and isinstance(result, list) and len(result) != self.item_count:
                continue
            if isinstance(item, dict) and "href" not in item and self.is_geospatial_result(output_id, [item]):
                key = quote(str(output_id), safe="")
                path = f"assets/items/{self.job.id}-{item_index}/{key}.json"
                out_def = self.output_definition(output_id)
                fmt = self.output_format(output_id, item)
                profile = fmt.get("profile") if isinstance(fmt, dict) else None
                assets[key] = self.make_document_asset(
                    path, item, out_def.get("title") or output_id,
                    self.output_media_type(output_id, item) or ContentType.APP_GEOJSON,
                    profile=profile, output_id=output_id
                )
                continue
            if not isinstance(item, dict) or "href" not in item:
                data = get_any_value(item) if isinstance(item, dict) else item
                if data is None and isinstance(item, dict):
                    data = item
                values[output_id] = data
                continue
            out_def = self.output_definition(output_id)
            key = quote(str(output_id), safe="")
            assets[key] = self.make_reference_asset(item, out_def.get("title") or output_id, output_id)
        return assets, values

    def make_document_asset(self, path, content, title, media_type, profile=None, output_id=None):
        # type: (str, Any, str, str, Optional[str], Optional[str]) -> JSON
        """
        Generates an :term:`Asset` referencing a JSON document stored in the :term:`Collection` directory.
        """
        self.asset_documents[path] = content
        asset = {
            "href": self.collection_asset_url(path),
            "type": media_type,
            "title": title,
            "roles": ["data"],
        }  # type: JSON
        if profile:
            asset["profile"] = profile
        if output_id:
            asset.update(self._make_processing_properties(output_id))
        return asset

    @cached_property
    def collection_assets(self):
        # type: () -> Dict[str, JSON]
        """
        Generates :term:`Collection`-level :term:`Assets <Asset>` for metadata and arrays not aligned to
        :term:`Items <Item>`.
        """
        assets = {}  # type: Dict[str, JSON]
        if self.results:
            path = "assets/results.json"
            assets["results"] = self.make_document_asset(
                path, self.results, "Complete job results document", ContentType.APP_JSON,
                profile=sd.OGC_API_PROC_PROFILE_RESULTS_URI
            )
        prov_asset = self.provenance_asset
        if prov_asset:
            assets["provenance"] = prov_asset

        for output_id, result in self.results.items():
            if not isinstance(result, list) or len(result) == self.item_count:
                continue
            out_def = self.output_definition(output_id)
            output_key = quote(str(output_id), safe="")
            title = out_def.get("title") or output_id
            for index, item in enumerate(result):
                key = f"output-{output_key}-{index}"
                if isinstance(item, dict) and ("href" in item or "reference" in item):
                    assets[key] = self.make_reference_asset(item, title, output_id)
                else:
                    path = f"assets/outputs/{output_key}-{index}.json"
                    value = get_any_value(item) if isinstance(item, dict) else item
                    if value is None and isinstance(item, dict):
                        value = item
                    is_geo_value = self.is_geospatial_result(output_id, [item])
                    media_type = self.output_media_type(output_id, item) if is_geo_value else ContentType.APP_JSON
                    if is_geo_value and not media_type:
                        media_type = ContentType.APP_GEOJSON
                    fmt = self.output_format(output_id, item)
                    profile = fmt.get("profile") if isinstance(fmt, dict) else None
                    assets[key] = self.make_document_asset(
                        path, value, f"{title} [{index}]",
                        media_type, profile=profile, output_id=output_id
                    )
        return assets

    @cached_property
    def provenance_asset(self):
        # type: () -> Optional[JSON]
        """
        Generates a :term:`Collection` :term:`Asset` for the :term:`Job` :term:`Provenance` record.
        """
        if not self.prov_enabled:
            return None
        prov_format = ProvenanceFormat.PROV_JSON
        path = self.job.prov_path(self.settings, ProvenancePathType.PROV, prov_format)
        if not path or not os.path.isfile(path):
            return None
        href = map_wps_output_location(path, self.settings, url=True)
        if not href:
            return None
        return {
            "href": href,
            "type": ProvenanceFormat.as_media_type(prov_format),
            "title": "Job provenance record.",
            "roles": ["metadata"],
        }

    def write_asset_documents(self):
        # type: () -> None
        """
        Writes generated :term:`JSON` :term:`Assets <Asset>` under the :term:`Collection` directory.
        """
        for path, content in self.asset_documents.items():
            self.write_json(os.path.join(self.collection_dir, path), content)

    def _make_item(self, item_index):
        # type: (int) -> JSON
        """
        Generates an :term:`Item` representing a shared result instance across aligned output IDs.
        """
        output_ids = [
            output_id for output_id, result in self.results.items()
            if not isinstance(result, list) or len(result) == self.item_count
        ]
        assets, values = self.item_assets[item_index]
        bbox = merge_bbox([
            self.result_extents[output_id][item_index][0]
            for output_id in output_ids
            if item_index < len(self.result_extents[output_id])
        ])
        descriptions = [
            self.output_definition(out_id).get("description")
            for out_id in output_ids
            if self.output_definition(out_id).get("description")
        ]
        keywords = list(dict.fromkeys(
            keyword
            for out_id in output_ids
            for keyword in self.output_definition(out_id).get("keywords") or []
        ))
        item_id = f"{self.job.id}-{item_index}"
        props = {
            **self._make_datetime_properties(item_index),
            "created": self.finished,
            "title": f"Result {item_index + 1} of Job {self.job.id}",
            "weaver:job": str(self.job.id),
            "weaver:process": self.job.process,
            "weaver:outputs": output_ids,
        }  # type: JSON
        if descriptions:
            props["description"] = " ".join(descriptions)
        if keywords:
            props["keywords"] = keywords
        if self.job.service:
            props["weaver:provider"] = self.job.service
        if values:
            props["processing:expression"] = {"format": "results", "expression": values}
        props.update(self._make_processing_properties(output_ids))
        props.update(self.application_properties)

        extensions = [STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS]
        if any(key.startswith("file:") for asset in assets.values() for key in asset):
            extensions.append(STAC_EXT_FILE)

        item_url = self.item_url(item_id)
        links = [
            make_link_json(item_url, "self", f"Result Item [{item_id}].", ContentType.APP_GEOJSON),
            make_link_json(self.collection_url, "root", "Job results collection.", ContentType.APP_JSON),
            make_link_json(self.collection_url, "parent", "Job results collection.", ContentType.APP_JSON),
            make_link_json(self.collection_url, "collection", "Job results collection.", ContentType.APP_JSON),
        ]
        for output_id in output_ids:
            output_key = quote(output_id, safe="")
            links.append(make_link_json(
                f"{self.job_url}/results/{output_key}", "alternate",
                f"Job result of output [{output_id}].", ContentType.APP_JSON
            ))
        links.extend(self.links)
        return {
            "type": "Feature",
            "stac_version": STAC_VERSION,
            "stac_extensions": extensions,
            "id": item_id,
            "collection": str(self.job.id),
            "geometry": get_bbox_geometry(bbox),
            **({"bbox": bbox} if bbox else {}),
            "properties": props,
            "assets": assets,
            "links": links,
        }

    @cached_property
    def extent(self):
        # type: () -> JSON
        """
        Generates the :term:`STAC` :term:`Collection` extent that contains the extents of all :term:`Items <Item>`.

        If no spatial extent could be found from any result, the whole world is indicated as per :term:`STAC` guidance.
        """
        bbox = merge_bbox([
            extent[0]
            for output_extents in self.result_extents.values()
            for extent in output_extents
        ]) or STAC_WORLD_BBOX
        times = list(self.input_output_datetimes)  # type: List[datetime]
        for item in self.items.values():
            for field in ["datetime", "start_datetime", "end_datetime"]:
                dt = parse_datetime(item["properties"].get(field) or "")
                if dt:
                    times.append(dt)
        interval = [datetime_rfc3339(min(times)), datetime_rfc3339(max(times))] if times else [None, None]
        return {"spatial": {"bbox": [bbox]}, "temporal": {"interval": [interval]}}

    @cached_property
    def item_collection(self):
        # type: () -> JSON
        """
        Generates the :term:`STAC` ``ItemCollection`` listing :term:`Items <Item>`, like ``/collections/{id}/items``.
        """
        items_url = self.job.collection_url(self.settings, STAC_ITEMS_FILE)
        return {
            "type": "FeatureCollection",
            "stac_version": STAC_VERSION,
            "features": list(self.items.values()),
            "numberMatched": len(self.items),
            "numberReturned": len(self.items),
            "links": [
                make_link_json(items_url, "self", "Job results items.", ContentType.APP_GEOJSON),
                make_link_json(self.collection_url, "root", "Job results collection.", ContentType.APP_JSON),
                make_link_json(self.collection_url, "parent", "Job results collection.", ContentType.APP_JSON),
                make_link_json(self.collection_url, "collection", "Job results collection.", ContentType.APP_JSON),
            ],
        }

    @cached_property
    def collection(self):
        # type: () -> JSON
        """
        Generates the :term:`STAC` :term:`Collection` of the :term:`Job` results.
        """
        output_ids = list(self.results)
        process = self.process
        proc_title = (process.title if process is not None else None) or self.job.process
        keywords = list(process.keywords or []) if process is not None else []
        provider = {
            "name": self.settings.get("weaver.wps_metadata_provider_name") or __title__,
            "description": "Server that executed the process and generated the job results.",
            "roles": ["processor", "host"],
            "url": self.weaver_url or self.out_url,
        }  # type: JSON
        provider.update(self.processing_properties)
        expression = self.processing_expression
        if expression:
            provider["processing:expression"] = expression
        provider.update(self.application_properties)

        extensions = [STAC_EXT_PROCESSING, STAC_EXT_APPLICATION, STAC_EXT_VCS]
        if any(key.startswith("file:") for asset in self.collection_assets.values() for key in asset):
            extensions.append(STAC_EXT_FILE)

        links = [
            make_link_json(self.collection_url, "self", "Job results collection.", ContentType.APP_JSON),
            make_link_json(self.collection_url, "root", "Job results collection.", ContentType.APP_JSON),
        ]
        links.append(
            make_link_json(self.job.collection_url(self.settings, STAC_ITEMS_FILE), "items", "Job results items.",
                           ContentType.APP_GEOJSON)
        )
        links.extend(
            make_link_json(self.item_url(item_id), "item", f"Result Item [{item_id}].",
                           ContentType.APP_GEOJSON, id=item_id)
            for item_id in self.items
        )
        links.extend(self.links)
        description = (process.description if process is not None else None) or ""
        description = f"Results of Job [{self.job.id}] from Process [{proc_title}]. {description}".strip()
        app_props = self.application_properties
        return {
            "type": "Collection",
            "stac_version": STAC_VERSION,
            "stac_extensions": extensions,
            **app_props,
            "id": str(self.job.id),
            "title": f"Results of Job {self.job.id}",
            "description": description,
            "keywords": ["weaver", "job", "results", str(self.job.process)] + [str(kw) for kw in keywords],
            "license": STAC_LICENSE,
            "providers": [provider],
            "extent": self.extent,
            "summaries": {"weaver:outputs": output_ids},
            "assets": self.collection_assets,
            "links": links,
        }

    @staticmethod
    def write_json(path, content):
        # type: (Path, JSON) -> None
        make_dirs(os.path.dirname(path), exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, mode="w", encoding="utf-8") as tmp_file:
                json.dump(content, tmp_file, indent=2, ensure_ascii=False)
            os.chmod(tmp_path, 0o644)  # nosec: B103  # outputs are served statically like other job results
            os.replace(tmp_path, path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    @cached_property
    def item_assets(self):
        # type: () -> List[Tuple[Dict[str, JSON], JSON]]
        """
        Obtains assets and literal values aligned to each :term:`Item`.
        """
        return [self._make_item_assets(index) for index in range(self.item_count)]

    @cached_property
    def items(self):
        # type: () -> Dict[str, JSON]
        """
        Obtains the :term:`Items <Item>` representing aligned output instances of the :term:`Job`.
        """
        return {
            f"{self.job.id}-{index}": self._make_item(index)
            for index in range(self.item_count)
        }

    def write(self):
        # type: () -> Optional[Path]
        """
        Generates and writes all :term:`STAC` documents to the :term:`Collection` directory of the :term:`Job`.

        :returns: Path of the :term:`Collection` document.
        """
        if not collection_enabled(self.settings):
            return None
        if collection_api_url(self.settings):
            return self.post()
        collection = self.collection
        self.delete()
        self.write_asset_documents()
        for item_id, item in self.items.items():
            self.write_json(os.path.join(self.collection_dir, get_item_path(item_id)), item)
        self.write_json(os.path.join(self.collection_dir, STAC_ITEMS_FILE), self.item_collection)
        collection_file = os.path.join(self.collection_dir, STAC_COLLECTION_FILE)
        self.write_json(collection_file, collection)
        return collection_file

    def post(self):
        # type: () -> Optional[Path]
        """
        Publishes the :term:`Collection` and :term:`Items <Item>` to the :term:`STAC` API instead of static files.

        :returns: Local publication marker path, or ``None`` if API publication is not configured or enabled.
        """
        if not collection_enabled(self.settings) or not collection_api_url(self.settings):
            return None
        staging = collection_api_url(self.settings, staging=True)
        coll_url = f"{staging}/collections"
        collection = self.collection
        self.write_asset_documents()
        job_id = quote(str(self.job.id), safe="")
        items_url = f"{coll_url}/{job_id}/items"
        for url, document in [(coll_url, collection), *[(items_url, item) for item in self.items.values()]]:
            for method in ["POST", "PUT"]:
                response = request_extra(
                    method, url, json=document, settings=self.settings, cache_enabled=False,
                    headers={"Content-Type": ContentType.APP_JSON, "Accept": ContentType.APP_JSON},
                )
                if method == "POST" and response.status_code == 409:
                    document_id = quote(str(document["id"]), safe="")
                    url = f"{url}/{document_id}"
                    continue
                if response.status_code >= 400:
                    raise IOError(f"STAC API request [{method} {url}] failed with status [{response.status_code}].")
                break
        marker = os.path.join(self.collection_dir, STAC_API_MARKER)
        self.write_json(marker, {"href": self.collection_url})
        return marker

    def delete(self):
        # type: () -> None
        """
        Removes the collection from its configured API, if applicable, and its local publication documents.
        """
        if not collection_enabled(self.settings):
            return
        if collection_api_url(self.settings):
            staging = collection_api_url(self.settings, staging=True)
            job_id = quote(str(self.job.id), safe="")
            url = f"{staging}/collections/{job_id}"
            try:
                response = request_extra("DELETE", url, settings=self.settings, cache_enabled=False)
                if response.status_code >= 400 and response.status_code != 404:
                    raise IOError(f"STAC API request [DELETE {url}] failed with status [{response.status_code}].")
            except Exception as exc:  # noqa: W0703
                LOGGER.warning("Ignoring failed removal of previous STAC collection of job [%s]: [%s]",
                               self.job.id, exc)
        if os.path.isdir(self.collection_dir):
            shutil.rmtree(self.collection_dir)


def generate_job_collection(job, settings, results, process=None, force=False):
    # type: (Job, AnySettingsContainer, ExecutionResults, Optional[Process], bool) -> Optional[Path]
    """
    Generates the static :term:`STAC` :term:`Collection` and :term:`Items <Item>` of a successful :term:`Job`.

    Errors are logged and ignored to avoid impacting the :term:`Job` status when the :term:`Collection`
    cannot be generated.

    :param job: Successful :term:`Job` for which to generate the :term:`Collection`.
    :param settings: Application settings.
    :param results: Results of the :term:`Job` using the :term:`OGC` mapping with resolved ``href`` values.
    :param process: :term:`Process` definition from which the results were generated, if available.
    :param force: Regenerate the :term:`Collection` even if it already exists. Otherwise, the existing one is reused.
    :returns: Path of the :term:`Collection` document, or ``None`` if disabled, not applicable or on failure.
    """
    if not collection_enabled(settings):
        return None
    if not force and job.collection_exists(settings):
        api = collection_api_url(settings)
        return job.collection_path(settings, STAC_API_MARKER if api else STAC_COLLECTION_FILE)
    try:
        collection = JobCollection(job, settings, results, process)
        return collection.write()
    except AmbiguousCollectionItems:
        raise
    except Exception as exc:  # noqa: W0703
        LOGGER.warning("Failed generation of STAC collection of job [%s]: [%s]", job.id, exc, exc_info=exc)
    return None
