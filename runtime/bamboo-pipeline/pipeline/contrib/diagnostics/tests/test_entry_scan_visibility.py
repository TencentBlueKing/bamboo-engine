from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from pipeline.contrib.diagnostics.case_types import CHILD_START_LOST, INITIAL_DISPATCH_LOST, RETRY_DISPATCH_LOST
from pipeline.contrib.diagnostics.models import DiagnosticCase, DiagnosticRecovery
from pipeline.contrib.diagnostics.recovery import BLOCKER_NOT_REPLAYABLE, MODE_APPLY, plan_replay, replay_case
from pipeline.contrib.diagnostics.recovery_runner import _breaker_open, run_recovery
from pipeline.contrib.diagnostics.signature_scan import scan_signatures
from pipeline.contrib.diagnostics.tests.base import DiagnosticsTestCase
from pipeline.contrib.diagnostics.tests.factories import (
    ROOT,
    ago,
    fork_parent,
    make_process,
    make_schedule,
    make_state,
    running_root,
)
from pipeline.eri.models import Process, State


@override_settings(
    PIPELINE_DIAGNOSTICS_SIGNATURE_SCAN_ENABLED=True,
    PIPELINE_DIAGNOSTICS_SYNC_ADVANCE_ENABLED=False,
    PIPELINE_DIAGNOSTICS_RECOVERY_BREAKER_THRESHOLD=1,
)
class EntryScanVisibilityTest(DiagnosticsTestCase):
    @override_settings(PIPELINE_DIAGNOSTICS_SIGNATURE_SCAN_ENABLED=False)
    def test_existing_switch_disables_entry_scan(self):
        running_root()
        make_process(node="", beat=ago(700))
        self.assertEqual(scan_signatures(confirm_seconds=0), [])
        self.assertFalse(DiagnosticCase.objects.exists())

    @override_settings(
        PIPELINE_DIAGNOSTICS_APPLY_ENABLED=True,
        PIPELINE_DIAGNOSTICS_RECOVERY_ENABLED=True,
        PIPELINE_DIAGNOSTICS_RECOVERY_MODE="apply",
        PIPELINE_DIAGNOSTICS_AUTO_REPLAY_TYPES=(INITIAL_DISPATCH_LOST, RETRY_DISPATCH_LOST),
        PIPELINE_DIAGNOSTICS_RECOVERY_SCOPE_RESOLVER="builtins.bool",
    )
    @patch("pipeline.contrib.diagnostics.recovery.dispatch")
    def test_entries_are_reported_and_closed_without_replay(self, dispatch):
        running_root()
        initial = make_process(node="", beat=ago(700))
        running_root("retry-root")
        make_process(root="retry-root", node="retry", beat=ago(700))
        state = make_state("retry", name="READY", root="retry-root", version="v2")
        State.objects.filter(pk=state.pk).update(retry=1)

        processes = list(Process.objects.order_by("pk").values())
        states = list(State.objects.order_by("pk").values())
        scan_signatures(confirm_seconds=0)
        cases = {case.stuck_type: case for case in DiagnosticCase.objects.filter(status=DiagnosticCase.STATUS_OPEN)}
        self.assertEqual(cases[INITIAL_DISPATCH_LOST].node_id, ROOT)
        self.assertEqual(cases[INITIAL_DISPATCH_LOST].evidence["signature"], "S8")
        self.assertEqual(cases[RETRY_DISPATCH_LOST].evidence["signature"], "S9")
        self.assertEqual(cases[RETRY_DISPATCH_LOST].evidence["state_version"], "v2")
        for case in cases.values():
            self.assertEqual(case.evidence["derived_message"], "")
            plan = plan_replay(case, confirm_risk=True)
            self.assertIsNone(plan.message)
            self.assertEqual(plan.blockers, [BLOCKER_NOT_REPLAYABLE])
            self.assertFalse(replay_case(case.pk, "operator", mode=MODE_APPLY, confirm_risk=True).result)
        self.assertFalse(_breaker_open(timezone.now()))
        self.assertEqual(run_recovery().cases, 0)
        dispatch.assert_not_called()
        self.assertFalse(DiagnosticRecovery.objects.exists())
        self.assertEqual(list(Process.objects.order_by("pk").values()), processes)
        self.assertEqual(list(State.objects.order_by("pk").values()), states)

        Process.objects.filter(pk=initial.pk).update(current_node_id="start")
        State.objects.filter(pk=state.pk).update(name="RUNNING", started_time=timezone.now())
        scan_signatures(confirm_seconds=0)
        self.assertEqual(DiagnosticCase.objects.filter(status=DiagnosticCase.STATUS_RESOLVED).count(), 2)

    def test_excludes_paused_root_normal_ready_and_scheduled_retry(self):
        make_state(ROOT, name="SUSPENDED")
        make_process(node="", beat=ago(700))
        running_root("active")
        make_process(root="active", node="normal", beat=ago(700))
        make_state("normal", name="READY", root="active")
        process = make_process(root="active", node="retry", beat=ago(700))
        state = make_state("retry", name="READY", root="active")
        State.objects.filter(pk=state.pk).update(retry=1)
        make_schedule(process, "retry")
        scan_signatures(confirm_seconds=0)
        self.assertFalse(DiagnosticCase.objects.exists())

    def test_awake_branch_at_first_node_is_diagnostic_only(self):
        running_root()
        parent = fork_parent(need_ack=2)
        make_process(node="b1", parent_id=parent.id, destination_id="cg", asleep=False, beat=ago(700))
        make_process(node="b2", parent_id=parent.id, destination_id="cg", asleep=True, beat=ago(700))
        make_process(node="later", parent_id=parent.id, destination_id="cg", asleep=False, beat=ago(700))
        scan_signatures(confirm_seconds=0)
        self.assertEqual(DiagnosticCase.objects.count(), 2)
        self.assertEqual(DiagnosticCase.objects.get(node_id="b2").stuck_type, CHILD_START_LOST)
        case = DiagnosticCase.objects.get(node_id="b1")
        self.assertEqual(case.stuck_type, INITIAL_DISPATCH_LOST)
        self.assertEqual(plan_replay(case).blockers, [BLOCKER_NOT_REPLAYABLE])

    def test_dry_run_and_confirmation_do_not_report_progressing_entries(self):
        running_root()
        initial = make_process(node="", beat=ago(700))
        running_root("retry-root")
        make_process(root="retry-root", node="retry", beat=ago(700))
        state = make_state("retry", name="READY", root="retry-root", version="v2")
        State.objects.filter(pk=state.pk).update(retry=1)

        reports = scan_signatures(confirm_seconds=0, dry_run=True)
        self.assertEqual(sum(len(report.hits) for report in reports), 2)
        self.assertFalse(DiagnosticCase.objects.exists())

        def progress(_seconds):
            Process.objects.filter(pk=initial.pk).update(last_heartbeat=timezone.now())
            State.objects.filter(pk=state.pk).update(version="v3")

        with patch("pipeline.contrib.diagnostics.signature_scan.time.sleep", side_effect=progress):
            scan_signatures(confirm_seconds=1)
        self.assertFalse(DiagnosticCase.objects.exists())
