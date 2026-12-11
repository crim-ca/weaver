---
name: api-conformance
description: |
  Retrieve the *OGC API - Processes* conformance classes that the Weaver instance implements.
  Shows which parts of the OGC standard are supported. Use to verify compliance and feature availability.
license: Apache-2.0
compatibility: Requires Weaver API access.
metadata:
  category: system-information
  version: 1.0.0
  author: CRIM
allowed-tools: http_request
---

# Check Conformance

Retrieve OGC API - Processes conformance classes implemented by Weaver.

## When to Use

- Verifying OGC standards compliance
- Checking which features are supported
- Validating integration compatibility
- Testing interoperability
- Documenting system capabilities
- Manually validating the conformance listing in the code after a feature or behavior change

## Parameters

None required.

## CLI Usage

```bash
# Get conformance classes
weaver conformance -u $WEAVER_URL

# Check specific feature support
weaver conformance -u $WEAVER_URL | grep -i "deploy"
```

## Python Usage

```python
from weaver.cli import WeaverClient

client = WeaverClient(url="https://weaver.example.com")

# Get conformance
conformance = client.conformance()

# Check supported conformance classes
for uri in conformance.body.get("conformsTo", []):
    print(uri)

# Check specific feature
if "http://www.opengis.net/spec/ogcapi-processes-2/1.0/conf/deploy-replace-undeploy" in conformance.body["conformsTo"]:
    print("Supports process deployment")
```

## API Request

```bash
curl -X GET \
  "${WEAVER_URL}/conformance"
```

## Returns

```json
{
  "conformsTo": [
    "https://www.opengis.net/spec/ogcapi-processes-1/1.0/conf/core",
    "https://www.opengis.net/spec/ogcapi-processes-1/1.0/conf/ogc-process-description",
    "https://www.opengis.net/spec/ogcapi-processes-1/1.0/conf/json",
    "https://www.opengis.net/spec/ogcapi-processes-1/1.0/conf/job-list",
    "https://www.opengis.net/spec/ogcapi-processes-2/1.0/conf/deploy-replace-undeploy",
    "https://www.opengis.net/spec/ogcapi-processes-3/0.0/conf/workflows",
    "https://www.opengis.net/spec/ogcapi-processes-4/1.0/conf/job-management",
    "https://www.opengis.net/spec/ogcapi-processes-5/1.0/conf/provenance"
  ]
}
```

**Note**: Response may include additional fields. See
[API documentation](https://pavics-weaver.readthedocs.io/en/latest/api.html) for complete response schemas.

## Conformance Classes

### OGC API - Processes Part 1: Core

- `core`: Basic process execution
- `ogc-process-description`: Standard process descriptions
- `json`: JSON encoding support
- `job-list`: Job listing capability

### OGC API - Processes Part 2: Deploy, Replace, Undeploy (DRU)

- `deploy-replace-undeploy`: Dynamic process deployment
- `ogcapppkg`: OGC Application Package support
- `cwl`: Common Workflow Language support

### OGC API - Processes Part 3: Workflows and Chaining

- `workflows`: Workflow execution support
- `chaining`: Process chaining capabilities

### OGC API - Processes Part 4: Job Management

- `job-management`: Enhanced job operations
- `job-callback`: Notification callbacks
- `job-dismiss`: Job cancellation

### OGC API - Processes Part 5: Provenance and Profiles

- `provenance`: W3C PROV job provenance (`/jobs/{jobId}/prov`). Conditional on `weaver.cwl_prov`.
- `metadata-profiles`: Metadata profile links and `?metadata[<role>]=<profile>` process listing filter.

## Manual Validation of Conformance Listing

Alternate method to the [CLI](#cli-usage), [Python](#python-usage) or [API](#api-request) access of a running
instance. It inspects the source of the listing directly, to verify that conformance URIs implemented by a new
feature or behavior change are listed. URIs that are missing, or still commented out although now implemented,
must be added or uncommented respectively.
Use it when a code change implements (or removes support for) a requirement defined by an OGC (or other)
specification.

### Procedure

Only consider the conformance classes and URIs relevant to the context of the modified features.
Unless explicitly requested, it is not expected to verify every conformance URI of the listing each time.

1. Locate the listing in `get_conformance` of [`weaver/wps_restapi/api.py`](../../../weaver/wps_restapi/api.py).
   The URIs are grouped per standard using base variables (e.g.: `ogcapi_proc_part4`, `ogcapi_proc_apppkg`).
2. Identify the standard, version and conformance class (`conf`) related to the change.
3. Look up the related `conf`, `req`, `rec` and `per` definitions in the standard
   (see [Finding Document References](#finding-document-references)).
4. Compare the definitions against the listing and classify each URI as one of:
   - **existing**: listed and implemented by the change.
   - **missing**: implemented by the change but absent from the listing. Add it.
   - **commented**: present as a comment (`# f"..."`) but now implemented. Uncomment it.
     If it remains unsupported, keep it commented and ensure a `FIXME` with the issue link explains why.
   - **stale**: listed, but no longer implemented following the change.
     Comment it out, with another comment line above it briefly indicating why it is no longer supported.

**Note**: The API response is sorted, but the source listing order is still relevant for maintainability.
See [Ordering of URIs](#ordering-of-uris).

### Ordering of URIs

URIs of a given feature must be kept together, in the same block, and in the following order:

1. `conf/<class>`: the conformance class itself.
2. `req/<class>[/<name>]`: the requirements, starting with the class-level `req/<class>` if defined.
3. `rec/<class>[/<name>]`: the recommendations.
4. `per/<class>[/<name>]`: the permissions.

Each URI is evaluated individually. The `rec` and `per` URIs do not necessarily all come together with the
`conf` and `req` ones. For example, a requirement can be implemented while a permission or recommendation of the same
class remains unimplemented. Only the implemented URIs are listed, and the unimplemented ones stay commented in their
respective position with a `FIXME` explaining why.

Sub-requirements follow the order of the standard's document when possible.
Features (conformance classes) are listed in the order of their standard and part
(e.g.: Common, Part 1, Part 2, ... Part 5, then other specifications).
Comments explaining unsupported items (`FIXME` with issue links) stay adjacent to the URI they refer to.

### Enable Settings

The listing is conditional on settings for features that can be turned on or off.
When a change touches a feature, verify the related `weaver.*` settings are considered, such that the URIs
are only reported when the feature is actually active. Existing examples in `get_conformance`:

| Setting                   | Impact                                                                           |
| ------------------------- | -------------------------------------------------------------------------------- |
| `weaver.wps`              | Enables WPS endpoints. Controls `ows_wps_conformance` URIs.                      |
| `weaver.wps_restapi`      | Enables the *OGC API - Processes* endpoints. Controls the whole `ogcapi_*` list. |
| `weaver.wps_restapi_html` | Enables HTML responses. Controls `rec/core/html`.                                |
| `weaver.cwl_prov`         | Enables provenance. Controls the Part 5 `provenance` URIs.                       |

For any new feature toggle, ensure that:

- the setting is read with `asbool(settings.get("weaver.<name>", <default>))` consistent with the other flags.
- only the URIs relying on the toggled behavior are wrapped by the condition, using the existing
  `+ ([ ... ] if <enabled> else []) +` pattern.
- the setting is documented in [`docs/source/configuration.rst`](../../../docs/source/configuration.rst) and in the
  [`config/weaver.ini.example`](../../../config/weaver.ini.example)
  (if applicable) and that the default matches the one used for the conformance condition.
- the frontpage (`api_frontpage_body`) and related links are consistent with the same setting.

### Finding Document References

When the definitions of `conf`, `req`, `rec` or `per` are needed, resolve the specification documents from
the link targets in [`docs/source/references.rst`](../../../docs/source/references.rst) rather than guessing URLs:

```bash
# list all OGC specification references
grep -n "^\.\. _ogc-api-" docs/source/references.rst

# find the document of a given Part
grep -n -A1 "_ogc-api-proc-part4" docs/source/references.rst
```

| Reference name                    | Specification                                           |
| --------------------------------- | ------------------------------------------------------- |
| `ogc-api-proc-part1-spec-html`    | OGC API - Processes Part 1: Core                        |
| `ogc-api-proc-part2`              | OGC API - Processes Part 2: Deploy, Replace, Undeploy   |
| `ogc-api-proc-part3`              | OGC API - Processes Part 3: Workflows and Chaining      |
| `ogc-api-proc-part4`              | OGC API - Processes Part 4: Job Management              |
| `ogc-api-proc-part5`              | OGC API - Processes Part 5: Provenance and Profiles     |
| `ogc-api-common`                  | OGC API - Common                                        |

Fetch the referenced document and search for the requirement/recommendation/permission identifiers
(e.g.: `/req/job-management/update-body`) within the corresponding conformance class section.
If a needed standard is not yet listed in `references.rst`, add it there following the existing format
(`.. _<name>: <url>`) so that other documents and docstrings can refer to it.

## Feature Detection

### Check Process Deployment Support

```python
conformance = client.conformance()
conforms_to = conformance.body.get("conformsTo", [])

has_deployment = any("deploy" in uri for uri in conforms_to)
if has_deployment:
    print("This Weaver supports dynamic process deployment")
```

### Check Workflow Support

```bash
if weaver conformance -u $WEAVER_URL | grep -q "workflows"; then
    echo "Workflow chaining is supported"
else
    echo "Workflow chaining not available"
fi
```

### Check Job Management

```python
conforms_to = client.conformance().body["conformsTo"]

features = {
    "Job Listing": any("job-list" in uri for uri in conforms_to),
    "Job Dismissal": any("dismiss" in uri for uri in conforms_to),
    "Job Callbacks": any("callback" in uri for uri in conforms_to),
}

for feature, supported in features.items():
    status = "✓" if supported else "✗"
    print(f"{status} {feature}")
```

## Use Cases

### Compatibility Testing

```python
# Test if client and server are compatible
required_features = [
    "http://www.opengis.net/spec/ogcapi-processes-1/1.0/conf/core",
    "http://www.opengis.net/spec/ogcapi-processes-1/1.0/conf/json"
]

conformance = client.conformance()
supported = conformance.body.get("conformsTo", [])

compatible = all(feature in supported for feature in required_features)
if compatible:
    print("Server is compatible with client requirements")
```

### Feature Documentation

```bash
# Generate feature report
echo "Weaver Capabilities Report"
echo "========================="
weaver version -u $WEAVER_URL
echo ""
echo "Supported OGC Features:"
weaver conformance -u $WEAVER_URL | grep -o 'processes-[0-9]/.*' | sort -u
```

## Related Skills

- [api-info](../api-info/) - Get general API information
- [api-version](../api-version/) - Check version
- [process-list](../process-list/) - See what processes are available
- [process-deploy](../process-deploy/) - Use deployment if supported
- [weaver-code-review](../weaver-code-review/) - References this skill for conformance validation

## Documentation

- [OGC API - Processes Conformance](https://pavics-weaver.readthedocs.io/en/latest/processes.html)
- [Supported Features](https://pavics-weaver.readthedocs.io/en/latest/index.html#implementations)
- [CLI Reference](https://pavics-weaver.readthedocs.io/en/latest/cli.html)
- [OGC API - Processes Specification](https://docs.ogc.org/is/18-062r2/18-062r2.html)
