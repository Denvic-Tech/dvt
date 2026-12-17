import traceback

import pandas as pd
from dask import dataframe as dd

from src.logger import logger
from src.node_dsl import DFOutputBaseNode, InputField, OutputField


class DataFrameExecCode(DFOutputBaseNode):
    TITLE = "Execute Python Code on DataFrame"
    ICON_KEY = "dataframe-exec-code"
    EMOJI = "💻"
    CATEGORY = "Transform"
    # ВНИМАНИЕ: Выполнение произвольного кода может быть небезопасно!
    # Рассмотрите использование более безопасных альтернатив, если возможно.

    df: dd.DataFrame = InputField(
        agent_description=(
            "Connect a Dask DataFrame; it is exposed to code as df_in. Prefer specialized "
            "transforms and justify the custom-code node in its comment."
        ),
    )
    code: str = InputField(
        agent_description=(
            "Use only when specialized transforms cannot express the task; give the reason in the "
            "node comment. Code sees df_in (Dask), pd, dd, node, logger, input_variables, "
            "project_variables and output_variables, and must assign a Dask DataFrame to df_out; "
            "a pandas or missing df_out fails. Compute on Dask with lazy DataFrame, Series and "
            "Scalar operations; use a reduction such as df_in['x'].sum() directly in expressions. "
            "Do not call compute(), persist(), len(), head() or iterrows(), do not convert data to "
            "pandas or numpy, and do not force repartition(npartitions=1). Use map_partitions only "
            "for row-local logic, with meta built from df_in._meta. Avoid reset_index(); "
            "groupby(...).agg(...).reset_index() is the accepted way to turn group keys into "
            "columns. A single-file SaveExcel downstream computes the whole result in worker "
            "memory. The code also runs in metadata-only runs."
        ),
        multiline=True, default="df_out = df_in",
    )  # Python код
    # Код должен присвоить результат переменной df_out

    output: dd.DataFrame = OutputField()  # Выходной DataFrame

    def process(self):
        logger.warning("Executing arbitrary Python code on DataFrame. Ensure the code is trusted.")
        output_var_name = "df_out"  # Ожидаемое имя выходной переменной

        # Pass the node's own dict so that writes made by the code are published.
        output_variables = self.output_variables
        if not isinstance(output_variables, dict):
            output_variables = {}
            self.output_variables = output_variables

        exec_env = {
            "__builtins__": __builtins__,
            "node": self,
            "logger": logger,
            "input_variables": self.immutable_input_variables,
            "output_variables": output_variables,
            "project_variables": self.immutable_project_variables,
            "pd": pd,
            "dd": dd,
            "df_in": self.df,
        }

        try:
            # Исполняем код в локальном окружении
            exec(self.code, exec_env, exec_env)  # Передаем только pandas в globals
        except Exception as e:
            logger.error(f"Error executing custom code: {e}")
            logger.debug(traceback.format_exc())
            raise ValueError(f"Error in provided Python code: {e}")

        # Проверяем, была ли создана выходная переменная
        if output_var_name not in exec_env:
            raise ValueError(
                f"Output variable '{output_var_name}' not found after executing code. Make sure your code assigns the result to '{output_var_name}'.")

        result = exec_env[output_var_name]
        if not isinstance(result, dd.DataFrame):
            raise ValueError(f"Result variable '{output_var_name}' is not a dask DataFrame (type: {type(result)}).")

        self.output = result.copy()
        logger.info(f"Custom code execution finished. Output DataFrame shape: {self.output.shape}")
