"""Operations permitted for protected ETL design and execution. Deny new tools by default."""

from enum import StrEnum


class MCPAccessMode(StrEnum):
    STRICT = "strict"
    ANONYMIZED = "anonymized"
    FULL = "full"


DESIGN_NODES = frozenset(
    {
        "GetExistDBConnection",
        "ReadTableFromDBV3",
        "ReadMasterForm",
        "JsonToDataFrame",
        "DataFrameToJson",
        "DataFrameCastColumnType",
        "DataFrameDropColumns",
        "DataFrameFillNA",
        "DataFrameFilter",
        "DataFrameGroupByAgg",
        "DataFrameJoin",
        "DataFrameRenameColumns",
        "DataFrameSelectColumns",
        "DataFrameSortValues",
        "DataFrameUnion",
    }
)

DESIGN_TOOLS = frozenset(
    {
        "list_projects",
        "get_project",
        "create_project",
        "get_project_graph",
        "validate_graph_changes",
        "apply_graph_changes",
        "search_nodes",
        "get_node_definition",
        "list_connections",
        "get_connection",
        "browse_database",
        "get_database_table",
        "list_master_forms",
        "get_master_form",
        "run_project",
        "get_task",
        "wait_task",
    }
)
