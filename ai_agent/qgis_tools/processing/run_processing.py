from typing import Any

from qgis.core import Qgis

from ai_agent.config import limits
from ai_agent.i18n import tr
from ai_agent.qgis_tools.base import EGRESS_FEATURE_VALUES, SAFETY_DESTRUCTIVE, SAFETY_WRITE, BaseTool
from ai_agent.qgis_tools.common.background import Background
from ai_agent.qgis_tools.common.expressions import refuse_unsafe_functions
from ai_agent.qgis_tools.processing.background_run import ProcessingInBackground, repair_hint, runs_in_background
from ai_agent.qgis_tools.processing.deadline import DeadlineFeedback
from ai_agent.qgis_tools.processing.destinations import (
    check_destinations,
    database_destinations,
    destination_values,
    make_output_folders,
    name_layer_outputs,
    with_full_paths,
)
from ai_agent.qgis_tools.processing.effects import (
    contacts_network,
    creates_folders,
    needs_own_confirmation,
    writes_external_data,
)
from ai_agent.qgis_tools.processing.loose import check_crs_values, read_loosely, rename_parameters
from ai_agent.qgis_tools.processing.preflight import check_expressions, check_layer_kinds, match_fields
from ai_agent.qgis_tools.processing.units import check_distance_units
from ai_agent.qgis_tools.processing.utils import (
    check_layers_exist,
    check_output_name_free,
    check_parameter_names,
    check_parameter_values,
    coerce_parameters,
    destination_parameter_names,
    empty_output_warnings,
    expression_texts,
    find_algorithm,
    layer_destination_names,
    loaded_layer_names,
    name_result_layer,
    normalize_output,
    project_layer_ids,
)

PROCESSING_MISSING_MSG = "The Processing plugin is not available. Enable it in Plugins → Manage and Install Plugins."
MAX_SUMMARY_PARAMS = 3


class RunProcessingTool(BaseTool):
    name = "run_processing"
    description = (
        "Run a QGIS processing algorithm with the given parameters. "
        "Check the signature with describe_processing first. "
        "By default the result is added to the project."
    )
    skill = "processing"
    safety = SAFETY_WRITE
    network_access = False
    egress = EGRESS_FEATURE_VALUES
    argument_aliases = {
        "algorithm": "algorithm_id",
        "params": "parameters",
        "output_layer_name": "output_name",
        "output_layer": "output_name",
        "overwrite": "overwrite_outputs",
    }
    constraints = [
        "The algorithm identifier must exist in the registry",
        "Parameter names must match describe_processing exactly",
        "Distances in metres require a layer in a metric CRS",
        "Existing filesystem outputs are never replaced unless overwrite_outputs=true",
    ]
    examples = ["Build a 500 metre buffer around the roads", "Reproject the layer to UTM"]
    params_schema = [
        {
            "name": "algorithm_id",
            "type": "string",
            "description": "Algorithm identifier, for example native:buffer",
            "required": True,
        },
        {
            "name": "parameters",
            "type": "object",
            "description": (
                "Object holding the algorithm parameters. Layers are given by name, "
                "the output is usually 'TEMPORARY_OUTPUT'."
            ),
            "required": True,
        },
        {
            "name": "output_name",
            "type": "string",
            "description": ("Name for the resulting layer. Set it when a later step will refer to this result."),
            "required": False,
        },
        {
            "name": "load_output",
            "type": "boolean",
            "description": "Add the result to the project (true by default)",
            "required": False,
        },
        {
            "name": "overwrite_outputs",
            "type": "boolean",
            "description": (
                "Allow Processing destination parameters to replace existing files. "
                "Requires an additional destructive confirmation."
            ),
            "required": False,
        },
    ]

    def prepare(self, params: dict[str, Any]) -> dict[str, Any]:
        algorithm, prepared, output_name = self._prepare(params)
        check_output_name_free(output_name)
        destination_names = destination_parameter_names(algorithm)
        check_destinations(prepared, bool(params.get("overwrite_outputs")), destination_names)
        return {
            **params,
            "algorithm_id": algorithm.id(),
            "parameters": prepared,
            **({"output_name": output_name} if output_name else {}),
            "_destination_names": destination_names,
            "_algorithm_security_risk": _security_risk(algorithm),
        }

    def safety_for(self, params: dict[str, Any]) -> str:
        if _known_external_algorithm(params) or needs_own_confirmation(str(params.get("algorithm_id") or "")):
            return SAFETY_DESTRUCTIVE
        if bool(params.get("overwrite_outputs")):
            return SAFETY_DESTRUCTIVE
        arguments = params.get("parameters")
        if isinstance(arguments, dict) and database_destinations(arguments, params.get("_destination_names")):
            return SAFETY_DESTRUCTIVE
        return SAFETY_WRITE

    def has_network_access(self, params: dict[str, Any]) -> bool:
        return contacts_network(str(params.get("algorithm_id") or ""))

    def has_external_effect(self, params: dict[str, Any]) -> bool:
        arguments = params.get("parameters")
        return (
            _known_external_algorithm(params)
            or creates_folders(str(params.get("algorithm_id") or ""))
            or (isinstance(arguments, dict) and bool(destination_values(arguments, params.get("_destination_names"))))
        )

    def summarize_call(self, params: dict[str, Any]) -> str:
        algorithm_id = (params.get("algorithm_id") or "").strip()
        arguments = params.get("parameters") or {}
        shown = ", ".join(f"{key}={value}" for key, value in list(arguments.items())[:MAX_SUMMARY_PARAMS])
        tail = "…" if len(arguments) > MAX_SUMMARY_PARAMS else ""
        output_name = (params.get("output_name") or "").strip()
        result_part = f" → '{output_name}'" if output_name else ""
        return tr("Run {0} ({1}{2}){3}.").format(algorithm_id, shown, tail, result_part)

    def detail_call(self, params: dict[str, Any]) -> str:
        algorithm_id = str(params.get("algorithm_id") or "").strip()
        arguments = params.get("parameters")
        lines = [tr("Algorithm: {0}").format(algorithm_id or tr("unknown"))]
        if isinstance(arguments, dict) and arguments:
            lines.append(tr("Parameters:"))
            lines.extend(f"  {key} = {value}" for key, value in arguments.items())
        else:
            lines.append(tr("No parameters."))
        return "\n".join(lines)

    def start(self, params: dict[str, Any]) -> Background | None:
        algorithm, prepared, load_output, output_name = self._ready(params)
        if not runs_in_background(algorithm):
            return None
        self._get_runner(load_output)
        layers_before = project_layer_ids()
        return ProcessingInBackground(
            algorithm.id(),
            prepared,
            load_output,
            lambda result: _payload(algorithm.id(), prepared, result, output_name, layers_before),
            limits.tool_seconds(),
        )

    def execute(self, params: dict[str, Any]) -> dict[str, Any]:
        algorithm, prepared, load_output, output_name = self._ready(params)
        runner = self._get_runner(load_output)
        feedback = DeadlineFeedback(limits.tool_seconds())
        layers_before = project_layer_ids()
        try:
            # runAndLoadResults swaps the destinations for objects JSON cannot hold: it gets its own copy.
            result = runner(algorithm.id(), dict(prepared), feedback=feedback)
        except Exception as err:
            if feedback.timed_out:
                raise TimeoutError(feedback.timeout_message()) from None
            hint = repair_hint(algorithm, prepared, str(err))
            if hint:
                raise RuntimeError(f"{err} {hint}") from None
            raise
        if feedback.timed_out:
            raise TimeoutError(feedback.timeout_message())
        return _payload(algorithm.id(), prepared, result, output_name, layers_before)

    def _ready(self, params: dict[str, Any]) -> tuple[Any, dict[str, Any], bool, str]:
        algorithm, prepared, output_name = self._prepare(params)
        # Only now: while the plan was queued, a layer an earlier step makes did not exist yet.
        check_layers_exist(algorithm, prepared)
        destination_names = destination_parameter_names(algorithm)
        check_destinations(prepared, bool(params.get("overwrite_outputs")), destination_names)
        make_output_folders(prepared, destination_names)
        return algorithm, prepared, self._resolve_load_output(params), output_name

    @staticmethod
    def _prepare(params: dict[str, Any]) -> tuple[Any, dict[str, Any], str]:
        algorithm = find_algorithm(params.get("algorithm_id") or "")
        arguments = params.get("parameters")
        if not isinstance(arguments, dict):
            raise ValueError("The parameters argument must be an object.")
        arguments = rename_parameters(algorithm, arguments)
        check_parameter_names(algorithm, arguments)
        prepared = match_fields(algorithm, coerce_parameters(algorithm, read_loosely(algorithm, arguments)))
        prepared, output_name = name_layer_outputs(
            prepared, layer_destination_names(algorithm), str(params.get("output_name") or "")
        )
        prepared = with_full_paths(prepared, destination_parameter_names(algorithm))
        for name, text in expression_texts(algorithm, prepared):
            refuse_unsafe_functions(text, name)
        check_parameter_values(algorithm, prepared)
        check_crs_values(algorithm, prepared)
        check_layer_kinds(algorithm, prepared)
        check_expressions(algorithm, prepared)
        check_distance_units(algorithm, prepared)
        return algorithm, prepared, output_name

    @staticmethod
    def _resolve_load_output(params: dict[str, Any]) -> bool:
        load_output = params.get("load_output")
        return True if load_output is None else bool(load_output)

    @staticmethod
    def _get_runner(load_output: bool) -> Any:
        try:
            import processing
        except ImportError:
            raise RuntimeError(PROCESSING_MISSING_MSG) from None
        return processing.runAndLoadResults if load_output else processing.run


def _payload(
    algorithm_id: str,
    prepared: dict[str, Any],
    result: Any,
    output_name: str,
    layers_before: set[str],
) -> dict[str, Any]:
    # What the project holds now, not what was asked for: a split writes files and a selection makes no layer.
    layer_name = name_result_layer(result, output_name, layers_before)
    loaded = loaded_layer_names(layers_before)
    payload = {
        "algorithm_id": algorithm_id,
        "loaded_to_project": bool(loaded),
        "result_layer_name": layer_name,
        "parameters_used": prepared,
        "outputs": normalize_output(result),
    }
    if len(loaded) > 1:
        payload["loaded_layers"] = loaded
    warnings = empty_output_warnings(result, layers_before)
    if warnings:
        payload["warnings"] = warnings
    return payload


def _known_external_algorithm(params: dict[str, Any]) -> bool:
    return writes_external_data(str(params.get("algorithm_id") or ""), bool(params.get("_algorithm_security_risk")))


def _security_risk(algorithm: Any) -> bool:
    try:
        return bool(algorithm.flags() & Qgis.ProcessingAlgorithmFlag.SecurityRisk)
    except AttributeError:
        return False
