"""
Resolution of :term:`OGC API - Records` :term:`Catalog` parameters shared by listing, queryables and sortables
of processes and jobs.
"""
import urllib.parse
from typing import TYPE_CHECKING

import colander
from jsonschema import Draft202012Validator
from pyramid.httpexceptions import HTTPBadRequest, HTTPUnprocessableEntity
from pyramid.response import Response
from pyramid.settings import asbool

from weaver.database import get_db
from weaver.formats import ContentType, OutputFormat, guess_target_format
from weaver.sort import Sort
from weaver.utils import get_path_kvp, get_request_args, get_settings
from weaver.wps_restapi import swagger_definitions as sd
from weaver.wps_restapi.filter import FilterLanguage
from weaver.wps_restapi.utils import get_wps_restapi_base_url

if TYPE_CHECKING:
    from typing import Any, Dict, List, Type, Union

    from cornice import Service

    from weaver.store.base import StoreJobs, StoreProcesses
    from weaver.typedefs import AnyViewResponse, JSON, OpenAPISchema, PyramidRequest


def resolve_queryables_params(params):
    # type: (Dict[str, Any]) -> Dict[str, Any]
    """
    Converts validated queryable query parameters into the arguments supported by the listing search of the stores.

    The ``datetime`` and ``filter`` expressions are parsed.

    :raises HTTPUnprocessableEntity: If the ``datetime`` interval is inverted.
    """
    params = dict(params)

    filter_expr = params.pop("filter", None)
    filter_lang = params.pop("filter-lang", None)
    params.pop("filter-crs", None)
    if filter_expr:
        default_lang = FilterLanguage.CQL2_TEXT if isinstance(filter_expr, str) else FilterLanguage.CQL2_JSON
        filter_lang = filter_lang or default_lang
        try:
            params["filter_ast"] = sd.FilterSchema().validate(filter_expr, filter_lang)
        except colander.Invalid as exc:
            raise HTTPBadRequest(json={
                "error": "ListingInvalidParameter",
                "description": f"Invalid 'filter' expression: {exc.msg}",
                "value": {"filter": filter_expr, "filter-lang": filter_lang},
            })

    datetime_value = params.pop("datetime", None)
    if datetime_value:
        dti = sd.datetime_interval_parser(datetime_value)
        if dti.get("before", False) and dti.get("after", False) and dti["after"] > dti["before"]:
            raise HTTPUnprocessableEntity(json={
                "code": "InvalidDateFormat",
                "description": "Datetime at the start of the interval must be less than the datetime at the end."
            })
        params["datetime_interval"] = dti
    return params


def schema_response(request, properties):
    # type: (PyramidRequest, Dict[str, OpenAPISchema]) -> AnyViewResponse
    """
    Provides the JSON Schema body using the media-type indicated by :term:`OGC API - Records`.
    """
    return Response(json_body={
        "$schema": Draft202012Validator.META_SCHEMA["$id"],
        "$id": request.path_url,
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
    }, content_type=ContentType.APP_SCHEMA_JSON)


def get_queryables_schema(request, store_type):
    # type: (PyramidRequest, Union[Type[StoreJobs], Type[StoreProcesses]]) -> AnyViewResponse
    """
    Describes filterable :term:`Catalog` properties from the store that evaluates filter expressions.
    """
    store = get_db(request).get_store(store_type)
    return schema_response(request, store.get_queryables())


def get_sortables_schema(request, schema):
    # type: (PyramidRequest, sd.SortByArray) -> AnyViewResponse
    """
    Describes supported :term:`Catalog` sorting fields using the enum values that validate the ``sortby`` parameter.
    """
    fields = sorted({field.lstrip("+-") for field in schema.children[0].validator.choices})
    properties = {}  # type: Dict[str, OpenAPISchema]
    for field in fields:
        properties[field] = {"title": field, "type": "string"}
        if field in [Sort.CREATED, Sort.FINISHED]:
            properties[field]["format"] = "date-time"
    return schema_response(request, properties)


def get_catalog_format_links(request, url, html_supported=True):
    # type: (PyramidRequest, str, bool) -> List[JSON]
    """
    Provides ``self`` and ``alternate`` representation links while preserving :term:`Catalog` queries.
    """
    current_format = OutputFormat.get(guess_target_format(request))
    formats = {OutputFormat.JSON: ContentType.APP_JSON}
    if html_supported and asbool(get_settings(request).get("weaver.wps_restapi_html", True)):
        formats[OutputFormat.HTML] = ContentType.TEXT_HTML
    params = {
        urllib.parse.quote(name, safe=""): urllib.parse.quote(value, safe="")
        for name, value in get_request_args(request).items()
        if name not in ["f", "format"]
    }
    links = []
    for output_format, content_type in formats.items():
        links.append({
            "href": get_path_kvp(url, **params, f=output_format),
            "rel": "self" if output_format == current_format else "alternate",
            "type": content_type,
            "title": f"{output_format.upper()} representation of the current listing.",
        })
    return links


def get_catalog_links(request, rel, services):
    # type: (PyramidRequest, str, Dict[str, Service]) -> JSON
    """
    Provides links to the queryables or sortables endpoint of each :term:`Catalog`, named by their respective key.
    """
    base_url = get_wps_restapi_base_url(request)
    links = [{"href": request.path_url, "rel": "self", "type": ContentType.APP_JSON, "title": "Current endpoint."}]
    for name, service in services.items():
        links.append({
            "href": base_url + service.path, "rel": rel, "type": ContentType.APP_SCHEMA_JSON,
            "title": f"Supported {name} {rel.rsplit('/', 1)[-1]}.",
        })
    return {"links": links}
