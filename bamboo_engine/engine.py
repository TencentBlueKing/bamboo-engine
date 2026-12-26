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

# 引擎核心模块

import logging
import random
import time
from contextlib import contextmanager, nullcontext
from functools import wraps
from typing import Any, Dict, Optional

from . import fence, states, validator
from .config import Settings
from .eri import (
    CallbackData,
    ContextValue,
    ContextValueType,
    DataInput,
    EngineRuntimeInterface,
    ExecuteResult,
    ExecutionData,
    HookType,
    Node,
    NodeType,
    ProcessInfo,
    ScheduleResult,
    ScheduleType,
    Service,
    State,
)
from .exceptions import InvalidOperationError, NotFoundError, RenderInfrastructureError, StaleExecutionError
from .fence import ExecuteFence, ScheduleFence
from .handler import HandlerFactory
from .interrupt import ExecuteInterrupter, ExecuteKeyPoint, InterruptException, ScheduleInterrupter, ScheduleKeyPoint
from .local import CurrentNodeInfo, clear_node_info, set_node_info
from .metrics import (
    ENGINE_EXECUTE_POST_PROCESS_DURATION,
    ENGINE_EXECUTE_PRE_PROCESS_DURATION,
    ENGINE_NODE_EXECUTE_TIME,
    ENGINE_NODE_SCHEDULE_TIME,
    ENGINE_PROCESS_RUNNING_TIME,
    ENGINE_RUNNING_PROCESSES,
    ENGINE_RUNNING_SCHEDULES,
    ENGINE_SCHEDULE_POST_PROCESS_DURATION,
    ENGINE_SCHEDULE_PRE_PROCESS_DURATION,
    ENGINE_SCHEDULE_RUNNING_TIME,
    setup_gauge,
    setup_histogram,
)
from .utils.constants import RuntimeSettings
from .utils.host import get_hostname
from .utils.string import get_lower_case_name

logger = logging.getLogger("bamboo_engine")


def emit_diagnostic_event(*args, **kwargs):
    try:
        from pipeline.contrib.diagnostics.events import emit_event
    except Exception:
        logger.debug("pipeline diagnostics event module is unavailable", exc_info=True)
        return None

    try:
        return emit_event(*args, **kwargs)
    except Exception:
        logger.debug("pipeline diagnostics event emit failed", exc_info=True)
        return None


def emit_diagnostic_alert(*args, **kwargs):
    try:
        from pipeline.contrib.diagnostics.metrics import emit_alert_log
    except Exception:
        logger.debug("pipeline diagnostics alert module is unavailable", exc_info=True)
        return None

    try:
        return emit_alert_log(*args, **kwargs)
    except Exception:
        logger.debug("pipeline diagnostics alert emit failed", exc_info=True)
        return None


def interrupt_exception_catcher(func):
    @wraps(func)
    def _wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except InterruptException:
            pass
        finally:
            clear_node_info()

    return _wrapper


class Engine:
    """
    流程引擎，封装流程核心调度逻辑
    """

    PURE_SKIP_ENABLE_NODE_TYPE = {NodeType.ServiceActivity, NodeType.EmptyStartEvent}
    CALLBACK_LOCK_RETRY_HEADER = "callback_lock_retry_times"
    CALLBACK_LOCK_RETRY_LIMIT = 3
    CALLBACK_LOCK_RETRY_DELAY_RANGES = ((1, 3), (3, 6), (6, 10))

    def __init__(self, runtime: EngineRuntimeInterface):
        self.runtime = runtime
        self._hostname = get_hostname()
        self._guard_pause = getattr(runtime, "supports_pause_guard", False) is True
        if Settings.SYNC_ADVANCE_CHECKPOINT_ENABLED and not all(
            callable(getattr(runtime, method, None))
            for method in ("prepare_sync_advance", "claim_sync_advance", "wake_sync_recovery")
        ):
            raise RuntimeError("runtime does not support sync advance checkpoints")

    def _schedule_lock_retry_count(self, headers: Optional[dict]) -> int:
        if not headers:
            return 0

        try:
            return int(headers.get(self.CALLBACK_LOCK_RETRY_HEADER, 0))
        except (TypeError, ValueError):
            return 0

    def _callback_lock_retry_context(self, node_id: str, callback_data_id: Optional[int]):
        if not callback_data_id:
            return None, False

        callback_data = self.runtime.get_callback_data(callback_data_id)
        node = self.runtime.get_node(node_id)
        service = self.runtime.get_service(code=node.code, version=node.version)
        return callback_data, service.callback_lock_retryable(callback_data=callback_data.data)

    def _callback_lock_retry_delay(self, retry_count: int) -> int:
        delay_range = self.CALLBACK_LOCK_RETRY_DELAY_RANGES[
            min(retry_count, len(self.CALLBACK_LOCK_RETRY_DELAY_RANGES) - 1)
        ]
        return random.randint(*delay_range)

    # api
    def run_pipeline(
        self,
        pipeline: dict,
        root_pipeline_data: Optional[dict] = None,
        root_pipeline_context: Optional[dict] = None,
        subprocess_context: Optional[dict] = None,
        **options,
    ):
        """
        运行流程

        :param pipeline: 流程数据
        :type pipeline: dict
        :param root_pipeline_data 根流程数据
        :type root_pipeline_data: dict
        :param root_pipeline_context 根流程上下文
        :type root_pipeline_context: dict
        :param subprocess_context 子流程预置流程上下文
        :type subprocess_context: dict
        """

        root_pipeline_data = {} if root_pipeline_data is None else root_pipeline_data
        root_pipeline_context = {} if root_pipeline_context is None else root_pipeline_context
        subprocess_context = {} if subprocess_context is None else subprocess_context
        cycle_tolerate = options.get("cycle_tolerate", False)
        validator.validate_and_process_pipeline(pipeline, cycle_tolerate)

        start_node_id = options.get("start_node_id", pipeline["start_event"]["id"])
        # 如果起始位置不是开始节点，则需要进行额外校验
        validator.validate_pipeline_start_node(pipeline, start_node_id)

        self.runtime.pre_prepare_run_pipeline(
            pipeline, root_pipeline_data, root_pipeline_context, subprocess_context, **options
        )

        process_id = self.runtime.prepare_run_pipeline(
            pipeline, root_pipeline_data, root_pipeline_context, subprocess_context, **options
        )

        # execute from start event
        self.runtime.execute(
            process_id=process_id,
            node_id=start_node_id,
            root_pipeline_id=pipeline["id"],
            parent_pipeline_id=pipeline["id"],
        )

        self.runtime.post_prepare_run_pipeline(
            pipeline, root_pipeline_data, root_pipeline_context, subprocess_context, **options
        )

    def pause_pipeline(self, pipeline_id: str):
        """
        暂停流程

        :param pipeline_id: 流程 ID
        :type pipeline_id: str
        """
        guard = {}
        if self._guard_pause:
            guard["expected_state"] = self.runtime.get_state_or_none(pipeline_id)
            exists = guard["expected_state"] is not None
        else:
            exists = self.runtime.has_state(pipeline_id)
        if not exists:
            raise NotFoundError("node({}) does not exist".format(pipeline_id))

        self.runtime.pre_pause_pipeline(pipeline_id)
        self.runtime.set_state(node_id=pipeline_id, to_state=states.SUSPENDED, **guard)

        self.runtime.post_pause_pipeline(pipeline_id)

    def revoke_pipeline(self, pipeline_id: str):
        """
        撤销流程

        :param pipeline_id: 流程 ID
        :type pipeline_id: str
        """
        if not self.runtime.has_state(pipeline_id):
            raise NotFoundError("node({}) does not exist".format(pipeline_id))

        self.runtime.pre_revoke_pipeline(pipeline_id)

        self.runtime.set_state(node_id=pipeline_id, to_state=states.REVOKED, set_archive_time=True)

        self.runtime.post_revoke_pipeline(pipeline_id)

    def resume_pipeline(self, pipeline_id: str):
        """
        继续流程

        :param pipeline_id: 流程 ID
        :type pipeline_id: str
        """
        state = self.runtime.get_state(pipeline_id)

        if state.name != states.SUSPENDED:
            raise InvalidOperationError("pipeline({}) state is: {}".format(pipeline_id, state.name))

        self.runtime.pre_resume_pipeline(pipeline_id)
        if self._guard_pause:
            self.runtime.resume_suspended(state, states.RUNNING)
        else:
            self.runtime.set_state(node_id=pipeline_id, to_state=states.RUNNING)
            self._resume_processes(pipeline_id, batch=True)
        self.runtime.post_resume_pipeline(pipeline_id)

    def pause_node_appoint(self, node_id: str):
        """
        预约暂停节点

        :param node_id: 节点 ID
        :type node_id: str
        """
        node = self.runtime.get_node(node_id)

        if node.type in (NodeType.SubProcess, NodeType.SubCanvas):
            raise InvalidOperationError("can not use pause_node_appoint api for {}".format(node.type))

        state = self.runtime.get_state_or_none(node_id)
        # 预约只在节点启动前生效。LOOP_READY 继续为 READY 会从第一轮重新执行。
        if state and (state.name != states.READY or (self._guard_pause and state.started_time is not None)):
            raise InvalidOperationError("can not appoint pause for node({}) in state {}".format(node_id, state.name))

        process_id = self.runtime.get_process_id_with_current_node_id(node_id)
        process_info: Optional[ProcessInfo] = None
        if process_id:
            process_info = self.runtime.get_process_info(process_id)

        self.runtime.pre_pause_node(node_id)
        if process_info:
            self.hook_dispatch(
                top_pipeline_id=process_info.top_pipeline_id,
                root_pipeline_id=process_info.root_pipeline_id,
                node_id=node.id,
                hook=HookType.PRE_PAUSE_NODE,
                node=node,
            )

        if self._guard_pause:
            self.runtime.set_state(node_id=node_id, to_state=states.SUSPENDED, expected_state=state)
        else:
            self.runtime.set_state(node_id=node_id, to_state=states.SUSPENDED)

        self.runtime.post_pause_node(node_id)
        if process_info:
            self.hook_dispatch(
                top_pipeline_id=process_info.top_pipeline_id,
                root_pipeline_id=process_info.root_pipeline_id,
                node_id=node.id,
                hook=HookType.POST_PAUSE_NODE,
                node=node,
            )

    @staticmethod
    def can_resume_started_appointment(runtime):
        return getattr(runtime, "supports_pause_guard", False) is True and hasattr(
            type(runtime), "resume_started_appointment"
        )

    def resume_node_appoint(self, node_id: str):
        """
        继续由于节点暂停被阻塞的流程的执行

        :param node_id: 节点 ID
        :type node_id: str
        """
        node = self.runtime.get_node(node_id)

        if node.type in (NodeType.SubProcess, NodeType.SubCanvas):
            raise InvalidOperationError("can not use pause_node_appoint api for {}".format(node.type))

        if self._guard_pause:
            state = self.runtime.get_state_or_none(node_id)
            if not state or state.name != states.SUSPENDED:
                raise InvalidOperationError("node({}) has no pending pause appointment".format(node_id))
            if state.started_time is not None and (
                node.type != NodeType.ServiceActivity or not self.can_resume_started_appointment(self.runtime)
            ):
                raise InvalidOperationError("cannot restart an already started node({})".format(node_id))

        self.runtime.pre_resume_node(node_id)
        if self._guard_pause and state.started_time is not None:
            self.runtime.resume_started_appointment(state)
        elif self._guard_pause:
            self.runtime.resume_suspended(state, states.READY)
        else:
            self.runtime.set_state(node_id=node_id, to_state=states.READY)
            self._resume_processes(node_id, batch=False)
        self.runtime.post_resume_node(node_id)

    def _resume_processes(self, suspended_by, batch):
        # Compatibility path for runtimes without conditional pause registration.
        info_list = self.runtime.get_suspended_process_info(suspended_by)
        if batch and info_list:
            self.runtime.batch_resume(process_id_list=[i.process_id for i in info_list])
        for info in info_list:
            if not batch:
                self.runtime.resume(process_id=info.process_id)
            self.runtime.execute(
                process_id=info.process_id,
                node_id=info.current_node,
                root_pipeline_id=info.root_pipeline_id,
                parent_pipeline_id=info.top_pipeline_id,
            )

    def _suspend_if_paused(self, process_id, node_id, by):
        if self._guard_pause:
            return self.runtime.suspend_if_paused(process_id, node_id, by)
        self.runtime.suspend(process_id, by)
        return True

    def _node_operation_guard(self, process_info, state):
        if hasattr(type(self.runtime), "node_operation_guard"):
            return self.runtime.node_operation_guard(process_info.process_id, state)
        return nullcontext(lambda action: action())

    def _dispatch_after_failure(self, process_info, source_id, version, target_id, *, retry=False):
        kwargs = {}
        if fence.emit_enabled():
            kwargs["headers"] = fence.dispatch_headers({}, ExecuteFence(source_id, version, before_start=retry))
        self.runtime.execute(
            process_id=process_info.process_id,
            node_id=target_id,
            root_pipeline_id=process_info.root_pipeline_id,
            parent_pipeline_id=process_info.top_pipeline_id,
            **kwargs,
        )

    def retry_node(self, node_id: str, data: Optional[dict] = None, loop_retry: bool = False):
        """
        重试节点

        :param node_id: 节点 ID
        :type node_id: str
        :param data: 重试时使用的输入数据, defaults to None
        :type data: Optional[dict], optional
        :param loop_retry: 是否循环重试
        :type loop_retry: bool
        """
        node = self.runtime.get_node(node_id)
        escape_render_keys = data.pop("_escape_render_keys", []) if data else []

        if loop_retry:
            # 循环重试：只校验 can_loop_retryable
            if not node.can_loop_retryable or not node.loop_times:
                raise InvalidOperationError("node({}) is not loop retryable".format(node_id))
        else:
            # 普通重试：校验 can_retry
            if not node.can_retry:
                raise InvalidOperationError("can not retry node({}) with can_retry({})".format(node_id, node.can_retry))

        state = self.runtime.get_state(node_id)

        process_info = self._ensure_state_is_fail_and_return_process_info(state)

        self.runtime.pre_retry_node(node_id, data)
        self.hook_dispatch(
            top_pipeline_id=process_info.top_pipeline_id,
            root_pipeline_id=process_info.root_pipeline_id,
            node_id=node.id,
            hook=HookType.PRE_RETRY_NODE,
            node=node,
        )

        with self._node_operation_guard(process_info, state) as on_commit:
            if data is not None:
                self.runtime.set_data_inputs(
                    node_id,
                    {
                        k: DataInput(need_render=False if k in escape_render_keys else True, value=v)
                        for k, v in data.items()
                    },
                )

            self._add_history(node_id, state)
            loop_outputs_key = node.loop_outputs_key
            if node.loop_enabled and loop_outputs_key:
                pipeline_id = process_info.top_pipeline_id
                loop_outputs = self.runtime.get_context_values(pipeline_id, {loop_outputs_key})
                if loop_outputs:
                    outputs = loop_outputs[0].value
                    # 强制失败等场景可能尚未追加本轮输出，循环内重试只能移除属于本轮的末项。
                    last = outputs[-1] if isinstance(outputs, list) and outputs else None
                    if not loop_retry or (isinstance(last, dict) and last.get("inner_loop") == state.inner_loop):
                        value = outputs[:-1] if loop_retry else []
                        updated = ContextValue(key=loop_outputs_key, type=ContextValueType.PLAIN, value=value)
                        self.runtime.update_context_values(pipeline_id, [updated])

            version = self.runtime.set_state(
                node_id=node_id,
                to_state=states.LOOP_READY if loop_retry else states.READY,
                is_retry=False if loop_retry else True,
                refresh_version=True,
                clear_started_time=True,
                clear_archived_time=True,
            )

            def dispatch():
                self._dispatch_after_failure(process_info, node_id, version, node_id, retry=True)
                self.runtime.post_retry_node(node_id, data)
                self.hook_dispatch(
                    top_pipeline_id=process_info.top_pipeline_id,
                    root_pipeline_id=process_info.root_pipeline_id,
                    node_id=node.id,
                    hook=HookType.POST_RETRY_NODE,
                    node=node,
                )

            on_commit(dispatch)

    def retry_subprocess(self, node_id: str):
        """
        重试进入失败的子流程

        :param node_id: 子流程 ID
        :type node_id: str
        :raises InvalidOperationError: [description]
        """
        node = self.runtime.get_node(node_id)

        if node.type is not NodeType.SubProcess:
            raise InvalidOperationError("node({}) type is not SubProcess".format(node_id))

        state = self.runtime.get_state(node_id)

        process_info = self._ensure_state_is_fail_and_return_process_info(state)

        self.runtime.pre_retry_subprocess(node_id)

        with self._node_operation_guard(process_info, state) as on_commit:
            # reset pipeline stack
            if process_info.pipeline_stack[-1] == node_id:
                self.runtime.set_pipeline_stack(process_info.process_id, process_info.pipeline_stack[:-1])

            self._add_history(node_id, state)

            version = self.runtime.set_state(
                node_id=node_id,
                to_state=states.READY,
                is_retry=True,
                refresh_version=True,
                clear_started_time=True,
                clear_archived_time=True,
            )

            def dispatch():
                self._dispatch_after_failure(process_info, node_id, version, node_id, retry=True)
                self.runtime.post_retry_subprocess(node_id)

            on_commit(dispatch)

    def skip_node(self, node_id: str, loop_skip: bool = False):
        """
        跳过失败的节点继续执行

        :param node_id: 节点 ID
        :type node_id: str
        :param loop_skip: 是否循环跳过
        :type loop_skip: bool
        :raises InvalidOperationError: [description]
        :raises InvalidOperationError: [description]
        """
        node = self.runtime.get_node(node_id)

        if loop_skip:
            # 循环跳过：只校验 can_loop_skippable 和 loop_times
            if not node.can_loop_skippable or not node.loop_times:
                raise InvalidOperationError("node({}) can not loop skip".format(node_id))
        else:
            # 普通跳过：校验 can_skip
            if not node.can_skip:
                raise InvalidOperationError("can not skip this node")

        if node.type not in self.PURE_SKIP_ENABLE_NODE_TYPE:
            raise InvalidOperationError("can not use skip_node api for {}".format(node.type))

        state = self.runtime.get_state(node_id)

        process_info = self._ensure_state_is_fail_and_return_process_info(state)

        self.runtime.pre_skip_node(node_id)
        self.hook_dispatch(
            top_pipeline_id=process_info.top_pipeline_id,
            root_pipeline_id=process_info.root_pipeline_id,
            node_id=node.id,
            hook=HookType.PRE_SKIP_NODE,
            node=node,
        )

        # pure skip node type only has 1 next node
        if loop_skip and node.should_continue_loop(state.inner_loop):
            next_node_id = node.id
        else:
            next_node_id = node.target_nodes[0]

        with self._node_operation_guard(process_info, state) as on_commit:
            self._add_history(node_id, state)

            version = self.runtime.set_state(
                node_id=node_id,
                to_state=states.FINISHED,
                is_skip=True,
                refresh_version=True,
                set_archive_time=True,
            )

            # 跳过节点时不再做节点输出提取到上下文的操作
            # 因为节点失败的位置未知，可能提取出来的变量是无法预知的，会导致不可预知的行为
            def dispatch():
                self._dispatch_after_failure(process_info, node_id, version, next_node_id)
                self.runtime.post_skip_node(node_id)
                self.hook_dispatch(
                    top_pipeline_id=process_info.top_pipeline_id,
                    root_pipeline_id=process_info.root_pipeline_id,
                    node_id=node.id,
                    hook=HookType.POST_SKIP_NODE,
                    node=node,
                )

            on_commit(dispatch)

    def skip_exclusive_gateway(self, node_id: str, flow_id: str):
        """
        跳过执行失败的分支网关继续执行

        :param node_id: 节点 ID
        :type node_id: str
        :param flow_id: 需要继续执行的流 ID
        :type flow_id: str
        :raises InvalidOperationError: [description]
        """
        node = self.runtime.get_node(node_id)

        if node.type != NodeType.ExclusiveGateway:
            raise InvalidOperationError("{} is not exclusive gateway, actual: {}".format(node_id, node.type.value))

        next_node_id = node.targets[flow_id]

        state = self.runtime.get_state(node_id)

        process_info = self._ensure_state_is_fail_and_return_process_info(state)

        self.runtime.pre_skip_exclusive_gateway(node_id, flow_id)

        with self._node_operation_guard(process_info, state) as on_commit:
            self._add_history(node_id, state)

            version = self.runtime.set_state(
                node_id=node_id,
                to_state=states.FINISHED,
                is_skip=True,
                refresh_version=True,
                set_archive_time=True,
            )

            def dispatch():
                self._dispatch_after_failure(process_info, node_id, version, next_node_id)
                self.runtime.post_skip_exclusive_gateway(node_id, flow_id)

            on_commit(dispatch)

    def skip_conditional_parallel_gateway(self, node_id: str, flow_ids: list, converge_gateway_id: str):
        """
        跳过执行失败的条件并行网关继续执行

        :param node_id: 节点 ID
        :type node_id: str
        :param flow_ids: 需要继续执行的流 ID 列表
        :type flow_ids: list
        :param converge_gateway_id: 目标汇聚网关 ID
        :type converge_gateway_id: str
        :raises InvalidOperationError: [description]
        """
        node = self.runtime.get_node(node_id)

        if node.type != NodeType.ConditionalParallelGateway:
            raise InvalidOperationError(
                "{} is not conditional parallel gateway, actual: {}".format(node_id, node.type.value)
            )

        state = self.runtime.get_state(node_id)
        process_info = self._ensure_state_is_fail_and_return_process_info(state)
        process_id = process_info.process_id

        if not isinstance(flow_ids, list) or not flow_ids:
            raise InvalidOperationError("select at least one outgoing flow of gateway({})".format(node_id))
        if any(not isinstance(flow_id, str) or flow_id not in node.targets for flow_id in flow_ids):
            raise InvalidOperationError("invalid outgoing flow of gateway({})".format(node_id))
        if len(set(flow_ids)) != len(flow_ids):
            raise InvalidOperationError("duplicate outgoing flow of gateway({})".format(node_id))
        if not converge_gateway_id or converge_gateway_id != node.converge_gateway_id:
            raise InvalidOperationError("invalid converge gateway for gateway({})".format(node_id))

        # 仅在当前失败版本仍占有休眠进程时创建分支，事务提交后再派发。
        with self._node_operation_guard(process_info, state) as on_commit:
            self.runtime.pre_skip_conditional_parallel_gateway(node_id, flow_ids, converge_gateway_id)

            self.runtime.sleep(process_id)
            fork_targets = [node.targets[flow_id] for flow_id in flow_ids]
            from_to = {target: converge_gateway_id for target in fork_targets}
            dispatch_processes = self.runtime.fork(
                parent_id=process_info.process_id,
                root_pipeline_id=process_info.root_pipeline_id,
                pipeline_stack=process_info.pipeline_stack,
                from_to=from_to,
            )
            children = [d.process_id for d in dispatch_processes]
            self.runtime.join(process_id, children)

            # 必须先刷新网关版本再派发：子进程结束时按网关当前版本生成唤醒父进程的令牌，先派发会取到旧版本
            self._add_history(node_id, state)

            self.runtime.set_state(
                node_id=node_id,
                to_state=states.FINISHED,
                is_skip=True,
                refresh_version=True,
                set_archive_time=True,
            )

            # Capture the versions before commit, while a read failure can still roll back the fork.
            children_fences = self._children_fences(dispatch_processes)

            def dispatch_branches():
                error = None
                for branch in dispatch_processes:
                    kwargs = {}
                    if branch.process_id in children_fences:
                        kwargs["headers"] = fence.dispatch_headers({}, children_fences[branch.process_id])
                    try:
                        self.runtime.execute(
                            process_id=branch.process_id,
                            node_id=branch.node_id,
                            root_pipeline_id=process_info.root_pipeline_id,
                            parent_pipeline_id=process_info.top_pipeline_id,
                            **kwargs,
                        )
                    except Exception as exc:
                        logger.exception("Failed to dispatch child %s of gateway %s", branch.process_id, node_id)
                        error = exc
                if error is not None:
                    raise error
                self.runtime.post_skip_conditional_parallel_gateway(node_id, flow_ids, converge_gateway_id)

            on_commit(dispatch_branches)

    def forced_fail_activity(self, node_id: str, ex_data: str, send_post_set_state_signal: bool = True):
        """
        强制失败某个 Activity

        :param node_id: 节点 ID
        :type node_id: str
        :param ex_data: 强制失败时写入节点有慈航数据的信息
        :type ex_data: str
        :param send_post_set_state_signal: 强制失败时，是否发送post_set_state信号
        :type send_post_set_state_signal: bool, optional
        :raises InvalidOperationError: [description]
        :raises InvalidOperationError: [description]
        """
        node = self.runtime.get_node(node_id)

        if node.type != NodeType.ServiceActivity:
            raise InvalidOperationError("{} is not activity, actual: {}".format(node_id, node.type.value))

        state = self.runtime.get_state(node_id)

        if state.name != states.RUNNING:
            raise InvalidOperationError("{} state is not RUNNING, actual: {}".format(node_id, state.name))

        process_id = self.runtime.get_process_id_with_current_node_id(node_id)

        if not process_id:
            raise InvalidOperationError("can not find process with current node id: {}".format(node_id))

        process_info: ProcessInfo = self.runtime.get_process_info(process_id)

        self.runtime.pre_forced_fail_activity(node_id, ex_data)
        self.hook_dispatch(
            top_pipeline_id=process_info.top_pipeline_id,
            root_pipeline_id=process_info.root_pipeline_id,
            node_id=node.id,
            hook=HookType.PRE_FORCED_FAIL_ACTIVITY,
            node=node,
        )

        with self._node_operation_guard(process_info, state) as on_commit:
            outputs = self.runtime.get_execution_data_outputs(node_id)

            outputs["ex_data"] = ex_data
            outputs["_forced_failed"] = True

            old_ver = state.version
            new_ver = self.runtime.set_state(
                node_id=node_id,
                to_state=states.FAILED,
                refresh_version=True,
                set_archive_time=True,
                send_post_set_state_signal=send_post_set_state_signal,
            )

            self.runtime.set_execution_data_outputs(node_id, outputs)

            self.runtime.kill(process_id)

            def post_failure():
                self.runtime.post_forced_fail_activity(node_id, ex_data, old_ver, new_ver)
                self.hook_dispatch(
                    top_pipeline_id=process_info.top_pipeline_id,
                    root_pipeline_id=process_info.root_pipeline_id,
                    node_id=node.id,
                    hook=HookType.POST_FORCED_FAIL_ACTIVITY,
                    node=node,
                )

            on_commit(post_failure)

    def _is_paused_callback(self, state, schedule):
        return (
            self._guard_pause
            and state.name == states.SUSPENDED
            and state.started_time is not None
            and schedule.type in (ScheduleType.CALLBACK, ScheduleType.MULTIPLE_CALLBACK)
        )

    def callback(self, node_id: str, version: str, data: dict):
        """
        回调某个节点

        :param node_id: 节点 ID
        :type node_id: str
        :param version: 回调执行版本
        :type version: str
        :param data: 回调数据
        :type data: dict
        :raises InvalidOperationError: [description]
        :raises InvalidOperationError: [description]
        :raises InvalidOperationError: [description]
        :raises InvalidOperationError: [description]
        """

        process_info = self.runtime.get_sleep_process_info_with_current_node_id(node_id)

        if not process_info:
            raise InvalidOperationError("can not find sleep process with current node id: {}".format(node_id))

        state = self.runtime.get_state(node_id)

        schedule = self.runtime.get_schedule_with_node_and_version(node_id, version)

        if state.version != version:
            self.runtime.expire_schedule(schedule.id)
            raise InvalidOperationError("node version {} not exist".format(version))

        if schedule.finished:
            raise InvalidOperationError("schedule is already finished")

        if schedule.expired:
            raise InvalidOperationError("schedule is already expired")

        if self._is_paused_callback(state, schedule):
            raise InvalidOperationError("node({}) is suspended, resume before callback".format(node_id))

        data_id: int = self.runtime.set_callback_data(node_id, state.version, data)
        callback_data: CallbackData = self.runtime.get_callback_data(data_id)

        self.runtime.pre_callback(node_id, version, data)
        self.hook_dispatch(
            top_pipeline_id=process_info.top_pipeline_id,
            root_pipeline_id=process_info.root_pipeline_id,
            node_id=node_id,
            hook=HookType.PRE_CALLBACK,
            callback_data=callback_data,
        )

        self.runtime.schedule(process_info.process_id, node_id, schedule.id, data_id)

        self.runtime.post_callback(node_id, version, data)
        self.hook_dispatch(
            top_pipeline_id=process_info.top_pipeline_id,
            root_pipeline_id=process_info.root_pipeline_id,
            node_id=node_id,
            hook=HookType.POST_CALLBACK,
            callback_data=callback_data,
        )

    def hook_dispatch(
        self,
        top_pipeline_id: str,
        root_pipeline_id: str,
        node_id: str,
        hook: HookType,
        node: Optional[Node] = None,
        service: Optional[Service] = None,
        callback_data: Optional[CallbackData] = None,
        *args,
        execution_version: Optional[str] = None,
        **kwargs,
    ):
        """
        Hook 分发
        :param top_pipeline_id:
        :param root_pipeline_id:
        :param node_id:
        :param hook:
        :param node:
        :param service:
        :param callback_data:
        :return:
        """
        if not node:
            node: Node = self.runtime.get_node(node_id)

        if node.type != NodeType.ServiceActivity:
            logger.info(
                "[pipeline-trace](root_pipeline: %s) skip dispatch(%s) at node(%s, %s)",
                root_pipeline_id,
                hook.value,
                node.id,
                node.type,
            )
            return

        if not service:
            service: Service = self.runtime.get_service(code=node.code, version=node.version, name=node.name)

        if not service.need_run_hook():
            logger.info(
                "[pipeline-trace](root_pipeline: %s) skip dispatch(%s) at node(%s, %s), service(%s, %s, %s)",
                root_pipeline_id,
                hook.value,
                node.id,
                node.type,
                node.code,
                node.version,
                node.name,
            )
            return

        state: State = self.runtime.get_state(node_id)
        if execution_version is None:
            execution_version = state.version
        else:
            fence.check_execution_version(state, node_id, execution_version)
        service.setup_runtime_attributes(
            id=node.id,
            version=state.version,
            top_pipeline_id=top_pipeline_id,
            root_pipeline_id=root_pipeline_id,
            loop=state.loop,
            inner_loop=state.inner_loop,
        )

        service_data: ExecutionData = self.runtime.get_execution_data(node.id)
        root_pipeline_inputs: Dict[str, Any] = {
            key: di.value for key, di in self.runtime.get_data_inputs(root_pipeline_id).items()
        }
        root_pipeline_data: ExecutionData = ExecutionData(inputs=root_pipeline_inputs, outputs={})
        try:
            dispatch_success: bool = service.hook_dispatch(
                hook=hook, data=service_data, root_pipeline_data=root_pipeline_data, callback_data=callback_data
            )
            # 只有处于执行主逻辑并且钩子执行成功，才允许保存上下文
            if dispatch_success and hook.value in [
                HookType.NODE_ENTER.value,
                HookType.NODE_FINISH.value,
                HookType.NODE_EXECUTE_FAIL.value,
                HookType.NODE_SCHEDULE_FAIL.value,
                HookType.NODE_EXECUTE_EXCEPTION.value,
                HookType.NODE_SCHEDULE_EXCEPTION.value,
            ]:
                # 保存数据
                with fence.execution_data_guard(self.runtime, node.id, execution_version):
                    self.runtime.set_execution_data(node_id=node.id, data=service_data)
        except StaleExecutionError:
            raise
        except RenderInfrastructureError:
            # Other operation hooks retain their historical best-effort behavior.
            if hook == HookType.NODE_FINISH:
                raise
        except Exception:
            pass

    def _fail_rendering(self, node_id, version, loop, inner_loop, interrupter, exc=None, scheduling=False):
        """Checkpoint the failure before database writes, without replaying service or hook work."""
        action = "schedule" if scheduling else "execute"
        if exc is None:
            handler_data = interrupter.recover_point.handler_data
            outputs = self.runtime.deserialize_execution_data(
                getattr(handler_data, action + "_serialize_outputs"),
                getattr(handler_data, action + "_outputs_serializer"),
            )
        else:
            outputs = {"ex_data": str(exc)}
        outputs.update(_result=False, _loop=loop, _inner_loop=inner_loop)
        serialized, serializer = self.runtime.serialize_execution_data(outputs)
        key_point = ScheduleKeyPoint.SCHEDULE_NODE_DONE if scheduling else ExecuteKeyPoint.EXECUTE_NODE_DONE
        interrupter.check_and_set(
            key_point,
            from_handler=True,
            render_infrastructure_failed=True,
            **{
                "service_" + action + "d": True,
                "service_" + action + "_fail": True,
                action + "_serialize_outputs": serialized,
                action + "_outputs_serializer": serializer,
            },
        )
        if scheduling:
            result = ScheduleResult(has_next_schedule=False, schedule_after=-1, schedule_done=False, next_node_id=None)
            interrupter.check_and_set(key_point, schedule_result=result)
        else:
            result = ExecuteResult(
                should_sleep=True,
                schedule_ready=False,
                schedule_type=None,
                schedule_after=-1,
                dispatch_processes=[],
                next_node_id=None,
            )
            interrupter.check_and_set(key_point, execute_result=result)

        # The checkpoint above also covers interruptions while reading/writing the outputs or state.
        saved_outputs = self.runtime.get_execution_data_outputs(node_id)
        saved_outputs.update(outputs)
        with fence.execution_data_guard(self.runtime, node_id, version):
            self.runtime.set_execution_data_outputs(node_id, saved_outputs)
        self.runtime.set_state(
            node_id=node_id,
            version=version,
            to_state=states.FAILED,
            set_archive_time=True,
            reset_error_ignored=True,
            ignore_boring_set=interrupter.recover_point is not None,
        )
        return result

    @contextmanager
    def _discard_stale_execution(self, interrupter, schedule_id=None):
        try:
            yield
        except StaleExecutionError as exc:
            logger.info("Discard stale worker for node and version %s", exc)
            if schedule_id is not None:
                self._expire_stale_schedule(schedule_id, interrupter)

    def _expire_stale_schedule(self, schedule_id, interrupter):
        self.runtime.expire_schedule(schedule_id)
        # A recovery can resume after the original worker already released the lock.
        point, recovered = interrupter.check_point, interrupter.recover_point
        if point.lock_released or (recovered and recovered.lock_released):
            return
        if point.lock_get or (recovered and recovered.lock_get):
            self.runtime.release_schedule_lock(schedule_id)

    # engine event
    @setup_gauge(ENGINE_RUNNING_PROCESSES)
    @setup_histogram(ENGINE_PROCESS_RUNNING_TIME)
    @interrupt_exception_catcher
    def execute(
        self,
        process_id: int,
        node_id: str,
        root_pipeline_id: str,
        parent_pipeline_id: str,
        interrupter: ExecuteInterrupter,
        headers: dict,
    ):
        """
        在某个进程上从某个节点开始进入推进循环

        :param process_id: 进程 ID
        :type process_id: int
        :param node_id: 节点 ID
        :type node_id: str
        :param root_pipeline_id: 根流程 ID
        :type root_pipeline_id: str
        :param parent_pipeline_id: 父流程 ID
        :type parent_pipeline_id: str
        """
        engine_pre_execute_start_at = time.time()
        if interrupter.recover_point:
            logger.info(
                "[pipeline-trace](root_pipeline: %s) recover execute with point(%s)",
                root_pipeline_id,
                interrupter.recover_point.to_json(),
            )

        current_node_id = node_id
        with interrupter(), self._discard_stale_execution(interrupter):
            process_info = self.runtime.get_process_info(process_id)
            recovery_version = getattr(interrupter.recover_point, "running_node_version", None)
            if recovery_version:
                fence.check_execution_version(self.runtime.get_state_or_none(node_id), node_id, recovery_version)
            if Settings.SYNC_ADVANCE_CHECKPOINT_ENABLED and recovery_version:
                # A delayed database-interrupt retry must not wake a released process or
                # re-enter an already persisted handler. Let checkpoint recovery handle it.
                if not self.runtime.wake_sync_recovery(process_id, node_id, recovery_version):
                    return
            elif not self._wake_up(process_id, node_id, root_pipeline_id, interrupter, headers):
                return

            # 推进循环
            while True:
                interrupter.check(ExecuteKeyPoint.START_PUSH_NODE)
                ignore_boring_set = interrupter.recover_point is not None
                # 进程心跳
                try:
                    self.runtime.beat(process_id)
                except Exception:
                    # do not fail the flow when beat failed
                    logger.exception("process(%s) beat error" % process_id)

                # 遇到推进终点后需要尝试唤醒父进程
                if current_node_id == process_info.destination_id:
                    wake_up_seccess = self.runtime.child_process_finish(process_info.parent_id, process_id)

                    if wake_up_seccess:
                        logger.info(
                            "[pipeline-trace](root_pipeline: %s) child(%s) wake up parent(%s) success",
                            root_pipeline_id,
                            process_id,
                            process_info.parent_id,
                        )
                        self.runtime.execute(
                            process_id=process_info.parent_id,
                            node_id=process_info.destination_id,
                            root_pipeline_id=process_info.root_pipeline_id,
                            parent_pipeline_id=process_info.top_pipeline_id,
                            headers=fence.dispatch_headers(headers, self._process_fence(process_info.parent_id)),
                        )

                    logger.info(
                        "[pipeline-trace](root_pipeline: %s) child(%s) wake up parent(%s) fail",
                        root_pipeline_id,
                        process_id,
                        process_info.parent_id,
                    )
                    return

                logger.info("[pipeline-trace](root_pipeline: %s) execute node %s", root_pipeline_id, current_node_id)
                self.runtime.set_current_node(process_id, current_node_id)

                node_state_map = self.runtime.batch_get_state_name(process_info.pipeline_stack)

                # 检测根流程是否被撤销
                if node_state_map[process_info.root_pipeline_id] == states.REVOKED:
                    self.runtime.die(process_id)

                    logger.info(
                        "[pipeline-trace](root_pipeline: %s) revoked checked at node %s",
                        process_info.root_pipeline_id,
                        current_node_id,
                    )
                    return

                # 检测流程栈中是否有被暂停的流程
                paused = next(
                    (pid for pid in process_info.pipeline_stack if node_state_map[pid] == states.SUSPENDED), None
                )
                if paused is not None:
                    if self._suspend_if_paused(process_id, current_node_id, paused):
                        logger.info("process %s suspended by pipeline %s", process_id, paused)
                        return
                    # A resume won the race. Check the entire stack again, including revocation.
                    continue

                node = self.runtime.get_node(current_node_id)
                node_state = self.runtime.get_state_or_none(current_node_id)
                if interrupter.recover_point and interrupter.recover_point.running_node_version:
                    fence.check_execution_version(
                        node_state, current_node_id, interrupter.recover_point.running_node_version
                    )

                if interrupter.recover_point and getattr(
                    interrupter.recover_point.handler_data, "render_infrastructure_failed", False
                ):
                    # Keep the original version guard across repeated database interruptions.
                    interrupter.check_and_set(
                        ExecuteKeyPoint.SET_NODE_RUNNING_DONE,
                        running_node_version=interrupter.recover_point.running_node_version,
                    )
                    self._fail_rendering(
                        node.id,
                        interrupter.recover_point.running_node_version,
                        node_state.loop if node_state else 1,
                        node_state.inner_loop if node_state else 1,
                        interrupter,
                    )
                    self.runtime.sleep(process_id)
                    return

                loop = 1
                inner_loop = 1
                reset_mark_bit = False

                if node_state:
                    if (
                        interrupter.recover_point
                        and not interrupter.recover_point.state_already_exist
                        and node_state.name not in (states.SUSPENDED, states.READY)
                    ):
                        interrupter.check_and_set(
                            ExecuteKeyPoint.SET_NODE_RUNNING_PRE_CHECK_DONE, state_already_exist=False
                        )
                        # 如果 running_node_version 不为空，则说明节点是在设置 RUNNING 成功后失败
                        # 此时不能够设置 running_node_version，防止当前实际 version 和 running_node_version 不一致
                        if not interrupter.recover_point.running_node_version:
                            interrupter.recover_point.running_node_version = node_state.version
                    else:
                        interrupter.check_and_set(
                            ExecuteKeyPoint.SET_NODE_RUNNING_PRE_CHECK_DONE, state_already_exist=True
                        )
                        rerun_limit = self.runtime.node_rerun_limit(process_info.root_pipeline_id, current_node_id)
                        # 重入次数超过限制
                        if (
                            node_state.name == states.FINISHED
                            and node.type not in (NodeType.SubProcess, NodeType.SubCanvas)
                            and node_state.loop > rerun_limit
                        ):
                            exec_outputs = self.runtime.get_execution_data_outputs(current_node_id)

                            exec_outputs["ex_data"] = "node execution exceed rerun limit {}".format(rerun_limit)

                            with fence.execution_data_guard(self.runtime, current_node_id, node_state.version):
                                self.runtime.set_execution_data_outputs(current_node_id, exec_outputs)

                            self.runtime.sleep(process_id)

                            self.runtime.set_state(
                                node_id=current_node_id,
                                version=node_state.version,
                                to_state=states.FAILED,
                                set_archive_time=True,
                                ignore_boring_set=ignore_boring_set,
                            )

                            return

                        # 检测节点是否被预约暂停
                        if node_state.name == states.SUSPENDED:
                            # 支持条件暂停的运行时在锁内补齐预约节点的归属。
                            if not self._guard_pause:
                                self.runtime.set_state_root_and_parent(
                                    node_id=current_node_id,
                                    root_id=process_info.root_pipeline_id,
                                    parent_id=process_info.top_pipeline_id,
                                )

                            if not self._suspend_if_paused(process_id, current_node_id, current_node_id):
                                continue

                            logger.info(
                                "[pipeline-trace](root_pipeline: %s) process %s suspended by node %s",
                                process_info.root_pipeline_id,
                                process_id,
                                current_node_id,
                            )
                            return

                        # 设置状态前检测
                        if node_state.name not in states.INVERTED_TRANSITION[states.RUNNING]:
                            logger.info(
                                "[pipeline-trace](root_pipeline: %s) can not transit state from %s to RUNNING "
                                "for exist state",
                                process_info.root_pipeline_id,
                                node_state.name,
                            )
                            self.runtime.sleep(process_id)
                            return

                        if node_state.name == states.FINISHED:
                            loop = node_state.loop + 1
                            inner_loop = node_state.inner_loop + 1
                            reset_mark_bit = True
                            # 重入前记录历史
                            self._add_history(node_id=current_node_id, state=node_state)
                        elif node.loop_enabled and node_state.name == states.READY:
                            loop = 1
                            inner_loop = 1
                        else:
                            loop = node_state.loop
                            inner_loop = node_state.inner_loop
                else:
                    interrupter.check_and_set(
                        ExecuteKeyPoint.SET_NODE_RUNNING_PRE_CHECK_DONE, state_already_exist=False
                    )

                if interrupter.recover_point and interrupter.recover_point.running_node_version:
                    version = interrupter.recover_point.running_node_version
                else:
                    # A concurrent appointment can win both the first INSERT and a READY update.
                    guard = {}
                    if self._guard_pause and (node_state is None or node_state.name == states.READY):
                        guard["expected_state"] = node_state
                    version = self.runtime.set_state(
                        node_id=current_node_id,
                        to_state=states.RUNNING,
                        version=interrupter.recover_point.running_node_version if interrupter.recover_point else None,
                        loop=loop,
                        inner_loop=inner_loop,
                        root_id=process_info.root_pipeline_id,
                        parent_id=process_info.top_pipeline_id,
                        set_started_time=True,
                        reset_skip=reset_mark_bit,
                        reset_retry=reset_mark_bit if not node.loop_enabled else False,
                        reset_error_ignored=reset_mark_bit,
                        refresh_version=reset_mark_bit,
                        ignore_boring_set=ignore_boring_set,
                        **guard,
                    )
                    if guard and version is None:
                        continue
                interrupter.check_and_set(ExecuteKeyPoint.SET_NODE_RUNNING_DONE, running_node_version=version)

                set_node_info(CurrentNodeInfo(node_id=current_node_id, version=version, loop=loop))

                logger.info(
                    "root pipeline[%s] before execute %s(%s) state: %s",
                    process_info.root_pipeline_id,
                    node.__class__.__name__,
                    current_node_id,
                    node_state,
                )
                type_label = self._get_metrics_node_type(node)
                execute_start = time.time()

                if interrupter.recover_point and interrupter.recover_point.execute_result:
                    logger.info(
                        "root pipeline[%s] skip real execute node %s, using recover result",
                        root_pipeline_id,
                        node,
                    )
                    execute_result = interrupter.recover_point.execute_result
                else:
                    handler = HandlerFactory.get_handler(node, self.runtime, interrupter)
                    ENGINE_EXECUTE_PRE_PROCESS_DURATION.labels(type=node.type.value, hostname=self._hostname).observe(
                        time.time() - engine_pre_execute_start_at
                    )
                    try:
                        execute_result = handler.execute(
                            process_info=process_info,
                            loop=loop,
                            inner_loop=inner_loop,
                            version=version,
                            recover_point=interrupter.recover_point,
                        )
                    except RenderInfrastructureError as exc:
                        logger.warning("root_pipeline[%s] node(%s) %s", root_pipeline_id, node.id, exc)
                        execute_result = self._fail_rendering(node.id, version, loop, inner_loop, interrupter, exc)

                engine_post_execute_start_at = time.time()
                interrupter.check_and_set(ExecuteKeyPoint.EXECUTE_NODE_DONE, execute_result=execute_result)

                logger.info(
                    "root pipeline[%s] node(%s) execute result: %s",
                    process_info.root_pipeline_id,
                    node.id,
                    execute_result.__dict__,
                )

                ENGINE_NODE_EXECUTE_TIME.labels(type=type_label, hostname=self._hostname).observe(
                    time.time() - execute_start
                )

                # 节点运行成功并且不需要进行调度
                if not execute_result.should_sleep and execute_result.next_node_id != node.id:
                    try:
                        self.runtime.node_finish(root_pipeline_id=root_pipeline_id, node_id=node.id)
                        if process_info.pipeline_stack:
                            self.hook_dispatch(
                                top_pipeline_id=process_info.top_pipeline_id,
                                root_pipeline_id=process_info.root_pipeline_id,
                                node_id=node.id,
                                hook=HookType.NODE_FINISH,
                                execution_version=version,
                                node=node,
                            )
                    except RenderInfrastructureError as exc:
                        execute_result = self._fail_rendering(node.id, version, loop, inner_loop, interrupter, exc)
                    if (
                        not execute_result.should_sleep
                        and node.type == NodeType.ServiceActivity
                        and self.runtime.get_config(RuntimeSettings.PIPELINE_ENABLE_ROLLBACK.value)
                    ):
                        self._set_snapshot(root_pipeline_id, node)
                        # 判断是否已经预约了回滚，如果已经预约，则kill掉当前的process，直接return
                        if node.reserve_rollback:
                            self.runtime.die(process_id)
                            self.runtime.start_rollback(root_pipeline_id, node_id)
                            return

                # 进程是否要进入睡眠
                if execute_result.should_sleep:
                    self.runtime.sleep(process_id)

                # 节点是否准备好进入调度
                if execute_result.schedule_ready:
                    schedule = self.runtime.set_schedule(
                        process_id=process_id,
                        node_id=current_node_id,
                        version=version,
                        schedule_type=execute_result.schedule_type,
                    )
                    schedule_id = schedule.id

                    if execute_result.schedule_type == ScheduleType.POLL and (
                        not interrupter.recover_point or not interrupter.recover_point.set_schedule_done
                    ):
                        self.runtime.schedule(
                            process_id=process_id,
                            node_id=current_node_id,
                            schedule_id=schedule_id,
                            headers=fence.dispatch_headers(headers, ScheduleFence(schedule.times)),
                        )

                    interrupter.check_and_set(ExecuteKeyPoint.EXECUTE_DONE_SET_SCHEDULE_DONE, set_schedule_done=True)

                # 是否有待调度的子进程
                elif execute_result.dispatch_processes:
                    children = [d.process_id for d in execute_result.dispatch_processes]
                    logger.info(
                        "root pipeline[%s] with top pipeline[%s] dispatch %s children: %s",
                        process_info.root_pipeline_id,
                        process_info.top_pipeline_id,
                        len(execute_result.dispatch_processes),
                        execute_result.dispatch_processes,
                    )

                    self.runtime.join(process_id, children)

                    children_fences = self._children_fences(execute_result.dispatch_processes)
                    for d in execute_result.dispatch_processes:
                        self.runtime.execute(
                            process_id=d.process_id,
                            node_id=d.node_id,
                            root_pipeline_id=process_info.root_pipeline_id,
                            parent_pipeline_id=process_info.top_pipeline_id,
                            headers=fence.dispatch_headers(headers, children_fences.get(d.process_id)),
                        )

                if execute_result.should_die:
                    self.runtime.die(process_id)

                if execute_result.should_sleep or execute_result.should_die:
                    ENGINE_EXECUTE_POST_PROCESS_DURATION.labels(type=node.type.value, hostname=self._hostname).observe(
                        time.time() - engine_post_execute_start_at
                    )
                    return

                # The handler has persisted context outputs AND execution data. FINISHED alone
                # is earlier than that boundary and must never authorize continuation recovery.
                if Settings.SYNC_ADVANCE_CHECKPOINT_ENABLED and node.type == NodeType.ServiceActivity:
                    prepared = self.runtime.prepare_sync_advance(
                        process_id, current_node_id, version, execute_result.next_node_id
                    )
                    if prepared is False or (
                        prepared is True and not self.runtime.claim_sync_advance(process_id, current_node_id, version)
                    ):
                        logger.info("sync advance ownership lost: process=%s node=%s", process_id, current_node_id)
                        return

                current_node_id = execute_result.next_node_id
                interrupter.to_node(current_node_id)
                ENGINE_EXECUTE_POST_PROCESS_DURATION.labels(type=node.type.value, hostname=self._hostname).observe(
                    time.time() - engine_post_execute_start_at
                )

    @setup_gauge(ENGINE_RUNNING_SCHEDULES)
    @setup_histogram(ENGINE_SCHEDULE_RUNNING_TIME)
    @interrupt_exception_catcher
    def schedule(
        self,
        process_id: int,
        node_id: str,
        schedule_id: str,
        interrupter: ScheduleInterrupter,
        headers: dict,
        callback_data_id: Optional[int] = None,
    ):
        """
        在某个进程上开始某个节点的调度

        :param process_id: 进程 ID
        :type process_id: int
        :param node_id: 节点 ID
        :type node_id: str
        :param schedule_id: 调度对象 ID
        :type schedule_id: str
        :param callback_data_id: 回调数据 ID, defaults to None
        :type callback_data_id: Optional[int], optional
        """
        engine_pre_schedule_start_at = time.time()
        if interrupter.recover_point:
            logger.info(
                "[pipeline-trace](schedule: %s) recover schedule with point(%s)",
                schedule_id,
                interrupter.recover_point.to_json(),
            )

        root_pipeline_id = ""

        with interrupter(), self._discard_stale_execution(interrupter, schedule_id):
            process_info = self.runtime.get_process_info(process_id)
            root_pipeline_id = process_info.root_pipeline_id

            state = self.runtime.get_state(node_id)
            schedule = self.runtime.get_schedule(schedule_id)

            # engine context prepare
            set_node_info(CurrentNodeInfo(node_id=node_id, version=state.version, loop=state.loop))

            # schedule already finished
            if schedule.finished:
                logger.warning(
                    "root pipeline[%s] schedule(%s) %s with version %s already finished",
                    root_pipeline_id,
                    schedule_id,
                    node_id,
                    schedule.version,
                )
                return

            root_state = self.runtime.batch_get_state_name([root_pipeline_id]).get(root_pipeline_id)
            if root_state == states.REVOKED:
                logger.info(
                    "root pipeline[%s] schedule(%s) %s expired because root pipeline is revoked",
                    root_pipeline_id,
                    schedule_id,
                    node_id,
                )
                self.runtime.expire_schedule(schedule_id)
                return

            # 检查 schedule 是否过期
            version_mismatch = state.version != schedule.version or bool(
                interrupter.recover_point and interrupter.recover_point.version_mismatch
            )
            interrupter.check_and_set(ScheduleKeyPoint.VERSION_MISMATCH_CHECKED, version_mismatch=version_mismatch)
            if version_mismatch:
                logger.info(
                    "root pipeline[%s] schedule(%s) %s with version %s expired, current version: %s",
                    root_pipeline_id,
                    schedule_id,
                    node_id,
                    schedule.version,
                    state.version,
                )
                self._expire_stale_schedule(schedule_id, interrupter)
                return

            # 检查节点状态是否合法
            node_not_running = False
            if interrupter.recover_point and interrupter.recover_point.node_not_running is not None:
                node_not_running = interrupter.recover_point.node_not_running
            elif state.name != states.RUNNING:
                node_not_running = True

            interrupter.check_and_set(ScheduleKeyPoint.NODE_NOT_RUNNING_CHECKED, node_not_running=node_not_running)
            if node_not_running:
                logger.info(
                    "root pipeline[%s] schedule(%s) %s with version %s state is not running: %s",
                    root_pipeline_id,
                    schedule_id,
                    node_id,
                    schedule.version,
                    state.name,
                )
                # 旧版预约暂停期间到达的消息不能使原回调失效。
                if not self._is_paused_callback(state, schedule):
                    self.runtime.expire_schedule(schedule_id)
                return

            # try to get lock
            if interrupter.recover_point and interrupter.recover_point.lock_get is not None:
                lock_get = interrupter.recover_point.lock_get
            else:
                lock_get = self._apply_schedule_lock(schedule_id, node_id, root_pipeline_id, headers)
                if lock_get is None:
                    return
            interrupter.check_and_set(ScheduleKeyPoint.APPLY_LOCK_DONE, lock_get=lock_get)

            if not lock_get:
                event_payload = {
                    "schedule_type": getattr(schedule.type, "name", schedule.type),
                    "headers": headers or {},
                }
                emit_diagnostic_event(
                    event_type="schedule_lock_conflict",
                    root_pipeline_id=root_pipeline_id,
                    node_id=node_id,
                    version=schedule.version,
                    result="failed",
                    reason="lock_busy",
                    process_id=process_id,
                    schedule_id=schedule_id,
                    callback_data_id=callback_data_id,
                    payload=event_payload,
                )
                emit_diagnostic_alert(
                    alert_type="schedule_lock_conflict",
                    root_pipeline_id=root_pipeline_id,
                    node_id=node_id,
                    payload=event_payload,
                )
                callback_data = None
                # only retry at multiple callback type
                should_retry = schedule.type is ScheduleType.MULTIPLE_CALLBACK
                if not should_retry:
                    callback_data, should_retry = self._callback_lock_retry_context(node_id, callback_data_id)
                    retry_count = self._schedule_lock_retry_count(headers)
                    if should_retry and retry_count >= self.CALLBACK_LOCK_RETRY_LIMIT:
                        logger.error(
                            "root pipeline[%s] schedule(%s) %s with version %s callback data(%s) retry exhausted "
                            "after %s attempts, callback_data=%s",
                            root_pipeline_id,
                            schedule_id,
                            node_id,
                            schedule.version,
                            callback_data_id,
                            retry_count,
                            callback_data.data if callback_data else None,
                        )
                        return

                if not should_retry:
                    logger.info(
                        "root pipeline[%s] schedule(%s) %s with version %s callback data(%s) "
                        "will not retry to get lock",
                        root_pipeline_id,
                        schedule_id,
                        node_id,
                        schedule.version,
                        callback_data_id,
                    )
                    return

                retry_headers = dict(headers or {})
                if schedule.type is ScheduleType.CALLBACK:
                    current_retry_count = self._schedule_lock_retry_count(headers)
                    try_after = self._callback_lock_retry_delay(current_retry_count)
                    retry_headers[self.CALLBACK_LOCK_RETRY_HEADER] = current_retry_count + 1
                else:
                    try_after = random.randint(1, 5)
                logger.info(
                    "root pipeline[%s] schedule(%s) lock %s with data %s fetch fail, try after %s, "
                    "retry_count=%s, callback_data=%s",
                    root_pipeline_id,
                    node_id,
                    schedule_id,
                    callback_data_id,
                    try_after,
                    retry_headers.get(self.CALLBACK_LOCK_RETRY_HEADER, 0),
                    callback_data.data if callback_data else None,
                )
                self.runtime.set_next_schedule(
                    process_id=process_id,
                    node_id=node_id,
                    schedule_id=schedule_id,
                    callback_data_id=callback_data_id,
                    schedule_after=try_after,
                    headers=retry_headers,
                )
                return

            logger.info(
                "[pipeline-trace](root_pipeline: %s) schedule node %s with version %s"
                % (root_pipeline_id, node_id, schedule.version)
            )
            # 进程心跳
            try:
                self.runtime.beat(process_id)
            except Exception:
                pass

            # A competing callback may finish after our initial read but before we acquire the lock.
            # Recovery of an already executed handler still has to complete output processing.
            recovered = interrupter.recover_point
            if callback_data_id and not (
                recovered and (recovered.schedule_result or recovered.handler_data.service_scheduled)
            ):
                current = self.runtime.get_state(node_id)
                if current.version != schedule.version:
                    raise StaleExecutionError("callback version changed at node({})".format(node_id))
                if current.name != states.RUNNING:
                    self.runtime.release_schedule_lock(schedule_id)
                    return

            # fetch callback data
            callback_data = None
            if callback_data_id:
                callback_data = self.runtime.get_callback_data(callback_data_id)

            # fetch node info and start schedule
            node = self.runtime.get_node(node_id)
            type_label = self._get_metrics_node_type(node)

            logger.info(
                "root pipeline[%s] before schedule node %s with data %s",
                root_pipeline_id,
                node,
                callback_data,
            )
            schedule_start = time.time()

            if interrupter.recover_point and getattr(
                interrupter.recover_point.handler_data, "render_infrastructure_failed", False
            ):
                schedule_result = self._fail_rendering(
                    node.id, schedule.version, state.loop, state.inner_loop, interrupter, scheduling=True
                )
            elif interrupter.recover_point and interrupter.recover_point.schedule_result:
                logger.info(
                    "root pipeline[%s] skip real schedule node %s, using recover result",
                    root_pipeline_id,
                    node,
                )
                schedule_result = interrupter.recover_point.schedule_result
            else:
                handler = HandlerFactory.get_handler(node, self.runtime, interrupter)
                ENGINE_SCHEDULE_PRE_PROCESS_DURATION.labels(type=node.type.value, hostname=self._hostname).observe(
                    time.time() - engine_pre_schedule_start_at
                )
                try:
                    schedule_result = handler.schedule(
                        process_info=process_info,
                        loop=state.loop,
                        inner_loop=state.inner_loop,
                        schedule=schedule,
                        callback_data=callback_data,
                        recover_point=interrupter.recover_point,
                    )
                except RenderInfrastructureError as exc:
                    schedule_result = self._fail_rendering(
                        node.id, schedule.version, state.loop, state.inner_loop, interrupter, exc, scheduling=True
                    )

            engine_post_schedule_start_at = time.time()
            interrupter.check_and_set(ScheduleKeyPoint.SCHEDULE_NODE_DONE, schedule_result=schedule_result)

            ENGINE_NODE_SCHEDULE_TIME.labels(type=type_label, hostname=self._hostname).observe(
                time.time() - schedule_start
            )
            logger.info(
                "root pipeline[%s] node(%s) schedule result: %s",
                process_info.root_pipeline_id,
                node.id,
                schedule_result.__dict__,
            )

            # release lock first
            if not interrupter.recover_point or not interrupter.recover_point.lock_released:
                self.runtime.release_schedule_lock(schedule_id)
            interrupter.check_and_set(ScheduleKeyPoint.RELEASE_LOCK_DONE, lock_released=True)

            if schedule_result.has_next_schedule:
                self.runtime.set_next_schedule(
                    process_id=process_info.process_id,
                    node_id=node_id,
                    schedule_id=schedule_id,
                    schedule_after=schedule_result.schedule_after,
                    headers=fence.dispatch_headers(headers, self._next_schedule_fence(schedule_id)),
                )

            if schedule_result.schedule_done:
                try:
                    self.runtime.node_finish(root_pipeline_id, node.id)
                    self.hook_dispatch(
                        top_pipeline_id=process_info.top_pipeline_id,
                        root_pipeline_id=process_info.root_pipeline_id,
                        node_id=node.id,
                        hook=HookType.NODE_FINISH,
                        execution_version=schedule.version,
                        node=node,
                        callback_data=callback_data,
                    )
                except RenderInfrastructureError as exc:
                    schedule_result = self._fail_rendering(
                        node.id, schedule.version, state.loop, state.inner_loop, interrupter, exc, scheduling=True
                    )
                except StaleExecutionError:
                    raise
                except Exception:
                    # Preserve the old completion behavior for ordinary runtime hook errors.
                    self.runtime.finish_schedule(schedule_id)
                    raise

            if schedule_result.schedule_done:
                self.runtime.finish_schedule(schedule_id)
                if node.type == NodeType.ServiceActivity and self.runtime.get_config(
                    RuntimeSettings.PIPELINE_ENABLE_ROLLBACK.value
                ):
                    self._set_snapshot(root_pipeline_id, node)
                    # 判断是否已经预约了回滚，如果已经预约，启动回滚流程
                    if node.reserve_rollback:
                        self.runtime.start_rollback(root_pipeline_id, node_id)
                        return

                self.runtime.execute(
                    process_id=process_id,
                    node_id=schedule_result.next_node_id,
                    root_pipeline_id=process_info.root_pipeline_id,
                    parent_pipeline_id=process_info.top_pipeline_id,
                    headers=fence.dispatch_headers(headers, ExecuteFence(node_id, state.version)),
                )

            ENGINE_SCHEDULE_POST_PROCESS_DURATION.labels(type=node.type.value, hostname=self._hostname).observe(
                time.time() - engine_post_schedule_start_at
            )

    def _set_snapshot(self, root_pipeline_id, node):
        inputs = self.runtime.get_execution_data_inputs(node.id)
        outputs = self.runtime.get_execution_data_outputs(node.id)
        root_pipeline_input = {key: di.value for key, di in self.runtime.get_data_inputs(root_pipeline_id).items()}
        self.runtime.set_node_snapshot(
            root_pipeline_id=root_pipeline_id,
            node_id=node.id,
            code=node.code,
            version=node.version,
            context_values=root_pipeline_input,
            inputs=inputs,
            outputs=outputs,
        )

    def _wake_up(
        self, process_id: int, node_id: str, root_pipeline_id: str, interrupter: ExecuteInterrupter, headers: dict
    ) -> bool:
        """唤醒进程；消息带令牌时按令牌抢占，返回 False 表示消息应被丢弃"""
        token = fence.read_execute_fence(headers)
        # 断点恢复是同一条消息的重试；停在 ENTRY 的恢复还没抢占过进程，仍要校验
        recover_point = interrupter.recover_point
        recovering = recover_point is not None and recover_point.name != ExecuteKeyPoint.ENTRY
        if token is None or recovering:
            self.runtime.wake_up(process_id)
            return True

        reason = fence.claim_execute(self.runtime, process_id, token)
        if reason is None:
            return True

        enforced = fence.enforce_enabled()
        fence.record_drop(
            kind=fence.KIND_EXECUTE,
            reason=reason,
            enforced=enforced,
            root_pipeline_id=root_pipeline_id,
            process_id=process_id,
            node_id=node_id,
            token=token.to_dict(),
        )
        if enforced:
            return False
        self.runtime.wake_up(process_id)
        return True

    def _apply_schedule_lock(self, schedule_id, node_id: str, root_pipeline_id: str, headers: dict) -> Optional[bool]:
        """获取调度锁；消息带令牌时同时校验调度次数，返回 None 表示消息应被丢弃"""
        token = fence.read_schedule_fence(headers)
        if token is None:
            return self.runtime.apply_schedule_lock(schedule_id)

        lock_get = fence.apply_schedule_lock(self.runtime, schedule_id, token)
        if lock_get is not None:
            return lock_get

        enforced = fence.enforce_enabled()
        fence.record_drop(
            kind=fence.KIND_SCHEDULE,
            reason=fence.REASON_SCHEDULE_TIMES_MISMATCH,
            enforced=enforced,
            root_pipeline_id=root_pipeline_id,
            schedule_id=schedule_id,
            node_id=node_id,
            token=token.to_dict(),
        )
        if enforced:
            return None
        return self.runtime.apply_schedule_lock(schedule_id)

    def _process_fence(self, process_id: int) -> Optional[ExecuteFence]:
        """按进程当前所在节点及其状态版本生成令牌，用于唤醒睡在并行网关上的父进程

        调用时子进程已提交 dead=True，读库报错若交给断点恢复，重投的子进程消息会因 child_process_finish
        返回 False 而不再唤醒父进程，所以读库失败时不带令牌，退回无条件唤醒
        """
        if not fence.emit_enabled():
            return None
        try:
            node_id = self.runtime.get_current_node_id(process_id)
            if not node_id:
                return None
            state = self.runtime.get_state_or_none(node_id)
        except Exception:
            logger.exception("[fence] build fence for process(%s) failed, dispatch without fence", process_id)
            return None
        return ExecuteFence(node_id, state.version if state else None)

    def _children_fences(self, dispatch_processes: list) -> dict:
        """按子进程起始节点在派发时的状态版本生成令牌；循环流程里起始节点可能留有上一轮的状态"""
        if not fence.emit_enabled():
            return {}
        versions = self.runtime.batch_get_state_version([d.node_id for d in dispatch_processes])
        return {d.process_id: ExecuteFence(d.node_id, versions.get(d.node_id)) for d in dispatch_processes}

    def _next_schedule_fence(self, schedule_id) -> Optional[ScheduleFence]:
        """续派令牌取 add_schedule_times 之后的库内次数；断点恢复时内存里的 schedule.times 与库内不一致，必须重读"""
        if not fence.emit_enabled():
            return None
        return ScheduleFence(self.runtime.get_schedule(schedule_id).times)

    def _add_history(
        self,
        node_id: str,
        state: Optional[State] = None,
        exec_data: Optional[ExecutionData] = None,
    ) -> int:
        if not state:
            state = self.runtime.get_state(node_id)

        if not exec_data:
            try:
                exec_data = self.runtime.get_execution_data(node_id)
            except NotFoundError:
                # execution data may be lack with some node
                logger.warning("can't not find execution data for {} at loop {}".format(node_id, state.loop))
                history_inputs = {}
                history_outputs = {}
            else:
                history_inputs = exec_data.inputs
                history_outputs = exec_data.outputs

        return self.runtime.add_history(
            node_id=node_id,
            started_time=state.started_time,
            archived_time=state.archived_time,
            loop=state.loop,
            skip=state.skip,
            retry=state.retry,
            version=state.version,
            inputs=history_inputs,
            outputs=history_outputs,
        )

    def _ensure_state_is_fail_and_return_process_info(self, state: State) -> str:
        if state.name != states.FAILED:
            raise InvalidOperationError("{} state is not FAILED, actual {}".format(state.node_id, state.name))

        process_info = self.runtime.get_sleep_process_info_with_current_node_id(state.node_id)

        if not process_info:
            raise InvalidOperationError("can not find sleep process with current node id: {}".format(state.node_id))

        return process_info

    def _get_metrics_node_type(self, node: Node) -> str:
        if node.type != NodeType.ServiceActivity:
            return get_lower_case_name(node.type.value)

        return "{}_{}".format(node.code, node.version)
