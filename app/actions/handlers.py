import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import traceback
import uuid
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import pydantic

from gundi_core import schemas
from gundi_core.events import GundiDelivery
from gundi_core.schemas.v2 import Integration, LogLevel
from gundi_client_v2 import GundiClient
from gundi_client_v2.transformations import apply_transformations

from app.datasource.client import CmoreClient
from app.datasource.er_admin_client import ErAdminClient
from app.datasource.er_event_types import (
    EventTypeSpec,
    build_choice_records,
    build_event_type_payload,
    build_event_type_spec,
    category_value,
    CHOICE_VALUE_LIMIT,
    generated_type_prefix,
    parse_generated_event_type,
    parse_generated_field_key,
    ExistingType,
    SiteSchemaUnreadable,
    merge_event_type_schema,
    site_field_keys,
    plan_choice_additions,
)
from app.datasource.schemas import (
    CmoreClassification,
    CmoreComment,
    CmoreEvent,
    CmoreEventTag,
    CmoreLocation,
    CmoreProperty,
    CmoreTagValue,
    CmoreVirtualClientRequest,
    UploadType,
)
from app.datasource.tag_index import TagIndex, TagIndexData, tag_index, _build_index
from app.services.activity_logger import activity_logger, ephemeral_run, log_action_activity
from app import settings
from app.services.action_scheduler import trigger_action
from app.services.errors import IntegrationConfigurationError
from app.actions.errors import ErEventTypesRejectedError, ErEventTypesRunBusyError
from app.services.redaction import redact_body, redact_text
from app.services.retry_policies import is_retryable_failure
from app.services.cloud_storage import download_attachment
from .errors import IntegrationDependencyNotReadyError
from .state import CmoreStateManager
from .core import action_title
from .configurations import AuthenticateConfig, CmoreFieldMapping, CmoreTagMapping, CreateErEventTypesConfig, DeliverConfig, ListTagNamesQuery, ListTagFieldsQuery, ListFieldOptionsQuery, ListClassificationValuesQuery
from .reference_data import ReferenceDataResponse, ReferenceOption

logger = logging.getLogger(__name__)

TRACK_SOURCE = "Gundi"

# TTL for the per-event gundi_id → cmore_message_id mapping. Long
# enough that any realistic edit window (notes, status flips) lands while we
# can still find the target CMORE event; short enough that the keyspace
# eventually prunes itself for events that nobody touches again.
CMORE_EVENT_MAPPING_TTL_SECONDS = 90 * 24 * 60 * 60  # 90 days

state_manager = CmoreStateManager()


def _get_auth_config(integration: Integration) -> AuthenticateConfig:
    auth_config = integration.get_action_config("auth")
    if not auth_config:
        raise ValueError("Authentication configuration (auth) is required.")
    return AuthenticateConfig.parse_obj(auth_config.data)


def _track_no_for(subject_key: str) -> int:
    # Stable across process restarts (Python's built-in hash is salted per-process).
    # Not cryptographic — sha256 is just used as a deterministic, well-distributed
    # source of bits for the trackNo identifier.
    digest = hashlib.sha256(subject_key.encode("utf-8")).hexdigest()
    return int(digest[:14], 16)  # 56 bits, fits comfortably in C-more's 64-bit signed int


async def action_auth(integration: Integration, action_config: AuthenticateConfig):
    token = action_config.token.get_secret_value()
    if not token or not action_config.base_url:
        return {"valid_credentials": False, "error": "base_url and token are required."}
    try:
        async with CmoreClient(base_url=action_config.base_url, token=token) as client:
            # gateway_mapping is a tiny authenticated read (401 on a bad token)
            # that also proves the token belongs to a service. get_tags would
            # prove tag visibility too, but takes ~25s on production catalogs
            # (DFFE) — past the portal's patience for "test credentials". Tag
            # visibility is covered by the validate CLI and reference actions.
            await client.get_gateway_mapping()
    except Exception as e:
        return {"valid_credentials": False, "error": f"{type(e).__name__}: {e}"}
    return {"valid_credentials": True}


# Short-TTL tag cache for reference actions (config-time UX). Separate from
# the no-TTL delivery singleton: config forms should reflect current CMORE
# state, but "fresh within a couple of minutes" is fresh enough — production
# get_tags takes ~25s (DFFE), so the dropdown cascade (tag → fields → options)
# must not pay that once per dropdown.
REFERENCE_TAGS_TTL_SECONDS = 120
reference_tag_index = TagIndex(ttl_seconds=REFERENCE_TAGS_TTL_SECONDS)


def _reference_cache_scope(token: str) -> str:
    """Cache scope for the reference tag index: a digest of the token.

    CMORE scopes tag visibility by the token's ShareGroup, so the token is
    what actually decides which tags a fetch returns. The integration id is
    not usable here: the portal's draft (ephemeral) runs mint a fresh id per
    call, so an id-keyed cache would never hit and every dropdown in the
    tag -> fields -> options cascade would pay the full get_tags fetch. The
    digest keeps the token itself out of cache keys and log lines."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


async def _fetch_tag_index(integration: Integration) -> TagIndexData:
    """Tag index for reference actions, cached for REFERENCE_TAGS_TTL_SECONDS
    per (base_url, token)."""
    auth = _get_auth_config(integration)
    token = auth.token.get_secret_value()
    scope = _reference_cache_scope(token)
    # A hit is the common case in the dropdown cascade; do not build an httpx
    # client (synchronous SSL setup) for a call that sends nothing.
    cached = reference_tag_index.peek(auth.base_url, scope)
    if cached is not None:
        return cached
    async with CmoreClient(base_url=auth.base_url, token=token) as client:
        return await reference_tag_index.get_index(client, auth.base_url, scope)


async def action_list_tag_names(
    integration: Integration, action_config: ListTagNamesQuery
):
    """Reference action: all CMORE tags visible to this integration.

    Option values carry the immutable tag id (the preferred mapping key);
    the tag name is the display label. Listed from the id view so same-named
    tags in different domains all appear, disambiguated by group."""
    index = await _fetch_tag_index(integration)
    options = [
        ReferenceOption(
            value=str(tag.id),
            label=tag.name,
            group=tag.domain,
            description=f"ID {tag.id}",
        )
        for tag in index.by_id.values()
    ]
    options.sort(key=lambda o: (o.group or "", o.label or ""))
    return ReferenceDataResponse(options=options).dict()


async def action_list_tag_fields(
    integration: Integration, action_config: ListTagFieldsQuery
):
    """Reference action: fields within one CMORE tag (id-valued options)."""
    index = await _fetch_tag_index(integration)
    tag = index.resolve(action_config.tag)
    if tag is None:
        raise ValueError(
            f"Unknown CMORE tag {action_config.tag!r} for this integration."
        )
    options = [
        ReferenceOption(
            value=str(f.id),
            label=f.name,
            description=f"{f.data_type} · ID {f.id}",
        )
        for f in tag.fields_by_id.values()
    ]
    return ReferenceDataResponse(options=options).dict()


async def action_list_field_options(
    integration: Integration, action_config: ListFieldOptionsQuery
):
    """Reference action: allowed values for a Lookup/FixedLookup field.

    Non-lookup fields legitimately return an empty options list — they are
    free-text in CMORE, so there is nothing to suggest.
    """
    index = await _fetch_tag_index(integration)
    tag = index.resolve(action_config.tag)
    if tag is None:
        raise ValueError(
            f"Unknown CMORE tag {action_config.tag!r} for this integration."
        )
    field_info = tag.resolve_field(action_config.field)
    if field_info is None:
        raise ValueError(
            f"Unknown field {action_config.field!r} in CMORE tag "
            f"{action_config.tag!r}."
        )
    if field_info.data_type not in ("Lookup", "FixedLookup"):
        return ReferenceDataResponse(options=[]).dict()
    lookups = [lookup for lookup in field_info.lookups if lookup.get("value")]
    lookups.sort(
        key=lambda lookup: (
            lookup.get("order") is None,
            lookup.get("order") if lookup.get("order") is not None else 0,
            lookup["value"],
        )
    )
    options = [ReferenceOption(value=lookup["value"]) for lookup in lookups]
    return ReferenceDataResponse(options=options).dict()


def _classification_options(tree: list, query) -> list:
    """Walk the classification tree one level past the deepest set param."""
    if not query.battleDimension:
        return [n["battleDimension"] for n in tree if n.get("battleDimension")]
    node = next(
        (n for n in tree if n.get("battleDimension") == query.battleDimension), None
    )
    if node is None:
        raise ValueError(f"Unknown battleDimension {query.battleDimension!r}.")
    forces = node.get("forces") or []
    if not query.force:
        return [f["force"] for f in forces if f.get("force")]
    force_node = next((f for f in forces if f.get("force") == query.force), None)
    if force_node is None:
        raise ValueError(
            f"Unknown force {query.force!r} under battleDimension "
            f"{query.battleDimension!r}."
        )
    types = force_node.get("types") or []
    if not query.type:
        return [t["type"] for t in types if t.get("type")]
    type_node = next((t for t in types if t.get("type") == query.type), None)
    if type_node is None:
        raise ValueError(f"Unknown type {query.type!r} under force {query.force!r}.")
    return [r for r in (type_node.get("roles") or []) if r]


async def action_list_classification_values(
    integration: Integration, action_config: ListClassificationValuesQuery
):
    """Reference action: next level of the CMORE classification tree."""
    auth = _get_auth_config(integration)
    async with CmoreClient(
        base_url=auth.base_url, token=auth.token.get_secret_value()
    ) as client:
        tree = await client.get_classification_tree()
    values = _classification_options(tree, action_config)
    return ReferenceDataResponse(
        options=[ReferenceOption(value=v) for v in values]
    ).dict()


async def _resolve_client_id(
    client: CmoreClient,
    integration_id: str,
    subject_key: str,
    request: CmoreVirtualClientRequest,
) -> tuple:
    """Return (client_id, was_created) for a subject, looking up or creating a GNode in Cmore."""
    state = await state_manager.get_state(
        integration_id=integration_id,
        action_id="deliver",
        source_id=subject_key,
    )
    if state.get("client_id"):
        return state["client_id"], False

    # Recover from state loss: check if the GNode already exists in C-more.
    mappings = await client.get_gateway_mapping()
    for mapping in mappings:
        if mapping.trackSource == request.trackSource and mapping.trackNo == request.trackNo:
            await state_manager.set_state(
                integration_id=integration_id,
                action_id="deliver",
                state={"client_id": mapping.clientId},
                source_id=subject_key,
            )
            logger.info(f"Recovered GNode clientId={mapping.clientId} for subject '{subject_key}' from gateway_mapping.")
            return mapping.clientId, False

    gnodes = await client.create_gnodes([request])
    if not gnodes:
        raise ValueError(
            f"C-more create_gnodes returned no results for subject '{subject_key}'."
        )
    gnode = gnodes[0]
    if gnode.error:
        raise ValueError(
            f"C-more create_gnodes failed for subject '{subject_key}': {gnode.error}"
        )
    if not gnode.clientId:
        raise ValueError(
            f"C-more create_gnodes returned no clientId for subject '{subject_key}'."
        )
    client_id = gnode.clientId
    await state_manager.set_state(
        integration_id=integration_id,
        action_id="deliver",
        state={"client_id": client_id},
        source_id=subject_key,
    )
    logger.info(f"Created GNode clientId={client_id} for subject '{subject_key}'.")
    return client_id, True


def _find_subject_mapping(observation: schemas.v2.Observation, mappings):
    """Return the first mapping whose subject_type matches the observation.

    Matches against subject_subtype first, then subject_type. Returns the
    mapping object itself (not a value); call sites pick the relevant
    attribute (`.affiliation`, `.classification`, etc.).
    """
    if not mappings:
        return None
    additional = observation.additional or {}
    for cand in (additional.get("subject_subtype"), observation.subject_type):
        if not cand:
            continue
        for m in mappings:
            if m.subject_type == cand:
                return m
    return None


def _gnode_request_for(
    observation: schemas.v2.Observation,
    action_config: DeliverConfig,
    subject_key: str,
    track_source_type: str,
) -> CmoreVirtualClientRequest:
    aff_mapping = _find_subject_mapping(
        observation, action_config.subject_type_to_affiliation
    )
    affiliation = (
        aff_mapping.affiliation if aff_mapping else action_config.default_affiliation
    )
    cls_mapping = _find_subject_mapping(
        observation, action_config.subject_type_to_classification
    )
    classification = (
        CmoreClassification(
            battleDimension=cls_mapping.battleDimension,
            force=cls_mapping.force,
            type=cls_mapping.type,
            role=cls_mapping.role,
        )
        if cls_mapping
        else None
    )
    return CmoreVirtualClientRequest(
        trackSource=TRACK_SOURCE,
        trackNo=_track_no_for(subject_key),
        # Callsign is the display name in the portal; targetId identifies the device/unit.
        callsign=observation.source_name or observation.external_source_id,
        targetId=observation.external_source_id,
        trackSourceType=track_source_type,
        affiliation=affiliation,
        classification=classification,
    )


def _subject_properties(client_id: int, observation: schemas.v2.Observation) -> list:
    additional = observation.additional or {}
    candidates = [
        ("subject_name", observation.source_name),
        ("subject_type", observation.subject_type),
        ("subject_subtype", additional.get("subject_subtype")),
        ("manufacturer_id", observation.external_source_id),
    ]
    return [
        CmoreProperty(clientId=client_id, name=name, value=str(value))
        for name, value in candidates
        if value
    ]


async def _push_observation(
    integration: Integration,
    action_config: DeliverConfig,
    observation: schemas.v2.Observation,
    metadata: dict,
    track_source_type: str,
):
    auth = _get_auth_config(integration)
    integration_id = str(integration.id)

    # external_source_id is the stable subject identifier (source_name can change).
    # Fall back to source_name if the provider doesn't supply external_source_id.
    subject_key = observation.external_source_id or observation.source_name
    if not subject_key:
        raise ValueError(
            "Observation has no external_source_id or source_name; cannot map to a C-more GNode."
        )

    request = _gnode_request_for(observation, action_config, subject_key, track_source_type)

    async with CmoreClient(base_url=auth.base_url, token=auth.token.get_secret_value()) as client:
        try:
            client_id, was_created = await _resolve_client_id(
                client, integration_id, subject_key, request
            )
        except Exception as e:
            await log_action_activity(
                integration_id=integration_id,
                action_id="deliver",
                title=f"Failed to resolve GNode for subject '{subject_key}'",
                level=LogLevel.ERROR,
                data={**metadata, "error": f"{type(e).__name__}: {e}", "error_traceback": traceback.format_exc()},
            )
            raise

        if was_created:
            properties = _subject_properties(client_id, observation)
            if properties:
                await client.post_properties(properties)

        if not observation.location:
            logger.warning(f"Observation for '{subject_key}' has no location; skipping.")
            return {"locations_posted": 0, "subject": subject_key, "client_id": client_id}

        location = CmoreLocation(
            clientId=client_id,
            latitude=observation.location.lat,
            longitude=observation.location.lon,
            timestamp=observation.recorded_at,
            source="GPS",
        )
        await client.post_locations([location])

    return {"locations_posted": 1, "subject": subject_key, "client_id": client_id}


def _stringify_for_cmore(value) -> Optional[str]:
    """Coerce a Python value into the text form C-more's field model expects.

    C-more field values are all strings. None signals "skip this field
    entirely" (don't send an empty value).
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    # bool subclasses int, so check bool first.
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (list, dict)):
        return json.dumps(value, default=str)
    return str(value)


def _normalize_for_match(value: str) -> str:
    """Casefold + drop whitespace/punctuation so source values can match CMORE
    options despite cosmetic differences (e.g. 'sub_adult' ↔ 'Sub-Adult')."""
    return re.sub(r"[^a-z0-9]+", "", str(value).strip().lower())


def _resolve_field_value(field_info, candidate: str) -> Optional[str]:
    """Coerce/validate a single candidate value for one CMORE field, by data type.

    Returns the string to send to CMORE, or None to skip the value (logging why).
    """
    data_type = field_info.data_type or "String"

    if data_type in ("Lookup", "FixedLookup"):
        # CMORE matches lookups by their value string (verified empirically),
        # so resolve to the canonical option whose value matches the candidate.
        target = _normalize_for_match(candidate)
        for lookup in field_info.lookups or []:
            option = lookup.get("value")
            if option is not None and _normalize_for_match(option) == target:
                return option
        # A generated EarthRanger choice value is the CMORE option cut to the
        # Choice.value limit, so a candidate of exactly that length may be a
        # prefix of the real option. Only then is a prefix match accepted.
        if len(str(candidate)) == CHOICE_VALUE_LIMIT:
            for lookup in field_info.lookups or []:
                option = lookup.get("value")
                if option is not None and _normalize_for_match(option).startswith(target):
                    return option
        logger.warning(
            "CMORE field %r (%s) has no option matching %r; dropping value. "
            "Valid options: %s",
            field_info.name,
            data_type,
            candidate,
            [lk.get("value") for lk in (field_info.lookups or [])],
        )
        return None

    if data_type == "Number":
        try:
            float(candidate)
        except (TypeError, ValueError):
            logger.warning(
                "CMORE field %r is Number but value %r is not numeric; dropping value.",
                field_info.name,
                candidate,
            )
            return None
        return candidate

    if data_type == "Boolean":
        norm = _normalize_for_match(candidate)
        if norm in ("true", "yes", "y", "1"):
            return "true"
        if norm in ("false", "no", "n", "0"):
            return "false"
        logger.warning(
            "CMORE field %r is Boolean but value %r is not boolean-like; dropping value.",
            field_info.name,
            candidate,
        )
        return None

    # String / Text / unknown — send as-is.
    return candidate


def _resolve_field_values(field_info, mapping_field, raw_value) -> list:
    """Resolve one event_details value into the CmoreTagValue value strings to
    send for a field, applying source→CMORE value translations, multi-value
    handling, and per-type coercion."""
    value_map = {
        _normalize_for_match(vm.from_value): vm.to_value
        for vm in (mapping_field.value_mappings or [])
    }

    # Multi-value fields may carry a list; everything else is treated as scalar.
    if field_info.allow_multiple and isinstance(raw_value, (list, tuple)):
        raw_items = list(raw_value)
    else:
        raw_items = [raw_value]

    resolved = []
    for item in raw_items:
        item_str = _stringify_for_cmore(item)
        if item_str is None:
            continue
        candidate = value_map.get(_normalize_for_match(item_str), item_str)
        value = _resolve_field_value(field_info, candidate)
        if value is not None:
            resolved.append(value)
    return resolved


async def _build_event_tag(
    client: CmoreClient,
    base_url: str,
    integration_id: str,
    mapping: CmoreTagMapping,
    event: schemas.v2.Event,
    *,
    convention: bool = False,
) -> Tuple[Optional[CmoreEventTag], bool]:
    """Resolve mapping + event_details into a CmoreEventTag.

    With ``convention=True`` the event type was generated from this tag by
    ``action_create_er_event_types``: ``mapping`` carries only the tag, and
    the fields come from the event_details keys themselves (``f<fieldid>_…``),
    with no value mappings. Keys that are not generated field keys on this
    tag (an operator added a field by hand) are ignored.

    Returns ``(tag, reporter_placed)``. ``tag`` is None if the configured tag
    is not found on the C-more instance — the event still gets posted (with
    description + location), just without the structured tag.
    ``reporter_placed`` says whether the event's reporter went into one of
    the tag's fields; when it did not, the caller renders it in the source
    comment instead.
    """
    tag_info = await tag_index.get(client, base_url, integration_id, mapping.tag)
    if tag_info is None:
        logger.warning(
            "CMORE tag %r not found on instance; dropping tag from event "
            "(event_type=%r). Event will still post with description/location only.",
            mapping.tag,
            event.event_type,
        )
        return None, False

    # The C-more events endpoint accepts tags whose typeLimiter is Message or
    # Incident. Resource-typed tags belong to a different entity model.
    if tag_info.type_limiter not in ("Message", "Incident"):
        logger.warning(
            "CMORE tag %r has typeLimiter=%r which is not Message/Incident; "
            "C-more may reject the event.",
            tag_info.name,
            tag_info.type_limiter,
        )

    details = event.event_details or {}
    values = []
    field_mappings = list(mapping.field_mappings or [])
    if convention:
        field_mappings = [
            CmoreFieldMapping(event_details_key=key, cmore_field=str(field_id))
            for key in details
            for field_id in [parse_generated_field_key(key)]
            if field_id is not None and field_id in tag_info.fields_by_id
        ]
    for fm in field_mappings:
        ed_key = fm.event_details_key
        field_ref = fm.cmore_field
        field_info = tag_info.resolve_field(field_ref)
        if field_info is None:
            logger.warning(
                "CMORE tag %r has no field %r; skipping event_details key %r.",
                tag_info.name,
                field_ref,
                ed_key,
            )
            continue
        raw_value = details.get(ed_key)
        if raw_value is None:
            continue
        for value in _resolve_field_values(field_info, fm, raw_value):
            values.append(CmoreTagValue(fieldId=field_info.id, value=value))

    # The original reporter (EarthRanger user or subject) goes into the
    # tag's "Reported by" field when it has one, so CMORE attributes the
    # event to them rather than to the integration account.
    reporter_placed = False
    reporter = _get_reported_by(event)
    if reporter is not None:
        reporter_field = _reporter_field(tag_info, mapping)
        if reporter_field is not None and any(v.fieldId == reporter_field.id for v in values):
            # A field mapping already filled this field from event_details.
            # That explicit choice wins: a second value for the same fieldId
            # would hand CMORE conflicting values, so the reporter goes into
            # the source comment instead.
            logger.info(
                "CMORE field %r (%d) already has a value from field_mappings; "
                "the reporter goes into the source comment instead.",
                reporter_field.name,
                reporter_field.id,
            )
            reporter_field = None
        if reporter_field is not None:
            value = _resolve_field_value(reporter_field, reporter)
            if value is not None:
                values.append(CmoreTagValue(fieldId=reporter_field.id, value=value))
                reporter_placed = True

    logger.info(
        "Attached CMORE tag %r (tagId=%d, typeLimiter=%s) with %d field value(s) "
        "to event (event_type=%r).",
        tag_info.name,
        tag_info.id,
        tag_info.type_limiter,
        len(values),
        event.event_type,
    )
    return CmoreEventTag(tagId=tag_info.id, values=values), reporter_placed


def _get_source_event_url(event: schemas.v2.Event) -> Optional[str]:
    """Pull the provider deep-link out of event.provider_metadata.

    Returns ``None`` if the field is missing, the dict is malformed, or the
    URL is blank. Callers should treat ``None`` as "no deep-link to render."
    """
    pm = event.provider_metadata or {}
    if not isinstance(pm, dict):
        return None
    url = pm.get("source_event_url")
    return url if isinstance(url, str) and url else None


def _get_serial_number(event: schemas.v2.Event):
    """Pull the source event's serial number out of event.provider_metadata
    (set by the EarthRanger runner). Returns None if absent/malformed."""
    pm = event.provider_metadata or {}
    if not isinstance(pm, dict):
        return None
    return pm.get("serial_number")


def _get_reported_by(event: schemas.v2.Event) -> Optional[str]:
    """The reporter's display name from event.provider_metadata (set by the
    EarthRanger runner), or None when absent or blank."""
    pm = event.provider_metadata or {}
    if not isinstance(pm, dict):
        return None
    name = pm.get("reported_by")
    return name.strip() if isinstance(name, str) and name.strip() else None


REPORTED_BY_FIELD_NAME = "reported by"


def _reporter_field(tag_info, mapping: CmoreTagMapping):
    """The CMORE field that takes the reporter: the configured
    ``reported_by_field`` when it resolves, else the tag's field named
    "Reported by" (case-insensitive), else None."""
    if mapping.reported_by_field:
        field_info = tag_info.resolve_field(mapping.reported_by_field)
        if field_info is not None:
            return field_info
        logger.warning(
            "CMORE tag %r has no field %r (reported_by_field); the reporter "
            "goes into the source comment instead.",
            tag_info.name,
            mapping.reported_by_field,
        )
        return None
    for field_info in tag_info.fields_by_id.values():
        if field_info.name.strip().lower() == REPORTED_BY_FIELD_NAME:
            return field_info
    return None


def _build_event_description(event: schemas.v2.Event) -> str:
    """Render the CMORE event description.

    The event title, with the source event's serial number appended when
    available (e.g. "Rhino Carcass (#267)"). The deep-link is NOT included
    here — it's posted as a comment after ``post_event`` (see ``_push_event``).

    Title fallback chain: title → event_type slug → "Gundi Event".
    """
    base = event.title or event.event_type or "Gundi Event"
    serial = _get_serial_number(event)
    if serial is not None:
        return f"{base} (#{serial})"
    return base


async def _push_event(
    integration: Integration,
    action_config: DeliverConfig,
    event: schemas.v2.Event,
):
    auth = _get_auth_config(integration)

    # Diagnostic: log what we received from Gundi so missing/empty
    # provider_metadata can be traced upstream (cdip-routing's gundi-core
    # version must include the field for it to flow through here).
    logger.info(
        "_push_event received: external_source_id=%r event_type=%r title=%r "
        "provider_metadata=%r",
        event.external_source_id,
        event.event_type,
        event.title,
        event.provider_metadata,
    )

    mapping = None
    if action_config.event_type_to_tag and event.event_type:
        mapping = next(
            (m for m in action_config.event_type_to_tag if m.event_type == event.event_type),
            None,
        )

    # Generated event types (action_create_er_event_types) carry the CMORE
    # tag id in their name, qualified by this integration's share group, so
    # they map by convention with no stored entry. An explicit entry above
    # always wins; another group's generated type is unmapped here.
    convention = False
    if mapping is None and event.event_type:
        generated_tag_id = parse_generated_event_type(event.event_type, auth.owner_group_id)
        if generated_tag_id is not None:
            mapping = CmoreTagMapping(event_type=event.event_type, tag=str(generated_tag_id), field_mappings=[])
            convention = True

    if mapping is None:
        # Guardrail: an event whose type has no "Event type → CMORE tag" entry
        # (or when no entries are configured at all) is NOT posted. Posting it
        # untagged let historical and unexpected events flood CMORE before any
        # mapping was set up; the skip is surfaced in the activity log instead.
        configured = [m.event_type for m in (action_config.event_type_to_tag or [])]
        serial = _get_serial_number(event)
        if event.event_type:
            title = f"No CMORE tag mapping for event type {event.event_type!r} — skipping event"
            reason = "event_type_not_mapped"
        else:
            title = "Event has no event type, so it cannot be mapped to a CMORE tag — skipping event"
            reason = "event_type_missing"
        await log_action_activity(
            integration_id=str(integration.id),
            action_id="deliver",
            title=title,
            level=LogLevel.WARNING,
            data={
                "event_type": event.event_type,
                "serial_number": serial,
                "gundi_id": str(event.gundi_id) if event.gundi_id else None,
                "configured_event_types": configured,
            },
        )
        return {"dropped": True, "reason": reason}

    async with CmoreClient(base_url=auth.base_url, token=auth.token.get_secret_value()) as client:
        tags = None
        tag, reporter_placed = await _build_event_tag(
            client, auth.base_url, str(integration.id), mapping, event, convention=convention
        )
        if tag is not None:
            tags = [tag]

        location = event.location
        cmore_event = CmoreEvent(
            description=_build_event_description(event),
            latitude=location.lat if location else None,
            longitude=location.lon if location else None,
            dateOccurred=event.recorded_at,
            uploadType=UploadType.GENERATED,
            ownerGroupId=auth.owner_group_id,
            tags=tags,
        )
        # Diagnostic: log the outbound description verbatim so it can be
        # cross-checked against what shows up in CMORE's UI.
        logger.info(
            "Posting CMORE event: description=%r",
            cmore_event.description,
        )
        response = await client.post_event(cmore_event)
        logger.info(
            "Posted CMORE event (event_type=%r, has_tag=%s): cmore_response=%r",
            event.event_type,
            tags is not None,
            response,
        )
        cmore_message_id = _extract_message_id(response)

        # Post a comment carrying the source cross-reference — the EarthRanger
        # serial number, the reporter when no tag field took it, and the
        # deep-link URL — so they surface in CMORE's event detail view (kept
        # out of the title except for the serial). Posted when we have a
        # messageId AND at least one part is present.
        source_event_url = _get_source_event_url(event)
        serial = _get_serial_number(event)
        reporter = None if reporter_placed else _get_reported_by(event)
        if cmore_message_id is not None and (source_event_url or serial is not None or reporter):
            parts = []
            if serial is not None:
                parts.append(f"EarthRanger event #{serial}")
            if reporter:
                parts.append(f"Reported by: {reporter}")
            if source_event_url:
                parts.append(f"Source: {source_event_url}")
            comment_body = " — ".join(parts)
            # Diagnostic: log the outbound comment body so it can be
            # cross-checked against what shows up in CMORE's UI.
            logger.info(
                "Posting CMORE source comment: description=%r root_message_id=%s",
                comment_body,
                cmore_message_id,
            )
            await client.post_comment(CmoreComment(
                description=comment_body,
                rootMessageId=cmore_message_id,
                uploadType=UploadType.GENERATED,
            ))
            logger.info(
                "Posted CMORE source comment (root_message_id=%s).",
                cmore_message_id,
            )
        else:
            # Explicit "we didn't post a comment" log so an absent source ref is
            # distinguishable from a posted-but-invisible one.
            logger.info(
                "Skipping CMORE source comment: source_event_url=%r serial=%r "
                "reporter=%r cmore_message_id=%r",
                source_event_url,
                serial,
                reporter,
                cmore_message_id,
            )

    # Persist the event→messageId mapping so a subsequent EventUpdate for the
    # same event can be hung off this CMORE event as a comment (GUNDI-5386).
    # Keyed by gundi_id (the event's object_id) — unique per event and present
    # on both Event and EventUpdate payloads. NOT external_source_id, which
    # identifies the source (device/provider) and is shared across every event
    # from that source, so keying on it collides (updates would route to the
    # most-recently-seen event from the same source).
    if event.gundi_id and cmore_message_id is not None:
        await state_manager.set_state(
            integration_id=str(integration.id),
            action_id="deliver",
            source_id=str(event.gundi_id),
            state={"cmore_message_id": cmore_message_id},
            ttl_seconds=CMORE_EVENT_MAPPING_TTL_SECONDS,
        )

    return {"event_posted": True, "cmore_response": response}


def _extract_message_id(post_event_response):
    """Pull the CMORE messageId out of a post_event response.

    CMORE returns ``{"messageId": <int>, ...}`` on success. Coerces to int
    here so callers can rely on an integer (or None) — guards against
    string-typed messageIds slipping into Redis state and crashing
    downstream CmoreComment construction with a ValueError.
    """
    if not isinstance(post_event_response, dict):
        return None
    raw = post_event_response.get("messageId")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.error(
            "CMORE post_event response had non-integer messageId=%r; "
            "skipping gundi_id → cmore_message_id mapping write.",
            raw,
        )
        return None


def _format_event_update_comment(changes: dict) -> Optional[str]:
    """Render a Gundi EventUpdate.changes dict as CMORE comment text.

    Per GUNDI-5386 the upstream ER runner emits one update_event per change,
    so a given changes dict carries exactly one of these keys:

    - ``notes``: list of ER note dicts. One note per emission.
    - ``status`` / ``priority`` / ``title``: the new field value.

    Returns ``None`` if the changes dict has no recognised field — caller
    should treat as a no-op (and log).
    """
    if not isinstance(changes, dict):
        return None

    notes = changes.get("notes")
    if notes and isinstance(notes, list):
        note = notes[0] or {}
        text = (note.get("text") or "").strip()
        # ER notes don't carry a top-level "author" field directly; the
        # first entry in the note's ``updates`` history is the "Created"
        # event whose user is the author. Best-effort extraction.
        author = _extract_note_author(note)
        created_at = note.get("created_at") or ""
        if author and created_at:
            return f"{author} ({created_at}): {text}".strip()
        if author:
            return f"{author}: {text}".strip()
        if created_at:
            return f"{created_at}: {text}".strip()
        return text or None

    if "status" in changes:
        return f"Status changed to {changes['status']}"
    if "priority" in changes:
        return f"Priority changed to {changes['priority']}"
    if "title" in changes:
        return f"Title changed to '{changes['title']}'"
    return None


def _extract_note_author(note: dict) -> str:
    """Best-effort: find the author from an ER note's updates history."""
    updates = note.get("updates") or []
    for entry in updates:
        user = entry.get("user") or {}
        username = user.get("username")
        if username:
            return username
    return ""


async def _push_event_update_as_comment(
    integration: Integration,
    action_config: DeliverConfig,
    event_update: schemas.v2.EventUpdate,
):
    """Forward a Gundi EventUpdate to CMORE as a comment on the original event.

    Looks up the CMORE messageId we stored at ``_push_event`` time, formats
    the changes dict as comment text, and POSTs via ``CmoreClient.post_comment``.

    A missing mapping (e.g. CMORE never received the original Event because
    of a race or a backfill ordering issue) is logged as WARNING and dropped
    rather than crashing the handler.
    """
    gundi_id = event_update.gundi_id
    if not gundi_id:
        logger.warning(
            "EventUpdate without gundi_id; cannot route to a CMORE event. Dropping."
        )
        return {"dropped": True, "reason": "missing_gundi_id"}

    state = await state_manager.get_state(
        integration_id=str(integration.id),
        action_id="deliver",
        source_id=str(gundi_id),
    )
    cmore_message_id = state.get("cmore_message_id") if state else None
    if not cmore_message_id:
        await log_action_activity(
            integration_id=str(integration.id),
            action_id="deliver",
            title="CMORE event not yet seen — skipping update",
            level=LogLevel.WARNING,
            data={"gundi_id": str(gundi_id)},
        )
        return {"dropped": True, "reason": "cmore_message_id_not_found"}

    comment_text = _format_event_update_comment(event_update.changes or {})
    if not comment_text:
        logger.info(
            "EventUpdate.changes (%r) produced no recognised comment text; skipping.",
            event_update.changes,
        )
        return {"dropped": True, "reason": "unrecognised_changes"}

    auth = _get_auth_config(integration)
    async with CmoreClient(base_url=auth.base_url, token=auth.token.get_secret_value()) as client:
        cmore_comment = CmoreComment(
            description=comment_text,
            rootMessageId=cmore_message_id,
            uploadType=UploadType.GENERATED,
        )
        response = await client.post_comment(cmore_comment)
        logger.info(
            "Posted CMORE comment (root_message_id=%s, len=%d): cmore_response=%r",
            cmore_message_id,
            len(comment_text),
            response,
        )

    return {"comment_posted": True, "cmore_message_id": cmore_message_id, "cmore_response": response}


async def _push_attachment_as_comment(
    integration: Integration,
    action_config: DeliverConfig,
    attachment: schemas.v2.Attachment,
):
    """Deliver a Gundi Attachment as a CMORE file comment on the parent event.

    ``related_to`` carries the gundi_id of the Event the file belongs to; the
    CMORE messageId stored at ``_push_event`` time tells us which CMORE event
    to hang the media comment on. The bytes live in Gundi's attachment bucket
    under ``file_path``.

    A missing event mapping raises (→ PubSub redelivery with backoff) rather
    than dropping: message ordering isn't guaranteed, so the attachment often
    just beat its parent Event through the pipeline. This intentionally
    differs from the EventUpdate path's warn-and-drop — a retried update is
    redundant next pull, a dropped photo is gone for good.
    """
    related_to = attachment.related_to
    if not related_to or str(related_to) == "None":
        logger.warning(
            "Attachment without related_to; cannot route to a CMORE event. Dropping."
        )
        return {"dropped": True, "reason": "missing_related_to"}

    state = await state_manager.get_state(
        integration_id=str(integration.id),
        action_id="deliver",
        source_id=str(related_to),
    )
    cmore_message_id = state.get("cmore_message_id") if state else None
    if not cmore_message_id:
        # Classified so the activity log shows a labeled, retryable ordering
        # wait instead of an unclassified failure with a full traceback.
        raise IntegrationDependencyNotReadyError(
            f"CMORE event for gundi_id={related_to} not delivered yet; "
            "attachment will be retried."
        )

    file_bytes = await asyncio.to_thread(download_attachment, attachment.file_path)
    if file_bytes is None:
        await log_action_activity(
            integration_id=str(integration.id),
            action_id="deliver",
            title="Attachment file not found in storage — dropping",
            level=LogLevel.ERROR,
            data={"file_path": attachment.file_path, "gundi_id": str(attachment.gundi_id)},
        )
        return {"dropped": True, "reason": "file_not_found"}

    filename = os.path.basename(attachment.file_path) or "attachment"
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    auth = _get_auth_config(integration)
    async with CmoreClient(base_url=auth.base_url, token=auth.token.get_secret_value()) as client:
        cmore_comment = CmoreComment(
            description=f"EarthRanger attachment: {filename}",
            rootMessageId=int(cmore_message_id),
            uploadType=UploadType.GENERATED,
        )
        response = await client.post_comment_with_file(
            cmore_comment,
            filename=filename,
            content=file_bytes,
            content_type=content_type,
        )
        logger.info(
            "Posted CMORE file comment (root_message_id=%s, filename=%r, %d bytes): "
            "cmore_response=%r",
            cmore_message_id,
            filename,
            len(file_bytes),
            response,
        )

    return {
        "attachment_posted": True,
        "cmore_message_id": cmore_message_id,
        "cmore_response": response,
    }



# ---------------------------------------------------------------------------
# Create EarthRanger event types from CMORE tags
# (design: docs/superpowers/specs/2026-10-23-cmore-tags-to-er-event-types-design.md)
# ---------------------------------------------------------------------------

# The EarthRanger integration type's value in Gundi (dev and prod: "earth_ranger").
ER_PROVIDER_TYPE = "earth_ranger"

# What EarthRanger enforces on the writes this action makes (verified in
# das): creating the category needs ``activity.add_eventcategory``; once the
# category exists, event types in it need the per-category permission
# ``activity.cmore_<group>_update`` (and ``_read`` to list them), which
# user/me reports under the category value with verbs add/change/view/delete;
# choices need ``choices.add_choice`` / ``change_choice``, which user/me never
# lists (only the "activity" app is reported), so those are probed on the
# endpoint. A superuser passes everything.
CATEGORY_PERMISSION_VERBS = {"change", "view"}


class ErProvider(pydantic.BaseModel):
    """The connected EarthRanger provider's site and credentials, read from
    its own Gundi auth configuration."""
    integration_id: str
    name: str = ""
    site_root: str
    token: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None


def _er_site_root(base_url: Optional[str]) -> str:
    parsed = urlparse(base_url or "")
    if not (parsed.scheme and parsed.hostname):
        raise IntegrationConfigurationError(
            "The EarthRanger provider's site URL is missing or malformed"
        )
    return f"{parsed.scheme}://{parsed.hostname}"


async def _resolve_er_provider(integration: Integration) -> ErProvider:
    """The one EarthRanger provider connected to this destination, with its
    auth config. None or several is a configuration error, not a guess."""
    async with GundiClient() as gundi:
        connections = await gundi.get_connections(
            params={"destination_id": str(integration.id), "provider_type": ER_PROVIDER_TYPE}
        )
        provider_ids = []
        for connection in connections or []:
            provider_type = getattr(connection.provider.type, "value", None)
            if provider_type != ER_PROVIDER_TYPE:
                continue
            provider_id = str(connection.provider.id)
            if provider_id not in provider_ids:
                provider_ids.append(provider_id)
        if len(provider_ids) != 1:
            raise IntegrationConfigurationError(
                "Expected exactly one connected EarthRanger provider, found "
                f"{len(provider_ids)} EarthRanger provider(s)"
            )
        er_integration = await gundi.get_integration_details(provider_ids[0])
    auth = er_integration.get_action_config("auth")
    data = dict(auth.data or {}) if auth else {}
    return ErProvider(
        integration_id=provider_ids[0],
        name=er_integration.name or "",
        site_root=_er_site_root(er_integration.base_url),
        token=data.get("token") or None,
        username=data.get("username") or None,
        password=data.get("password") or None,
    )


def _missing_er_permissions(
    me: dict,
    *,
    group: int,
    category_exists: bool,
    can_add_choices: bool,
    can_change_choices: bool,
) -> Dict[str, List[str]]:
    """Required permissions the EarthRanger user lacks, per resource (sorted
    verbs); {} when the run may proceed."""
    me = me or {}
    if me.get("is_superuser"):
        return {}
    granted = me.get("permissions") or {}
    missing: Dict[str, List[str]] = {}
    if category_exists:
        category = category_value(group)
        lacking = sorted(CATEGORY_PERMISSION_VERBS - set(granted.get(category) or []))
        if lacking:
            missing[category] = lacking
    elif "add" not in (granted.get("eventcategory") or []):
        missing["eventcategory"] = ["add"]
    choice_missing = [verb for verb, ok in (("add", can_add_choices), ("change", can_change_choices)) if not ok]
    if choice_missing:
        missing["choice"] = choice_missing
    return missing


async def _er_preflight(er: ErAdminClient, group: int) -> Tuple[dict, List[dict]]:
    """Check the EarthRanger user can do what this run needs, before any
    write. Returns the preflight report and the site's categories (fetched
    here because the required permissions depend on whether ours exists)."""
    me = await er.get_me()
    categories = await er.get_event_categories()
    category_exists = any(c.get("value") == category_value(group) for c in categories)
    missing = _missing_er_permissions(
        me,
        group=group,
        category_exists=category_exists,
        can_add_choices=await er.can_add_choices(),
        can_change_choices=await er.can_change_choices(),
    )
    username = (me or {}).get("username") or "<unknown>"
    if missing:
        detail = "; ".join(f"{resource}: {', '.join(verbs)}" for resource, verbs in sorted(missing.items()))
        raise IntegrationConfigurationError(
            f"EarthRanger user {username!r} lacks permissions: {detail}"
        )
    return {"username": username, "permissions_ok": True}, categories


def _raw_tags_by_id(raw_response: list) -> Dict[int, dict]:
    """The raw ``/v2/tags/getfull`` tag entries keyed by id. The builder
    needs the raw shape (lookups, hints, isMandatory), not TagInfo."""
    return {
        int(tag["id"]): tag
        for domain in raw_response or []
        for tag in domain.get("tags") or []
        if tag.get("id") is not None
    }


def _resolve_tag_refs(refs: List[str], raw_response: list, index: TagIndexData) -> List[dict]:
    """Each configured tag ref (id or exact name) → its raw tag entry.
    Any unknown ref fails the whole run before anything is written."""
    by_id = _raw_tags_by_id(raw_response)
    resolved: List[dict] = []
    unknown: List[str] = []
    for ref in refs:
        tag_info = index.resolve(ref)
        if tag_info is None or tag_info.id not in by_id:
            unknown.append(str(ref))
            continue
        if not any(t["id"] == tag_info.id for t in resolved):
            resolved.append(by_id[tag_info.id])
    if unknown:
        raise IntegrationConfigurationError(
            f"{len(unknown)} configured CMORE tag(s) not found on this instance"
        )
    return resolved


def _hand_mapped_event_types(integration: Integration, index: TagIndexData, group: int) -> Dict[int, List[str]]:
    """Per CMORE tag id, the event types the saved Deliver config routes to it
    by an explicit entry (sorted), read the way delivery reads them: through
    DeliverConfig, and only the first entry per event type. An entry for one
    of this group's generated types counts only when it routes that type to
    a tag other than its own (delivery lets the explicit entry win). Tag refs
    that do not resolve are ignored; an invalid Deliver config yields none."""
    deliver = integration.get_action_config("deliver")
    if not deliver or not deliver.data:
        return {}
    try:
        mappings = DeliverConfig.parse_obj(deliver.data).event_type_to_tag or []
    except pydantic.ValidationError:
        logger.warning("Saved Deliver config does not validate; skipping the hand-mapping overlap check.")
        return {}
    found: Dict[int, set] = {}
    seen_event_types = set()
    for mapping in mappings:
        if mapping.event_type in seen_event_types:
            continue  # delivery uses the first entry per event type
        seen_event_types.add(mapping.event_type)
        tag_info = index.resolve(mapping.tag)
        if tag_info is None:
            continue
        if parse_generated_event_type(mapping.event_type, group) == tag_info.id:
            continue  # the generated type mapped to its own tag is not an overlap
        found.setdefault(tag_info.id, set()).add(mapping.event_type)
    return {tag_id: sorted(types) for tag_id, types in found.items()}


def _schema_dict(schema) -> dict:
    """An event type's schema as a dict. EarthRanger's v2 listing returns it
    as a JSON string; anything unparseable reads as empty, so the type is
    treated as having no generated fields rather than failing the run. The
    parts inside are left as they came: ``merge_event_type_schema`` refuses
    what it cannot read, and the type is then skipped and reported."""
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            return {}
    return schema if isinstance(schema, dict) else {}


def _existing_generated_types(existing: List[dict], group: int, specs: List[EventTypeSpec]) -> Dict[int, ExistingType]:
    """Per CMORE tag id, the EarthRanger event type that already carries its
    id prefix, with the existing field key for each CMORE field id. Matched
    by prefix, never by slug, so renames reuse the object (Decision 6)."""
    found: Dict[int, ExistingType] = {}
    for spec in specs:
        prefix = generated_type_prefix(group, spec.cmore_tag_id)
        bare = prefix.rstrip("_")
        for et in existing or []:
            value = str(et.get("value") or "")
            if value == bare or value.startswith(prefix):
                schema = _schema_dict(et.get("schema"))
                found[spec.cmore_tag_id] = ExistingType(value=value, keys=site_field_keys(schema), schema=schema)
                break
    return found


async def _ensure_category(
    er: ErAdminClient, group: int, label: Optional[str], dry_run: bool, categories: List[dict]
) -> dict:
    value = category_value(group)
    display = ((label or "").strip() or f"CMORE group {group}")[:100]
    for category in categories:
        if category.get("value") == value:
            return {"value": value, "display": category.get("display") or display, "action": "unchanged"}
    if not dry_run:
        await er.post_event_category({"value": value, "display": display, "is_active": True})
    return {"value": value, "display": display, "action": "created"}


# EarthRanger choice lists read at the same time: enough to take a preview's
# lookups from tens of seconds to a few, few enough not to lean on the site.
_CHOICE_READS_AT_ONCE = 8
# One refused option is stepped over. This many in a row means the cause is
# the list, and a long list would otherwise be sent to the end one doomed
# request at a time.
_CHOICE_REFUSALS_BEFORE_GIVING_UP = 3


async def _apply_choices(
    er: ErAdminClient, records_by_field: Dict[str, List[dict]], dry_run: bool, counts: dict
) -> Tuple[Dict[str, List[str]], Dict[str, dict]]:
    """Create the options a field is missing; never change or deactivate the
    site's own. Returns, per field key, the site's active options that CMORE
    no longer offers, and what EarthRanger refused: a refused lookup or
    option is recorded against its field and the rest are still done, since
    the event type they belong to is already written."""
    stale_by_field: Dict[str, List[str]] = {}
    refused_by_field: Dict[str, dict] = {}

    def refused(field_key_name: str, exc: Exception) -> None:
        entry = refused_by_field.setdefault(
            field_key_name,
            {
                "error": _er_error_text(exc), "status_code": exc.response.status_code,
                "refusals": 0, "not_attempted": 0,
            },
        )
        entry["refusals"] += 1

    # The lookups are reads and overlap; the writes below keep their order.
    reading = asyncio.Semaphore(_CHOICE_READS_AT_ONCE)

    async def read(field_key_name: str):
        """The field's choices, or the refusal EarthRanger answered with."""
        async with reading:
            try:
                return await er.get_choices(field_key_name)
            except Exception as exc:
                if not _is_er_rejection(exc):
                    raise
                return exc

    existing_by_field = dict(zip(records_by_field, await asyncio.gather(*(read(k) for k in records_by_field))))
    for field_key_name, desired in records_by_field.items():
        existing = existing_by_field[field_key_name]
        if isinstance(existing, Exception):
            refused(field_key_name, existing)
            continue
        plan = plan_choice_additions(existing, desired)
        if plan.stale:
            stale_by_field[field_key_name] = plan.stale
        refused_in_a_row = 0
        for position, payload in enumerate(plan.creates):
            if not dry_run:
                try:
                    await er.post_choice(payload)
                except Exception as exc:
                    if not _is_er_rejection(exc):
                        raise
                    refused(field_key_name, exc)
                    refused_in_a_row += 1
                    if refused_in_a_row == _CHOICE_REFUSALS_BEFORE_GIVING_UP:
                        # It is the list EarthRanger will not have, not one
                        # option: the rest would be refused the same way.
                        refused_by_field[field_key_name]["not_attempted"] = len(plan.creates) - position - 1
                        break
                    continue
                refused_in_a_row = 0
            counts["created"] += 1
    return stale_by_field, refused_by_field


# The action's id, used for its activity-log entries and as the action_id of
# its state records: per generated event type, the CMORE field ids it was
# built with, so a re-run can tell a field the reserve deleted (known,
# missing: stays deleted) from a field new in CMORE (unknown: added).
CREATE_ER_EVENT_TYPES_ACTION_ID = "create_er_event_types"

# How much of an EarthRanger error response goes into the logs: enough for a
# validation message, not a whole HTML error page.
_ER_ERROR_BODY_LIMIT = 2000
# Bad request, payload too large, unprocessable.
_ER_PAYLOAD_REJECTION_STATUSES = frozenset({400, 413, 422})


def _er_error_text(exc: Exception) -> str:
    """The exception with EarthRanger's response body, which is where it says
    why (httpx's own message carries only the status line and URL)."""
    # Masked as the runner masks its own failure events: this text goes to
    # the activity log, which the portal shows, and httpx names the full
    # request URL in its message.
    text = redact_text(f"{type(exc).__name__}: {exc}")
    body = (getattr(getattr(exc, "response", None), "text", "") or "").strip()
    if body:
        text += f" | EarthRanger said: {redact_body(body)[:_ER_ERROR_BODY_LIMIT]}"
    return text


def _is_er_rejection(exc: Exception) -> bool:
    """EarthRanger's verdict on one payload, as opposed to a problem with the
    site or our access to it, which the next request would meet as well.
    Only the statuses that say "this body": a 404 or 405 is a missing
    endpoint, a 409 a conflict the runner treats as "try again later", and
    401/403 are about who is asking."""
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    return status_code in _ER_PAYLOAD_REJECTION_STATUSES

def _field_record_key(site_root: str, type_value: str) -> str:
    """The record is about one type on one site: reconnecting the
    destination to another site must not read this site's record."""
    return f"{site_root}|{type_value}"


# Two runs must never work on one integration side by side: both would read
# a choice list before either wrote, and each create the same options. Two
# leases in the state store keep them apart, each held under its owner's
# name so nobody can give up one that is not theirs.
#
# "run-queued" belongs to a run (its run_id) from the moment the portal's
# request queues it until the run is over, so a second click queues nothing.
# A failure PubSub will retry does not end the run: the message comes back.
#
# "run-in-progress" belongs to one attempt at the work. Every delivery takes
# it before touching anything, whatever the first lease says, because
# deliveries can overlap without a second click: PubSub redelivers, may
# deliver twice, and the first lease can expire while a message waits.
_RUN_QUEUED_SOURCE_ID = "run-queued"
_RUN_IN_PROGRESS_SOURCE_ID = "run-in-progress"
# Longer than an attempt can last, so only a dead holder's lease expires.
_ATTEMPT_LEASE_SECONDS = settings.MAX_ACTION_EXECUTION_TIME + 60
# A run that keeps being redelivered outlives one attempt.
_QUEUED_LEASE_SECONDS = settings.MAX_ACTION_EXECUTION_TIME * 2


@action_title("Create EarthRanger event types")
@activity_logger()
async def action_create_er_event_types(
    integration: Integration, action_config: CreateErEventTypesConfig
) -> dict:
    """Create or update one EarthRanger event type (and choice lists) per
    selected CMORE tag, on the EarthRanger provider connected to this
    destination. Generated types are delivered by naming convention, so
    they need no event_type_to_tag entry. Every step is idempotent; a run
    that fails part-way can simply be re-run.

    A preview runs in the caller's request. A real run does not: the portal's
    request is cut off after 60 s and a first run can take minutes, and the
    service only has CPU while a request is open, so the work cannot simply
    carry on after answering. The run is handed to the runner's commands
    topic instead, which delivers it back as a request of its own (with a
    ``run_id``), and the caller is told to watch the activity log."""
    if ephemeral_run.get():
        raise IntegrationConfigurationError(
            "This action writes to EarthRanger and only runs on a saved integration"
        )
    if action_config.dry_run:
        return await _create_er_event_types(integration, action_config)
    if action_config.run_id:
        return await _run_queued_er_event_types(integration, action_config)
    return await _queue_er_event_types_run(integration, action_config)


def _run_lease(integration: Integration, source_id: str, owner: str) -> dict:
    return dict(
        integration_id=str(integration.id), action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
        source_id=source_id, owner=owner,
    )


async def _queue_er_event_types_run(integration: Integration, action_config: CreateErEventTypesConfig) -> dict:
    run_id = uuid.uuid4().hex
    queued = _run_lease(integration, _RUN_QUEUED_SOURCE_ID, run_id)
    if not await state_manager.acquire_lease(**queued, ttl_seconds=_QUEUED_LEASE_SECONDS):
        return {
            "status": "already_running",
            "message": (
                "A run for this integration is already in progress. Its result will appear in the "
                "activity log; start another once it has finished."
            ),
        }
    try:
        await trigger_action(
            integration_id=str(integration.id),
            action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
            config=action_config.copy(update={"run_id": run_id}),
        )
    except Exception:
        await state_manager.release_lease(**queued)
        raise
    await log_action_activity(
        integration_id=str(integration.id),
        action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
        title=f"Started creating EarthRanger event types for {len(action_config.tags)} CMORE tags",
        level=LogLevel.INFO,
        data={"tags": action_config.tags},
    )
    return {
        "status": "started",
        "message": (
            "Creating the event types has started and can take a few minutes. "
            "The result will appear in this integration's activity log."
        ),
    }


async def _run_queued_er_event_types(integration: Integration, action_config: CreateErEventTypesConfig) -> dict:
    """One delivery of a queued run: do the work under an attempt lease."""
    attempt = _run_lease(integration, _RUN_IN_PROGRESS_SOURCE_ID, uuid.uuid4().hex)
    if not await state_manager.acquire_lease(**attempt, ttl_seconds=_ATTEMPT_LEASE_SECONDS):
        raise ErEventTypesRunBusyError(
            "Another run is still creating event types for this integration; this one will start when it is done"
        )
    # Over unless the failure is one PubSub retries. A cancellation (the
    # runner's execution limit) is retried as well, and leaves this False.
    run_is_over = False
    try:
        result = await _create_er_event_types(integration, action_config)
        run_is_over = True
        return result
    except Exception as exc:
        run_is_over = not is_retryable_failure(exc)
        raise
    finally:
        await state_manager.release_lease(**attempt)
        if run_is_over:
            await state_manager.release_lease(
                **_run_lease(integration, _RUN_QUEUED_SOURCE_ID, action_config.run_id)
            )


async def _create_er_event_types(integration: Integration, action_config: CreateErEventTypesConfig) -> dict:
    auth = _get_auth_config(integration)
    group = int(auth.owner_group_id)
    dry_run = action_config.dry_run

    async with CmoreClient(base_url=auth.base_url, token=auth.token.get_secret_value()) as cmore:
        raw_response = await cmore.get_tags()
    tag_index_data = _build_index(raw_response)
    raw_tags = _resolve_tag_refs(action_config.tags, raw_response, tag_index_data)
    specs = [build_event_type_spec(raw, group) for raw in raw_tags]
    # Tags already mapped from a hand-built ER type are still generated; the
    # result names the existing types so the operator can decide which one
    # rangers should use, and the activity log warns when a second type appears.
    hand_mapped = _hand_mapped_event_types(integration, tag_index_data, group)

    provider = await _resolve_er_provider(integration)
    async with ErAdminClient(
        provider.site_root, token=provider.token, username=provider.username, password=provider.password
    ) as er:
        preflight, categories = await _er_preflight(er, group)
        existing = _existing_generated_types(await er.get_event_types(), group, specs)
        category = await _ensure_category(er, group, action_config.share_group_label, dry_run, categories)

        counts = {"created": 0}
        reported: List[dict] = []
        for spec in specs:
            prior = existing.get(spec.cmore_tag_id)
            existing_keys = prior.keys if prior else {}
            type_value = prior.value if prior else spec.value
            # Until the type itself is written a refusal is about the type;
            # after that it can only be about something that hangs off it.
            type_written = False
            try:
                if prior:
                    # Re-run: the site's type is the reserve's. Keep every edit
                    # (titles, hidden fields, sections, their own fields, the
                    # name) and add only the CMORE fields it has never had.
                    record = await state_manager.get_state(
                        integration_id=str(integration.id), action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                        source_id=_field_record_key(provider.site_root, type_value),
                    )
                    # A record of no fields (a tag with none supported when
                    # the type was made) is still a record.
                    known = set(record["field_ids"] or []) if "field_ids" in record else None
                    if known is None:
                        # A type from before records existed, or state that
                        # was lost: the site's fields are all we know, so a
                        # field the reserve deleted comes back once.
                        await log_action_activity(
                            integration_id=str(integration.id),
                            action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                            title=f"{type_value} has no record of its generated fields; trusting the site's",
                            level=LogLevel.WARNING,
                            data={"event_type": type_value, "known_field_ids": sorted(existing_keys)},
                        )
                    try:
                        merge = merge_event_type_schema(spec, prior.schema, existing_keys, known)
                    except SiteSchemaUnreadable:
                        merge = None
                    known = known if known is not None else set(existing_keys)
                else:
                    known, merge = set(), None
                if prior and merge is None:
                    # No readable form: every CMORE field would look new and
                    # the update would replace the reserve's whole form.
                    await log_action_activity(
                        integration_id=str(integration.id),
                        action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                        title=f"Skipped {type_value}: its form in EarthRanger could not be merged onto",
                        level=LogLevel.WARNING,
                        data={"event_type": type_value},
                    )
                    reported.append({
                        "value": type_value, "display": spec.display, "action": "skipped_schema_unreadable",
                        "fields": len(spec.fields), "added_fields": [], "removed_by_site": [], "stale_options": {},
                        "choices_rejected": {},
                        "skipped": [f.dict() for f in spec.skipped],
                        "shallow_fields": [f.dict() for f in spec.shallow_fields],
                        "mapped_by_hand": hand_mapped.get(spec.cmore_tag_id, []),
                    })
                    continue
                if merge is not None:
                    added, removed_by_site = merge.added, merge.removed_by_site
                    if added and not dry_run:
                        await er.patch_event_type(type_value, {"schema": merge.schema})
                    action = "updated" if added else "unchanged"
                else:
                    payload = build_event_type_payload(spec)
                    added, removed_by_site = list(spec.fields), []
                    action = "created"
                    if not dry_run:
                        await er.post_event_type(payload)
                        # Warn right after the second type appears: a later
                        # failure (its choices, the next tag) would skip an
                        # end-of-run warning, and the retry sees the type as
                        # existing and never warns.
                        if hand_mapped.get(spec.cmore_tag_id):
                            await log_action_activity(
                                integration_id=str(integration.id),
                                action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                                title=(
                                    f"{spec.display} is already mapped from "
                                    f"{', '.join(hand_mapped[spec.cmore_tag_id])}; rangers will see both types"
                                ),
                                level=LogLevel.WARNING,
                                data={"event_type": type_value, "mapped_by_hand": hand_mapped[spec.cmore_tag_id]},
                            )
                type_written = True
                if not dry_run:
                    # Recorded as soon as the fields exist, before the
                    # choices: a choice failure must not leave new fields
                    # unrecorded, or a retry would re-add one the reserve
                    # had deleted meanwhile. Fields CMORE has dropped stay
                    # on record for the same reason.
                    await state_manager.set_state(
                        integration_id=str(integration.id), action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                        source_id=_field_record_key(provider.site_root, type_value),
                        state={"field_ids": sorted(known | {f.cmore_field_id for f in spec.fields})},
                    )
                records = build_choice_records(spec, existing_keys)
                for f in removed_by_site:  # not on the site, so never under a site key
                    records.pop(f.key, None)
                # A generated field CMORE no longer has keeps its dropdown on
                # the site; nothing it offers delivers, so audit it with no
                # desired options and every active one shows as stale.
                spec_ids = {f.cmore_field_id for f in spec.fields}
                for field_id, key in existing_keys.items():
                    if field_id not in spec_ids:
                        records.setdefault(key, [])
                stale_options, choices_rejected = await _apply_choices(er, records, dry_run, counts)
                if choices_rejected:
                    logger.error("EarthRanger refused choice options for %s: %s", type_value, choices_rejected)
                    await log_action_activity(
                        integration_id=str(integration.id),
                        action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                        title=f"EarthRanger refused choice options for {spec.display}",
                        level=LogLevel.ERROR,
                        data={
                            "earthranger_site": provider.site_root, "event_type": type_value,
                            "choices_rejected": choices_rejected,
                        },
                    )
            except Exception as exc:
                error_text = _er_error_text(exc)
                if _is_er_rejection(exc) and not type_written:
                    # EarthRanger refused this type, not the run: the types
                    # after it are still written, and the run fails at the
                    # end naming every type that was refused.
                    logger.error("EarthRanger rejected event type %s: %s", type_value, error_text)
                    await log_action_activity(
                        integration_id=str(integration.id),
                        action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                        title=f"EarthRanger rejected {spec.display}",
                        level=LogLevel.ERROR,
                        data={"earthranger_site": provider.site_root, "event_type": type_value, "error": error_text},
                    )
                    reported.append({
                        "value": type_value, "display": spec.display, "action": "rejected", "error": error_text,
                        "status_code": exc.response.status_code,
                        "fields": len(spec.fields), "added_fields": [], "removed_by_site": [], "stale_options": {},
                        "choices_rejected": {},
                        "skipped": [f.dict() for f in spec.skipped],
                        "shallow_fields": [f.dict() for f in spec.shallow_fields],
                        "mapped_by_hand": hand_mapped.get(spec.cmore_tag_id, []),
                    })
                    continue
                # Every step is idempotent, so a re-run finishes the rest; the
                # operator still needs to see how far this run got.
                logger.error("Creating EarthRanger event types stopped at %s: %s", type_value, error_text)
                await log_action_activity(
                    integration_id=str(integration.id),
                    action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                    title=f"Creating EarthRanger event types stopped at {spec.display}",
                    level=LogLevel.ERROR,
                    data={
                        "earthranger_site": provider.site_root,
                        "category": category,
                        "event_types_completed": reported,
                        "failed_event_type": type_value,
                        "choices": counts,
                        "error": error_text,
                    },
                )
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code == 403:
                    raise IntegrationConfigurationError(
                        f"EarthRanger refused a write (HTTP 403): user {preflight['username']!r} lacks a "
                        "permission the preflight could not see; grant it and run again"
                    ) from exc
                raise
            reported.append({
                "value": type_value,
                "display": spec.display,
                "action": action,
                "fields": len(spec.fields),
                "added_fields": [f.label for f in added],
                "removed_by_site": [f.label for f in removed_by_site],
                "stale_options": stale_options,
                "choices_rejected": choices_rejected,
                "skipped": [f.dict() for f in spec.skipped],
                "shallow_fields": [f.dict() for f in spec.shallow_fields],
                "mapped_by_hand": hand_mapped.get(spec.cmore_tag_id, []),
            })

    result = {
        "earthranger": {"site": provider.site_root, **preflight},
        "category": category,
        "event_types": reported,
        "choices": counts,
        "dry_run": dry_run,
    }
    rejected = [et for et in reported if et["action"] == "rejected"]
    completed = [et for et in reported if et["action"] != "rejected"]
    choices_refused = [et for et in completed if et.get("choices_rejected")]
    problems = rejected + choices_refused
    await log_action_activity(
        integration_id=str(integration.id),
        action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
        title=("Previewed" if dry_run else "Created") + " EarthRanger event types from CMORE tags",
        level=LogLevel.WARNING if problems else LogLevel.INFO,
        data={
            "earthranger_site": provider.site_root,
            "category": category["value"],
            "event_types": len(reported),
            "rejected": [et["value"] for et in rejected],
            "choices_rejected": [et["value"] for et in choices_refused],
            "choices": counts,
            "dry_run": dry_run,
            # A run that ends in an error returns no result, so this entry
            # is the only record of what each type came to.
            **({"event_types_completed": completed} if problems else {}),
        },
    )
    for et in reported:
        if et["skipped"]:
            await log_action_activity(
                integration_id=str(integration.id),
                action_id=CREATE_ER_EVENT_TYPES_ACTION_ID,
                title=f"Fields skipped on {et['display']}",
                level=LogLevel.WARNING,
                data={"event_type": et["value"], "skipped": et["skipped"], "shallow_fields": et["shallow_fields"]},
            )
    # A preview only reads: what it could not read is in its report, and
    # there is nothing half-done to fail over.
    if problems and not dry_run:
        said = []
        if rejected:
            said.append(
                f"EarthRanger rejected {len(rejected)} of {len(reported)} event types. "
                + " ".join(f"{et['display']}: {et['error']}" for et in rejected)
            )
        if choices_refused:
            said.append(
                "EarthRanger refused choice options for: "
                + " ".join(
                    f"{et['display']} ("
                    + "; ".join(f"{key}: {r['error']}" for key, r in et["choices_rejected"].items())
                    + ")"
                    for et in choices_refused
                )
            )
        said.append(
            "Written: " + (", ".join(f"{et['display']} ({et['action']})" for et in completed) or "none") + "."
        )
        first = rejected[0] if rejected else next(iter(choices_refused[0]["choices_rejected"].values()))
        raise ErEventTypesRejectedError(
            " ".join(said),
            # Carries EarthRanger's own (permanent) status, so the runner
            # does not judge the failure worth redelivering: the same payload
            # would be refused again on every attempt.
            status_code=first["status_code"],
        )
    return result


@activity_logger()
async def action_deliver(
    integration: Integration,
    action_config: DeliverConfig,
    data: GundiDelivery,
    metadata: dict,
):
    """Single handler for generic-model delivery to C-more.

    Receives any Gundi payload type via the GundiDelivery envelope, applies
    any RouteConfiguration transformations, then dispatches by payload type.
    Unsupported payload types are logged and dropped.
    """
    payload = apply_transformations(
        data.payload,
        data.route_configuration,
        provider_id=data.provider.provider_id,
        destination_id=str(integration.id),
    )

    if isinstance(payload, schemas.v2.Observation):
        # trackSourceType identifies the equipment/source system in C-more
        # (e.g. "telonics"); the provider type slug is the closest Gundi analogue.
        return await _push_observation(
            integration,
            action_config,
            payload,
            metadata,
            track_source_type=data.provider.provider_type,
        )

    if isinstance(payload, schemas.v2.Event):
        return await _push_event(integration, action_config, payload)

    if isinstance(payload, schemas.v2.EventUpdate):
        # ER → CMORE comment forwarding (GUNDI-5386). One EventUpdate from
        # the ER runner per logical change; one CMORE comment per EventUpdate.
        return await _push_event_update_as_comment(integration, action_config, payload)

    if isinstance(payload, schemas.v2.Attachment):
        # ER event photos/files → CMORE media comments on the mapped event.
        return await _push_attachment_as_comment(integration, action_config, payload)

    # Graceful drop for TextMessage (no CMORE analogue yet).
    payload_type = type(payload).__name__
    await log_action_activity(
        integration_id=str(integration.id),
        action_id="deliver",
        title=f"C-more does not handle {payload_type}; dropping.",
        level=LogLevel.INFO,
        data={**metadata, "payload_type": payload_type},
    )
    return {"dropped": True, "payload_type": payload_type}
