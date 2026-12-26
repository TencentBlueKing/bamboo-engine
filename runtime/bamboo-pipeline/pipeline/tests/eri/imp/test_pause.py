# -*- coding: utf-8 -*-
"""
Tencent is pleased to support the open source community by making 蓝鲸智云PaaS平台社区版 (BlueKing PaaS Community
Edition) available.
Copyright (C) 2017 THL A29 Limited, a Tencent company. All rights reserved.
Licensed under the MIT License (the "License"); you may not use this file except in compliance with the License.
You may obtain a copy of the License at
http://opensource.org/licenses/MIT
Unless required by applicable law or agreed to in writing, software distributed under the License is distributed on
an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the License for the
specific language governing permissions and limitations under the License.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock, patch

from django.db import connections, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature

from bamboo_engine import fence, states
from bamboo_engine.engine import Engine
from bamboo_engine.eri import NodeType, ScheduleType
from bamboo_engine.exceptions import InvalidOperationError, StaleExecutionError
from bamboo_engine.interrupt import ScheduleInterrupter, ScheduleInterruptPoint, ScheduleKeyPoint
from pipeline.eri.models import Process, Schedule, State
from pipeline.eri.runtime import BambooDjangoRuntime


def race(first, second):
    barrier = Barrier(2, timeout=10)

    def run(operation):
        try:
            barrier.wait()
            return operation()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run, operation) for operation in (first, second)]
        return [future.result(timeout=15) for future in futures]


class PauseTestCase(TransactionTestCase):
    def setUp(self):
        self.runtime = BambooDjangoRuntime()
        self.runtime.execute = Mock()
        self.engine = Engine(self.runtime)
        self.process = self.create_process("node")
        self.runtime.set_state("root", states.SUSPENDED)

    def create_process(self, node_id, **kwargs):
        return Process.objects.create(
            priority=1,
            root_pipeline_id="root",
            pipeline_stack='["root"]',
            current_node_id=node_id,
            asleep=False,
            **kwargs,
        )

    def register(self):
        return self.runtime.suspend_if_paused(self.process.id, "node", "root")

    def test_resume_before_registration(self):
        self.engine.resume_pipeline("root")
        self.assertFalse(self.register())
        self.runtime.execute.assert_not_called()

    @patch("bamboo_engine.fence.emit_enabled", return_value=True)
    def test_resume_after_registration(self, emit):
        self.assertTrue(self.register())
        self.engine.resume_pipeline("root")
        self.runtime._resume_waiters("root")
        self.runtime.execute.assert_called_once()
        token = fence.read_execute_fence(self.runtime.execute.call_args.kwargs["headers"])
        self.assertEqual(token, fence.ExecuteFence("node", None))
        self.assertIsNone(fence.claim_execute(self.runtime, self.process.id, token))
        self.assertEqual(fence.claim_execute(self.runtime, self.process.id, token), fence.REASON_PROCESS_MOVED)

    def test_outer_rollback_keeps_registration(self):
        self.register()
        with transaction.atomic():
            self.engine.resume_pipeline("root")
            transaction.set_rollback(True)
        self.process.refresh_from_db()
        self.assertTrue(self.process.suspended)
        self.assertEqual(self.runtime.get_state("root").name, states.SUSPENDED)
        self.runtime.execute.assert_not_called()

    def test_pause_again_before_commit(self):
        self.register()
        with transaction.atomic():
            self.engine.resume_pipeline("root")
            self.engine.pause_pipeline("root")
        self.runtime.execute.assert_not_called()
        self.process.refresh_from_db()
        self.assertTrue(self.process.suspended)
        self.engine.resume_pipeline("root")
        self.runtime.execute.assert_called_once()

    def test_skip_frozen_and_dead_processes(self):
        self.create_process("dead", dead=True, suspended=True, suspended_by="root")
        self.create_process("frozen", frozen=True, suspended=True, suspended_by="root")
        self.engine.resume_pipeline("root")
        self.runtime.execute.assert_not_called()

    def test_publish_failure_does_not_strand_other_branches(self):
        self.register()
        other = self.create_process("other", suspended=True, suspended_by="root")
        self.runtime.execute.side_effect = [OSError("publish failed"), None]
        with self.assertRaises(OSError), self.assertLogs("pipeline.eri.imp.process", level="ERROR"):
            self.engine.resume_pipeline("root")
        self.assertEqual(self.runtime.execute.call_count, 2)
        self.assertEqual(self.runtime.execute.call_args.kwargs["process_id"], other.id)

    @patch("bamboo_engine.fence.emit_enabled", return_value=True)
    def test_late_appointment_resume_does_not_wake_callback_wait(self, emit):
        self.runtime.set_state("node", states.SUSPENDED, expected_state=None)
        self.runtime.suspend_if_paused(self.process.id, "node", "node")
        self.runtime.resume_suspended(self.runtime.get_state("node"), states.READY)
        token = fence.read_execute_fence(self.runtime.execute.call_args.kwargs["headers"])
        self.assertIsNone(fence.claim_execute(self.runtime, self.process.id, token))
        self.runtime.set_state("node", states.RUNNING, set_started_time=True)
        self.runtime.sleep(self.process.id)
        self.assertEqual(fence.claim_execute(self.runtime, self.process.id, token), fence.REASON_VERSION_MISMATCH)
        self.process.refresh_from_db()
        self.assertTrue(self.process.asleep)

    def test_force_failure_loses_to_completed_worker(self):
        self.runtime.set_state("node", states.RUNNING, set_started_time=True)
        self.runtime.get_node = Mock(return_value=Mock(type=NodeType.ServiceActivity))
        self.engine.hook_dispatch = Mock(side_effect=lambda **kwargs: self.runtime.set_state("node", states.FINISHED))
        with self.assertRaises(InvalidOperationError):
            self.engine.forced_fail_activity("node", "timeout")
        self.assertEqual(self.runtime.get_state("node").name, states.FINISHED)
        self.process.refresh_from_db()
        self.assertFalse(self.process.asleep)

    def test_force_failure_output_error_rolls_back_attempt(self):
        version = self.runtime.set_state("node", states.RUNNING, set_started_time=True)
        self.runtime.get_node = Mock(return_value=Mock(type=NodeType.ServiceActivity))
        self.engine.hook_dispatch = Mock()
        self.runtime.get_execution_data_outputs = Mock(return_value={})
        self.runtime.set_execution_data_outputs = Mock(side_effect=RuntimeError("output failed"))
        with self.assertRaisesRegex(RuntimeError, "output failed"):
            self.engine.forced_fail_activity("node", "timeout")
        state = self.runtime.get_state("node")
        self.assertEqual((state.name, state.version), (states.RUNNING, version))
        self.process.refresh_from_db()
        self.assertFalse(self.process.asleep)

    def test_callback_loses_race_before_lock(self):
        version = self.runtime.set_state("node", states.RUNNING, set_started_time=True)
        schedule = Schedule.objects.create(node_id="node", version=version, type=1, process_id=self.process.id)
        acquire = self.runtime.apply_schedule_lock

        def finish_then_lock(schedule_id):
            self.runtime.set_state("node", states.FINISHED)
            return acquire(schedule_id)

        self.runtime.apply_schedule_lock = finish_then_lock
        self.runtime.get_callback_data = Mock()
        point = ScheduleInterruptPoint(name=ScheduleKeyPoint.ENTRY)
        inter = ScheduleInterrupter(self.runtime, self.process.id, "node", schedule.id, {}, None, point, None)
        self.engine.schedule(self.process.id, "node", schedule.id, inter, {}, callback_data_id=1)
        self.runtime.get_callback_data.assert_not_called()
        schedule.refresh_from_db()
        self.assertFalse(schedule.scheduling)
        self.runtime.execute.assert_not_called()

    def test_late_state_write_expires_and_releases_only_old_schedule(self):
        version = self.runtime.set_state("node", states.RUNNING, set_started_time=True)
        schedule = Schedule.objects.create(node_id="node", version=version, type=1, scheduling=True)
        self.runtime.set_state("node", states.FAILED, refresh_version=True)
        point = ScheduleInterruptPoint(name=ScheduleKeyPoint.APPLY_LOCK_DONE, lock_get=True)
        with self.engine._discard_stale_execution(Mock(check_point=point, recover_point=None), schedule.id):
            self.runtime.set_state("node", states.FINISHED, version=version)
        schedule.refresh_from_db()
        self.assertTrue(schedule.expired)
        self.assertFalse(schedule.scheduling)
        self.assertEqual(self.runtime.get_state("node").name, states.FAILED)

    def test_cancel_before_arrival_does_not_dispatch(self):
        self.runtime.set_state("node", states.SUSPENDED, expected_state=None)
        self.runtime.resume_suspended(self.runtime.get_state("node"), states.READY)
        self.assertFalse(self.runtime.suspend_if_paused(self.process.id, "node", "node"))
        self.runtime.execute.assert_not_called()

    def test_appointment_keeps_parent_and_version(self):
        version = self.runtime.set_state("node", states.SUSPENDED, expected_state=None)
        self.assertTrue(self.runtime.suspend_if_paused(self.process.id, "node", "node"))
        state = self.runtime.get_state("node")
        self.assertEqual((state.root_id, state.parent_id), ("root", "root"))
        self.runtime.resume_suspended(state, states.READY)
        self.assertEqual(self.runtime.get_state("node").version, version)
        self.runtime.execute.assert_called_once()

    def test_conflict_with_new_execution_or_new_version(self):
        self.runtime.set_state("node", states.RUNNING, set_started_time=True, expected_state=None)
        with self.assertRaises(InvalidOperationError):
            self.runtime.set_state("node", states.SUSPENDED, expected_state=None)
        with self.assertRaises(StaleExecutionError):
            self.runtime.set_state("node", states.RUNNING, expected_state=None, set_started_time=True)
        self.runtime.set_state("retry", states.READY)
        previous = self.runtime.get_state("retry")
        State.objects.filter(node_id="retry").update(version="new")
        with self.assertRaises(StaleExecutionError):
            self.runtime.set_state("retry", states.RUNNING, expected_state=previous, set_started_time=True)

    def test_legacy_running_appointment_cannot_restart_plugin(self):
        self.runtime.set_state("node", states.SUSPENDED, set_started_time=True)
        with patch.object(self.runtime, "get_node", return_value=Mock(type=NodeType.ServiceActivity)):
            with self.assertRaises(InvalidOperationError):
                self.engine.resume_node_appoint("node")
        self.assertEqual(self.runtime.get_state("node").name, states.SUSPENDED)
        self.runtime.execute.assert_not_called()

    def prepare_legacy_callback(self, kind=ScheduleType.CALLBACK):
        self.engine.resume_pipeline("root")
        Process.objects.filter(pk=self.process.pk).update(asleep=True)
        version = self.runtime.set_state(
            "node", states.RUNNING, root_id="root", parent_id="root", set_started_time=True
        )
        self.runtime.set_state("node", states.SUSPENDED)
        self.runtime.get_node = Mock(return_value=Mock(type=NodeType.ServiceActivity))
        return Schedule.objects.create(node_id="node", version=version, type=kind.value, process_id=self.process.pk)

    def test_legacy_appointment_keeps_original_callback(self):
        schedule = self.prepare_legacy_callback()
        before = self.runtime.get_state("node")
        self.engine.resume_node_appoint("node")
        current = self.runtime.get_state("node")
        self.assertEqual(current.name, states.RUNNING)
        self.assertEqual(current.started_time, before.started_time)
        self.assertEqual(current.version, before.version)
        self.runtime.schedule = Mock()
        self.engine.hook_dispatch = Mock()
        self.engine.callback("node", before.version, {"result": True})
        self.assertEqual(self.runtime.schedule.call_args.args[:3], (self.process.pk, "node", schedule.pk))
        self.runtime.execute.assert_not_called()

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_legacy_resume_only_succeeds_once(self):
        self.prepare_legacy_callback(ScheduleType.MULTIPLE_CALLBACK)

        def resume():
            try:
                self.engine.resume_node_appoint("node")
                return True
            except InvalidOperationError:
                return False

        self.assertCountEqual(race(resume, resume), [True, False])
        self.assertEqual(self.runtime.get_state("node").name, states.RUNNING)
        self.runtime.execute.assert_not_called()

    def test_legacy_resume_rejects_unverified_callback(self):
        schedule = self.prepare_legacy_callback()
        for obj, changes in [
            (schedule, {"finished": True}),
            (schedule, {"expired": True}),
            (schedule, {"scheduling": True}),
            (schedule, {"process_id": -1}),
            (schedule, {"version": "old"}),
            (schedule, {"type": ScheduleType.POLL.value}),
            (self.process, {"dead": True}),
            (self.process, {"frozen": True}),
            (self.process, {"suspended": True}),
            (self.process, {"pipeline_stack": '["root", "other"]'}),
            (self.process, {"asleep": False}),
            (State.objects.get(node_id="root"), {"name": states.REVOKED}),
        ]:
            with self.subTest(changes=changes), transaction.atomic():
                type(obj).objects.filter(pk=obj.pk).update(**changes)
                with self.assertRaises(InvalidOperationError):
                    self.engine.resume_node_appoint("node")
                self.assertEqual(self.runtime.get_state("node").name, states.SUSPENDED)
                transaction.set_rollback(True)
        self.runtime.execute.assert_not_called()

    def test_cannot_appoint_legacy_ready_state_that_cannot_resume(self):
        self.runtime.set_state("node", states.READY, set_started_time=True)
        with patch.object(self.runtime, "get_node", return_value=Mock(type=NodeType.ServiceActivity)):
            with self.assertRaises(InvalidOperationError):
                self.engine.pause_node_appoint("node")
        self.assertEqual(self.runtime.get_state("node").name, states.READY)

    def test_join_with_no_children(self):
        with self.assertRaises(ValueError):
            self.runtime.join(self.process.id, [])
        self.process.refresh_from_db()
        self.assertEqual(self.process.need_ack, -1)

    @skipUnlessDBFeature("has_select_for_update")
    def test_registration_races_resume(self):
        registered, _ = race(self.register, lambda: self.engine.resume_pipeline("root"))
        self.process.refresh_from_db()
        self.assertFalse(self.process.suspended)
        self.assertEqual(self.runtime.execute.call_count, int(registered))
        self.assertEqual(self.process.asleep, registered)
        self.assertEqual(self.runtime.get_state("root").name, states.RUNNING)

    @skipUnlessDBFeature("has_select_for_update")
    def test_appointment_races_first_start_and_retry(self):
        for node_id in ("first", "retry"):
            if node_id == "retry":
                self.runtime.set_state(node_id, states.READY)
            expected = self.runtime.get_state_or_none(node_id)

            def appoint():
                try:
                    return self.runtime.set_state(node_id, states.SUSPENDED, expected_state=expected)
                except InvalidOperationError:
                    return None

            def start():
                return self.runtime.set_state(node_id, states.RUNNING, set_started_time=True, expected_state=expected)

            with patch("pipeline.eri.imp.state.post_set_state.send") as signal:
                paused, running = race(appoint, start)
                signal.assert_called_once()
            self.assertNotEqual(bool(paused), bool(running))
            self.assertEqual(self.runtime.get_state(node_id).name, states.SUSPENDED if paused else states.RUNNING)


class GatewaySkipTestCase(TransactionTestCase):
    def setUp(self):
        self.runtime = BambooDjangoRuntime()
        self.runtime.execute = Mock()
        self.engine = Engine(self.runtime)
        self.process = Process.objects.create(
            priority=1, root_pipeline_id="root", pipeline_stack='["root"]', current_node_id="gateway"
        )
        self.runtime.set_state("gateway", states.FAILED, root_id="root", set_started_time=True, set_archive_time=True)
        self.runtime.get_node = Mock(
            return_value=Mock(
                type=NodeType.ConditionalParallelGateway,
                targets={"f1": "branch", "f2": "branch"},
                converge_gateway_id="join",
            )
        )
        self.runtime.get_execution_data = Mock(return_value=Mock(inputs={}, outputs={}))

    def skip(self):
        self.engine.skip_conditional_parallel_gateway("gateway", ["f1", "f2"], "join")

    def test_distinct_flows_to_same_target_wait_for_one_branch(self):
        self.skip()
        self.process.refresh_from_db()
        self.assertEqual(self.process.need_ack, 1)
        self.assertEqual(Process.objects.filter(parent_id=self.process.pk).count(), 1)
        self.runtime.execute.assert_called_once()

    def test_skip_dispatch_waits_for_outer_transaction(self):
        with transaction.atomic():
            self.skip()
            transaction.set_rollback(True)
        self.runtime.execute.assert_not_called()
        with transaction.atomic():
            self.skip()
            self.runtime.execute.assert_not_called()
        self.runtime.execute.assert_called_once()

    def test_stale_skip_fails_before_hook(self):
        self.runtime.pre_skip_conditional_parallel_gateway = Mock()
        self.runtime.get_state = Mock(return_value=Mock(node_id="gateway", version="old"))
        self.runtime.get_state.return_value.name = states.FAILED
        with self.assertRaises(InvalidOperationError):
            self.skip()
        self.runtime.pre_skip_conditional_parallel_gateway.assert_not_called()
        self.assertFalse(Process.objects.filter(parent_id=self.process.pk).exists())

    @skipUnlessDBFeature("has_select_for_update")
    def test_two_skips_of_same_failure_create_one_group(self):
        both_read = Barrier(2, timeout=10)
        get_waiter = self.runtime.get_sleep_process_info_with_current_node_id

        def read_waiter(node_id):
            process = get_waiter(node_id)
            both_read.wait()
            return process

        def attempt():
            try:
                self.skip()
                return True
            except InvalidOperationError:
                return False

        self.runtime.get_sleep_process_info_with_current_node_id = read_waiter
        self.assertCountEqual(race(attempt, attempt), [True, False])
        self.runtime.execute.assert_called_once()
        self.assertEqual(Process.objects.filter(parent_id=self.process.pk).count(), 1)

    @patch("bamboo_engine.fence.emit_enabled", return_value=True)
    def test_branch_publish_error_does_not_skip_remaining_children(self, emit):
        self.runtime.get_node.return_value.targets["f2"] = "other"
        version = self.runtime.set_state("branch", states.FINISHED)
        self.runtime.execute.side_effect = [OSError("publish failed"), None]
        with self.assertRaises(OSError), self.assertLogs(level="ERROR"):
            self.skip()
        self.assertEqual(self.runtime.execute.call_count, 2)
        for call in self.runtime.execute.call_args_list:
            node = call.kwargs["node_id"]
            token = fence.read_execute_fence(call.kwargs["headers"])
            self.assertEqual(token, fence.ExecuteFence(node, version if node == "branch" else None))
            self.assertIsNone(fence.claim_execute(self.runtime, call.kwargs["process_id"], token))
            self.assertEqual(
                fence.claim_execute(self.runtime, call.kwargs["process_id"], token), fence.REASON_PROCESS_MOVED
            )
        with self.assertRaises(InvalidOperationError):
            self.skip()

    @patch("bamboo_engine.fence.emit_enabled", return_value=True)
    def test_child_version_read_failure_rolls_back_before_publish(self, emit):
        with patch.object(self.runtime, "batch_get_state_version", side_effect=RuntimeError("read failed")):
            with self.assertRaises(RuntimeError):
                self.skip()
        self.assertFalse(Process.objects.filter(parent_id=self.process.pk).exists())
        self.assertEqual(self.runtime.get_state("gateway").name, states.FAILED)
        self.runtime.execute.assert_not_called()

    def test_stale_retry_cannot_consume_new_failure_with_same_version(self):
        node = self.runtime.get_node.return_value
        node.loop_enabled = False
        previous = self.runtime.get_state("gateway")
        State.objects.filter(node_id="gateway").update(archived_time=None)
        with patch.object(self.runtime, "get_state", return_value=previous):
            with self.assertRaises(InvalidOperationError):
                self.engine.retry_node("gateway")
        self.runtime.execute.assert_not_called()

    @skipUnlessDBFeature("has_select_for_update")
    def test_retry_and_skip_consume_one_failure(self):
        node = self.runtime.get_node.return_value
        node.loop_enabled = False
        both_read = Barrier(2, timeout=10)
        get_waiter = self.runtime.get_sleep_process_info_with_current_node_id

        def read_waiter(node_id):
            process = get_waiter(node_id)
            both_read.wait()
            return process

        def attempt(action):
            try:
                action()
                return True
            except InvalidOperationError:
                return False

        self.runtime.get_sleep_process_info_with_current_node_id = read_waiter
        results = race(lambda: attempt(self.skip), lambda: attempt(lambda: self.engine.retry_node("gateway")))
        self.assertCountEqual(results, [True, False])
        self.runtime.execute.assert_called_once()
        skipped = self.runtime.get_state("gateway").name == states.FINISHED
        self.assertEqual(Process.objects.filter(parent_id=self.process.pk).count(), int(skipped))
        self.process.refresh_from_db()
        self.assertEqual(self.process.need_ack, 1 if skipped else -1)

    @patch("bamboo_engine.fence.emit_enabled", return_value=True)
    def test_retry_rollback_then_skip_with_refreshed_version(self, emit):
        node = self.runtime.get_node.return_value
        node.type = NodeType.EmptyStartEvent
        node.loop_enabled = False
        node.target_nodes = ["next"]
        with transaction.atomic():
            self.engine.retry_node("gateway")
            transaction.set_rollback(True)
        self.runtime.execute.assert_not_called()
        with transaction.atomic():
            self.engine.skip_node("gateway")
            self.runtime.execute.assert_not_called()
        self.runtime.execute.assert_called_once()
        call = self.runtime.execute.call_args.kwargs
        self.assertEqual(call["node_id"], "next")
        token = fence.read_execute_fence(call["headers"])
        self.assertEqual(token, fence.ExecuteFence("gateway", self.runtime.get_state("gateway").version))
        self.assertIsNone(fence.claim_execute(self.runtime, self.process.pk, token))

    @patch("bamboo_engine.fence.emit_enabled", return_value=True)
    def test_retry_can_be_appointed_but_cannot_be_redelivered_after_start(self, emit):
        self.runtime.get_node.return_value.loop_enabled = False
        self.engine.retry_node("gateway")
        token = fence.read_execute_fence(self.runtime.execute.call_args.kwargs["headers"])
        self.engine.pause_node_appoint("gateway")
        self.assertIsNone(fence.claim_execute(self.runtime, self.process.id, token))
        self.engine.resume_node_appoint("gateway")
        self.runtime.set_state("gateway", states.RUNNING, set_started_time=True)
        self.runtime.sleep(self.process.id)
        self.assertEqual(fence.claim_execute(self.runtime, self.process.id, token), fence.REASON_VERSION_MISMATCH)
        self.process.refresh_from_db()
        self.assertTrue(self.process.asleep)

    def test_history_failure_rolls_back_fork_and_allows_retry(self):
        with patch.object(self.runtime, "add_history", side_effect=RuntimeError("history failed")):
            with self.assertRaises(RuntimeError):
                self.skip()
        self.process.refresh_from_db()
        self.assertEqual(self.process.need_ack, -1)
        self.assertFalse(Process.objects.filter(parent_id=self.process.pk).exists())
        self.assertEqual(self.runtime.get_state("gateway").name, states.FAILED)
        self.runtime.execute.assert_not_called()
        self.skip()
        self.runtime.execute.assert_called_once()
