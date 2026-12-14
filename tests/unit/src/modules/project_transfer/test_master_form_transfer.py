from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.modules.master_forms.infra.db_models import MasterFormRecord, MasterFormVersionRecord
from src.modules.project_transfer.domain.entities import (
    GraphEdgeSnapshot,
    GraphNodeSnapshot,
    GraphSnapshot,
    ProjectMeta,
    SourceProject,
)
from src.modules.project_transfer.domain.exceptions import InvalidMasterFormDecisionError
from src.modules.project_transfer.domain.gateways import (
    ConnectionCatalogGateway,
    NodeTypeCatalog,
    ScheduleGateway,
)
from src.modules.project_transfer.domain.repositories import (
    ProjectTransferReadRepository,
    ProjectTransferWriteRepository,
)
from src.modules.project_transfer.domain.types import ImportMode, TransferWarningCode
from src.modules.project_transfer.domain.value_objects import (
    ExpectedMasterFormColumn,
    ExportOptions,
    ExportSelection,
    ImportTarget,
    InstanceInfo,
    NodeTypeInfo,
    TransferActor,
)
from src.modules.project_transfer.flow.use_cases import (
    ExportBundleUseCase,
    ImportBundleUseCase,
    PreviewImportUseCase,
)
from src.modules.project_transfer.infra import mappers
from src.modules.project_transfer.infra.crypto import PassphraseSecretsCipher
from src.modules.project_transfer.infra.gateways import SQLMasterFormsTransferGateway
from src.modules.project_transfer.infra.schemas import BundleProjectDoc, ImportRequestSchema
from src.modules.project_transfer.infra.serialization import read_bundle, write_bundle

_SOURCE = TransferActor("source-user", "source-org")
_TARGET = TransferActor("target-user", "target-org")
_CREATE = ImportTarget(mode=ImportMode.CREATE)
_FORMS = MasterFormRecord.__table__
_VERSIONS = MasterFormVersionRecord.__table__


def _const(value):
    return {"__dvt_type": "const", "value": value}


def _reader(ui_id, form_id, version=None):
    return GraphNodeSnapshot(
        ui_id=ui_id,
        type="custom",
        position_x=0,
        position_y=0,
        name="ReadMasterForm",
        display_name=ui_id,
        input_values={"form_id": form_id, "version_number": version},
    )


@pytest.fixture
async def catalog():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    now = datetime.now(UTC)
    async with engine.begin() as connection:
        await connection.run_sync(
            lambda conn: MasterFormRecord.metadata.create_all(conn, tables=[_FORMS, _VERSIONS])
        )
        for form_id, org, name, deleted in (
            ("source", _SOURCE.organization_id, "Orders", False),
            ("exact", _TARGET.organization_id, "Orders", False),
            ("another", _TARGET.organization_id, "A different name", False),
            ("incompatible", _TARGET.organization_id, "Orders", False),
            ("deleted", _TARGET.organization_id, "Orders", True),
            ("private", "other-org", "Orders", False),
        ):
            await connection.execute(
                _FORMS.insert().values(
                    id=form_id,
                    organization_id=org,
                    name=name,
                    active_version_number=2,
                    created_by_user_id="user",
                    created_at=now,
                    updated_at=now,
                    deleted_at=now if deleted else None,
                )
            )
            for number, status in ((1, "LOCKED"), (2, "ACTIVE"), (3, "MIGRATING")):
                await connection.execute(
                    _VERSIONS.insert().values(
                        id=f"{form_id}-{number}",
                        form_id=form_id,
                        version_number=number,
                        version_tag=f"tag-{number}",
                        status=status,
                        created_by_user_id="user",
                        created_at=now,
                        updated_at=now,
                        schema_snapshot={
                            "fields": [
                                {
                                    "field_id": f"{form_id}-amount",
                                    "name": "Сумма заказа",
                                    "kind": "STRING" if form_id == "incompatible" else "DECIMAL",
                                    "nullable": form_id == "incompatible",
                                    "default_value": "99.99",
                                }
                            ]
                        },
                    )
                )
    try:
        async with AsyncSession(engine) as session:
            yield SQLMasterFormsTransferGateway(session)
    finally:
        await engine.dispose()


@pytest.fixture
def node_types():
    types = AsyncMock(spec=NodeTypeCatalog)
    types.describe.side_effect = lambda name: NodeTypeInfo(name, known=True)
    return types


@pytest.fixture
async def exported(catalog, node_types):
    source_repository = AsyncMock(spec=ProjectTransferReadRepository)
    source_repository.get_folder_subtrees.return_value = ([], [])
    source_repository.get_projects.return_value = [
        SourceProject("project", None, _SOURCE.organization_id, ProjectMeta("Source"))
    ]
    source_repository.read_graph.return_value = GraphSnapshot(
        nodes=[
            _reader("pin", _const("source"), _const(1)),
            _reader("latest", "source"),
            _reader("repeat-pin", "source", 1),
            _reader("missing", _const("missing")),
            _reader("foreign-source", _const("private")),
            _reader("dynamic", {"__dvt_type": "expr", "value": "form"}),
            _reader("connected", _const("private")),
        ],
        edges=[
            GraphEdgeSnapshot(
                ui_id="edge",
                type="default",
                source="latest",
                target="connected",
                source_handle="output-output",
                target_handle="input-form_id",
            )
        ],
    )
    return await ExportBundleUseCase(
        repository=source_repository,
        connections=AsyncMock(spec=ConnectionCatalogGateway),
        schedules=AsyncMock(spec=ScheduleGateway),
        cipher=PassphraseSecretsCipher(),
        instance_info=Mock(get=Mock(return_value=InstanceInfo("stand", "1.0"))),
        node_types=node_types,
        master_forms=catalog,
    ).execute(
        ExportSelection(project_ids=("project",)),
        ExportOptions(include_connections=False, include_files=False),
        actor=_SOURCE,
    )


def _round_trip(bundle):
    with write_bundle(bundle) as stream:
        data = stream.read()
    return data, read_bundle(data, max_uncompressed_bytes=10_000)


def _importer(catalog, node_types):
    repository = AsyncMock(spec=ProjectTransferWriteRepository)
    repository.create_project.return_value = "imported"
    use_case = ImportBundleUseCase(
        repository=repository,
        connections=AsyncMock(spec=ConnectionCatalogGateway),
        node_types=node_types,
        schedules=AsyncMock(spec=ScheduleGateway),
        cipher=PassphraseSecretsCipher(),
        master_forms=catalog,
    )
    return repository, use_case


async def test_export_and_preview_transfer_published_form_schema(exported, catalog, node_types):
    data, bundle = _round_trip(exported.bundle)
    assert bundle == exported.bundle
    with ZipFile(BytesIO(data)) as archive:
        assert b"99.99" not in archive.read("master_forms.json")
        assert b"field_id" not in archive.read("master_forms.json")
    pinned, latest, missing, foreign = bundle.master_forms
    assert pinned.name == latest.name == "Orders"
    assert (pinned.pinned_version_number, pinned.pinned_version_tag) == (1, "tag-1")
    assert latest.pinned_version_number is None
    assert pinned.expected_columns == [ExpectedMasterFormColumn("Сумма заказа", "DECIMAL", False)]
    assert missing.inaccessible and foreign.inaccessible
    assert [warning.code for warning in exported.warnings] == [
        TransferWarningCode.MASTER_FORM_INACCESSIBLE,
        TransferWarningCode.MASTER_FORM_INACCESSIBLE,
    ]
    bindings = {
        binding.node_ui_id: binding.form_ref for binding in bundle.projects[0].master_form_bindings
    }
    assert bindings == {
        "pin": pinned.ref,
        "repeat-pin": pinned.ref,
        "latest": latest.ref,
        "missing": missing.ref,
        "foreign-source": foreign.ref,
    }

    preview = await PreviewImportUseCase(
        repository=AsyncMock(spec=ProjectTransferWriteRepository),
        connections=AsyncMock(spec=ConnectionCatalogGateway),
        node_types=node_types,
        master_forms=catalog,
    ).execute(bundle, _CREATE, actor=_TARGET)
    payload = mappers.preview_to_schema(preview).model_dump()
    candidates = payload["master_forms"][0]["candidates"]
    assert [candidate["id"] for candidate in candidates] == ["exact", "another", "incompatible"]
    assert candidates[0]["schema_compatible"] is True
    assert candidates[0]["active_version_number"] == 2
    assert candidates[0]["available_versions"] == [1, 2]
    assert candidates[-1]["schema_compatible"] is False
    assert "Column 'Сумма заказа' allows nulls" in candidates[-1]["compatibility_issues"]
    assert {warning.details.get("form_ref") for warning in preview.warnings} == {
        missing.ref,
        foreign.ref,
    }


async def test_import_binds_form_and_uses_explicit_version_override(exported, catalog, node_types):
    _, bundle = _round_trip(exported.bundle)
    pinned, latest, missing, foreign = bundle.master_forms
    request = ImportRequestSchema.model_validate(
        {
            "master_forms": {
                pinned.ref: {"action": "bind", "form_id": "exact", "version_number": 2},
                latest.ref: {"action": "bind", "form_id": "exact"},
                missing.ref: {"action": "skip"},
            }
        }
    )
    target, decisions = mappers.import_request_to_domain(request)
    repository, importer = _importer(catalog, node_types)

    result = await importer.execute(bundle, target, decisions, actor=_TARGET)

    payload = mappers.result_to_schema(result).model_dump()
    assert payload["master_form_ids"] == {pinned.ref: "exact", latest.ref: "exact"}
    assert payload["skipped_master_form_refs"] == [missing.ref, foreign.ref]
    _, graph = repository.insert_graph.await_args.args
    nodes = {node.display_name: node for node in graph.nodes}
    for name in ("pin", "repeat-pin"):
        assert nodes[name].input_values == {"form_id": _const("exact"), "version_number": _const(2)}
    assert nodes["latest"].input_values == {"form_id": _const("exact"), "version_number": None}
    assert nodes["missing"].input_values["form_id"] == _const("missing")
    assert nodes["dynamic"].input_values["form_id"]["__dvt_type"] == "expr"
    assert graph.edges[0].target == nodes["connected"].ui_id
    assert bundle.projects[0].graph.nodes[0].input_values["form_id"] == _const("source")


@pytest.mark.parametrize(
    ("form_id", "version", "error"),
    [
        ("private", None, "not accessible"),
        ("deleted", None, "not accessible"),
        ("exact", 3, "no published version"),
    ],
)
async def test_import_rejects_inaccessible_forms_and_drafts(
    exported, catalog, node_types, form_id, version, error
):
    form_ref = exported.bundle.master_forms[0].ref
    _, decisions = mappers.import_request_to_domain(
        ImportRequestSchema.model_validate(
            {
                "master_forms": {
                    form_ref: {"action": "bind", "form_id": form_id, "version_number": version}
                }
            }
        )
    )
    repository, importer = _importer(catalog, node_types)
    with pytest.raises(InvalidMasterFormDecisionError, match=error):
        await importer.execute(exported.bundle, _CREATE, decisions, actor=_TARGET)
    repository.create_project.assert_not_awaited()


def test_legacy_transfer_payloads_default_to_empty_master_form_collections():
    project = mappers.project_from_doc(
        BundleProjectDoc.model_validate({"ref": "legacy", "meta": {"name": "Legacy project"}})
    )
    assert project.master_form_bindings == []
    assert mappers.import_request_to_domain(ImportRequestSchema())[1].master_forms == {}
