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
import copy

import mock
import pytest
from mock import MagicMock, call

from bamboo_engine import states
from bamboo_engine.engine import Engine
from bamboo_engine.eri import (
    CallbackData,
    ExecutionData,
    NodeType,
    ProcessInfo,
    Schedule,
    ScheduleType,
    ServiceActivity,
    State,
)
from bamboo_engine.eri.models.interrupt import ScheduleInterruptPoint
from bamboo_engine.handler import ScheduleResult
from bamboo_engine.interrupt import ScheduleInterrupter, ScheduleKeyPoint


@pytest.mark.parametrize("schedule_type", [ScheduleType.POLL, ScheduleType.CALLBACK, ScheduleType.MULTIPLE_CALLBACK])
def test_render_failure_during_schedule_cannot_be_ignored(
    node_id, pi, state, schedule, node, interrupter, monkeypatch, schedule_type
):
    from bamboo_engine.eri import ExecutionData
    from bamboo_engine.handlers.service_activity import ServiceActivityHandler  # noqa
    from bamboo_engine.template import Template, template
    from tests.template.test_render_backend_failures import pool

    node.id = node_id
    node.error_ignorable = True
    schedule.type = schedule_type
    runtime = MagicMock()
    runtime.get_process_info.return_value = pi
    runtime.get_state.return_value = state
    runtime.get_schedule.return_value = schedule
    runtime.get_node.return_value = node
    runtime.apply_schedule_lock.return_value = True
    runtime.get_data_inputs.return_value = {}
    runtime.get_data_outputs.return_value = {}
    runtime.get_execution_data.return_value = ExecutionData(inputs={}, outputs={})
    runtime.get_execution_data_outputs.return_value = {}
    runtime.serialize_execution_data.return_value = ("{}", "json")
    service = runtime.get_service.return_value
    service.schedule_type.return_value = schedule_type
    service.schedule.side_effect = lambda **kwargs: Template("${x + 1}").render({"x": 2})
    interrupter.runtime.interrupt_errors.return_value = ()
    backend = pool(fallback_inprocess=True)

    def fail_start():
        raise OSError("synthetic process quota")

    monkeypatch.setattr(backend, "_spawn_worker", fail_start)
    monkeypatch.setattr(template, "get_render_backend", lambda: backend)
    try:
        Engine(runtime).schedule(pi.process_id, node_id, schedule.id, interrupter, {})
    finally:
        backend.close()

    assert runtime.set_state.call_args.kwargs["to_state"] == states.FAILED
    assert runtime.set_state.call_args.kwargs["version"] == state.version
    outputs = runtime.set_execution_data.call_args.kwargs["data"].outputs
    assert outputs["_result"] is False
    assert "isolated render failed" in outputs["ex_data"]
    runtime.release_schedule_lock.assert_called_once_with(schedule.id)
    runtime.execute.assert_not_called()
    runtime.finish_schedule.assert_not_called()
    runtime.set_next_schedule.assert_not_called()
    assert ScheduleInterruptPoint.from_json(interrupter.check_point.to_json()).handler_data.render_infrastructure_failed


@pytest.fixture
def node_id():
    return "nid"


@pytest.fixture
def schedule_id():
    return 1


@pytest.fixture
def version():
    return "v"


@pytest.fixture
def state(version):
    return State(
        node_id=node_id,
        root_id="root",
        parent_id="root",
        name=states.RUNNING,
        version=version,
        loop=1,
        inner_loop=1,
        retry=0,
        skip=False,
        error_ignored=False,
        created_time=None,
        started_time=None,
        archived_time=None,
    )


@pytest.fixture
def pi():
    return ProcessInfo(
        process_id="pid",
        destination_id="",
        root_pipeline_id="root",
        pipeline_stack=["root"],
        parent_id="parent",
    )


@pytest.fixture
def schedule(schedule_id, version):
    return Schedule(
        id=schedule_id,
        type=ScheduleType.MULTIPLE_CALLBACK,
        process_id=1,
        node_id="nid",
        finished=False,
        expired=False,
        version=version,
        times=0,
    )


@pytest.fixture
def interrupter(pi, node_id, schedule_id):
    return ScheduleInterrupter(
        runtime=MagicMock(),
        process_id=pi.process_id,
        current_node_id=node_id,
        schedule_id=schedule_id,
        callback_data_id=None,
        check_point=ScheduleInterruptPoint(name="name"),
        recover_point=None,
        headers={},
    )


@pytest.fixture
def node():
    return ServiceActivity(
        id="nid",
        type=NodeType.ServiceActivity,
        target_flows=["f1"],
        target_nodes=["t1"],
        targets={"f1": "t1"},
        root_pipeline_id="root",
        parent_pipeline_id="root",
        code="",
        version="",
        error_ignorable=False,
    )


@pytest.fixture
def recover_point():
    return ScheduleInterruptPoint(name="name")


@mock.patch("bamboo_engine.engine.random.randint", return_value=5)
def test_schedule__lock_get_failed(random_randint, node_id, schedule_id, state, pi, schedule, interrupter):
    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=False)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_schedule = MagicMock(return_value=schedule)

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule_id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.get_schedule.assert_called_once_with(schedule_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule_id)
    assert runtime.set_next_schedule.call_args.kwargs["process_id"] == pi.process_id
    assert runtime.set_next_schedule.call_args.kwargs["node_id"] == node_id
    assert runtime.set_next_schedule.call_args.kwargs["schedule_id"] == schedule_id
    assert runtime.set_next_schedule.call_args.kwargs["callback_data_id"] is None
    assert runtime.set_next_schedule.call_args.kwargs["schedule_after"] == 5
    random_randint.assert_called_once_with(1, 5)
    runtime.beat.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.APPLY_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is False


def test_schedule__lock_get_failed_but_not_retry(node_id, schedule_id, state, pi, schedule, interrupter):
    schedule.type = ScheduleType.CALLBACK

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=False)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_schedule = MagicMock(return_value=schedule)

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule_id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.get_schedule.assert_called_once_with(schedule_id)
    runtime.set_next_schedule.assert_not_called()
    runtime.beat.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.APPLY_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is False


@mock.patch("bamboo_engine.engine.random.randint", return_value=3)
def test_schedule__lock_get_failed_and_retry_enabled_callback(
    random_randint, node_id, schedule_id, state, pi, schedule, interrupter
):
    schedule.type = ScheduleType.CALLBACK
    callback_data = CallbackData(
        id=1,
        node_id=node_id,
        version=state.version,
        data={"task_success": True},
    )
    service = MagicMock()
    service.callback_lock_retryable = MagicMock(return_value=True)
    node = ServiceActivity(
        id=node_id,
        type=NodeType.ServiceActivity,
        target_flows=["f1"],
        target_nodes=["t1"],
        targets={"f1": "t1"},
        root_pipeline_id="root",
        parent_pipeline_id="root",
        code="subprocess_plugin",
        version="1.0.0",
        error_ignorable=False,
    )

    interrupter.headers = {"route_info": {"queue": "default", "priority": 500}}

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=False)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_callback_data = MagicMock(return_value=callback_data)
    runtime.get_node = MagicMock(return_value=node)
    runtime.get_service = MagicMock(return_value=service)

    engine = Engine(runtime=runtime)
    engine.schedule(
        pi.process_id, node_id, schedule_id, interrupter, callback_data_id=callback_data.id, headers=interrupter.headers
    )

    runtime.get_callback_data.assert_called_once_with(callback_data.id)
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_service.assert_called_once_with(code=node.code, version=node.version)
    set_next_schedule_kwargs = runtime.set_next_schedule.call_args[1]
    assert set_next_schedule_kwargs["process_id"] == pi.process_id
    assert set_next_schedule_kwargs["node_id"] == node_id
    assert set_next_schedule_kwargs["schedule_id"] == schedule_id
    assert set_next_schedule_kwargs["callback_data_id"] == callback_data.id
    assert set_next_schedule_kwargs["schedule_after"] == 3
    assert set_next_schedule_kwargs["headers"]["callback_lock_retry_times"] == 1
    random_randint.assert_called_once_with(1, 3)
    runtime.beat.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.APPLY_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is False


@pytest.mark.parametrize(
    "headers, expected_range, expected_retry_count",
    [
        ({}, (1, 3), 1),
        ({"callback_lock_retry_times": 1}, (3, 6), 2),
        ({"callback_lock_retry_times": 2}, (6, 10), 3),
    ],
)
def test_schedule__lock_get_failed_and_retry_enabled_callback_uses_incremental_jitter(
    headers, expected_range, expected_retry_count, node_id, schedule_id, state, pi, schedule, interrupter
):
    schedule.type = ScheduleType.CALLBACK
    callback_data = CallbackData(
        id=1,
        node_id=node_id,
        version=state.version,
        data={"task_success": True},
    )
    service = MagicMock()
    service.callback_lock_retryable = MagicMock(return_value=True)
    node = ServiceActivity(
        id=node_id,
        type=NodeType.ServiceActivity,
        target_flows=["f1"],
        target_nodes=["t1"],
        targets={"f1": "t1"},
        root_pipeline_id="root",
        parent_pipeline_id="root",
        code="subprocess_plugin",
        version="1.0.0",
        error_ignorable=False,
    )

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=False)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_callback_data = MagicMock(return_value=callback_data)
    runtime.get_node = MagicMock(return_value=node)
    runtime.get_service = MagicMock(return_value=service)

    with mock.patch("bamboo_engine.engine.random.randint", return_value=expected_range[1]) as random_randint:
        Engine(runtime=runtime).schedule(
            pi.process_id,
            node_id,
            schedule_id,
            interrupter,
            callback_data_id=callback_data.id,
            headers=headers,
        )

    set_next_schedule_kwargs = runtime.set_next_schedule.call_args[1]
    assert set_next_schedule_kwargs["schedule_after"] == expected_range[1]
    assert set_next_schedule_kwargs["headers"]["callback_lock_retry_times"] == expected_retry_count
    random_randint.assert_called_once_with(*expected_range)


def test_schedule__lock_get_failed_and_retry_enabled_callback_reaches_retry_limit(
    node_id, schedule_id, state, pi, schedule, interrupter
):
    schedule.type = ScheduleType.CALLBACK
    callback_data = CallbackData(
        id=1,
        node_id=node_id,
        version=state.version,
        data={"task_success": True},
    )
    service = MagicMock()
    service.callback_lock_retryable = MagicMock(return_value=True)
    node = ServiceActivity(
        id=node_id,
        type=NodeType.ServiceActivity,
        target_flows=["f1"],
        target_nodes=["t1"],
        targets={"f1": "t1"},
        root_pipeline_id="root",
        parent_pipeline_id="root",
        code="subprocess_plugin",
        version="1.0.0",
        error_ignorable=False,
    )

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=False)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_callback_data = MagicMock(return_value=callback_data)
    runtime.get_node = MagicMock(return_value=node)
    runtime.get_service = MagicMock(return_value=service)

    engine = Engine(runtime=runtime)
    engine.schedule(
        pi.process_id,
        node_id,
        schedule_id,
        interrupter,
        callback_data_id=callback_data.id,
        headers={"callback_lock_retry_times": 3},
    )

    runtime.get_callback_data.assert_called_once_with(callback_data.id)
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_service.assert_called_once_with(code=node.code, version=node.version)
    runtime.set_next_schedule.assert_not_called()
    runtime.beat.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.APPLY_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is False


def test_schedule__schedule_is_finished(node_id, pi, schedule, interrupter):
    schedule.finished = True

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock()

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.apply_schedule_lock.assert_not_called()
    runtime.beat.assert_not_called()


def test_schedule__root_pipeline_is_revoked(node_id, pi, state, schedule, node, interrupter):
    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.batch_get_state_name = MagicMock(return_value={pi.root_pipeline_id: states.REVOKED})
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_node = MagicMock(return_value=node)

    handler = MagicMock()
    get_handler = MagicMock(return_value=handler)

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.batch_get_state_name.assert_called_once_with([pi.root_pipeline_id])
    runtime.expire_schedule.assert_called_once_with(schedule.id)
    runtime.apply_schedule_lock.assert_not_called()
    runtime.get_node.assert_not_called()
    handler.schedule.assert_not_called()


def test_schedule__schedule_version_not_match(node_id, pi, state, schedule, interrupter):
    state.version = "v2"

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.expire_schedule.assert_called_once_with(schedule.id)
    runtime.beat.assert_not_called()
    runtime.apply_schedule_lock.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.VERSION_MISMATCH_CHECKED
    assert interrupter.check_point.version_mismatch is True


def test_schedule__schedule_node_state_is_not_running(node_id, pi, state, schedule, interrupter):
    state.name = states.FAILED

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.expire_schedule.assert_called_once_with(schedule.id)
    runtime.get_node.assert_not_called()
    runtime.beat.assert_not_called()
    runtime.apply_schedule_lock.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.NODE_NOT_RUNNING_CHECKED
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is True


def test_schedule__has_callback_data(node_id, state, pi, version, schedule, node, interrupter):
    schedule.type = ScheduleType.POLL

    callback_data = CallbackData(id=1, node_id=node_id, version=version, data={})

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_callback_data = MagicMock(return_value=callback_data)
    runtime.get_node = MagicMock(return_value=node)

    handler = MagicMock()
    handler.schedule = MagicMock(
        return_value=ScheduleResult(
            has_next_schedule=False,
            schedule_after=-1,
            schedule_done=False,
            next_node_id=None,
        )
    )
    get_handler = MagicMock(return_value=handler)

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(
            pi.process_id, node_id, schedule.id, interrupter, callback_data_id=callback_data.id, headers={"k": "v"}
        )

    runtime.beat.assert_called_once_with(pi.process_id)
    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule.id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    assert runtime.get_state.call_args_list == [call(node_id), call(node_id)]
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_callback_data.assert_called_once_with(callback_data.id)
    handler.schedule.assert_called_once_with(
        process_info=pi,
        loop=state.loop,
        inner_loop=state.inner_loop,
        schedule=schedule,
        callback_data=callback_data,
        recover_point=interrupter.recover_point,
    )

    assert interrupter.check_point.name == ScheduleKeyPoint.RELEASE_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is True
    assert interrupter.check_point.schedule_result is not None
    assert interrupter.check_point.lock_released is True


def test_schedule__without_callback_data(node_id, state, pi, schedule, node, interrupter):
    schedule.type = ScheduleType.POLL

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_node = MagicMock(return_value=node)

    handler = MagicMock()
    handler.schedule = MagicMock(
        return_value=ScheduleResult(
            has_next_schedule=False,
            schedule_after=-1,
            schedule_done=False,
            next_node_id=None,
        )
    )
    get_handler = MagicMock(return_value=handler)

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.beat.assert_called_once_with(pi.process_id)
    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule.id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_callback_data.assert_not_called()
    handler.schedule.assert_called_once_with(
        process_info=pi,
        loop=state.loop,
        inner_loop=state.inner_loop,
        schedule=schedule,
        callback_data=None,
        recover_point=interrupter.recover_point,
    )

    assert interrupter.check_point.name == ScheduleKeyPoint.RELEASE_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is True
    assert interrupter.check_point.schedule_result is not None
    assert interrupter.check_point.lock_released is True


def test_schedule__has_next_schedule(node_id, state, pi, schedule, node, interrupter):
    schedule.type = ScheduleType.POLL

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_node = MagicMock(return_value=node)

    handler = MagicMock()
    handler.schedule = MagicMock(
        return_value=ScheduleResult(
            has_next_schedule=True,
            schedule_after=60,
            schedule_done=False,
            next_node_id=None,
        )
    )
    get_handler = MagicMock(return_value=handler)

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={"k": "v"})

    runtime.beat.assert_called_once_with(pi.process_id)
    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule.id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_callback_data.assert_not_called()
    handler.schedule.assert_called_once_with(
        process_info=pi,
        loop=state.loop,
        inner_loop=state.inner_loop,
        schedule=schedule,
        callback_data=None,
        recover_point=interrupter.recover_point,
    )
    runtime.set_next_schedule.assert_called_once_with(
        process_id=pi.process_id, node_id=node_id, schedule_id=schedule.id, schedule_after=60, headers={"k": "v"}
    )
    runtime.finish_schedule.assert_not_called()
    runtime.execute.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.RELEASE_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is True
    assert interrupter.check_point.schedule_result is not None
    assert interrupter.check_point.lock_released is True


def test_schedule__schedule_done(node_id, state, pi, schedule, node, interrupter):
    schedule.type = ScheduleType.POLL
    execution_data = ExecutionData({"key": "value"}, {})

    service = MagicMock()
    service.need_run_hook = MagicMock(return_value=True)
    service.hook_dispatch = MagicMock(return_value=True)

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.get_execution_data_outputs = MagicMock(return_value={})

    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_node = MagicMock(return_value=node)
    runtime.node_finish = MagicMock()
    runtime.get_service = MagicMock(return_value=service)
    runtime.get_execution_data = MagicMock(return_value=execution_data)
    runtime.get_data_inputs = MagicMock(return_value={})
    runtime.set_execution_data = MagicMock()
    handler = MagicMock()
    handler.schedule = MagicMock(
        return_value=ScheduleResult(
            has_next_schedule=False,
            schedule_after=-1,
            schedule_done=True,
            next_node_id="nid2",
        )
    )
    get_handler = MagicMock(return_value=handler)

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.beat.assert_called_once_with(pi.process_id)
    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule.id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.node_finish.assert_called_once_with(pi.root_pipeline_id, node.id)
    runtime.get_state.assert_has_calls(calls=[call(node_id)] * 2)
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_execution_data.assert_called_once_with(node_id)
    runtime.set_execution_data.assert_called_once_with(node_id=node.id, data=execution_data)
    runtime.get_data_inputs.assert_has_calls([call("root"), call("root")])
    runtime.get_callback_data.assert_not_called()
    service.hook_dispatch.assert_called_once()
    handler.schedule.assert_called_once_with(
        process_info=pi,
        loop=state.loop,
        inner_loop=state.inner_loop,
        schedule=schedule,
        callback_data=None,
        recover_point=interrupter.recover_point,
    )
    runtime.set_next_schedule.assert_not_called()
    runtime.finish_schedule.assert_called_once_with(schedule.id)
    runtime.execute.assert_called_once_with(
        process_id=pi.process_id, node_id="nid2", root_pipeline_id="root", parent_pipeline_id="root", headers={}
    )
    runtime.get_service.assert_called_once_with(code=node.code, version=node.version, name=node.name)

    assert interrupter.check_point.name == ScheduleKeyPoint.RELEASE_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is True
    assert interrupter.check_point.schedule_result is not None
    assert interrupter.check_point.lock_released is True


def test_schedule__schedule_done_with_node_reserved_rollback(node_id, state, pi, schedule, node, interrupter):
    node = copy.deepcopy(node)
    node.reserve_rollback = True

    schedule.type = ScheduleType.POLL
    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.start_rollback = MagicMock(return_value=True)
    runtime.get_config = MagicMock(return_value=True)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_node = MagicMock(return_value=node)
    runtime.node_finish = MagicMock()
    handler = MagicMock()
    handler.schedule = MagicMock(
        return_value=ScheduleResult(
            has_next_schedule=False,
            schedule_after=-1,
            schedule_done=True,
            next_node_id="nid2",
        )
    )
    get_handler = MagicMock(return_value=handler)

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.beat.assert_called_once_with(pi.process_id)
    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule.id)
    runtime.schedule.assert_not_called()

    runtime.start_rollback.assert_called_once_with(pi.root_pipeline_id, node_id)

    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.node_finish.assert_called_once_with(pi.root_pipeline_id, node.id)

    runtime.get_state.assert_has_calls([call(node_id), call(node_id)])
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_callback_data.assert_not_called()
    handler.schedule.assert_called_once_with(
        process_info=pi,
        loop=state.loop,
        inner_loop=state.inner_loop,
        schedule=schedule,
        callback_data=None,
        recover_point=interrupter.recover_point,
    )
    runtime.set_next_schedule.assert_not_called()
    runtime.finish_schedule.assert_called_once_with(schedule.id)

    assert interrupter.check_point.name == ScheduleKeyPoint.RELEASE_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is True
    assert interrupter.check_point.schedule_result is not None
    assert interrupter.check_point.lock_released is True


def test_schedule__recover_version_mismatch(node_id, pi, state, schedule, interrupter, recover_point):
    recover_point.version_mismatch = True
    interrupter.recover_point = recover_point

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.expire_schedule.assert_called_once_with(schedule.id)
    runtime.beat.assert_not_called()
    runtime.apply_schedule_lock.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.VERSION_MISMATCH_CHECKED
    assert interrupter.check_point.version_mismatch is True


def test_schedule__recover_not_not_running(node_id, pi, state, schedule, interrupter, recover_point):
    recover_point.node_not_running = True
    interrupter.recover_point = recover_point

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)

    engine = Engine(runtime=runtime)
    engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={})

    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.expire_schedule.assert_called_once_with(schedule.id)
    runtime.get_node.assert_not_called()
    runtime.beat.assert_not_called()
    runtime.apply_schedule_lock.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.NODE_NOT_RUNNING_CHECKED
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is True


def test_schedule__recover_has_schedule_result(node_id, pi, node, state, schedule, interrupter, recover_point):
    recover_point.schedule_result = ScheduleResult(
        has_next_schedule=True,
        schedule_after=60,
        schedule_done=False,
        next_node_id=None,
    )
    interrupter.recover_point = recover_point

    runtime = MagicMock()
    runtime.get_process_info = MagicMock(return_value=pi)
    runtime.apply_schedule_lock = MagicMock(return_value=True)
    runtime.get_schedule = MagicMock(return_value=schedule)
    runtime.get_state = MagicMock(return_value=state)
    runtime.get_node = MagicMock(return_value=node)

    get_handler = MagicMock()

    engine = Engine(runtime=runtime)

    with mock.patch(
        "bamboo_engine.engine.HandlerFactory.get_handler",
        get_handler,
    ):
        engine.schedule(pi.process_id, node_id, schedule.id, interrupter, headers={"k": "v"})

    runtime.beat.assert_called_once_with(pi.process_id)
    runtime.get_process_info.assert_called_once_with(pi.process_id)
    runtime.apply_schedule_lock.assert_called_once_with(schedule.id)
    runtime.schedule.assert_not_called()
    runtime.get_schedule.assert_called_once_with(schedule.id)
    runtime.get_state.assert_called_once_with(node_id)
    runtime.get_node.assert_called_once_with(node_id)
    runtime.get_callback_data.assert_not_called()
    runtime.set_next_schedule.assert_called_once_with(
        process_id=pi.process_id, node_id=node_id, schedule_id=schedule.id, schedule_after=60, headers={"k": "v"}
    )
    runtime.finish_schedule.assert_not_called()
    runtime.execute.assert_not_called()
    get_handler.assert_not_called()

    assert interrupter.check_point.name == ScheduleKeyPoint.RELEASE_LOCK_DONE
    assert interrupter.check_point.version_mismatch is False
    assert interrupter.check_point.node_not_running is False
    assert interrupter.check_point.lock_get is True
    assert interrupter.check_point.schedule_result is not None
    assert interrupter.check_point.lock_released is True
