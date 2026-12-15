import re
from collections.abc import Callable
from typing import Any

from qgis.core import (
    Qgis,
    QgsApplication,
    QgsMapLayer,
    QgsProcessingAlgRunnerTask,
    QgsProcessingFeedback,
    QgsProcessingOutputLayerDefinition,
    QgsProcessingOutputMapLayer,
    QgsProcessingOutputMultipleLayers,
    QgsProcessingOutputRasterLayer,
    QgsProcessingOutputVectorLayer,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterVectorDestination,
    QgsProject,
    QgsTask,
)

from ai_agent.qgis_tools.common.background import Background
from ai_agent.qgis_tools.processing.deadline import TIMED_OUT

FAILED = "There were errors executing the algorithm{0}"
# QGIS stops most algorithms at the first invalid geometry and words that in its own language: the feature it
# numbers is read back instead.
FEATURE_NUMBER = re.compile(r"\d+")
MAX_FEATURE_NUMBERS = 5
REPAIR_ALGORITHM = "native:fixgeometries"
REPAIRABLE_TYPES = ("source", "vector")
REPAIR_HINT = (
    "Repair the layer first and run this step on the result: "
    'run_processing(algorithm_id="native:fixgeometries", parameters={{"INPUT": "{layer}"}}, '
    'output_name="{layer} fixed").'
)
REPAIRED_WARNING = (
    "Layer '{layer}' has invalid geometries, so this step ran on a repaired copy of it (native:fixgeometries). "
    "The layer itself is unchanged."
)
PROJECT_DESTINATIONS = (
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterVectorDestination,
    QgsProcessingParameterRasterDestination,
)
LAYER_OUTPUTS = (
    QgsProcessingOutputVectorLayer,
    QgsProcessingOutputRasterLayer,
    QgsProcessingOutputMapLayer,
)


def repair_hint(algorithm: Any, parameters: dict[str, Any], reason: str) -> str:
    broken = broken_input(algorithm, parameters, reason)
    return REPAIR_HINT.format(layer=broken[1].name()) if broken else ""


def broken_input(algorithm: Any, parameters: dict[str, Any], reason: str) -> tuple[str, Any] | None:
    numbers = [int(number) for number in FEATURE_NUMBER.findall(reason)[:MAX_FEATURE_NUMBERS]]
    for definition in algorithm.parameterDefinitions():
        value = parameters.get(definition.name())
        layer = QgsProject.instance().mapLayer(value) if isinstance(value, str) else None
        if layer is None or str(definition.type()).lower() not in REPAIRABLE_TYPES:
            continue
        if any(_is_invalid(layer, number) for number in numbers):
            return definition.name(), layer
    return None


def _is_invalid(layer: Any, feature_id: int) -> bool:
    try:
        geometry = layer.getFeature(feature_id).geometry()
        return not geometry.isNull() and not geometry.isGeosValid()
    except Exception:
        return False


def runs_in_background(algorithm: Any) -> bool:
    try:
        return not bool(algorithm.flags() & Qgis.ProcessingAlgorithmFlag.NoThreading)
    except AttributeError:
        return False


class ProcessingInBackground(Background):
    def __init__(
        self,
        algorithm_id: str,
        parameters: dict[str, Any],
        load_output: bool,
        finish: Callable[[dict[str, Any]], dict[str, Any]],
        seconds: float,
    ) -> None:
        super().__init__(seconds, TIMED_OUT)
        self._algorithm_id = algorithm_id
        self._parameters = dict(parameters)
        self._load_output = load_output
        self._finish = finish
        # Held until the task is over: QGIS keeps only references to them.
        self._algorithm: Any = None
        self._context: Any = None
        self._feedback = _ErrorsKept()
        self._task: Any = None
        self._repaired: dict[str, str] = {}

    def _launch(self) -> None:
        from processing.tools.dataobjects import createContext

        self._algorithm = QgsApplication.processingRegistry().createAlgorithmById(self._algorithm_id)
        if self._algorithm is None:
            raise ValueError(f"Algorithm not found: {self._algorithm_id}.")
        if self._load_output:
            _point_outputs_at_project(self._algorithm, self._parameters)
        self._context = createContext(self._feedback)
        ok, message = self._algorithm.checkParameterValues(self._parameters, self._context)
        if not ok:
            raise ValueError(f"Unable to execute algorithm: {message}")
        self._run(self._algorithm, self._parameters, self._executed)

    def _run(self, algorithm: Any, parameters: dict[str, Any], done: Callable[[bool, Any], None]) -> None:
        flags = QgsTask.Flag.CanCancel | QgsTask.Flag.Hidden
        task = QgsProcessingAlgRunnerTask(algorithm, parameters, self._context, self._feedback, flags)
        if task.isCanceled():
            # The task cancels itself when prepare() refuses the parameters; the feedback holds why.
            raise ValueError(FAILED.format(self._feedback.reason()))
        task.progressChanged.connect(self._report)

        def executed(ok: bool, results: Any) -> None:
            # The task manager deletes the task after this signal.
            self._task = None
            outputs = dict(results or {})
            self._after_task(lambda: done(ok, outputs))

        task.executed.connect(executed)
        self._task = task
        QgsApplication.taskManager().addTask(task)

    def _halt(self) -> None:
        if self._task is not None:
            self._task.cancel()

    def _executed(self, ok: bool, results: Any) -> None:
        if not ok or self._stopped_because is not None:
            reason = self._feedback.reason()
            if self._stopped_because is None and self._repairs(reason):
                return
            # A stop that came while the results waited in the queue loads nothing.
            self._end(RuntimeError(FAILED.format(reason)))
            return
        try:
            outputs = dict(results or {})
            if self._load_output:
                _load_results(self._algorithm, self._context, self._parameters, self._feedback)
            else:
                outputs = _take_result_layers(self._algorithm, self._context, outputs)
            payload = self._finish(outputs)
            for layer in dict.fromkeys(self._repaired.values()):
                payload.setdefault("warnings", []).append(REPAIRED_WARNING.format(layer=layer))
            self._end(payload)
        except Exception as err:
            self._end(err)

    def _repairs(self, reason: str) -> bool:
        broken = broken_input(self._algorithm, self._parameters, reason)
        if broken is None:
            return False
        name, layer = broken
        failed = RuntimeError(f"{FAILED.format(reason)} {REPAIR_HINT.format(layer=layer.name())}")

        def repaired(ok: bool, results: Any) -> None:
            made = dict(results or {}).get("OUTPUT") if ok and self._stopped_because is None else None
            try:
                # Out of the context's store: a later task's own context would not find the copy by its id.
                fixed = self._context.takeResultLayer(made) if made else None
                if fixed is None:
                    raise failed
                self._repaired[name] = layer.name()
                self._parameters[name] = fixed
                self._feedback.errors.clear()
                self._run(self._algorithm, self._parameters, self._executed)
            except Exception as err:
                self._end(err)

        try:
            repair = QgsApplication.processingRegistry().createAlgorithmById(REPAIR_ALGORITHM)
            self._run(repair, {"INPUT": layer.id(), "OUTPUT": "TEMPORARY_OUTPUT"}, repaired)
        except Exception:
            return False
        return True


def _load_results(algorithm: Any, context: Any, parameters: dict[str, Any], feedback: Any) -> None:
    try:
        from processing.gui.Postprocessing import handleAlgorithmResults
    except ImportError:
        # QGIS 4.4 took result loading out of the Processing plugin: the registry does it.
        QgsApplication.processingRegistry().handleAlgorithmResults(algorithm, context, parameters, feedback)
        return
    handleAlgorithmResults(algorithm, context, feedback)


class _ErrorsKept(QgsProcessingFeedback):
    def __init__(self) -> None:
        super().__init__()
        self.errors: list[str] = []

    def reportError(self, error: str, fatalError: bool = False) -> None:
        self.errors.append(str(error))
        super().reportError(error, fatalError)

    def reason(self) -> str:
        return (": " + "; ".join(self.errors)) if self.errors else "."


def _point_outputs_at_project(algorithm: Any, parameters: dict[str, Any]) -> None:
    for definition in algorithm.parameterDefinitions():
        name = definition.name()
        if name not in parameters or not isinstance(definition, PROJECT_DESTINATIONS):
            continue
        value = parameters[name]
        if isinstance(value, QgsProcessingOutputLayerDefinition):
            value.destinationProject = QgsProject.instance()
        else:
            parameters[name] = QgsProcessingOutputLayerDefinition(value, QgsProject.instance())


def _take_result_layers(algorithm: Any, context: Any, results: dict[str, Any]) -> dict[str, Any]:
    for output in algorithm.outputDefinitions():
        name = output.name()
        if name not in results:
            continue
        if isinstance(output, LAYER_OUTPUTS) and not isinstance(results[name], QgsMapLayer):
            layer = context.takeResultLayer(results[name])
            if layer:
                results[name] = layer
        elif isinstance(output, QgsProcessingOutputMultipleLayers) and results[name]:
            results[name] = [
                (context.takeResultLayer(item) or item) if not isinstance(item, QgsMapLayer) else item
                for item in results[name]
            ]
    return results
