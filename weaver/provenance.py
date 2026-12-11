"""
Definitions related to :term:`Provenance` features and the :term:`W3C` ``PROV`` specification.
"""
import datetime
import hashlib
import json
from logging import getLogger
from typing import TYPE_CHECKING, NamedTuple, cast
from urllib.parse import urlparse

from cwltool.cwlprov import provenance_constants as cwl_prov_const
from cwltool.cwlprov.ro import ResearchObject
from prov import constants as prov_const
from prov.identifier import Identifier, QualifiedName
from prov.model import ProvDocument, ProvRelation

from weaver.__meta__ import __version__ as weaver_version
from weaver.base import Constants
from weaver.collections.utils import collection_enabled
from weaver.execute import ExecuteResponse
from weaver.formats import ContentType, OutputFormat
from weaver.utils import get_path_kvp, get_weaver_url

if TYPE_CHECKING:
    from typing import Any, Dict, List, Optional, Set, Tuple, Union
    from uuid import UUID

    from cwltool.cwlprov.provenance_profile import ProvenanceProfile
    from cwltool.stdfsaccess import StdFsAccess

    from weaver.base import EnumType
    from weaver.datatype import Job
    from weaver.formats import AnyContentType, AnyOutputFormat
    from weaver.typedefs import URL, AnyKey, AnySettingsContainer

    AnyProvenanceFormat = Union[AnyContentType, "ProvenanceFormat"]

LOGGER = getLogger(__name__)

ORE_NAMESPACE = "http://www.openarchives.org/ore/terms/"


class ProvenancePathType(Constants):
    PROV = "/prov"
    PROV_INFO = "/prov/info"
    PROV_WHO = "/prov/who"
    PROV_INPUTS = "/prov/inputs"
    PROV_OUTPUTS = "/prov/outputs"
    PROV_RUN = "/prov/run"
    PROV_RUNS = "/prov/runs"

    @classmethod
    def types(cls):
        # type: () -> List[str]
        return [cls.as_type(prov) for prov in cls.values()]

    @classmethod
    def as_type(cls, prov):
        # type: (Any) -> Optional[str]
        prov = cls.get(prov)
        if isinstance(prov, str):
            return prov.rsplit("/", 1)[-1]
        return None

    @classmethod
    def get(            # pylint: disable=W0221,W0237  # arguments differ/renamed for clarity
        cls,
        prov,           # type: Union[AnyKey, EnumType, "ProvenancePathType"]
        default=None,   # type: Optional[Any]
        run_id=None,    # type: Optional[str]
    ):                  # type: (...) -> Optional["ProvenancePathType"]
        prov_found = super().get(prov)
        if prov_found is not None and run_id is None:
            return prov_found
        if isinstance(prov, str):
            if not prov_found and prov.strip("/") not in ProvenancePathType.types():
                return default
            prov = f"/{prov}" if not prov.startswith("/") else prov
            prov = f"/prov{prov}" if not prov.startswith("/prov") else prov
            if run_id:
                if prov.rsplit("/", 1)[-1] in ["run", "inputs", "outputs"]:
                    prov = f"{prov}/{run_id}"
                else:
                    return default
            return cast("ProvenancePathType", prov)
        return default


class ProvenanceFormat(Constants):
    PROV_JSON = "PROV-JSON"
    PROV_JSONLD = "PROV-JSONLD"
    PROV_XML = "PROV-XML"
    PROV_TURTLE = "PROV-TURTLE"
    PROV_N = "PROV-N"
    PROV_NT = "PROV-NT"
    PROV_OGC_JSON = "PROV-OGC-JSON"
    PROV_OGC_JSON_ACTIVITY = "PROV-OGC-JSON-ACTIVITY"

    _media_types = {
        ContentType.APP_YAML: PROV_JSON,
        ContentType.APP_JSON: PROV_JSON,
        ContentType.APP_PROV_JSON: PROV_JSON,
        ContentType.APP_JSONLD: PROV_JSONLD,
        ContentType.TEXT_TURTLE: PROV_TURTLE,
        ContentType.TEXT_PROVN: PROV_N,
        ContentType.TEXT_XML: PROV_XML,
        ContentType.APP_XML: PROV_XML,
        ContentType.APP_PROV_XML: PROV_XML,
        ContentType.APP_NT: PROV_NT,
    }
    _prov_formats = {
        PROV_JSON: ContentType.APP_PROV_JSON,
        PROV_JSONLD: ContentType.APP_JSONLD,
        PROV_XML: ContentType.APP_PROV_XML,
        PROV_TURTLE: ContentType.TEXT_TURTLE,
        PROV_N: ContentType.TEXT_PROVN,
        PROV_NT: ContentType.APP_NT,
        PROV_OGC_JSON: ContentType.APP_JSON,
        PROV_OGC_JSON_ACTIVITY: ContentType.APP_JSON,
    }
    _profiles = {
        PROV_JSON: "https://www.w3.org/submissions/prov-json/",
        PROV_JSONLD: "https://www.w3.org/submissions/prov-jsonld/",
        PROV_TURTLE: "https://www.w3.org/TR/prov-o/",
        PROV_N: "https://www.w3.org/TR/prov-n/",
        PROV_XML: "https://www.w3.org/TR/prov-xml/",
        PROV_NT: "https://www.w3.org/TR/prov-o/",
        PROV_OGC_JSON: (
            "https://ogcincubator.github.io/"
            "bblock-prov-schema/build/annotated/ogc-utils/prov/schema.json"
        ),
        PROV_OGC_JSON_ACTIVITY: (
            "https://ogcincubator.github.io/"
            "bblock-prov-schema/build/annotated/ogc-utils/prov-activity/schema.json"
        ),
    }
    _profile_formats = {v: k for k, v in _profiles.items()}

    @classmethod
    def get(                        # pylint: disable=W0221,W0237  # arguments differ/renamed for clarity
        cls,
        prov_format,                # type: Optional[AnyProvenanceFormat]
        default=None,               # type: Optional[Any]
        allow_media_type=False,     # type: bool
    ):                              # type: (...) -> Optional["ProvenanceFormat"]
        prov = super().get(prov_format, default=default)
        if prov is None and allow_media_type:
            prov = cls._media_types.get(prov_format)
            return prov
        return prov

    @classmethod
    def media_types(cls):
        # type: () -> List[ContentType]
        return list(cls._media_types)

    @classmethod
    def formats(cls):
        # type: () -> List[Union[ProvenanceFormat, str]]
        return cls.values()

    @classmethod
    def profiles(cls):
        # type: () -> List[str]
        return list(cls._profiles.values())

    @classmethod
    def as_media_type(cls, prov_format, output_format=None):
        # type: (Optional[AnyProvenanceFormat], Optional[AnyOutputFormat]) -> Optional[AnyContentType]
        ctype = cls._prov_formats.get(prov_format)
        # YAML is not a distinct PROV representation on its own, but merely an alternate serialization of PROV-JSON.
        # When the desired 'output_format' is specifically YAML, request/report that exact media-type instead of the
        # generic PROV-JSON, such that the API can return the native YAML representation directly.
        if (
            ctype == ContentType.APP_PROV_JSON and
            OutputFormat.get(output_format) in [OutputFormat.YAML, OutputFormat.YML]
        ):
            ctype = ContentType.APP_YAML
        return ctype

    @classmethod
    def as_profile(cls, prov_format):
        # type: (Optional[AnyProvenanceFormat]) -> Optional[URL]
        return cls._profiles.get(prov_format)

    @classmethod
    def from_profile(cls, profile, content_type=None):
        # type: (str, Optional[AnyContentType]) -> Optional["ProvenanceFormat"]
        """Resolve a profile to a :class:`ProvenanceFormat`.

        Because some profiles are shared by multiple formats, the requested :term:`Media-Type` can be used to
        disambiguate them.

        :param content_type: Optional content type to disambiguate provenance formats that share the same profile.
        """
        if content_type:
            for prov_format, prov_profile in cls._profiles.items():
                if prov_profile == profile and cls.as_media_type(prov_format) == content_type:
                    return prov_format
        return cls._profile_formats.get(profile)

    @classmethod
    def resolve_compatible_formats(
        cls,
        prov,           # type: Optional[Union[ProvenancePathType, str]]
        prov_format,    # type: Optional[Union[ProvenanceFormat, str]]
        output_format,  # type: Optional[Union[OutputFormat, str]]
    ):                  # type: (...) -> Tuple[Optional[ProvenanceFormat], Optional[str]]
        """
        Resolves multiple :class:`OutputFormat` and :class:`ProvenanceFormat` combinations for compatible formats.

        Compatible formats depend on the PROV endpoint being requested.
        If output format is not specified, apply the corresponding PROV format that will work transparently.
        Otherwise, ensure they are aligned against the expected PROV endpoints and supported :term:`Media-Types`.

        :returns:
            Tuple of a resolved PROV format if only the output format was specified,
            and the relevant error detail if they are incompatible.
        """
        prov = ProvenancePathType.get(prov, default=ProvenancePathType.PROV)
        prov_format_requested = prov_format
        prov_format = ProvenanceFormat.get(prov_format, allow_media_type=True)
        default_format = output_format
        output_format = OutputFormat.get(output_format)

        # if an explicit PROV format was requested but could not be resolved, it is unsupported
        if prov_format_requested and prov_format is None:
            return None, f"PROV format '{prov_format_requested}' could not be identified or is not supported"

        # if default was originally falsy, it would have been replaced by 'JSON'
        # ignore it in this case to resolve any explicitly specified PROV format by itself
        if not output_format or not default_format:
            if prov == ProvenancePathType.PROV:
                prov_format = prov_format or ProvenanceFormat.PROV_JSON
            else:
                prov_format = None
            return prov_format, None

        out_fmt = output_format.split("+", 1)[0]
        err_mismatch = (
            None,
            f"output format '{output_format}' conflicts with PROV format '{prov_format}'"
        )

        # only main PROV endpoint supports alternate formats
        # all others are plain text only
        if prov not in [None, ProvenancePathType.PROV]:
            if out_fmt in [OutputFormat.TEXT, OutputFormat.TXT]:
                return None, None
            return err_mismatch

        if out_fmt in [OutputFormat.JSON, OutputFormat.YAML, OutputFormat.YML]:
            if prov_format not in [
                None,
                ProvenanceFormat.PROV_JSON,
                ProvenanceFormat.PROV_JSONLD,
                ProvenanceFormat.PROV_OGC_JSON,
                ProvenanceFormat.PROV_OGC_JSON_ACTIVITY,
            ]:
                return err_mismatch
            if prov_format is None:
                prov_format = ProvenanceFormat.PROV_JSON
            return prov_format, None

        if out_fmt in [OutputFormat.XML]:
            if prov_format not in [None, ProvenanceFormat.PROV_XML]:
                return err_mismatch
            if prov_format is None:
                prov_format = ProvenanceFormat.PROV_XML
            return prov_format, None

        if out_fmt in [OutputFormat.TEXT, OutputFormat.TXT]:
            if prov_format not in [
                None,
                ProvenanceFormat.PROV_N,
                ProvenanceFormat.PROV_NT,
                ProvenanceFormat.PROV_TURTLE,
            ]:
                return err_mismatch
            if prov_format is None:
                prov_format = ProvenanceFormat.PROV_N
            return prov_format, None

        return None, f"output format '{output_format}' does not have any PROV equivalent"


class WeaverResearchObject(ResearchObject):
    """
    Defines extended :term:`Provenance` details with `Weaver` operations and referencing the active server instance.
    """

    def __init__(self, job, settings, fs_access, temp_prefix_ro="tmp", orcid="", full_name=""):
        # type: (Job, AnySettingsContainer, StdFsAccess, str, str, str) -> None
        super(WeaverResearchObject, self).__init__(fs_access, temp_prefix_ro, orcid, full_name)

        # rewrite auto-initialized random UUIDs with Weaver-specific references
        self.job = job
        self.ro_uuid = job.uuid
        self.base_uri = f"arcp://uuid,{self.ro_uuid}/"
        self.settings = settings
        self.prov_document = None  # type: Optional[ProvDocument]

    @staticmethod
    def sha1_uuid(document, identifier):
        # type: (ProvDocument, str) -> str
        """
        Generate a prefixed SHA1 hash from the identifier value.
        """
        sha1_ns = document._namespaces[cwl_prov_const.DATA]
        sha1_id = f"{sha1_ns.prefix}:{hashlib.sha1(identifier.encode(), usedforsecurity=False).hexdigest()}"
        return sha1_id

    def initialize_provenance(self, full_name, host_provenance, user_provenance, orcid, fsaccess, run_uuid=None):
        # type: (str, bool, bool, str, StdFsAccess, Optional[UUID]) -> ProvenanceProfile
        """
        Hook `Weaver` metadata onto user provenance step.
        """
        prov_profile = super(WeaverResearchObject, self).initialize_provenance(
            full_name=full_name,
            host_provenance=host_provenance,
            user_provenance=user_provenance,
            orcid=orcid,
            fsaccess=fsaccess,
            run_uuid=run_uuid,
        )
        document = prov_profile.document
        self.prov_document = document

        # following agents are expected to exist (created by inherited class)
        user_uuid = self.orcid or cwl_prov_const.USER_UUID
        user_agent = document.get_record(user_uuid)[0]
        wf_agent = document.get_record(self.engine_uuid)[0]  # current job run aligned with cwl workflow

        doi_ns = document.add_namespace("doi", "https://doi.org/")

        weaver_full_name = f"crim-ca/weaver:{weaver_version}"
        weaver_code_url = "https://github.com/crim-ca/weaver"
        weaver_code_sha1 = self.sha1_uuid(document, weaver_code_url)
        weaver_code_entity = document.entity(
            weaver_code_sha1,
            other_attributes={
                prov_const.PROV_TYPE: cwl_prov_const.SCHEMA["SoftwareSourceCode"],
                prov_const.PROV_LABEL: "Source code repository",
                prov_const.PROV_LOCATION: weaver_code_url,
            },
        )

        weaver_url = get_weaver_url(self.settings)
        weaver_desc = self.settings.get(
            "weaver.wps_metadata_identification_abstract",
            "Weaver OGC API Processes Server"
        )
        weaver_instance_sha1 = self.sha1_uuid(document, weaver_url)
        weaver_instance_meta = [
            (prov_const.PROV_TYPE, prov_const.PROV["SoftwareAgent"]),
            (prov_const.PROV_LOCATION, weaver_url),
            (prov_const.PROV_LABEL, weaver_desc),
            (prov_const.PROV_LABEL, weaver_full_name),
            (prov_const.PROV_ATTR_GENERAL_ENTITY, weaver_code_sha1),
            (prov_const.PROV_ATTR_SPECIFIC_ENTITY, f"{doi_ns.prefix}:10.5281/zenodo.14210717"),  # see CITATION.cff
        ]
        weaver_instance_agent = document.agent(weaver_instance_sha1, weaver_instance_meta)

        crim_name = "Computer Research Institute of Montréal"
        crim_sha1 = self.sha1_uuid(document, crim_name)
        crim_agent = document.agent(
            crim_sha1,
            other_attributes={
                prov_const.PROV_TYPE: prov_const.PROV["Organization"],
                cwl_prov_const.FOAF["name"]: crim_name,
                cwl_prov_const.SCHEMA["name"]: crim_name,
            }
        )
        document.wasAttributedTo(weaver_code_entity, agent=crim_agent)

        server_provider_name = self.settings.get("weaver.wps_metadata_provider_name")
        server_provider_url = self.settings.get("weaver.wps_metadata_provider_url")
        server_provider_meta = []
        server_provider_agent = None
        if server_provider_name:
            server_provider_meta.extend([
                (cwl_prov_const.FOAF["name"], server_provider_name),
                (cwl_prov_const.SCHEMA["name"], server_provider_name),
            ])
        if server_provider_url:
            server_provider_meta.extend([
                (prov_const.PROV_LOCATION, server_provider_url),
            ])
        if server_provider_meta:
            server_provider_id = server_provider_url or server_provider_name
            server_provider_sha1 = self.sha1_uuid(document, server_provider_id)
            server_provider_meta.extend([
                (prov_const.PROV_TYPE, prov_const.PROV["Organization"]),
                (prov_const.PROV_LABEL, "Server Provider"),
            ])
            server_provider_agent = document.agent(
                server_provider_sha1,
                other_attributes=server_provider_meta,
            )

        proc_url = self.job.process_url(self.settings)
        proc_id = f"{self.job.service}:{self.job.process}" if self.job.service else self.job.process
        proc_uuid = f"{weaver_instance_sha1}:{proc_id}"
        proc_sha1 = self.sha1_uuid(document, proc_uuid)
        proc_entity = document.entity(
            proc_sha1,
            other_attributes={
                prov_const.PROV_TYPE: cwl_prov_const.WFDESC["Process"],
                prov_const.PROV_LOCATION: proc_url,
                prov_const.PROV_LABEL: "Process Description",
            }
        )

        # NOTE: Since prov 3.0.0 enforces PROV-CONSTRAINTS, this must
        # be an activity, not an entity, as it shares the ID of the
        # WorkflowRun.
        job_url = self.job.job_url(self.settings)
        job_activity = document.activity(
            self.job.uuid.urn,
            other_attributes={
                prov_const.PROV_TYPE: cwl_prov_const.WFPROV["ProcessRun"],
                prov_const.PROV_LOCATION: job_url,
                prov_const.PROV_LABEL: "Job Information",
                cwl_prov_const.WFPROV["wasEnactedBy"]: wf_agent.identifier,
                cwl_prov_const.WFPROV["describedByProcess"]: proc_entity.identifier,
            }
        )
        # Add a wasStartedBy relation (this is redundant for
        # single-process jobs, but will unify in RDF or JSONLD)
        document.wasStartedBy(activity=job_activity, starter=wf_agent)

        if collection_enabled(self.settings):
            results_entity = document.entity(
                f"{self.job.uuid.urn}:results",
                {
                    prov_const.PROV_TYPE: prov_const.PROV["Collection"],
                    prov_const.PROV_LOCATION: self.job.results_url(self.settings),
                    prov_const.PROV_LABEL: "Job Results",
                }
            )
            collection_entity = document.entity(
                f"{self.job.uuid.urn}:collection",
                {
                    prov_const.PROV_TYPE: prov_const.PROV["Collection"],
                    prov_const.PROV_LOCATION: get_path_kvp(
                        self.job.results_url(self.settings),
                        response=ExecuteResponse.COLLECTION,
                    ),
                    prov_const.PROV_LABEL: "Job Results STAC Collection",
                }
            )
            document.wasGeneratedBy(results_entity, job_activity)
            document.wasGeneratedBy(collection_entity, job_activity)
            document.alternateOf(collection_entity, results_entity)
            document.add_namespace("ore", ORE_NAMESPACE)

        # NOTE: This is a somewhat fragile workaround for cwlprov
        # unconditionally creating the user agent as a Person.  The
        # intent of PROV is that records should be update-only to
        # ensure their integrity, but the only other way to solve this
        # would be to duplicate all of the functionality in
        # `ResearchObject.user_provenance`.
        user_types = user_agent._attributes[prov_const.PROV_TYPE]
        user_types.discard(prov_const.PROV["Person"])
        user_types.discard(cwl_prov_const.SCHEMA["Person"])
        user_types.add(prov_const.PROV["SoftwareAgent"])
        user_types.add(cwl_prov_const.SCHEMA["SoftwareApplication"])

        document.actedOnBehalfOf(delegate=weaver_instance_agent, responsible=user_agent)
        if server_provider_agent:
            document.actedOnBehalfOf(delegate=weaver_instance_agent,
                                     responsible=server_provider_agent)
        document.used(activity=job_activity, entity=weaver_code_entity)

        return prov_profile

    def add_collection_members(self, results):
        # type: (Dict[str, Any]) -> None
        """
        Adds the result file entities as members of the :term:`Job` results and their :term:`Collection`.

        Each result is also aggregated (``ore:aggregates``) by both entities for non-PROV parsers.

        .. seealso::
            - https://www.openarchives.org/ore/1.0/vocabulary#ore:aggregates
            - https://www.w3.org/TR/prov-dm/#term-membership
        """
        document = self.prov_document
        if document is None or not collection_enabled(self.settings):
            return
        results_uri = self.job.results_url(self.settings)
        results_id = f"{self.job.uuid.urn}:results"
        collection_id = f"{self.job.uuid.urn}:collection"
        results_entity = document.get_record(results_id)[0]
        collection_entity = document.get_record(collection_id)[0]
        aggregates = document.valid_qualified_name("ore:aggregates")
        for result_id, result in results.items():
            values = result if isinstance(result, list) else [result]
            if not any(isinstance(value, dict) and "location" in value for value in values):
                continue
            member = document.entity(
                f"{self.job.uuid.urn}:results:{result_id}",
                {
                    prov_const.PROV_TYPE: prov_const.PROV["Entity"],
                    prov_const.PROV_LOCATION: f"{results_uri}/{result_id}",
                    prov_const.PROV_LABEL: f"Job Result '{result_id}'",
                }
            )
            document.wasGeneratedBy(member, document.get_record(f"{self.job.uuid.urn}")[0])
            for parent in (results_entity, collection_entity):
                document.hadMember(parent, member)
                parent.add_attributes([(aggregates, member.identifier)])

    def resolve_user(self):
        # type: () -> Tuple[str, str]
        """
        Override :mod:`cwltool.cwlprov` default machine user.

        It is expected that the :term:`CWL` runner will executed by the ``weaver-worker`` (i.e.: via :mod:`celery`).
        Define a generic user to avoid exposing implementation-specific "OS" user that will not be informative
        for the generated :term:`Provenance`. Using a distinct name than just "_Weaver_" allows preserving the
        distinction between the :term:`API` _agent_ and the "user" _agent_ for which :term:`Job` execution is
        acted on behalf between these _agent_ endoffs.

        .. seealso::
            :ref:`running-execution-details`
        """
        weaver_short_name = "weaver-worker"
        weaver_full_name = f"{weaver_short_name}@crim-ca/weaver:{weaver_version}"
        return weaver_short_name, weaver_full_name

    def resolve_host(self):
        # type: () -> Tuple[str, str]
        """
        Override :mod:`cwltool` default machine host.
        """
        weaver_url = get_weaver_url(self.settings)
        weaver_fqdn = urlparse(weaver_url).hostname
        return weaver_fqdn, weaver_url


class RelationHandler(NamedTuple):
    """
    Mapping of PROV relations to OGC Provenance Chain JSON properties.

    Forward and inverse relations are provided to allow rooted graphs
    to be built in the "object" form of OGC Provenance.  Some inverse
    relations are not officially part of PROV-O but "recommended" for
    specific implementation cases such as this one. These are defined
    in https://www.w3.org/ns/prov-o-inverses and were extracted with
    the following SPARQL query::

        SELECT ?rel ?inv WHERE { ?inv owl:inverseOf ?rel }

    The `subject_role` and `object_role` are reversed for the inverse
    relations.

    """
    forward: str
    inverse: str
    subject_role: str
    object_role: str


_RELATION_HANDLERS = {
    prov_const.PROV_GENERATION: RelationHandler("wasGeneratedBy", "generated",
                                                "entity", "activity"),
    prov_const.PROV_USAGE: RelationHandler("used", "wasUsedBy", "activity", "entity"),
    prov_const.PROV_ASSOCIATION: RelationHandler("wasAssociatedWith", "wasAssociateFor",
                                                 "activity", "agent"),
    prov_const.PROV_ATTRIBUTION: RelationHandler("wasAttributedTo", "contributed",
                                                 "entity", "agent"),
    prov_const.PROV_DERIVATION: RelationHandler("wasDerivedFrom", "hadDerivation",
                                                "generatedEntity", "usedEntity"),
    prov_const.PROV_DELEGATION: RelationHandler("actedOnBehalfOf", "hadDelegate",
                                                "delegate", "responsible"),
    prov_const.PROV_SPECIALIZATION: RelationHandler("generalEntity", "specificEntity",
                                                    "specificEntity", "generalEntity"),
}
# PROV-O terms we support, with their application type field used for
# additional PROV and non-PROV types (corresponding to type in
# PROV-JSONLD).
_PROV_TERMS = {
    "Entity": "entityType",
    "Activity": "activityType",
    "Agent": "agentType",
}
# Specific mappings for certain PROV-DM attributes that have different
# representations in PROV-O. PROV-JSON uses the PROV-DM names
# (prov:startTime) while PROV-JSONLD and OGC Provenance Chain use the
# PROV-O names (prov:startedAtTime).
_PROV_ATTRIBUTES = {
    prov_const.PROV_ATTR_STARTTIME: "startedAtTime",
    prov_const.PROV_ATTR_ENDTIME: "endedAtTime",
    prov_const.PROV_ATTR_TIME: "atTime",
    prov_const.PROV_LOCATION: "atLocation",
}


def _prov_value(value):
    # type: (Any) -> Any
    """
    Convert a PROV attribute value into a JSON-serializable representation.
    """
    if isinstance(value, (QualifiedName, Identifier)):
        return value.uri
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _ogc_prov_objects(document):
    # type: (ProvDocument) -> dict[str, dict[str, Any]]
    """Collect PROV objects from a document and convert to OGC Provenance JSON."""
    objects_by_uri = {}  # type: dict[str, dict[str, Any]]

    # The JSON schema for OGC Provenance Chain defines "Bundle" as an
    # entity type, but doesn't define any schema for bundles, so we
    # will use the flattened form here.  We also unify the records,
    # similarly to other graph representations.
    for record in document.flattened().unified().get_records():
        record_type = record.get_type().localpart
        prov_types_attr = _PROV_TERMS.get(record_type)
        if prov_types_attr is None:
            continue
        # Because the document is unified, this cannot be None, and
        # its URI will always be unique.
        assert record.identifier is not None
        key = record.identifier.uri
        prov_obj: dict[str, Any] = {"id": key, "provType": record_type}
        if record.value:
            # This is always a `set`, which is why we convert it to a
            # `list` (to make it serializable as JSON)
            prov_obj["value"] = list(record.value)
        if record.label != str(record.identifier):
            prov_obj["name"] = record.label
        prov_types = [str(val) for val in record.get_attribute(prov_const.PROV_TYPE)]
        if prov_types:
            prov_obj[prov_types_attr] = (
                prov_types[0] if len(prov_types) == 1 else prov_types
            )
        # value, label, type have special handling above, other PROV-O
        # attributes are simply passed through, modulo some remapping.
        for attr, val in record.attributes:
            if attr in (prov_const.PROV_VALUE, prov_const.PROV_LABEL,
                        prov_const.PROV_TYPE):
                continue
            # Remap startTime/endTime to their PROV-O names
            pkey = _PROV_ATTRIBUTES.get(attr)
            if pkey is None:
                # Omit prov: prefix on PROV attributes
                if attr.namespace == prov_const.PROV:
                    pkey = attr.localpart
                else:
                    pkey = str(attr)
            pval = _prov_value(val)
            if pkey not in prov_obj:
                prov_obj[pkey] = pval
            elif isinstance(prov_obj[pkey], list):
                prov_obj[pkey].append(pval)
            else:
                prov_obj[pkey] = [prov_obj[pkey], pval]
        objects_by_uri[key] = prov_obj
    return objects_by_uri


def _ogc_prov_nested(objects_by_uri, root_obj, expanded):
    # type: (dict[str, dict[str, Any]], dict[str, Any], Set[Union[str, None]]) -> dict[str, Any]
    """Convert OGC Provenance Chain to nested format rooted at the specified object."""
    for attr in list(root_obj):
        if attr == "id":
            continue
        value = root_obj[attr]
        is_list = isinstance(value, list)
        items = value if is_list else [value]
        for idx, uri in enumerate(items):
            if not isinstance(uri, str):
                continue
            obj = objects_by_uri.get(uri)
            if uri in expanded or obj is None:
                continue
            expanded.add(uri)
            items[idx] = _ogc_prov_nested(objects_by_uri, obj, expanded)
        root_obj[attr] = items if is_list else items[0]
    return root_obj


def convert_to_prov_chain(input_data, root_uri=None):
    # type: (str, str | None) -> str
    """Convert a PROV-JSON document (as text) to OGC Provenance Chain JSON.

    Since OGC Provenance Chain has no notion of bundles, this operates
    on the flattened PROV document.  Only objects and relations
    defined in the schema are considered:

    - Entity
    - Activity
    - Agent
    - Generation
    - Usage
    - Association
    - Attribution
    - Derivation
    - Delegation

    When `root_uri` is not ``None``, provenance will be returned for
    the specified object.  The first instance (in depth-first order)
    of an object referenced in any relation or property of this object
    will be nested in the graph, and subsequent references will be
    included as IRIs.  Both forward and inverse forms (using the
    recommended names from https://www.w3.org/ns/prov-o-inverses) of
    PROV relations will be added, in order to provide a complete graph
    when rooted at a non-Entity.

    In conformance with the JSON schema and PROV-JSONLD, the primary
    record type is returned in the ``provType` attribute, and ``type``
    is used for additional PROV types (e.g. ``Person``,
    ``SoftwareAgent``).  As with relations, if `root_uri` is not
    ``None``, attributes whose values are references to objects in the
    graph will directly include those objects on the first reference.
    The ``prov:label`` property (equivalent to ``rdfs:label``) is
    returned as ``name`` if it is distinct from the ``id`` property.

    Other attributes in the PROV-O vocabulary are passed through as
    primitive values (`str`, `int`, `float`).  Certain attributes are
    remapped due to inconsistencies between PROV-JSONLD and PROV-O.
    PROV attribute names are unprefixed, while attributes from other
    namespaces (``foaf``, ``wfprov``, etc) are returned as QNames
    (e.g. ``wfprov:wasEnactedBy``).

    :param input_data: Input data, as PROV-JSON.
    :param root_uri: If not ``None``, return object provenance rooted
        at the object with the given URI.  Otherwise, return
        array-form provenance for all objects.
    :return: Serialized OGC Provenance Chain JSON, according
        to the value of `root_uri`.

    .. seealso::
        - `OGC Provenance Chain Schemas <https://ogcincubator.github.io/bblock-prov-schema/>`_

    """
    document = ProvDocument.deserialize(content=input_data, format="json")
    objects_by_uri = _ogc_prov_objects(document)
    root_obj = None
    if root_uri is not None:
        root_obj = objects_by_uri.get(root_uri)
        if root_obj is None:
            raise ValueError(f"Requested root object {root_uri} not found in PROV document")

    def _resolve_relation(prov, prop, uri):
        # type: (dict[str, Any], str, str) -> None
        existing = prov.get(prop)
        if existing is None:
            prov[prop] = uri
        elif isinstance(existing, list):
            if uri not in existing:
                existing.append(uri)
        elif existing != uri:
            prov[prop] = [existing, uri]

    for record in document.get_records(ProvRelation):
        handler = _RELATION_HANDLERS.get(record.get_type())
        if handler is None:
            continue
        # Resolve attributes to QNames using local part (assume prefix is prov)
        formal = {key.localpart: value for key, value in record.formal_attributes}
        subj = formal.get(handler.subject_role)
        if subj is None:
            continue
        obj = formal.get(handler.object_role)
        if obj is None:
            continue
        subj_prov = objects_by_uri.get(subj.uri)
        if subj_prov is None:
            # Relation referencing a record not declared in this document
            continue
        _resolve_relation(subj_prov, handler.forward, obj.uri)
        if root_obj is None:
            continue
        obj_prov = objects_by_uri.get(obj.uri)
        if obj_prov is None:
            # Relation referencing a record not declared in this document
            continue
        _resolve_relation(obj_prov, handler.inverse, subj.uri)

    if root_obj is not None:
        # Object form: Traverse graph depth-first in document order
        # replacing the first instance of an URI reference within this
        # document with the object it references.
        expanded = set()
        expanded.add(root_uri)
        return json.dumps(_ogc_prov_nested(objects_by_uri, root_obj, expanded))
    else:
        return json.dumps([objects_by_uri[key] for key in objects_by_uri])
