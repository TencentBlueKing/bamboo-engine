# -*- coding: utf-8 -*-
"""Exercise both orderings of a worker write and a concurrent version change."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

from django.db import DatabaseError, connection, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone

from bamboo_engine import fence, states
from bamboo_engine.engine import Engine
from bamboo_engine.eri import ExecutionData, ScheduleType
from bamboo_engine.exceptions import StaleExecutionError
from bamboo_engine.handlers.service_activity import ServiceActivityHandler  # noqa
from bamboo_engine.interrupt import (
    ExecuteInterrupter,
    ExecuteInterruptPoint,
    ExecuteKeyPoint,
    ScheduleInterrupter,
    ScheduleInterruptPoint,
    ScheduleKeyPoint,
)
from pipeline.eri.models import Data, Node, Process, Schedule, State
from pipeline.eri.runtime import BambooDjangoRuntime


class ExecutionDataGuardTestCase(TransactionTestCase):
    def setUp(self):
        self.runtime = BambooDjangoRuntime()
        self.state = State.objects.create(
            node_id="act", root_id="root", name=states.RUNNING, version="v1", started_time=timezone.now()
        )
        self.runtime.set_execution_data("act", ExecutionData({"biz": "A"}, {"job": "job-A"}))

    def test_output_only_writes_accept_same_version_after_completion(self):
        for name in (states.FINISHED, states.FAILED):
            self.state.name = name
            self.state.save()
            with fence.execution_data_guard(self.runtime, "act", "v1"):
                self.runtime.set_execution_data_outputs("act", {"result": name})
            with self.assertRaises(StaleExecutionError), fence.execution_data_guard(self.runtime, "act", "old"):
                self.runtime.set_execution_data_outputs("act", {"result": "stale"})
            data = self.runtime.get_execution_data("act")
            self.assertEqual(data.inputs, {"biz": "A"})
            self.assertEqual(data.outputs, {"result": name})

    @skipUnlessDBFeature("has_select_for_update_nowait")
    def test_state_is_locked_until_data_write_commits(self):
        def change_version():
            try:
                with transaction.atomic():
                    state = State.objects.select_for_update(nowait=True).get(node_id="act")
                    state.version = "v2"
                    state.save(update_fields=["version"])
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with fence.execution_data_guard(self.runtime, "act", "v1"):
                with self.assertRaises(DatabaseError) as blocked:
                    pool.submit(change_version).result(timeout=10)
                if connection.vendor == "mysql" and not connection.mysql_is_mariadb:
                    self.assertEqual(blocked.exception.args[0], 3572)  # ER_LOCK_NOWAIT
                self.runtime.set_execution_data_outputs("act", {"job": "job-A2"})
            pool.submit(change_version).result(timeout=10)
        self.assertEqual(self.runtime.get_state("act").version, "v2")
        self.assertEqual(self.runtime.get_execution_data_outputs("act"), {"job": "job-A2"})

    @skipUnlessDBFeature("has_select_for_update")
    def test_retry_while_old_poll_is_in_flight(self):
        runtime = self.runtime
        engine = Engine(runtime)
        process = Process.objects.create(
            current_node_id="act", root_pipeline_id="root", pipeline_stack='["root"]', priority=1
        )
        State.objects.create(node_id="root", root_id="root", name=states.RUNNING, version="root-v")
        node = dict(
            type="ServiceActivity",
            code="test",
            version="1",
            can_skip=True,
            can_retry=True,
            root_pipeline_id="root",
            parent_pipeline_id="root",
            error_ignorable=False,
            targets={"flow": "next"},
        )
        Node.objects.create(node_id="act", detail=json.dumps(node))
        Data.objects.create(node_id="root", inputs="{}", outputs="{}")
        Data.objects.create(node_id="act", inputs="{}", outputs='{"job":"job_output"}')
        old = runtime.set_schedule(process.id, "act", "v1", ScheduleType.POLL)
        entered, resume = Event(), Event()

        def poll(data, **kwargs):
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("retry did not finish")
            return True

        def start(data, **kwargs):
            data.outputs.job = "job-" + data.inputs.biz
            return True

        service = Mock()
        service.need_run_hook.return_value = False
        service.need_schedule.return_value = True
        service.schedule_type.return_value = ScheduleType.POLL
        service.schedule_after.return_value = 5
        service.is_schedule_done.return_value = False
        service.schedule.side_effect = poll
        service.execute.side_effect = start
        runtime.get_service = Mock(return_value=service)
        runtime.execute = Mock()
        runtime.schedule = Mock()
        runtime.set_next_schedule = Mock()

        def schedule(schedule_id):
            point = ScheduleInterruptPoint(name=ScheduleKeyPoint.ENTRY)
            inter = ScheduleInterrupter(runtime, process.id, "act", schedule_id, {}, None, point, None)
            engine.schedule(process.id, "act", schedule_id, inter, {})

        def old_worker():
            try:
                schedule(old.id)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(old_worker)
            try:
                self.assertTrue(entered.wait(10))
                engine.forced_fail_activity("act", "timeout")
                engine.retry_node("act", {"biz": "B"})
                point = ExecuteInterruptPoint(name=ExecuteKeyPoint.ENTRY)
                inter = ExecuteInterrupter(runtime, "act", process.id, "root", "root", point, {}, None)
                engine.execute(process.id, "act", "root", "root", inter, {})
            finally:
                resume.set()
            worker.result(timeout=10)

        data = runtime.get_execution_data("act")
        self.assertEqual((data.inputs.biz, data.outputs.job), ("B", "job-B"))
        previous = Schedule.objects.get(id=old.id)
        self.assertTrue(previous.expired)
        self.assertFalse(previous.scheduling)
        runtime.set_next_schedule.assert_not_called()
        service.schedule.side_effect = None
        service.schedule.return_value = True
        service.is_schedule_done.return_value = True
        current = runtime.get_schedule_with_node_and_version("act", runtime.get_state("act").version)
        schedule(current.id)
        self.assertEqual(runtime.get_state("act").name, states.FINISHED)
        self.assertEqual(runtime.get_context_values("root", {"job_output"})[0].value, "job-B")
