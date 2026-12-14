from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from tests.unit.src.pipeline.test_processor import _register_nodes

from services.task_worker.deps.pipeline_callbacks import on_node_metadata_catalog

from src.enums import DVTDefaultRoles
from src.models import OrganizationRecord
from src.modules.data_catalog.domain import (
    ColumnDescriptionChange,
    LineageProvenance,
    ObservedField,
    ObservedPortSchema,
    PortStatus,
)
from src.modules.data_catalog.facade import build_data_catalog_use_cases, resolve_port_descriptions
from src.modules.data_catalog.infra import SQLAlchemyNodePortObservationRepository
from src.modules.master_forms import build_master_forms_use_cases
from src.modules.master_forms.domain import (
    FieldKind,
    FieldSpec,
    FormSchemaSnapshot,
    MasterFormActor,
)
from src.modules.master_forms.infra.db_models import MasterFormRecord, MasterFormVersionRecord
from src.modules.pipeline_graph.infra.db_models import GraphEdgeRecord, GraphNodeRecord
from src.modules.project.infra.db_models import ProjectRecord
from src.modules.user.infra.db_models import UserRecord
from src.node_dsl.core.input_values import NodeInputConstantValue
from src.nodes.extract.read_master_form import ReadMasterForm
from src.nodes.transform.df_query import DataFrameQuery
from src.pipeline.execution_mode import PipelineExecutionMode
from src.pipeline.processor import PipelineProcessor
from src.schemas.internal import NodeData, ProjectSettings, ProjectVariables, TaskInternal


def _schema(comment: str | None, name: str = "SKU") -> FormSchemaSnapshot:
    return FormSchemaSnapshot(
        fields=(FieldSpec("sku", name, FieldKind.STRING, description=comment),)
    )


@pytest.fixture
async def graph(async_test_db_engine):
    _register_nodes(ReadMasterForm, DataFrameQuery)
    async with async_sessionmaker(async_test_db_engine, expire_on_commit=False)() as session:
        org = OrganizationRecord(name="Org")
        session.add(org)
        await session.flush()
        user = UserRecord(
            email="user@example.com",
            hashed_password="h",
            auth_provider="email",
            is_verified=True,
            is_active=True,
            role=DVTDefaultRoles.USER.value,
            organization_id=org.id,
        )
        session.add(user)
        await session.flush()
        actor = MasterFormActor(user.id, org.id)
        forms = build_master_forms_use_cases(session)
        form = (
            await forms.create_form.execute(actor, "Items", schema=_schema("Product code"))
        ).form
        session.add(ProjectRecord(id="p", name="Project", user_id=user.id, organization_id=org.id))
        await session.flush()
        scope = {"project_id": "p", "organization_id": org.id, "user_id": user.id}
        for node_id, inputs in (
            ("latest", {"form_id": NodeInputConstantValue(value=form.id).model_dump()}),
            ("pinned", {"form_id": form.id, "version_number": {"__dvt_type": "const", "value": 1}}),
            ("query", {}),
        ):
            session.add(
                GraphNodeRecord(
                    **scope,
                    ui_id=node_id,
                    type="custom",
                    position_x=0,
                    position_y=0,
                    name="DataFrameQuery" if node_id == "query" else "ReadMasterForm",
                    display_name=node_id,
                    input_values=inputs,
                )
            )
        session.add(
            GraphEdgeRecord(
                **scope,
                ui_id="edge",
                type="default",
                source="latest",
                source_handle="output-output",
                target="query",
                target_handle="input-df",
            )
        )
        await session.commit()
        yield session, actor, form.id


@pytest.mark.parametrize("mode", [PipelineExecutionMode.METADATA_ONLY, PipelineExecutionMode.FULL])
async def test_pipeline_records_master_form_comments(
    graph, async_test_db_engine, monkeypatch, mode
):
    session, actor, form_id = graph
    monkeypatch.setattr("src.db.AsyncSessionLocal", async_sessionmaker(async_test_db_engine))
    monkeypatch.setattr(
        "src.nodes.extract.read_master_form.node.default_metadata_engine", async_test_db_engine
    )
    task = TaskInternal(
        user_id=actor.user_id,
        organization_id=actor.organization_id,
        project_id="p",
        task_id="task",
        mode=mode,
        project_settings=ProjectSettings(),
        project_variables=ProjectVariables(variables={}),
        pipeline={
            "latest": NodeData(
                name="ReadMasterForm",
                inputs={"form_id": NodeInputConstantValue(value=form_id)},
            )
        },
    )
    result = await PipelineProcessor(task=task, on_node_metadata=on_node_metadata_catalog).process()
    assert result.success
    (observation,) = await SQLAlchemyNodePortObservationRepository(session).list_for_node(
        "p", "latest"
    )
    assert observation.columns[0].comment == "Product code"
    assert observation.task_id == "task"
    catalog = build_data_catalog_use_cases(session=session)
    fields = await catalog.get_node_fields.execute(
        project_id="p", organization_id=actor.organization_id, node_id="query"
    )
    assert fields.fields[0].description == "Product code"
    assert fields.fields[0].provenance == LineageProvenance.INHERITED
    await build_master_forms_use_cases(session).save_schema.execute(actor, form_id, _schema(None))
    updated = await catalog.get_node_fields.execute(
        project_id="p", organization_id=actor.organization_id, node_id="latest"
    )
    assert updated.fields[0].description is None
    assert updated.fields[0].provenance == LineageProvenance.NONE


async def test_catalog_tracks_published_fields_and_manual_overrides_without_a_run(graph):
    session, actor, form_id = graph
    scope = {"project_id": "p", "organization_id": actor.organization_id}
    catalog = build_data_catalog_use_cases(session=session)
    forms = build_master_forms_use_cases(session)
    overview = await catalog.get_project_columns.execute(**scope)
    assert {row.description.text for row in overview.groups} == {"Product code"}
    assert {row.description.provenance for row in overview.groups} == {LineageProvenance.SOURCE}
    await session.commit()

    async def columns(node_id):
        result = await catalog.get_node_fields.execute(**scope, node_id=node_id)
        return [(column.name, column.description) for column in result.fields]

    await forms.save_schema.execute(actor, form_id, _schema("Stock identifier"))
    assert await columns("pinned") == [("SKU", "Stock identifier")]
    await forms.save_schema.execute(actor, form_id, _schema("Reference", name="Code"))
    assert await columns("query") == [("Code", "Reference")]
    assert await columns("pinned") == [("SKU", "Stock identifier")]
    await catalog.set_node_column_descriptions.execute(
        **scope,
        node_id="latest",
        actor_user_id=actor.user_id,
        changes=[ColumnDescriptionChange("Code", "Catalog override")],
    )
    assert await columns("query") == [("Code", "Catalog override")]
    await forms.save_schema.execute(actor, form_id, _schema(None, name="Code"))
    assert await columns("query") == [("Code", "Catalog override")]
    await catalog.set_node_column_descriptions.execute(
        **scope,
        node_id="latest",
        actor_user_id=actor.user_id,
        changes=[ColumnDescriptionChange("Code", None)],
    )
    assert await columns("query") == [("Code", None)]
    assert await columns("pinned") == [("SKU", "Stock identifier")]
    descriptions = await resolve_port_descriptions(
        session=session, project_id="p", node_id="pinned", port="output"
    )
    assert descriptions == {"SKU": "Stock identifier"}


@pytest.mark.parametrize("case", ["foreign", "deleted", "draft", "missing", "linked"])
async def test_unavailable_selection_never_reuses_a_previous_comment(graph, case):
    session, actor, form_id = graph
    now = datetime.now(UTC)
    if case == "foreign":
        org = OrganizationRecord(name="Other")
        session.add(org)
        await session.flush()
        form = await session.get(MasterFormRecord, form_id)
        form.organization_id = org.id
    elif case == "deleted":
        form = await session.get(MasterFormRecord, form_id)
        form.deleted_at = now
    elif case == "draft":
        await session.execute(sa.update(MasterFormVersionRecord).values(status="MIGRATING"))
    elif case == "missing":
        await session.execute(
            sa.update(GraphNodeRecord)
            .where(GraphNodeRecord.ui_id == "pinned")
            .values(input_values={"form_id": form_id, "version_number": 999})
        )
    else:
        session.add(
            GraphEdgeRecord(
                project_id="p",
                organization_id=actor.organization_id,
                user_id=actor.user_id,
                ui_id="version",
                type="default",
                source="query",
                source_handle="output-output",
                target="pinned",
                target_handle="input-version_number",
            )
        )
    await SQLAlchemyNodePortObservationRepository(session).upsert_many(
        [
            ObservedPortSchema(
                "p",
                "pinned",
                "output",
                (ObservedField("SKU", comment="Stale comment"),),
                now,
                graph_revision=-1,
            )
        ]
    )
    await session.commit()
    catalog = build_data_catalog_use_cases(session=session)
    fields = await catalog.get_node_fields.execute(
        project_id="p", organization_id=actor.organization_id, node_id="pinned"
    )
    assert fields.status == PortStatus.UNRESOLVED
    assert not fields.fields
