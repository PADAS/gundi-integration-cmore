"""Tests for action_create_er_event_types: provider lookup, permissions
preflight, and (Task 7) building and writing EarthRanger event types."""

import json
import pathlib
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from gundi_core.schemas.v2 import Integration

from app.actions.configurations import CreateErEventTypesConfig
from app.actions.handlers import action_create_er_event_types
from app.actions.tests.test_handlers import _integration_dict
from app.services.errors import IntegrationConfigurationError

FIXTURE = pathlib.Path(__file__).parent.parent.parent / "datasource" / "tests" / "fixtures" / "cmore_tags_sample.json"
RAW_TAGS = json.loads(FIXTURE.read_text())

def _worker_config(**kwargs) -> CreateErEventTypesConfig:
    """The config the runner's own queue delivers: the run does the work in
    this request. What the portal sends (no ``run_id``) only hands a real
    run to that queue; see the hand-off tests at the end of this file."""
    return CreateErEventTypesConfig(**{"run_id": "run-1", **kwargs})


ER_INTEGRATION_ID = "11111111-1111-1111-1111-111111111111"
# What user/me reports for a user who may create the category (and therefore
# gets its per-category permission set). EarthRanger never reports choice
# permissions there: the choices app is filtered out of user/me.
FULL_PERMISSIONS = {
    "eventcategory": ["view", "add", "change"],
    "eventtype": ["view", "add", "change"],
}
CATEGORY_PERMISSIONS = {"cmore_7932": ["view", "add", "change", "delete"]}


@pytest.fixture
def integration():
    return Integration.parse_obj(_integration_dict("99999999-9999-9999-9999-999999999999"))


def _er_integration(auth_data: dict, base_url: str = "https://site.pamdas.org/") -> Integration:
    data = _integration_dict(ER_INTEGRATION_ID)
    data["name"] = "Lapalala EarthRanger"
    data["base_url"] = base_url
    data["type"]["value"] = "earth_ranger"
    data["configurations"][0]["data"] = auth_data
    return Integration.parse_obj(data)


def _connection(provider_id: str = ER_INTEGRATION_ID) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "provider": {"id": provider_id, "name": "Lapalala EarthRanger", "type": {"id": str(uuid.uuid4()), "name": "EarthRanger", "value": "earth_ranger"}},
        "destinations": [],
        "routing_rules": [],
        "default_route": None,
        "owner": {"id": str(uuid.uuid4()), "name": "Org"},
        "status": "healthy",
    }


@pytest.fixture
def mock_gundi(mocker):
    """Patch GundiClient in handlers: one ER provider with token auth by default."""
    from gundi_core.schemas.v2 import Connection

    gundi = MagicMock()
    gundi.get_connections = AsyncMock(return_value=[Connection.parse_obj(_connection())])
    gundi.get_integration_details = AsyncMock(
        return_value=_er_integration({"authentication_type": "token", "token": "er-token"})
    )
    client_cls = MagicMock()
    client_cls.return_value.__aenter__ = AsyncMock(return_value=gundi)
    client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mocker.patch("app.actions.handlers.GundiClient", client_cls)
    gundi.cls = client_cls
    return gundi


@pytest.fixture
def mock_er_admin(mocker):
    """Patch ErAdminClient in handlers; full permissions, empty site by default."""
    er = MagicMock()
    er.get_me = AsyncMock(return_value={"username": "ingest", "permissions": dict(FULL_PERMISSIONS)})
    er.get_event_categories = AsyncMock(return_value=[])
    er.get_event_types = AsyncMock(return_value=[])
    er.get_choices = AsyncMock(return_value=[])
    er.post_event_category = AsyncMock(return_value={})
    er.post_event_type = AsyncMock(return_value={})
    er.patch_event_type = AsyncMock(return_value={})
    er.post_choice = AsyncMock(return_value={})
    er.patch_choice = AsyncMock(return_value={})
    er.can_add_choices = AsyncMock(return_value=True)
    er.can_change_choices = AsyncMock(return_value=True)
    client_cls = MagicMock()
    client_cls.return_value.__aenter__ = AsyncMock(return_value=er)
    client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mocker.patch("app.actions.handlers.ErAdminClient", client_cls)
    er.cls = client_cls
    return er


@pytest.fixture(autouse=True)
def mock_state(mocker):
    """The record of the CMORE fields each generated type was built with."""
    state = MagicMock()
    state.get_state = AsyncMock(return_value={})
    state.set_state = AsyncMock()
    state.acquire_lease = AsyncMock(return_value=True)
    state.release_lease = AsyncMock(return_value=True)
    mocker.patch("app.actions.handlers.state_manager", state)
    return state


@pytest.fixture
def mock_cmore(mocker):
    instance = MagicMock()
    instance.get_tags = AsyncMock(return_value=RAW_TAGS)
    client_cls = MagicMock()
    client_cls.return_value.__aenter__ = AsyncMock(return_value=instance)
    client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    mocker.patch("app.actions.handlers.CmoreClient", client_cls)
    return instance


@pytest.fixture
def activity_log(mocker):
    # The @activity_logger decorator publishes start/complete/error events to
    # PubSub; neutralise it like test_handlers does, then capture the
    # handler's own log_action_activity calls.
    mocker.patch("app.services.activity_logger.publish_event", AsyncMock(return_value=None))
    return mocker.patch("app.actions.handlers.log_action_activity", AsyncMock())


def _write_calls(er) -> int:
    return sum(
        m.await_count
        for m in (er.post_event_category, er.post_event_type, er.patch_event_type, er.post_choice, er.patch_choice)
    )


# ----- Task 6: provider resolution and preflight -----


def test_action_is_discoverable():
    from app.actions.core import discover_actions

    handlers = discover_actions(module_name="app.actions.handlers", prefix="action_")
    assert handlers["create_er_event_types"][1] is CreateErEventTypesConfig


@pytest.mark.asyncio
async def test_refuses_ephemeral_runs(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    from app.services.activity_logger import ephemeral_run

    token = ephemeral_run.set(True)
    try:
        with pytest.raises(IntegrationConfigurationError, match="saved integration"):
            await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    finally:
        ephemeral_run.reset(token)
    mock_gundi.cls.assert_not_called()


@pytest.mark.asyncio
async def test_resolves_the_single_connected_er_provider(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    mock_gundi.get_connections.assert_awaited_once_with(
        params={"destination_id": str(integration.id), "provider_type": "earth_ranger"}
    )
    mock_gundi.get_integration_details.assert_awaited_once_with(ER_INTEGRATION_ID)
    kwargs = mock_er_admin.cls.call_args.kwargs
    assert mock_er_admin.cls.call_args.args == ("https://site.pamdas.org",)
    assert kwargs["token"] == "er-token" and kwargs["username"] is None and kwargs["password"] is None


@pytest.mark.asyncio
async def test_ignores_non_earthranger_providers_the_server_returns(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """Defence in depth over the server-side provider_type filter: a dev CMORE
    destination is fed by EarthRanger, inReach and API-push providers, and a
    filter the server ignores must not pick another provider's credentials."""
    from gundi_core.schemas.v2 import Connection

    other = _connection(str(uuid.uuid4()))
    other["provider"]["type"]["value"] = "inreach"
    mock_gundi.get_connections.return_value = [Connection.parse_obj(other), Connection.parse_obj(_connection())]
    await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    mock_gundi.get_integration_details.assert_awaited_once_with(ER_INTEGRATION_ID)


@pytest.mark.asyncio
async def test_fails_with_no_provider(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    mock_gundi.get_connections.return_value = []
    with pytest.raises(IntegrationConfigurationError, match="found 0 EarthRanger provider"):
        await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    mock_er_admin.cls.assert_not_called()


@pytest.mark.asyncio
async def test_fails_with_two_providers(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    from gundi_core.schemas.v2 import Connection

    mock_gundi.get_connections.return_value = [
        Connection.parse_obj(_connection()),
        Connection.parse_obj(_connection(str(uuid.uuid4()))),
    ]
    with pytest.raises(IntegrationConfigurationError, match="found 2 EarthRanger provider"):
        await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))


@pytest.mark.asyncio
async def test_username_password_provider_is_passed_through(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    mock_gundi.get_integration_details.return_value = _er_integration(
        {"authentication_type": "username_password", "username": "u", "password": "p"}
    )
    await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    kwargs = mock_er_admin.cls.call_args.kwargs
    assert kwargs["username"] == "u" and kwargs["password"] == "p" and kwargs["token"] is None


@pytest.mark.asyncio
async def test_malformed_provider_url_is_a_configuration_error(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    mock_gundi.get_integration_details.return_value = _er_integration(
        {"authentication_type": "token", "token": "t"}, base_url="site.pamdas.org"
    )
    with pytest.raises(IntegrationConfigurationError, match="site URL"):
        await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))


@pytest.mark.asyncio
async def test_missing_category_add_permission_fails_before_any_write(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """No category yet: creating it needs activity.add_eventcategory."""
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": {"eventtype": ["view"]}}
    with pytest.raises(IntegrationConfigurationError) as exc:
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    message = str(exc.value)
    assert "'ingest'" in message and "eventcategory: add" in message
    assert _write_calls(mock_er_admin) == 0


@pytest.mark.asyncio
async def test_existing_category_requires_its_per_category_permissions(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """Once the category exists, EarthRanger enforces activity.cmore_<group>_update
    (and read, to list the types), not the model permissions."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "Old"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": {"eventcategory": ["add"]}}
    with pytest.raises(IntegrationConfigurationError, match="cmore_7932: change, view"):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert _write_calls(mock_er_admin) == 0

    # With the category permissions, no model permission is needed at all.
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert result["earthranger"]["permissions_ok"] is True


@pytest.mark.asyncio
async def test_superuser_passes_the_preflight_without_listed_permissions(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    mock_er_admin.get_me.return_value = {"username": "admin", "is_superuser": True, "permissions": {}}
    mock_er_admin.can_add_choices.return_value = False
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert result["earthranger"] == {"site": "https://site.pamdas.org", "username": "admin", "permissions_ok": True}


@pytest.mark.asyncio
async def test_choice_permissions_are_probed_not_read_from_user_me(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """user/me never lists the choices app, so the preflight probes the
    endpoint instead; a 403 there is reported like any other missing permission."""
    mock_er_admin.can_add_choices.return_value = False
    mock_er_admin.can_change_choices.return_value = False
    with pytest.raises(IntegrationConfigurationError, match="choice: add, change"):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert _write_calls(mock_er_admin) == 0


@pytest.mark.asyncio
async def test_a_403_on_a_write_becomes_a_configuration_error_with_the_partial_result(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    import httpx
    from gundi_core.schemas.v2 import LogLevel

    request = httpx.Request("POST", "https://site.pamdas.org/api/v1.0/choices/")
    mock_er_admin.post_choice.side_effect = httpx.HTTPStatusError(
        "forbidden", request=request, response=httpx.Response(403, request=request)
    )
    with pytest.raises(IntegrationConfigurationError, match="HTTP 403"):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    partial = next(c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.ERROR)
    assert partial.kwargs["data"]["failed_event_type"] == "cmore_7932_20_evidence_of_poacher"
    assert partial.kwargs["data"]["event_types_completed"] == []
    assert partial.kwargs["data"]["category"]["action"] == "created"


@pytest.mark.asyncio
async def test_other_write_failures_log_the_partial_result_and_propagate(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    import httpx
    from gundi_core.schemas.v2 import LogLevel

    request = httpx.Request("POST", "https://site.pamdas.org/api/v2.0/activity/eventtypes/")
    mock_er_admin.post_event_type.side_effect = [
        {},  # first tag is written
        httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request)),
    ]
    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43"]))
    partial = next(c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.ERROR)
    assert [et["value"] for et in partial.kwargs["data"]["event_types_completed"]] == ["cmore_7932_20_evidence_of_poacher"]
    assert partial.kwargs["data"]["failed_event_type"] == "cmore_7932_43_poached_animal"


@pytest.mark.asyncio
async def test_preflight_passes_and_reports(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert result["earthranger"] == {"site": "https://site.pamdas.org", "username": "ingest", "permissions_ok": True}
    assert result["dry_run"] is True


def test_missing_er_permissions_pure():
    from app.actions.handlers import _missing_er_permissions

    ok = {"username": "u", "permissions": dict(FULL_PERMISSIONS)}
    assert _missing_er_permissions(ok, group=7932, category_exists=False, can_add_choices=True, can_change_choices=True) == {}
    assert _missing_er_permissions({"permissions": {}}, group=7932, category_exists=False, can_add_choices=False, can_change_choices=False) == {
        "choice": ["add", "change"],
        "eventcategory": ["add"],
    }
    assert _missing_er_permissions({"permissions": {"cmore_7932": ["view"]}}, group=7932, category_exists=True, can_add_choices=True, can_change_choices=True) == {
        "cmore_7932": ["change"],
    }
    assert _missing_er_permissions({"is_superuser": True}, group=7932, category_exists=True, can_add_choices=False, can_change_choices=False) == {}
    assert _missing_er_permissions({}, group=1, category_exists=False, can_add_choices=True, can_change_choices=True) == {"eventcategory": ["add"]}


# ----- Task 7: build, reconcile and write -----

EVIDENCE_TYPE_OPTION_COUNT = 22


def _existing_type(value="cmore_7932_20_old_name", keys=("f261_old_key",)):
    return {
        "value": value,
        "display": "Old display",
        "category": "cmore_7932",
        "is_active": True,
        "schema": {"json": {"properties": {k: {"type": "string"} for k in keys}}, "ui": {}},
    }


@pytest.mark.asyncio
async def test_unknown_tag_ref_fails_before_any_write(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    with pytest.raises(IntegrationConfigurationError, match="not found"):
        await action_create_er_event_types(integration, _worker_config(tags=["No Such Tag"]))
    assert _write_calls(mock_er_admin) == 0


@pytest.mark.asyncio
async def test_dry_run_builds_but_writes_nothing(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert result["dry_run"] is True
    assert result["category"] == {"value": "cmore_7932", "display": "CMORE group 7932", "action": "created"}
    et = result["event_types"][0]
    assert et["value"] == "cmore_7932_20_evidence_of_poacher" and et["action"] == "created"
    assert et["fields"] == 5  # six CMORE fields minus Reported By
    assert result["choices"] == {"created": EVIDENCE_TYPE_OPTION_COUNT}
    assert _write_calls(mock_er_admin) == 0


@pytest.mark.asyncio
async def test_first_run_creates_category_type_and_choices(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    mock_er_admin.post_event_category.assert_awaited_once_with(
        {"value": "cmore_7932", "display": "CMORE group 7932", "is_active": True}
    )
    payload = mock_er_admin.post_event_type.await_args.args[0]
    assert payload["value"] == "cmore_7932_20_evidence_of_poacher" and payload["category"] == "cmore_7932"
    assert "f261_evidence_type" in payload["schema"]["json"]["properties"]
    assert mock_er_admin.post_choice.await_count == EVIDENCE_TYPE_OPTION_COUNT
    assert all(c.args[0]["field"] == "f261_evidence_type" for c in mock_er_admin.post_choice.await_args_list)
    mock_er_admin.patch_event_type.assert_not_awaited()
    assert result["category"]["action"] == "created"
    assert result["choices"] == {"created": EVIDENCE_TYPE_OPTION_COUNT}


@pytest.mark.asyncio
async def test_share_group_label_names_the_category(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    await action_create_er_event_types(
        integration, _worker_config(tags=["20"], share_group_label="Lapalala CMORE")
    )
    assert mock_er_admin.post_event_category.await_args.args[0]["display"] == "Lapalala CMORE"


@pytest.mark.asyncio
async def test_second_run_keeps_the_existing_field_and_adds_the_new_ones(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """A type made before field records existed: what is on the site is the
    known set, its field stays as the site has it, the CMORE fields it lacks
    are added, and only the schema is sent (name, category, active state
    are the reserve's)."""
    from app.datasource.er_event_types import slugify

    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    mock_er_admin.get_event_types.return_value = [_existing_type(), {"value": "rhino_carcass", "schema": {}}]
    tag = next(t for t in RAW_TAGS[0]["tags"] if t["id"] == 20)
    field = next(f for f in tag["fields"] if f["id"] == 261)
    mock_er_admin.get_choices.return_value = [
        {"id": str(i), "value": slugify(lk["value"]), "display": lk["value"], "is_active": True, "ordernum": lk["order"]}
        for i, lk in enumerate(field["lookups"])
    ]
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    mock_er_admin.post_event_type.assert_not_awaited()
    value, payload = mock_er_admin.patch_event_type.await_args.args
    assert value == "cmore_7932_20_old_name"
    assert set(payload) == {"schema"}
    props = payload["schema"]["json"]["properties"]
    assert props["f261_old_key"] == {"type": "string"}  # untouched
    assert "f261_evidence_type" not in props
    assert {"f262_cas_number", "f263_evidence_bag_no", "f264_number_of_snares_found", "f265_sap_13"} <= set(props)
    mock_er_admin.get_choices.assert_awaited_once_with("f261_old_key")
    assert mock_er_admin.post_choice.await_count == 0 and mock_er_admin.patch_choice.await_count == 0
    et = result["event_types"][0]
    assert et["action"] == "updated"
    assert et["added_fields"] == ["CAS Number", "Evidence Bag No", "Number of Snares Found", "SAP 13"]
    assert result["choices"] == {"created": 0}


def _edited_type():
    """Evidence of Poacher as a reserve left it: renamed, a shortened field
    title, a hidden field, a field of their own, CAS Number deleted."""
    return {
        "value": "cmore_7932_20_evidence_of_poacher",
        "display": "Evidence (short)",
        "category": "cmore_7932",
        "is_active": True,
        "schema": {
            "json": {"properties": {
                "f261_evidence_type": {"type": "array", "title": "Evidence", "deprecated": False},
                "f263_evidence_bag_no": {"type": "string", "title": "Bag", "deprecated": True},
                "f264_number_of_snares_found": {"type": "number", "title": "Snares", "deprecated": False},
                "f265_sap_13": {"type": "string", "title": "SAP 13", "deprecated": False},
                "ranger_notes": {"type": "string", "title": "Ranger notes", "deprecated": False},
            }, "required": []},
            "ui": {"fields": {}, "order": ["section-1"], "headers": {},
                   "sections": {"section-1": {"label": "Evidence", "leftColumn": [], "rightColumn": []}}},
        },
    }


@pytest.mark.asyncio
async def test_rerun_with_nothing_new_leaves_the_edited_type_alone(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """Every CMORE field is on the site or was deleted there (it is in the
    record), so nothing is written to the type at all."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    mock_er_admin.get_event_types.return_value = [_edited_type()]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265]}

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.patch_event_type.assert_not_awaited()
    mock_er_admin.post_event_type.assert_not_awaited()
    mock_state.get_state.assert_awaited_with(
        integration_id=str(integration.id), action_id="create_er_event_types",
        source_id="https://site.pamdas.org|cmore_7932_20_evidence_of_poacher",
    )
    et = result["event_types"][0]
    assert et["action"] == "unchanged"
    assert et["added_fields"] == []
    assert et["removed_by_site"] == ["CAS Number"]


@pytest.mark.asyncio
async def test_rerun_adds_a_field_new_in_cmore_and_keeps_every_edit(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    site = _edited_type()
    del site["schema"]["json"]["properties"]["f265_sap_13"]
    mock_er_admin.get_event_types.return_value = [site]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264]}  # 265 is new in CMORE

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    value, payload = mock_er_admin.patch_event_type.await_args.args
    assert value == "cmore_7932_20_evidence_of_poacher" and set(payload) == {"schema"}
    props = payload["schema"]["json"]["properties"]
    for key in ("f261_evidence_type", "f263_evidence_bag_no", "f264_number_of_snares_found", "ranger_notes"):
        assert props[key] == site["schema"]["json"]["properties"][key]
    assert "f262_cas_number" not in props
    assert props["f265_sap_13"]["title"] == "SAP 13"
    assert result["event_types"][0]["added_fields"] == ["SAP 13"]
    assert result["event_types"][0]["removed_by_site"] == ["CAS Number"]


@pytest.mark.asyncio
async def test_rerun_only_adds_choices_and_reports_stale_ones(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """Reworded or reordered options stay as the site has them; options CMORE
    added are created; an option CMORE no longer offers is reported, not
    deactivated."""
    from app.datasource.er_event_types import slugify

    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    mock_er_admin.get_event_types.return_value = [_edited_type()]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265]}
    tag = next(t for t in RAW_TAGS[0]["tags"] if t["id"] == 20)
    lookups = next(f for f in tag["fields"] if f["id"] == 261)["lookups"]
    site_choices = [
        {"id": str(i), "value": slugify(lk["value"]), "display": "short " + str(i), "is_active": True, "ordernum": 100 - i}
        for i, lk in enumerate(lookups[1:])  # the first CMORE option is new to the site
    ] + [{"id": "x", "value": "site_only_option", "display": "Ours", "is_active": True, "ordernum": 1}]
    mock_er_admin.get_choices.return_value = site_choices

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.patch_choice.assert_not_awaited()
    assert mock_er_admin.post_choice.await_count == 1
    assert mock_er_admin.post_choice.await_args.args[0]["value"] == slugify(lookups[0]["value"])
    assert result["choices"] == {"created": 1}
    assert result["event_types"][0]["stale_options"] == {"f261_evidence_type": ["site_only_option"]}


@pytest.mark.asyncio
async def test_the_record_of_generated_fields_is_written_after_a_run_not_a_preview(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    mock_state.set_state.assert_not_awaited()

    await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    mock_state.set_state.assert_awaited_once_with(
        integration_id=str(integration.id), action_id="create_er_event_types",
        source_id="https://site.pamdas.org|cmore_7932_20_evidence_of_poacher", state={"field_ids": [261, 262, 263, 264, 265]},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [None, "not json", {}, {"json": "{}"}, {"json": {"properties": "x"}},
                                    {"json": {"properties": {"f261_evidence_type": {}}}, "ui": None}])
async def test_rerun_skips_a_type_whose_schema_cannot_be_read(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, schema):
    """With no readable schema every CMORE field would look new, and the
    update would replace the reserve's whole form. Skip the type instead."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    site = _edited_type()
    site["schema"] = schema
    mock_er_admin.get_event_types.return_value = [site]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265]}

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.patch_event_type.assert_not_awaited()
    mock_er_admin.post_event_type.assert_not_awaited()
    mock_er_admin.post_choice.assert_not_awaited()
    mock_state.set_state.assert_not_awaited()
    et = result["event_types"][0]
    assert et["value"] == "cmore_7932_20_evidence_of_poacher"
    assert et["action"] == "skipped_schema_unreadable"
    assert et["added_fields"] == []
    assert mock_er_admin.get_event_types.return_value[0]["schema"] == schema  # the listing is not modified


@pytest.mark.asyncio
async def test_rerun_on_a_form_the_reserve_emptied_is_unchanged_not_skipped(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """Every generated field deleted, all of them in the record: a readable
    form with nothing to add, so the type is reported unchanged and a field
    CMORE adds later would still go in."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    site = _edited_type()
    site["schema"] = {"json": {"properties": {}}, "ui": {}}
    mock_er_admin.get_event_types.return_value = [site]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265]}

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.patch_event_type.assert_not_awaited()
    et = result["event_types"][0]
    assert et["action"] == "unchanged"
    assert et["removed_by_site"] == ["Evidence Type", "CAS Number", "Evidence Bag No", "Number of Snares Found", "SAP 13"]


@pytest.mark.asyncio
async def test_rerun_keeps_syncing_options_of_a_field_moved_into_a_conditional_section(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """EarthRanger moves a conditional section's fields into allOf[].then.
    The field is still on the site: not added again, not reported removed,
    and its options are still compared."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    site = _edited_type()
    evidence = site["schema"]["json"]["properties"].pop("f261_evidence_type")
    site["schema"]["json"]["allOf"] = [{"if": {}, "then": {"properties": {"f261_evidence_type": evidence}}, "x-section": "section-2"}]
    mock_er_admin.get_event_types.return_value = [site]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265]}

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.patch_event_type.assert_not_awaited()
    mock_er_admin.get_choices.assert_any_await("f261_evidence_type")
    et = result["event_types"][0]
    assert et["action"] == "unchanged" and et["removed_by_site"] == ["CAS Number"]


@pytest.mark.asyncio
async def test_options_of_a_lookup_cmore_dropped_are_all_reported_stale(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """The site still has the dropdown; CMORE has no field for it, so every
    active option it offers delivers nothing."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    site = _edited_type()
    site["schema"]["json"]["properties"]["f900_old_lookup"] = {"type": "string", "title": "Old lookup"}
    mock_er_admin.get_event_types.return_value = [site]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265, 900]}
    mock_er_admin.get_choices.side_effect = lambda key: (
        [{"id": "1", "value": "gone", "display": "Gone", "is_active": True, "ordernum": 1},
         {"id": "2", "value": "off", "display": "Off", "is_active": False, "ordernum": 2}] if key == "f900_old_lookup" else []
    )

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    assert all(c.args[0]["field"] != "f900_old_lookup" for c in mock_er_admin.post_choice.await_args_list)
    assert result["event_types"][0]["stale_options"]["f900_old_lookup"] == ["gone"]


@pytest.mark.asyncio
async def test_the_record_is_written_before_the_choices_so_a_choice_failure_keeps_it(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    import httpx

    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    request = httpx.Request("POST", "https://site.pamdas.org/api/v1.0/choices/")
    mock_er_admin.post_choice.side_effect = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(500, request=request))

    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.post_event_type.assert_awaited_once()
    mock_state.set_state.assert_awaited_once()
    assert mock_state.set_state.await_args.kwargs["state"] == {"field_ids": [261, 262, 263, 264, 265]}


@pytest.mark.asyncio
async def test_rerun_adds_the_first_fields_to_a_type_generated_with_none(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """The record says the type was built with no fields. That is a record,
    not a missing one: no warning, and CMORE's first fields are added."""
    from gundi_core.schemas.v2 import LogLevel

    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    site = _edited_type()
    site["schema"] = {"json": {"properties": {}}, "ui": {}}
    mock_er_admin.get_event_types.return_value = [site]
    mock_state.get_state.return_value = {"field_ids": []}

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    value, payload = mock_er_admin.patch_event_type.await_args.args
    assert value == "cmore_7932_20_evidence_of_poacher"
    assert {"f261_evidence_type", "f265_sap_13"} <= set(payload["schema"]["json"]["properties"])
    et = result["event_types"][0]
    assert et["action"] == "updated" and et["removed_by_site"] == []
    assert not any("no record" in c.kwargs["title"] for c in activity_log.await_args_list if c.kwargs.get("level") == LogLevel.WARNING)


@pytest.mark.asyncio
async def test_rerun_without_a_record_warns_that_it_trusts_the_site(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """No record (a type from before records, or lost state): the fields
    on the site are taken as the known set, and the operator is told."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    mock_er_admin.get_event_types.return_value = [_edited_type()]
    mock_state.get_state.return_value = {}
    from gundi_core.schemas.v2 import LogLevel

    await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    warnings = [c.kwargs for c in activity_log.await_args_list if c.kwargs.get("level") == LogLevel.WARNING]
    assert any("no record" in w["title"] for w in warnings), [w["title"] for w in warnings]
    assert mock_er_admin.patch_event_type.await_args.args[1]["schema"]["json"]["properties"].keys() >= {"f262_cas_number"}


@pytest.mark.asyncio
async def test_the_record_keeps_fields_cmore_has_since_dropped(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """A field the reserve deleted stays known even while CMORE drops it, so
    it does not come back if CMORE restores it later."""
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    mock_er_admin.get_event_types.return_value = [_edited_type()]
    mock_state.get_state.return_value = {"field_ids": [261, 262, 263, 264, 265, 999]}

    await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    assert mock_state.set_state.await_args.kwargs["state"] == {"field_ids": [261, 262, 263, 264, 265, 999]}


@pytest.mark.asyncio
async def test_second_run_reads_the_schema_earthranger_returns_as_a_json_string(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """EarthRanger's v2 listing returns `schema` as a JSON string, not an
    object (seen on dev 2026-10-23: the re-run failed with AttributeError
    'str' object has no attribute 'get'). Existing field keys must still be
    found so the re-run patches in place."""
    import json as _json

    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    existing = _existing_type()
    existing["schema"] = _json.dumps(existing["schema"], indent=2)
    mock_er_admin.get_event_types.return_value = [existing, {"value": "rhino_carcass", "schema": "not json"}]

    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.post_event_type.assert_not_awaited()
    value, payload = mock_er_admin.patch_event_type.await_args.args
    assert value == "cmore_7932_20_old_name"
    assert "f261_old_key" in payload["schema"]["json"]["properties"]
    assert result["event_types"][0]["action"] == "updated"


@pytest.mark.asyncio
async def test_existing_category_is_not_rewritten(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "Old"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    mock_er_admin.post_event_category.assert_not_awaited()
    assert result["category"] == {"value": "cmore_7932", "display": "Old", "action": "unchanged"}


@pytest.mark.asyncio
async def test_result_lists_skipped_and_shallow_fields(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    result = await action_create_er_event_types(integration, _worker_config(tags=["20", "Poached Animal"], dry_run=True))
    by_value = {et["value"]: et for et in result["event_types"]}
    evidence = by_value["cmore_7932_20_evidence_of_poacher"]
    assert evidence["skipped"][0]["name"] == "Reported By"
    animal = by_value["cmore_7932_43_poached_animal"]
    assert animal["shallow_fields"][0]["name"] == "Animal"


@pytest.mark.asyncio
async def test_activity_log_summarises_the_run(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    from gundi_core.schemas.v2 import LogLevel

    await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    levels = [c.kwargs["level"] for c in activity_log.await_args_list]
    assert LogLevel.INFO in levels and LogLevel.WARNING in levels
    summary = next(c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.INFO)
    assert summary.kwargs["data"]["event_types"] == 1
    assert summary.kwargs["data"]["choices"]["created"] == EVIDENCE_TYPE_OPTION_COUNT
    warning = next(c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.WARNING)
    assert "Evidence of Poacher" in warning.kwargs["title"]



# ----- overlap with hand-built mappings -----


def _with_deliver_mappings(integration, entries):
    """The integration with a saved Deliver config whose event_type_to_tag
    holds ``entries`` (dicts with event_type and tag)."""
    data = integration.dict()
    data["configurations"].append({
        "id": str(uuid.uuid4()),
        "integration": str(integration.id),
        "action": {"id": str(uuid.uuid4()), "type": "push", "name": "Deliver", "value": "deliver"},
        "data": {"event_type_to_tag": [dict(e, field_mappings=[]) for e in entries]},
    })
    return Integration.parse_obj(data)


@pytest.mark.asyncio
async def test_flags_a_tag_already_mapped_from_a_hand_built_type_and_creates_it_anyway(
    integration, mock_gundi, mock_er_admin, mock_cmore, activity_log
):
    """A tag that a hand-built ER type already maps to (by tag id or name) is
    created anyway; the result and the activity log name the existing type, so
    the operator can decide which one rangers should use."""
    from gundi_core.schemas.v2 import LogLevel

    integration = _with_deliver_mappings(integration, [
        {"event_type": "poacher_evidence", "tag": "20"},
        {"event_type": "snare_found", "tag": "Evidence of Poacher"},
        {"event_type": "poached_animal_rep", "tag": "43"},
    ])
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.post_event_type.assert_awaited_once()
    assert result["event_types"][0]["mapped_by_hand"] == ["poacher_evidence", "snare_found"]
    warning = next(
        c for c in activity_log.await_args_list
        if c.kwargs["level"] == LogLevel.WARNING and "already mapped" in c.kwargs["title"]
    )
    assert "Evidence of Poacher" in warning.kwargs["title"]
    assert warning.kwargs["data"]["mapped_by_hand"] == ["poacher_evidence", "snare_found"]


@pytest.mark.asyncio
async def test_an_explicit_mapping_for_the_generated_type_is_not_an_overlap(
    integration, mock_gundi, mock_er_admin, mock_cmore, activity_log
):
    integration = _with_deliver_mappings(integration, [
        {"event_type": "cmore_7932_20_evidence_of_poacher", "tag": "20"},
    ])
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert result["event_types"][0]["mapped_by_hand"] == []


@pytest.mark.asyncio
async def test_no_deliver_config_means_no_overlap(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert result["event_types"][0]["mapped_by_hand"] == []



@pytest.mark.asyncio
async def test_only_the_entry_delivery_uses_counts_as_an_overlap(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """Delivery uses the first event_type_to_tag entry per event type; a later
    duplicate never routes anything, so it is not an overlap."""
    integration = _with_deliver_mappings(integration, [
        {"event_type": "snare_found", "tag": "43"},
        {"event_type": "snare_found", "tag": "20"},
    ])
    result = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert result["event_types"][0]["mapped_by_hand"] == []


@pytest.mark.asyncio
async def test_a_generated_type_routed_to_another_tag_counts_as_an_overlap(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """An explicit entry wins over the naming convention, so a generated type
    mapped by hand to a different tag does land events on that tag."""
    integration = _with_deliver_mappings(integration, [
        {"event_type": "cmore_7932_20_evidence_of_poacher", "tag": "43"},
    ])
    result = await action_create_er_event_types(integration, _worker_config(tags=["43"], dry_run=True))
    assert result["event_types"][0]["mapped_by_hand"] == ["cmore_7932_20_evidence_of_poacher"]


@pytest.mark.asyncio
async def test_overlap_warning_is_logged_only_when_the_type_is_created(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """Preview and re-runs report the overlap in the result only; the
    activity-log warning is written once, when the second type appears."""
    integration = _with_deliver_mappings(integration, [{"event_type": "poacher_evidence", "tag": "20"}])

    def overlap_warnings():
        return [c for c in activity_log.await_args_list if "already mapped" in c.kwargs.get("title", "")]

    preview = await action_create_er_event_types(integration, _worker_config(tags=["20"], dry_run=True))
    assert preview["event_types"][0]["mapped_by_hand"] == ["poacher_evidence"]
    assert overlap_warnings() == []

    mock_er_admin.get_event_categories.return_value = [{"value": "cmore_7932", "display": "CMORE group 7932"}]
    mock_er_admin.get_me.return_value = {"username": "ingest", "permissions": dict(CATEGORY_PERMISSIONS)}
    mock_er_admin.get_event_types.return_value = [_existing_type()]
    rerun = await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert rerun["event_types"][0]["action"] == "updated"
    assert rerun["event_types"][0]["mapped_by_hand"] == ["poacher_evidence"]
    assert overlap_warnings() == []



@pytest.mark.asyncio
async def test_overlap_warning_survives_a_failure_after_the_type_is_created(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """The type is created, then writing its choices fails. The retry finds
    the type as existing ("updated") and would never warn, so the warning
    must already be in the activity log from the failed run."""
    import httpx

    integration = _with_deliver_mappings(integration, [{"event_type": "poacher_evidence", "tag": "20"}])
    request = httpx.Request("POST", "https://site.pamdas.org/api/v1.0/choices/")
    mock_er_admin.post_choice.side_effect = httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(500, request=request)
    )
    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_er_admin.post_event_type.assert_awaited_once()
    warnings = [c for c in activity_log.await_args_list if "already mapped" in c.kwargs.get("title", "")]
    assert len(warnings) == 1
    assert warnings[0].kwargs["data"]["mapped_by_hand"] == ["poacher_evidence"]
    assert warnings[0].kwargs["data"]["event_type"] == "cmore_7932_20_evidence_of_poacher"


def _rejection(body: str = '{"schema": ["Invalid JSON Schema: bad field at ui.fields.f1"]}'):
    import httpx

    request = httpx.Request("POST", "https://site.pamdas.org/api/v2.0/activity/eventtypes/")
    return httpx.HTTPStatusError("bad request", request=request, response=httpx.Response(400, request=request, text=body))


@pytest.mark.asyncio
async def test_a_rejected_type_does_not_stop_the_types_after_it(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """EarthRanger refusing one type (HTTP 400) is a verdict on that type.
    The rest are still created, and the run then fails naming the one that
    was refused and what EarthRanger said about it."""
    from gundi_core.schemas.v2 import LogLevel
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_event_type.side_effect = [{}, _rejection(), {}]
    with pytest.raises(ErEventTypesRejectedError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43", "29"]))

    assert mock_er_admin.post_event_type.await_count == 3
    assert "Poached Animal" in str(raised.value)
    assert "Invalid JSON Schema: bad field at ui.fields.f1" in str(raised.value)
    # Named as written, not among the rejected.
    assert "rejected 1 of 3 event types. Poached Animal:" in str(raised.value)
    assert "Written: Evidence of Poacher (created), Poacher Sighting (created)." in str(raised.value)

    rejected = [c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.ERROR]
    assert len(rejected) == 1
    assert rejected[0].kwargs["title"] == "EarthRanger rejected Poached Animal"
    assert rejected[0].kwargs["data"]["event_type"] == "cmore_7932_43_poached_animal"
    assert "Invalid JSON Schema: bad field at ui.fields.f1" in rejected[0].kwargs["data"]["error"]

    summary = next(c for c in activity_log.await_args_list if "event types from CMORE tags" in c.kwargs["title"])
    assert summary.kwargs["level"] == LogLevel.WARNING
    assert summary.kwargs["data"]["event_types"] == 3
    assert summary.kwargs["data"]["rejected"] == ["cmore_7932_43_poached_animal"]


@pytest.mark.asyncio
async def test_a_rejected_type_keeps_no_field_record(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """Nothing was created, so nothing is on record: the next run must build
    the type from scratch, not treat its fields as ones the reserve deleted."""
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_event_type.side_effect = _rejection()
    with pytest.raises(ErEventTypesRejectedError):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    mock_state.set_state.assert_not_awaited()
    mock_er_admin.post_choice.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_that_stops_the_run_logs_what_earthranger_said(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    import httpx
    from gundi_core.schemas.v2 import LogLevel

    request = httpx.Request("POST", "https://site.pamdas.org/api/v2.0/activity/eventtypes/")
    mock_er_admin.post_event_type.side_effect = httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(500, request=request, text="database is on fire")
    )
    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43"]))
    mock_er_admin.post_event_type.assert_awaited_once()
    partial = next(c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.ERROR)
    assert "database is on fire" in partial.kwargs["data"]["error"]


@pytest.mark.asyncio
async def test_a_run_with_rejected_types_is_not_worth_redelivering(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """EarthRanger will refuse the same payload again. Over PubSub a failure
    judged retryable is redelivered, so without a permanent status on the
    error the whole action would re-run until the message expires."""
    from app.actions.errors import ErEventTypesRejectedError
    from app.services.retry_policies import is_retryable_failure

    mock_er_admin.post_event_type.side_effect = [{}, _rejection()]
    with pytest.raises(ErEventTypesRejectedError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43"]))
    assert raised.value.status_code == 400
    assert is_retryable_failure(raised.value) is False


# ----- what counts as a rejection, and what a run with one reports -----


def _http_error(status: int, url: str, body: str = "", method: str = "POST"):
    import httpx

    request = httpx.Request(method, url)
    return httpx.HTTPStatusError("failed", request=request, response=httpx.Response(status, request=request, text=body))


CHOICES_URL = "https://site.pamdas.org/api/v1.0/choices/"
EVENT_TYPES_URL = "https://site.pamdas.org/api/v2.0/activity/eventtypes/"


@pytest.mark.asyncio
async def test_a_refused_choice_does_not_make_the_type_it_belongs_to_rejected(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """The type is on the site by the time its choices are written. One
    refused option is reported as that, the type keeps its real outcome,
    and the rest of its options and lists are still written."""
    from gundi_core.schemas.v2 import LogLevel
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_choice.side_effect = [_http_error(400, CHOICES_URL, '{"value": ["not a valid slug"]}')] + [{}] * 200
    with pytest.raises(ErEventTypesRejectedError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["43", "20"]))

    assert mock_er_admin.post_event_type.await_count == 2
    assert mock_er_admin.post_choice.await_count > 2
    assert "rejected 1 of" not in str(raised.value)
    assert "Poached Animal" in str(raised.value) and "not a valid slug" in str(raised.value)

    summary = next(c for c in activity_log.await_args_list if "event types from CMORE tags" in c.kwargs["title"])
    poached = next(et for et in summary.kwargs["data"]["event_types_completed"] if et["display"] == "Poached Animal")
    assert poached["action"] == "created" and poached["added_fields"]
    assert len(poached["choices_rejected"]) == 1
    assert summary.kwargs["data"]["rejected"] == []
    refused = [c for c in activity_log.await_args_list if c.kwargs["level"] == LogLevel.ERROR]
    assert [c.kwargs["title"] for c in refused] == ["EarthRanger refused choice options for Poached Animal"]


@pytest.mark.parametrize("status", [404, 405, 409])
@pytest.mark.asyncio
async def test_a_4xx_that_is_not_about_the_payload_stops_the_run(status, integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """A missing endpoint or a conflict would meet the next type as well:
    carrying on only repeats it once per tag."""
    import httpx

    mock_er_admin.post_event_type.side_effect = _http_error(status, EVENT_TYPES_URL, "<html>nope</html>")
    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43", "29"]))
    mock_er_admin.post_event_type.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_422_is_a_rejected_payload_too(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_event_type.side_effect = [_http_error(422, EVENT_TYPES_URL, "unprocessable"), {}]
    with pytest.raises(ErEventTypesRejectedError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43"]))
    assert mock_er_admin.post_event_type.await_count == 2
    assert raised.value.status_code == 422


@pytest.mark.asyncio
async def test_a_preview_that_meets_a_refusal_reports_it_and_claims_no_writes(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """A preview only reads. A refused choice lookup is part of what it
    found, not a reason to throw the rest of the report away."""
    from gundi_core.schemas.v2 import LogLevel

    async def get_choices(field):
        if field == "f261_evidence_type":
            raise _http_error(400, CHOICES_URL, '{"model": ["unknown model"]}', method="GET")
        return []

    mock_er_admin.get_choices.side_effect = get_choices
    result = await action_create_er_event_types(integration, _worker_config(tags=["20", "43"], dry_run=True))

    assert [et["action"] for et in result["event_types"]] == ["created", "created"]
    assert list(result["event_types"][0]["choices_rejected"]) == ["f261_evidence_type"]
    assert result["event_types"][1]["choices_rejected"] == {}
    assert _write_calls(mock_er_admin) == 0
    summary = next(c for c in activity_log.await_args_list if "event types from CMORE tags" in c.kwargs["title"])
    assert summary.kwargs["level"] == LogLevel.WARNING and summary.kwargs["title"].startswith("Previewed")
    assert all("written" not in json.dumps(c.kwargs) for c in activity_log.await_args_list)


@pytest.mark.asyncio
async def test_a_run_with_a_rejection_still_records_what_it_wrote(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """The run ends in an error, so its result never reaches the caller: the
    activity log has to say which types now exist, and the error which were
    written."""
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_event_type.side_effect = [{}, _rejection(), {}]
    with pytest.raises(ErEventTypesRejectedError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["20", "43", "29"]))

    summary = next(c for c in activity_log.await_args_list if "event types from CMORE tags" in c.kwargs["title"])
    completed = summary.kwargs["data"]["event_types_completed"]
    assert [(et["value"], et["action"]) for et in completed] == [
        ("cmore_7932_20_evidence_of_poacher", "created"),
        ("cmore_7932_29_poacher_sighting", "created"),
    ]
    assert {"added_fields", "stale_options", "removed_by_site", "mapped_by_hand"} <= set(completed[0])
    assert "Written: Evidence of Poacher (created), Poacher Sighting (created)" in str(raised.value)


@pytest.mark.asyncio
async def test_secrets_in_an_earthranger_error_body_are_masked(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, caplog):
    from app.actions.errors import ErEventTypesRejectedError

    body = '{"password": "hunter2", "schema": ["Invalid JSON Schema: bad field at ui.fields.f1"]}'
    mock_er_admin.post_event_type.side_effect = _http_error(400, EVENT_TYPES_URL + "?token=abc123secret", body)
    with caplog.at_level("ERROR"), pytest.raises(ErEventTypesRejectedError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    everything = str(raised.value) + caplog.text + json.dumps([c.kwargs for c in activity_log.await_args_list], default=str)
    assert "hunter2" not in everything and "abc123secret" not in everything
    assert "Invalid JSON Schema: bad field at ui.fields.f1" in str(raised.value)


@pytest.mark.asyncio
async def test_a_choice_list_refused_option_after_option_is_given_up_on(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """A refusal that applies to the whole list would otherwise be sent once
    per option: thousands of doomed requests on a long list, enough to run
    into the execution limit, which is retried, instead of ending in the
    rejection error, which is not. One bad option among good ones is still
    stepped over (see the refused-choice test above)."""
    from collections import Counter
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_choice.side_effect = lambda payload: (_ for _ in ()).throw(
        _http_error(400, CHOICES_URL, '{"field": ["not allowed"]}')
    )
    with pytest.raises(ErEventTypesRejectedError):
        await action_create_er_event_types(integration, _worker_config(tags=["43"]))

    attempts = Counter(c.args[0]["field"] for c in mock_er_admin.post_choice.await_args_list)
    summary = next(c for c in activity_log.await_args_list if "event types from CMORE tags" in c.kwargs["title"])
    refused = summary.kwargs["data"]["event_types_completed"][0]["choices_rejected"]
    assert len(attempts) == 5 and max(attempts.values()) == 3
    longest = max(attempts, key=lambda f: refused[f]["not_attempted"])
    assert refused[longest]["refusals"] == 3 and refused[longest]["not_attempted"] > 0


# ----- hand-off: a real run leaves the portal's request -----


@pytest.fixture
def mock_trigger(mocker):
    return mocker.patch("app.actions.handlers.trigger_action", AsyncMock(return_value=None))


@pytest.mark.asyncio
async def test_a_real_run_from_the_portal_is_handed_to_the_queue(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, mock_trigger):
    """The portal's request is cut off after 60 s and a first run can take
    minutes, so a real run answers at once and does its work in a request
    of its own, delivered by the runner's commands topic."""
    result = await action_create_er_event_types(integration, CreateErEventTypesConfig(tags=["20", "43"], share_group_label="Reserve"))

    assert result["status"] == "started"
    assert "activity log" in result["message"].lower()
    mock_trigger.assert_awaited_once()
    assert mock_trigger.await_args.kwargs["integration_id"] == str(integration.id)
    assert mock_trigger.await_args.kwargs["action_id"] == "create_er_event_types"
    queued = mock_trigger.await_args.kwargs["config"].dict()
    run_id = queued.pop("run_id")
    assert run_id and queued == {"tags": ["20", "43"], "share_group_label": "Reserve", "dry_run": False}
    # The marker that a run is queued belongs to that run.
    marker = mock_state.acquire_lease.await_args.kwargs
    assert marker["source_id"] == "run-queued" and marker["owner"] == run_id
    mock_cmore.get_tags.assert_not_awaited()
    mock_er_admin.get_me.assert_not_awaited()
    assert _write_calls(mock_er_admin) == 0
    assert any("started" in c.kwargs["title"].lower() for c in activity_log.await_args_list)


@pytest.mark.asyncio
async def test_a_preview_runs_in_the_portals_request(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, mock_trigger):
    result = await action_create_er_event_types(integration, CreateErEventTypesConfig(tags=["20"], dry_run=True))
    mock_trigger.assert_not_awaited()
    mock_state.acquire_lease.assert_not_awaited()
    assert result["dry_run"] is True and result["event_types"][0]["action"] == "created"


@pytest.mark.asyncio
async def test_a_second_real_run_is_refused_while_one_is_queued(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, mock_trigger):
    mock_state.acquire_lease.return_value = False
    result = await action_create_er_event_types(integration, CreateErEventTypesConfig(tags=["20"]))
    assert result["status"] == "already_running"
    mock_trigger.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_run_that_cannot_be_queued_frees_the_integration_for_a_retry(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, mock_trigger):
    mock_trigger.side_effect = RuntimeError("pubsub is down")
    with pytest.raises(RuntimeError):
        await action_create_er_event_types(integration, CreateErEventTypesConfig(tags=["20"]))
    taken, freed = mock_state.acquire_lease.await_args.kwargs, mock_state.release_lease.await_args.kwargs
    assert (freed["source_id"], freed["owner"]) == (taken["source_id"], taken["owner"])


def _leases(mock_state, method):
    return {c.kwargs["source_id"]: c.kwargs["owner"] for c in getattr(mock_state, method).await_args_list}


@pytest.mark.asyncio
async def test_the_queued_run_works_under_a_lease_of_its_own_and_clears_up(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, mock_trigger):
    await action_create_er_event_types(integration, _worker_config(tags=["20"]))

    mock_trigger.assert_not_awaited()
    mock_er_admin.post_event_type.assert_awaited_once()
    taken, freed = _leases(mock_state, "acquire_lease"), _leases(mock_state, "release_lease")
    # Each attempt holds the work under its own name, not the run's: two
    # deliveries of one message must shut each other out too.
    assert list(taken) == ["run-in-progress"] and taken["run-in-progress"] != "run-1"
    assert freed == {"run-in-progress": taken["run-in-progress"], "run-queued": "run-1"}


@pytest.mark.asyncio
async def test_a_queued_run_waits_its_turn_when_another_attempt_is_working(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """A redelivery, a duplicate delivery or a run queued after the marker
    expired finds the work in hand. It touches nothing and fails in the way
    PubSub retries, so it runs once the other attempt is done."""
    from app.actions.errors import ErEventTypesRunBusyError
    from app.services.retry_policies import is_retryable_failure

    mock_state.acquire_lease.return_value = False
    with pytest.raises(ErEventTypesRunBusyError) as raised:
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert is_retryable_failure(raised.value) is True
    mock_cmore.get_tags.assert_not_awaited()
    assert _write_calls(mock_er_admin) == 0
    # Not ours to give up: neither the other attempt's lease nor the marker
    # for a run that still has work to do.
    mock_state.release_lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_pubsub_will_retry_keeps_the_run_marked_as_queued(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """The message comes back, so the run is not over: letting a new one be
    queued now would put the two side by side when it does."""
    import httpx

    request = httpx.Request("GET", "https://site.pamdas.org/api/v1.0/user/me")
    mock_er_admin.get_me.side_effect = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(503, request=request))
    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert list(_leases(mock_state, "release_lease")) == ["run-in-progress"]


@pytest.mark.asyncio
async def test_a_failure_that_is_final_frees_the_integration(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    from app.actions.errors import ErEventTypesRejectedError

    mock_er_admin.post_event_type.side_effect = _rejection()
    with pytest.raises(ErEventTypesRejectedError):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert set(_leases(mock_state, "release_lease")) == {"run-in-progress", "run-queued"}


@pytest.mark.asyncio
async def test_a_cancelled_attempt_gives_up_its_lease_but_not_the_run(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state):
    """The runner cancels a handler at its execution limit and PubSub then
    redelivers the message."""
    import asyncio

    mock_cmore.get_tags.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await action_create_er_event_types(integration, _worker_config(tags=["20"]))
    assert list(_leases(mock_state, "release_lease")) == ["run-in-progress"]


@pytest.mark.asyncio
async def test_a_retried_run_and_a_new_request_never_work_side_by_side(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log, mock_state, mock_trigger):
    """The review's scenario, against a store that behaves like the real
    one: a queued run fails in a way PubSub retries, the operator asks
    again, and the old message comes back."""
    import httpx

    held = {}

    async def acquire(*, source_id, owner, **_):
        return held.setdefault(source_id, owner) == owner

    async def release(*, source_id, owner, **_):
        if held.get(source_id) == owner:
            del held[source_id]
            return True
        return False

    mock_state.acquire_lease.side_effect = acquire
    mock_state.release_lease.side_effect = release
    portal = CreateErEventTypesConfig(tags=["20"])

    assert (await action_create_er_event_types(integration, portal))["status"] == "started"
    queued = mock_trigger.await_args.kwargs["config"]

    request = httpx.Request("GET", "https://site.pamdas.org/api/v1.0/user/me")
    mock_er_admin.get_me.side_effect = httpx.HTTPStatusError("boom", request=request, response=httpx.Response(503, request=request))
    with pytest.raises(httpx.HTTPStatusError):
        await action_create_er_event_types(integration, queued)

    # Between the failure and the redelivery the operator tries again.
    assert (await action_create_er_event_types(integration, portal))["status"] == "already_running"
    mock_trigger.assert_awaited_once()

    # The redelivery finishes the run and only then is the integration free.
    mock_er_admin.get_me.side_effect = None
    await action_create_er_event_types(integration, queued)
    assert held == {}
    assert (await action_create_er_event_types(integration, portal))["status"] == "started"


def test_the_run_id_is_not_a_form_field_and_the_form_still_renders():
    """The portal's form library orders every schema property by ui:order
    before it looks at widgets, and throws on one the order leaves out."""
    ui = CreateErEventTypesConfig.ui_schema()
    assert ui["run_id"] == {"ui:widget": "hidden"}
    assert CreateErEventTypesConfig(tags=["20"]).run_id is None
    assert sorted(ui["ui:order"]) == sorted(CreateErEventTypesConfig.schema()["properties"])
    assert ui["ui:order"][:3] == ["tags", "share_group_label", "dry_run"]


@pytest.mark.asyncio
async def test_choice_lists_are_read_side_by_side(integration, mock_gundi, mock_er_admin, mock_cmore, activity_log):
    """One request at a time, the lookups alone took 10-25 s of a preview's
    60 s. They are reads, so they can overlap; the writes stay in order."""
    import asyncio

    in_flight = peak = 0

    async def slow_get_choices(field):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return []

    mock_er_admin.get_choices.side_effect = slow_get_choices
    await action_create_er_event_types(integration, _worker_config(tags=["43"], dry_run=True))
    assert mock_er_admin.get_choices.await_count == 5
    assert peak == 5
