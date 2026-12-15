import sys
import types
import unittest
from unittest import mock

from ai_agent.qgis_tools.common import background
from ai_agent.qgis_tools.common.background import STOPPED, Background, InTask, download_progress
from ai_agent.qgis_tools.processing import background_run
from ai_agent.qgis_tools.processing.background_run import ProcessingInBackground

TIMEOUT = "Stopped at the {seconds} s tool timeout."


def at_once():
    return mock.patch.object(background.QTimer, "singleShot", side_effect=lambda ms, slot: slot())


class Halting(Background):
    def __init__(self, seconds=None, launch_error=None):
        super().__init__(seconds, TIMEOUT)
        self.halts = 0
        self._error = launch_error

    def _launch(self):
        if self._error is not None:
            raise self._error

    def _halt(self):
        self.halts += 1


class BackgroundLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.ended = []
        self.deferred = []
        patcher = mock.patch.object(
            background.QTimer, "singleShot", side_effect=lambda ms, slot: self.deferred.append(slot)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(background._RUNNING.clear)

    def started(self, work):
        work.finished.connect(self.ended.append)
        work.start()
        return work

    def test_a_launch_that_fails_ends_only_after_start_returned(self):
        work = self.started(Halting(launch_error=RuntimeError("no task manager")))
        self.assertEqual(self.ended, [], "finished arrived before start returned")
        self.assertIn(work, background._RUNNING)
        self.deferred[0]()
        self.assertEqual([str(outcome) for outcome in self.ended], ["no task manager"])
        self.assertNotIn(work, background._RUNNING)

    def test_the_time_limit_stops_the_work_and_names_itself(self):
        work = self.started(Halting(seconds=5))
        self.assertEqual(work._limit.started, 1)
        work._limit.fire()
        work.cancel()
        self.assertEqual(work.halts, 1, "a second stop halted the work again")
        work._end({"layers": ["late"]})
        self.assertIsInstance(self.ended[0], TimeoutError)
        self.assertEqual(str(self.ended[0]), "Stopped at the 5 s tool timeout.")

    def test_progress_counts_and_the_outcome_arrive_once_and_stop_at_the_end(self):
        work = self.started(Halting())
        progress, counts = [], []
        work.progressed.connect(progress.append)
        work.counted.connect(counts.append)
        work._report(40)
        work._count(1024)
        work._end({"layers": ["roads"]})
        work._report(90)
        work._count(4096)
        work._end({"layers": ["again"]})
        work.cancel()
        self.assertEqual((progress, counts), ([40.0], [1024]))
        self.assertEqual(self.ended, [{"layers": ["roads"]}])
        self.assertEqual(work.halts, 0, "a stop after the end reached the work")
        self.assertEqual(work._limit.stopped, 1)


class InTaskOutcomeTest(unittest.TestCase):
    def setUp(self):
        self.ended = []
        for patcher in (
            mock.patch.object(background, "QgsApplication"),
            mock.patch.object(background.QgsTask, "cancel", create=True),
            at_once(),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(background._RUNNING.clear)

    def finish(self, work_function, complete):
        work = InTask("download", work_function, complete)
        work.finished.connect(self.ended.append)
        work.start()
        task = work._task
        task.finished(task.run())
        return work

    def test_a_result_that_cannot_be_made_on_the_main_thread_is_the_outcome(self):
        def complete(value):
            raise ValueError("The answer has no features.")

        self.finish(lambda feedback: b"{}", complete)
        self.assertEqual([str(outcome) for outcome in self.ended], ["The answer has no features."])

    def test_a_work_that_raises_ends_with_its_error_not_a_crash(self):
        made = []
        self.finish(lambda feedback: 1 / 0, made.append)
        self.assertEqual(made, [])
        self.assertIsInstance(self.ended[0], ZeroDivisionError)

    def test_a_work_cancelled_by_its_feedback_keeps_nothing(self):
        made = []

        def work(feedback):
            feedback.cancel()
            return "partial answer"

        self.finish(work, made.append)
        self.assertEqual(made, [])
        self.assertEqual([str(outcome) for outcome in self.ended], [STOPPED])

    def test_a_finished_task_whose_report_fails_is_logged_not_raised(self):
        def done(value, error):
            raise RuntimeError("the batch is gone")

        task = background._Worker("download", lambda feedback: "answer", done)
        with mock.patch.object(background.QgsMessageLog, "logMessage") as log:
            task.finished(task.run())
        self.assertIn("RuntimeError", log.call_args.args[0])


class DownloadProgressTest(unittest.TestCase):
    def test_bytes_and_percent_reach_the_feedback_and_stay_within_bounds(self):
        feedback = mock.Mock()
        report = download_progress(feedback)
        report(512, 2048)
        report(4096, 2048)
        report(100, 0)
        report(-5, -1)
        self.assertEqual([item.args[0] for item in feedback.setProcessedCount.call_args_list], [512, 4096, 100, 0])
        self.assertEqual([item.args[0] for item in feedback.setProgress.call_args_list], [25.0, 100.0])


class AfterTheTaskTest(unittest.TestCase):
    def setUp(self):
        self.deferred = []
        patcher = mock.patch.object(
            background.QTimer, "singleShot", side_effect=lambda ms, slot: self.deferred.append(slot)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(background._RUNNING.clear)

    def test_a_download_ends_only_after_qgis_is_done_with_its_task(self):
        ended = []
        work = InTask("download", lambda feedback: "answer", lambda value: {"layers": [value]})
        work.finished.connect(ended.append)
        with mock.patch.object(background, "QgsApplication"):
            work.start()
            task = work._task
            task.finished(task.run())
        self.assertEqual((ended, work._task), ([], None), "the next step would start inside the task's own ending")
        self.deferred.pop()()
        self.assertEqual(ended, [{"layers": ["answer"]}])

    def test_an_algorithm_reports_after_qgis_is_done_with_its_task(self):
        ended = []
        work = ProcessingInBackground("native:centroids", {}, False, lambda outputs: {"outputs": outputs}, 60)
        work.finished.connect(ended.append)
        work._algorithm, work._context = mock.Mock(outputDefinitions=lambda: []), mock.Mock()
        with (
            mock.patch.object(background_run, "QgsProcessingAlgRunnerTask", _Task),
            mock.patch.object(background_run.QgsApplication, "taskManager"),
        ):
            work._run(work._algorithm, {}, work._executed)
        _Task.made[-1].executed.slot(True, {"OUTPUT": "Centroids_id"})
        self.assertEqual((ended, work._task), ([], None))
        self.deferred.pop()()
        self.assertEqual(ended, [{"outputs": {"OUTPUT": "Centroids_id"}}])

    def test_a_step_that_breaks_after_its_task_ends_with_the_error(self):
        ended = []
        work = Halting()
        work.finished.connect(ended.append)
        work.start()
        work._after_task(lambda: 1 / 0)
        self.deferred.pop()()
        self.assertIsInstance(ended[0], ZeroDivisionError)


class StopAfterTheWorkTest(unittest.TestCase):
    def setUp(self):
        patcher = at_once()
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_download_stopped_while_its_ending_waits_adds_nothing(self):
        made, ended = [], []
        work = InTask("download", lambda feedback: "answer", lambda value: made.append(value) or {"layers": []})
        work.finished.connect(ended.append)
        with (
            mock.patch.object(background, "QgsApplication"),
            mock.patch.object(background.QgsTask, "cancel", create=True),
        ):
            work.start()
            task = work._task
            self.assertTrue(task.run(), "the work itself ran to its end")
            work.cancel()
            task.finished(True)
        self.assertEqual(made, [], "the answer was turned into layers after the Stop")
        self.assertEqual([str(outcome) for outcome in ended], [STOPPED])

    def test_an_algorithm_stopped_while_its_results_wait_loads_nothing(self):
        loaded, made, ended = [], [], []
        postprocessing = types.ModuleType("processing.gui.Postprocessing")
        postprocessing.handleAlgorithmResults = lambda *args: loaded.append(args)
        modules = {
            "processing": types.ModuleType("processing"),
            "processing.gui": types.ModuleType("processing.gui"),
            "processing.gui.Postprocessing": postprocessing,
        }
        work = ProcessingInBackground("native:centroids", {}, True, lambda outputs: made.append(outputs) or {}, 60)
        work.finished.connect(ended.append)
        work.cancel()
        with mock.patch.dict(sys.modules, modules):
            work._executed(True, {"OUTPUT": "Centroids_id"})
        self.assertEqual((loaded, made), ([], []), "the results were loaded into the project after the Stop")
        self.assertEqual([str(outcome) for outcome in ended], [STOPPED])

    def test_results_load_through_the_registry_where_the_plugin_has_no_loader(self):
        made, ended = [], []
        work = ProcessingInBackground(
            "native:centroids", {"INPUT": "pts"}, True, lambda out: made.append(out) or {}, 60
        )
        work.finished.connect(ended.append)
        work._algorithm, work._context = object(), object()
        registry = mock.Mock()
        modules = {"processing": types.ModuleType("processing"), "processing.gui": None}
        with (
            mock.patch.dict(sys.modules, modules),
            mock.patch.object(background_run.QgsApplication, "processingRegistry", return_value=registry),
        ):
            work._executed(True, {"OUTPUT": "Centroids_id"})
        registry.handleAlgorithmResults.assert_called_once_with(
            work._algorithm, work._context, {"INPUT": "pts"}, work._feedback
        )
        self.assertEqual(made, [{"OUTPUT": "Centroids_id"}])


class _Signal:
    def connect(self, slot):
        self.slot = slot


class _Task:
    made: list["_Task"] = []

    def __init__(self, algorithm, parameters, context, feedback, flags):
        self.algorithm, self.parameters = algorithm, dict(parameters)
        self.progressChanged, self.executed = _Signal(), _Signal()
        _Task.made.append(self)

    def isCanceled(self):
        return False

    def cancel(self):
        self.cancelled = True


class _Source:
    def __init__(self, name, kind="source"):
        self._name, self._kind = name, kind

    def name(self):
        return self._name

    def type(self):
        return self._kind


class _Overlay:
    @staticmethod
    def parameterDefinitions():
        return [_Source("INPUT"), _Source("OVERLAY"), _Source("OUTPUT", "sink")]


class _Geometry:
    def __init__(self, valid):
        self._valid = valid

    @staticmethod
    def isNull():
        return False

    def isGeosValid(self):
        return self._valid


class _Zones:
    @staticmethod
    def name():
        return "Zones"

    @staticmethod
    def id():
        return "zones-id"

    @staticmethod
    def getFeature(feature_id):
        return mock.Mock(geometry=lambda: _Geometry(feature_id != 1))


# QGIS words this in its own language; the German text names no layer at all.
INVALID = "Objekt (1) hat ungültige Geometrie. Bitte die Geometrie korrigieren."


class InvalidGeometryTest(unittest.TestCase):
    def setUp(self):
        _Task.made = []
        self.fixed, self.made, self.ended = object(), [], []
        project = mock.Mock()
        project.mapLayer.side_effect = lambda value: _Zones() if value == "zones-id" else None
        self.registry = mock.Mock()
        self.registry.createAlgorithmById.return_value = "the repair algorithm"
        modules = {"processing": types.ModuleType("processing"), "processing.gui": None}
        for patcher in (
            mock.patch.object(background_run, "QgsProcessingAlgRunnerTask", _Task),
            mock.patch.object(background_run.QgsProject, "instance", return_value=project),
            mock.patch.object(background_run.QgsApplication, "processingRegistry", return_value=self.registry),
            mock.patch.object(background_run.QgsApplication, "taskManager"),
            mock.patch.dict(sys.modules, modules),
            at_once(),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(background._RUNNING.clear)
        parameters = {"INPUT": "points-id", "OVERLAY": "zones-id", "OUTPUT": "TEMPORARY_OUTPUT"}
        self.work = ProcessingInBackground(
            "native:clip", parameters, True, lambda out: self.made.append(out) or {"outputs": out}, 60
        )
        self.work.finished.connect(self.ended.append)
        self.work._algorithm, self.work._context = _Overlay(), mock.Mock()
        self.work._context.takeResultLayer.return_value = self.fixed

    def fail_on_zones(self):
        self.work._feedback.errors.append(INVALID)
        self.work._executed(False, {})

    def test_the_step_runs_again_on_a_repaired_copy_and_says_so(self):
        self.fail_on_zones()
        repair = _Task.made[0]
        self.assertEqual((repair.algorithm, repair.parameters["INPUT"]), ("the repair algorithm", "zones-id"))
        self.registry.createAlgorithmById.assert_called_once_with("native:fixgeometries")
        repair.executed.slot(True, {"OUTPUT": "Fixed_id"})
        again = _Task.made[1]
        self.assertIs(again.parameters["OVERLAY"], self.fixed)
        self.assertEqual(again.parameters["INPUT"], "points-id")
        again.executed.slot(True, {"OUTPUT": "Clipped_id"})
        self.assertEqual(self.made, [{"OUTPUT": "Clipped_id"}])
        self.assertIn("Layer 'Zones' has invalid geometries", self.ended[0]["warnings"][0])
        self.assertIn("unchanged", self.ended[0]["warnings"][0])

    def test_a_layer_is_repaired_once(self):
        self.fail_on_zones()
        _Task.made[0].executed.slot(True, {"OUTPUT": "Fixed_id"})
        self.fail_on_zones()
        self.assertEqual(len(_Task.made), 2, "the same layer was repaired again")
        self.assertIn("ungültige Geometrie", str(self.ended[0]))

    def test_a_repair_that_fails_or_is_stopped_ends_the_step(self):
        self.fail_on_zones()
        _Task.made[0].executed.slot(False, {})
        self.assertEqual(len(_Task.made), 1)
        self.assertIn('{"INPUT": "Zones"}, output_name="Zones fixed"', str(self.ended[0]))

    def test_a_stop_during_the_repair_keeps_nothing(self):
        self.fail_on_zones()
        self.work.cancel()
        self.assertTrue(_Task.made[0].cancelled)
        _Task.made[0].executed.slot(True, {"OUTPUT": "Fixed_id"})
        self.assertEqual((len(_Task.made), [str(outcome) for outcome in self.ended]), (1, [STOPPED]))

    def test_any_other_failure_is_reported_as_it_is(self):
        self.work._feedback.errors.append("Field 'pop' was not found in INPUT source")
        self.work._executed(False, {})
        self.assertEqual(_Task.made, [])
        self.assertEqual(
            str(self.ended[0]),
            "There were errors executing the algorithm: Field 'pop' was not found in INPUT source",
        )

    def test_the_hint_names_the_layer_whose_feature_is_broken(self):
        hint = background_run.repair_hint(_Overlay(), self.work._parameters, INVALID)
        self.assertIn('{"INPUT": "Zones"}, output_name="Zones fixed"', hint)
        self.assertEqual(background_run.repair_hint(_Overlay(), self.work._parameters, "Could not create layer 2"), "")


if __name__ == "__main__":
    unittest.main()
