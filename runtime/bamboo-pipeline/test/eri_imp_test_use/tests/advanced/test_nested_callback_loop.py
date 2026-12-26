# -*- coding: utf-8 -*-
from time import sleep

from bamboo_engine.builder import (
    ConvergeGateway,
    Data,
    EmptyEndEvent,
    EmptyStartEvent,
    ExclusiveGateway,
    NodeOutput,
    ParallelGateway,
    ServiceActivity,
    SubCanvas,
    SubProcess,
    Var,
    build_tree,
)
from bamboo_engine.engine import Engine
from pipeline.eri.models import CallbackData, Schedule
from pipeline.eri.runtime import BambooDjangoRuntime

from ..utils import assert_all_finish, assert_schedule_finish


def wait_for_callbacks(node_ids, previous):
    prior_ids = [schedule.id for schedule in previous]
    for _ in range(200):
        waiting = list(
            Schedule.objects.filter(node_id__in=node_ids, finished=False, expired=False).exclude(id__in=prior_ids)
        )
        if {schedule.node_id for schedule in waiting} == set(node_ids):
            return waiting
        sleep(0.1)
    raise AssertionError(f"Missing callback schedules for {node_ids}")


def test_parallel_callbacks_in_repeated_nested_canvas():
    inner = EmptyStartEvent()
    fork = ParallelGateway()
    join = ConvergeGateway()
    left = ServiceActivity(component_code="callback_node")
    right = ServiceActivity(component_code="callback_node")
    inner.extend(fork).connect(left, right).to(fork).converge(join).extend(EmptyEndEvent())

    outer = EmptyStartEvent()
    child = SubProcess(start=inner)
    outer.extend(child).extend(EmptyEndEvent())

    start = EmptyStartEvent()
    canvas = SubCanvas(start=outer)
    decision = ExclusiveGateway(conditions={0: "${round} < 3", 1: "${round} >= 3"})
    end = EmptyEndEvent()
    start.extend(canvas).extend(decision).connect(canvas, end)
    data = Data()
    data.inputs["${round}"] = NodeOutput(type=Var.SPLICE, source_act=canvas.id, source_key="_loop", value="")
    pipeline = build_tree(start, data=data)
    runtime = BambooDjangoRuntime()
    engine = Engine(runtime)
    engine.run_pipeline(pipeline=pipeline, root_pipeline_data={}, cycle_tolerate=True)

    previous = []
    for iteration in range(1, 4):
        waiting = wait_for_callbacks([left.id, right.id], previous)
        # Deliver a previous branch's message again while the same node waits in the next round.
        for old in previous:
            receipt = CallbackData.objects.get(node_id=old.node_id, version=old.version)
            runtime.schedule(old.process_id, old.node_id, old.id, receipt.id)
        for schedule in waiting:
            assert runtime.get_state(schedule.node_id).loop == iteration
            engine.callback(schedule.node_id, schedule.version, {"bit": 1})
        previous = waiting

    assert_all_finish([pipeline["id"], canvas.id, child.id, fork.id, left.id, right.id, join.id, end.id])
    for node in (canvas, child, fork, left, right, join, decision):
        assert runtime.get_state(node.id).loop == 3
        assert len(runtime.get_histories(node.id)) == 2
    assert runtime.get_state(end.id).loop == 1
    for node in (left, right):
        schedules = Schedule.objects.filter(node_id=node.id)
        assert len({schedule.version for schedule in schedules}) == 3
        for schedule in schedules:
            assert_schedule_finish(node.id, times=1, version=schedule.version)


def test_callback_node_internal_loop_uses_a_fresh_schedule_per_iteration():
    start = EmptyStartEvent()
    activity = ServiceActivity(component_code="callback_node")
    end = EmptyEndEvent()
    start.extend(activity).extend(end)
    pipeline = build_tree(start)
    pipeline["activities"][activity.id]["loop_config"] = {"enable": True, "loop_times": 3}
    runtime = BambooDjangoRuntime()
    engine = Engine(runtime)
    engine.run_pipeline(pipeline=pipeline, root_pipeline_data={})

    previous = []
    for iteration in range(1, 4):
        waiting = wait_for_callbacks([activity.id], previous)
        schedule = waiting[0]
        state = runtime.get_state(activity.id)
        assert state.inner_loop == iteration
        assert state.version == schedule.version
        engine.callback(activity.id, state.version, {"bit": 1})
        previous = waiting

    assert_all_finish([pipeline["id"], activity.id, end.id])
    assert runtime.get_state(end.id).loop == 1
    assert Schedule.objects.filter(node_id=activity.id, finished=True, schedule_times=1).count() == 3
