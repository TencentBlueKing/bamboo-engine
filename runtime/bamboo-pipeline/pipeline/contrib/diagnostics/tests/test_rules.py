# -*- coding: utf-8 -*-

from django.test import TransactionTestCase

from pipeline.contrib.diagnostics.collector import collect_runtime_snapshot
from pipeline.contrib.diagnostics.rules import diagnose_snapshot
from pipeline.engine import states
from pipeline.eri.models import CallbackData, Process, Schedule, State


class DiagnosticRulesTestCase(TransactionTestCase):
    def setUp(self):
        super(DiagnosticRulesTestCase, self).setUp()
        self.process_ids = []
        self.state_ids = []
        self.schedule_ids = []
        self.callback_data_ids = []

    def tearDown(self):
        CallbackData.objects.filter(id__in=self.callback_data_ids).delete()
        Schedule.objects.filter(id__in=self.schedule_ids).delete()
        State.objects.filter(id__in=self.state_ids).delete()
        Process.objects.filter(id__in=self.process_ids).delete()
        super(DiagnosticRulesTestCase, self).tearDown()

    def _create_process(self, process_id, root_pipeline_id="root-rules", node_id="node-rules", **kwargs):
        defaults = {
            "id": process_id,
            "root_pipeline_id": root_pipeline_id,
            "current_node_id": node_id,
            "destination_id": "",
            "priority": 1,
            "queue": "diagnostics",
            "pipeline_stack": "[]",
        }
        defaults.update(kwargs)
        process = Process.objects.create(**defaults)
        self.process_ids.append(process.id)
        return process

    def _create_state(self, node_id, root_pipeline_id="root-rules", version="v1", name=states.RUNNING):
        state = State.objects.create(
            node_id=node_id,
            root_id=root_pipeline_id,
            parent_id="",
            name=name,
            version=version,
        )
        self.state_ids.append(state.id)
        return state

    def _create_schedule(self, schedule_id, process_id, node_id, version="v1", **kwargs):
        defaults = {
            "id": schedule_id,
            "process_id": process_id,
            "node_id": node_id,
            "version": version,
            "type": 1,
            "scheduling": False,
            "finished": False,
            "expired": False,
            "schedule_times": 0,
        }
        defaults.update(kwargs)
        schedule = Schedule.objects.create(**defaults)
        self.schedule_ids.append(schedule.id)
        return schedule

    def _create_callback_data(self, node_id, version="v1", data="{}", callback_data_id=None):
        kwargs = {"node_id": node_id, "version": version, "data": data}
        if callback_data_id is not None:
            kwargs["id"] = callback_data_id
        callback_data = CallbackData.objects.create(**kwargs)
        self.callback_data_ids.append(callback_data.id)
        return callback_data

    def _snapshot(self, root_pipeline_id="root-rules", node_id="node-rules", process_id=None):
        return collect_runtime_snapshot(root_pipeline_id=root_pipeline_id, node_id=node_id, process_id=process_id)

    def _root_snapshot(self, root_pipeline_id="root-rules"):
        """按 root 全量收集：只有这样子进程才在快照里，才能判断 ACK 收敛是否真的丢了。"""
        return collect_runtime_snapshot(root_pipeline_id=root_pipeline_id)

    def _assert_hit_complete(self, hit, stuck_type):
        self.assertEqual(hit.type, stuck_type)
        self.assertTrue(hit.severity)
        self.assertGreater(hit.confidence, 0)
        self.assertIsInstance(hit.evidence, dict)
        self.assertIsInstance(hit.related_objects, dict)
        self.assertIsInstance(hit.recommended_actions, list)
        self.assertIsInstance(hit.forbidden_actions, list)
        self.assertTrue(hit.message)

    def test_callback_lock_conflict_has_priority_over_schedule_lock_stuck(self):
        process = self._create_process(101)
        self._create_state("node-rules")
        schedule = self._create_schedule(
            101,
            process.id,
            "node-rules",
            scheduling=True,
            finished=False,
            expired=False,
            schedule_times=1,
        )
        self._create_callback_data("node-rules", callback_data_id=101)
        self._create_callback_data("node-rules", callback_data_id=102)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits[:2]], ["callback_lock_conflict", "schedule_lock_stuck"])
        self._assert_hit_complete(hits[0], "callback_lock_conflict")
        self.assertEqual(hits[0].evidence["callback_data_count"], 2)
        self.assertEqual(hits[0].evidence["schedule_times"], 1)
        self.assertEqual(hits[0].related_objects["schedule_ids"], [schedule.id])

    def test_callback_lock_conflict_not_reported_for_terminal_node(self):
        """JOB 节点失败后迟到的回调会写入 CallbackData 但不会自增 schedule_times，属于残留。"""
        process = self._create_process(121, dead=False, asleep=True)
        self._create_state("node-rules", name=states.FAILED)
        self._create_schedule(121, process.id, "node-rules", schedule_times=1, expired=True)
        self._create_callback_data("node-rules", callback_data_id=121)
        self._create_callback_data("node-rules", callback_data_id=122)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual(hits, [])

    def test_callback_lock_conflict_ignores_stale_version_residue(self):
        """节点重试后老 version 的回调残留挡不住当前 version 的调度。"""
        process = self._create_process(122, dead=False)
        self._create_state("node-rules", name=states.RUNNING, version="v2")
        self._create_schedule(122, process.id, "node-rules", version="v1", schedule_times=1, expired=True)
        self._create_schedule(123, process.id, "node-rules", version="v2", schedule_times=1)
        self._create_callback_data("node-rules", version="v1", callback_data_id=123)
        self._create_callback_data("node-rules", version="v1", callback_data_id=124)
        self._create_callback_data("node-rules", version="v2", callback_data_id=125)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], [])

    def test_callback_lock_conflict_reported_for_running_node(self):
        """回调写了但调度一次都没跑起来，节点会一直等着，仍然要报。"""
        process = self._create_process(123, dead=False)
        self._create_state("node-rules", name=states.RUNNING)
        self._create_schedule(124, process.id, "node-rules", schedule_times=0)
        self._create_callback_data("node-rules", callback_data_id=126)

        hits = diagnose_snapshot(self._snapshot())

        self.assertIn("callback_lock_conflict", [hit.type for hit in hits])
        conflict = [hit for hit in hits if hit.type == "callback_lock_conflict"][0]
        self.assertEqual(conflict.evidence["callback_data_count"], 1)
        self.assertEqual(conflict.evidence["schedule_times"], 0)
        self.assertEqual(conflict.evidence["version"], "v1")

    def test_old_schedule_count_cannot_hide_current_callback_conflict(self):
        process = self._create_process(150)
        self._create_state("node-rules", version="v2")
        self._create_schedule(150, process.id, "node-rules", version="v1", schedule_times=100, expired=True)
        current = self._create_schedule(151, process.id, "node-rules", version="v2", schedule_times=0)
        callback = self._create_callback_data("node-rules", version="v2", callback_data_id=150)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], ["callback_lock_conflict"])
        self.assertEqual(hits[0].related_objects["schedule_ids"], [current.id])
        self.assertEqual(hits[0].related_objects["callback_data_ids"], [callback.id])

    def test_partial_snapshot_does_not_infer_missing_children(self):
        parent = self._create_process(151, node_id="gateway", need_ack=2, ack_num=0)
        self._create_process(152, node_id="child", parent_id=parent.id)
        self._create_state("gateway", name=states.FINISHED)
        self._create_state("child")

        for snapshot in (self._snapshot(node_id="gateway"), self._snapshot(node_id="", process_id=parent.id)):
            with self.subTest(process_id=snapshot.process_id):
                self.assertEqual(diagnose_snapshot(snapshot), [])

    def test_old_schedule_does_not_satisfy_current_running_version(self):
        process = self._create_process(153)
        self._create_state("node-rules", version="v2")
        self._create_schedule(153, process.id, "node-rules", version="v1", expired=True)

        hits = diagnose_snapshot(self._snapshot(), stall_seconds=3600)

        self.assertEqual([hit.type for hit in hits], ["schedule_missing_for_running_node"])
        self.assertEqual(hits[0].evidence["version"], "v2")

    def test_schedule_lock_stuck(self):
        process = self._create_process(102)
        self._create_state("node-rules")
        schedule = self._create_schedule(102, process.id, "node-rules", scheduling=True)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], ["schedule_lock_stuck"])
        self._assert_hit_complete(hits[0], "schedule_lock_stuck")
        self.assertEqual(hits[0].related_objects["schedule_id"], schedule.id)

    def test_missing_state_for_live_process(self):
        process = self._create_process(103, node_id="node-without-state", dead=False)
        self._create_schedule(103, process.id, "node-without-state", schedule_times=1)
        self._create_callback_data("node-without-state")

        hits = diagnose_snapshot(collect_runtime_snapshot(root_pipeline_id="root-rules", node_id="node-without-state"))

        self.assertEqual([hit.type for hit in hits], ["missing_state_for_live_process"])
        self._assert_hit_complete(hits[0], "missing_state_for_live_process")
        self.assertEqual(hits[0].related_objects["process_id"], process.id)

    def test_missing_state_not_reported_for_suspended_process(self):
        """用户暂停整条流程时，进程停在还没建 State 的下一个节点上，不算卡住。"""
        self._create_process(
            113,
            node_id="node-without-state",
            dead=False,
            suspended=True,
            suspended_by="root-rules",
        )

        hits = diagnose_snapshot(collect_runtime_snapshot(root_pipeline_id="root-rules", node_id="node-without-state"))

        self.assertEqual(hits, [])

    def test_missing_state_not_reported_for_frozen_process(self):
        self._create_process(114, node_id="node-without-state", dead=False, frozen=True)

        hits = diagnose_snapshot(collect_runtime_snapshot(root_pipeline_id="root-rules", node_id="node-without-state"))

        self.assertEqual(hits, [])

    def test_missing_state_still_reported_for_asleep_process(self):
        """asleep 不等于人工停车，仍然要报出来。"""
        process = self._create_process(115, node_id="node-without-state", dead=False, asleep=True)

        hits = diagnose_snapshot(collect_runtime_snapshot(root_pipeline_id="root-rules", node_id="node-without-state"))

        self.assertEqual([hit.type for hit in hits], ["missing_state_for_live_process"])
        self.assertEqual(hits[0].related_objects["process_id"], process.id)

    def test_process_alive_but_terminal_state(self):
        process = self._create_process(104, dead=False)
        self._create_state("node-rules", name=states.FINISHED)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], ["process_alive_but_terminal_state"])
        self._assert_hit_complete(hits[0], "process_alive_but_terminal_state")
        self.assertEqual(hits[0].evidence["state"], states.FINISHED)
        self.assertEqual(hits[0].related_objects["process_id"], process.id)

    def test_terminal_state_not_reported_for_failed_node_parking(self):
        """节点失败后引擎会 sleep 进程停在 FAILED 节点等人工，是设计内行为。"""
        self._create_process(116, dead=False, asleep=True)
        self._create_state("node-rules", name=states.FAILED)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual(hits, [])

    def test_terminal_state_still_reported_for_awake_process_on_failed_node(self):
        """停在 FAILED 节点但没睡，说明不是正常停车。"""
        process = self._create_process(117, dead=False, asleep=False)
        self._create_state("node-rules", name=states.FAILED)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], ["process_alive_but_terminal_state"])
        self.assertEqual(hits[0].related_objects["process_id"], process.id)

    def test_terminal_state_not_reported_for_suspended_process(self):
        self._create_process(118, dead=False, suspended=True, suspended_by="root-rules")
        self._create_state("node-rules", name=states.FINISHED)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual(hits, [])

    def test_parallel_ack_not_reported_for_suspended_process(self):
        self._create_process(119, ack_num=1, need_ack=3, suspended=True, suspended_by="root-rules")
        self._create_state("node-rules")

        hits = diagnose_snapshot(self._root_snapshot())

        self.assertEqual(hits, [])

    def test_parallel_ack_not_reported_while_children_alive(self):
        """并行网关把自己置为 FINISHED 后让父进程沉睡等收敛，子进程还在跑就是正常形态。"""
        parent = self._create_process(130, node_id="gateway-node", ack_num=1, need_ack=3, asleep=True)
        self._create_process(131, node_id="child-node", parent_id=parent.id, dead=False, asleep=False)
        self._create_state("gateway-node", name=states.FINISHED)
        self._create_state("child-node", name=states.RUNNING)

        hits = diagnose_snapshot(self._root_snapshot())

        self.assertEqual(hits, [])

    def test_parallel_ack_reported_when_all_children_dead(self):
        parent = self._create_process(132, node_id="gateway-node", ack_num=0, need_ack=2, asleep=True)
        self._create_process(133, node_id="child-node", parent_id=parent.id, dead=True)
        self._create_state("gateway-node", name=states.FINISHED)

        hits = diagnose_snapshot(self._root_snapshot())

        self.assertEqual([hit.type for hit in hits], ["parallel_ack_not_converged"])
        self.assertEqual(hits[0].evidence["live_children"], 0)
        self.assertEqual(hits[0].related_objects["process_id"], parent.id)

    def test_schedule_missing_for_running_node_reported_for_both_asleep_states(self):
        """沉睡的确定不可唤醒；未沉睡的多是 worker 在 execute 途中被杀，同样不会再往前走。"""
        for index, asleep in enumerate((True, False)):
            with self.subTest(asleep=asleep):
                node_id = "node-missing-{}".format(index)
                process = self._create_process(140 + index, node_id=node_id, dead=False, asleep=asleep)
                self._create_state(node_id, name=states.RUNNING)

                hits = diagnose_snapshot(
                    collect_runtime_snapshot(root_pipeline_id="root-rules", node_id=node_id), stall_seconds=3600
                )

                self.assertEqual([hit.type for hit in hits], ["schedule_missing_for_running_node"])
                self.assertEqual(hits[0].evidence["process_asleep"], asleep)
                self.assertEqual(hits[0].related_objects["process_id"], process.id)

    def test_schedule_missing_not_reported_without_confirmed_stall(self):
        """没有确认静默时不报，避免把 execute 正在执行的瞬时窗口当成异常。"""
        self._create_process(142, node_id="node-missing-x", dead=False, asleep=False)
        self._create_state("node-missing-x", name=states.RUNNING)

        hits = diagnose_snapshot(collect_runtime_snapshot(root_pipeline_id="root-rules", node_id="node-missing-x"))

        self.assertEqual(hits, [])

    def test_schedule_missing_not_reported_when_current_version_has_schedule(self):
        process = self._create_process(143, node_id="node-missing-y", dead=False, asleep=True)
        self._create_state("node-missing-y", name=states.RUNNING, version="v9")
        self._create_schedule(143, process.id, "node-missing-y", version="v9")

        hits = diagnose_snapshot(
            collect_runtime_snapshot(root_pipeline_id="root-rules", node_id="node-missing-y"), stall_seconds=3600
        )

        self.assertEqual([hit.type for hit in hits], [])

    def test_parallel_ack_not_converged(self):
        process = self._create_process(105, ack_num=1, need_ack=3)
        self._create_state("node-rules")

        hits = diagnose_snapshot(self._root_snapshot())

        self.assertEqual([hit.type for hit in hits], ["parallel_ack_not_converged"])
        self._assert_hit_complete(hits[0], "parallel_ack_not_converged")
        self.assertEqual(hits[0].evidence["ack_num"], 1)
        self.assertEqual(hits[0].evidence["need_ack"], 3)
        self.assertEqual(hits[0].related_objects["process_id"], process.id)

    def test_multiple_sleep_process_for_node(self):
        process_1 = self._create_process(106, asleep=True, dead=False)
        process_2 = self._create_process(107, asleep=True, dead=False)
        self._create_state("node-rules")

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], ["multiple_sleep_process_for_node"])
        self._assert_hit_complete(hits[0], "multiple_sleep_process_for_node")
        self.assertEqual(hits[0].related_objects["process_ids"], [process_1.id, process_2.id])

    def test_schedule_finished_but_process_not_exited(self):
        process = self._create_process(108, dead=False)
        self._create_state("node-rules")
        schedule = self._create_schedule(108, process.id, "node-rules", finished=True)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual([hit.type for hit in hits], ["schedule_finished_but_process_not_exited"])
        self._assert_hit_complete(hits[0], "schedule_finished_but_process_not_exited")
        self.assertEqual(hits[0].related_objects["process_id"], process.id)
        self.assertEqual(hits[0].related_objects["schedule_id"], schedule.id)

    def test_failed_sleeping_process_ignores_finished_schedules_across_loops(self):
        p = self._create_process(160, dead=False, asleep=True)
        self._create_state("node-rules", version="v101", name=states.FAILED)
        for loop in range(1, 102):
            self._create_schedule(200 + loop, p.id, "node-rules", version="v%d" % loop, finished=True)
        self.assertEqual(diagnose_snapshot(self._snapshot(), stall_seconds=86400), [])

    def test_only_current_schedule_can_be_stuck(self):
        p = self._create_process(161, dead=False, asleep=True)
        self._create_state("node-rules", version="current")
        self._create_schedule(162, p.id, "node-rules", version="old", finished=True)
        self._create_schedule(163, p.id, "node-rules", version="older", scheduling=True)
        self._create_schedule(164, p.id, "node-rules", version="current", finished=True)
        hits = diagnose_snapshot(self._snapshot(), stall_seconds=3600)
        self.assertEqual(
            [(h.type, h.evidence["schedule_id"]) for h in hits], [("schedule_finished_but_process_not_exited", 164)]
        )

    def test_schedule_finished_not_reported_for_suspended_process(self):
        process = self._create_process(120, dead=False, suspended=True, suspended_by="root-rules")
        self._create_state("node-rules")
        self._create_schedule(120, process.id, "node-rules", finished=True)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual(hits, [])

    def test_healthy_snapshot_returns_empty(self):
        process = self._create_process(109, asleep=False, dead=False, ack_num=0, need_ack=-1)
        self._create_state("node-rules", name=states.RUNNING)
        self._create_schedule(109, process.id, "node-rules", scheduling=False, finished=False, expired=False)

        hits = diagnose_snapshot(self._snapshot())

        self.assertEqual(hits, [])
