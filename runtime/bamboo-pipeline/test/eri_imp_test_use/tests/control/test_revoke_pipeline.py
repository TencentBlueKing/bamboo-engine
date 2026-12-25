# -*- coding: utf-8 -*-

from time import monotonic, sleep

from bamboo_engine import states
from bamboo_engine.builder import (
    ConvergeGateway,
    EmptyEndEvent,
    EmptyStartEvent,
    ParallelGateway,
    ServiceActivity,
    Var,
    build_tree,
)
from bamboo_engine.engine import Engine
from pipeline.eri.models import Schedule
from pipeline.eri.runtime import BambooDjangoRuntime

from ..utils import assert_all_finish, assert_all_running, assert_not_executed


def _wait_for_timer_schedules(node_ids, *, expired):
    schedules = Schedule.objects.filter(node_id__in=node_ids, schedule_times__gt=0, finished=False, expired=expired)
    if expired:
        schedules = schedules.filter(scheduling=False)

    deadline = monotonic() + 15
    while True:
        pending = node_ids.difference(schedules.values_list("node_id", flat=True))
        if not pending:
            return
        if monotonic() >= deadline:
            raise AssertionError(f"timer schedules did not reach expired={expired}: {pending}")
        sleep(0.1)


def test_revoke_pipeline_with_nest_parallel():
    parallel_count = 5
    start = EmptyStartEvent()
    pg_1 = ParallelGateway()
    pg_2 = ParallelGateway()
    sleep_group_1 = []

    for _ in range(parallel_count):
        act = ServiceActivity(component_code="sleep_timer")
        act.component.inputs.bk_timing = Var(type=Var.PLAIN, value=60)
        sleep_group_1.append(act)

    sleep_group_2 = []
    for _ in range(parallel_count):
        act = ServiceActivity(component_code="sleep_timer")
        act.component.inputs.bk_timing = Var(type=Var.PLAIN, value=60)
        sleep_group_2.append(act)

    acts_group_1 = [ServiceActivity(component_code="debug_node") for _ in range(parallel_count)]
    acts_group_2 = [ServiceActivity(component_code="debug_node") for _ in range(parallel_count)]
    cg_1 = ConvergeGateway()
    cg_2 = ConvergeGateway()
    end = EmptyEndEvent()

    for i in range(parallel_count):
        sleep_group_1[i].connect(acts_group_1[i])
        sleep_group_2[i].connect(acts_group_2[i])

    start.extend(pg_1).connect(pg_2, *sleep_group_1).to(pg_2).connect(*sleep_group_2).converge(cg_1).to(pg_1).converge(
        cg_2
    ).extend(end)

    pipeline = build_tree(start)
    runtime = BambooDjangoRuntime()
    engine = Engine(runtime)
    engine.run_pipeline(pipeline=pipeline, root_pipeline_data={})

    # 等两组定时节点都至少轮询一次，确保撤销时已有待处理的调度。
    timer_ids = {act.id for act in sleep_group_1 + sleep_group_2}
    _wait_for_timer_schedules(timer_ids, expired=False)

    engine.revoke_pipeline(pipeline["id"])

    # 撤销后的下一次调度只标记过期，定时节点保留撤销时的状态。
    _wait_for_timer_schedules(timer_ids, expired=True)
    assert_all_finish([start.id, pg_1.id, pg_2.id])
    assert_all_running(timer_ids)

    state = runtime.get_state(pipeline["id"])
    assert state.name == states.REVOKED
    assert state.archived_time is not None

    assert_not_executed([node.id for node in acts_group_1 + acts_group_2 + [cg_1, cg_2, end]])
