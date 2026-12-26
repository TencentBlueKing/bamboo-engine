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

import json
import logging
from contextlib import contextmanager
from typing import Dict, List, Optional

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from pipeline.eri.models import Process, Schedule, State

from bamboo_engine import fence, metrics, states
from bamboo_engine.eri import DispatchProcess, ProcessInfo, ScheduleType, SuspendedProcessInfo
from bamboo_engine.exceptions import InvalidOperationError

logger = logging.getLogger(__name__)


class ProcessMixin:
    def beat(self, process_id: int):
        """
        进程心跳

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(last_heartbeat=timezone.now())

    def wake_up(self, process_id: int):
        """
        将当前进程标记为唤醒状态

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(asleep=False)

    @contextmanager
    def execute_claim_guard(self, process_id: int, node_id: str):
        # Keep the state check and wake in one critical section, in the same order as resume and retry.
        with transaction.atomic():
            Process.objects.select_for_update().filter(pk=process_id).exists()
            yield State.objects.select_for_update().filter(node_id=node_id).first()

    def wake_up_if_sleeping_at(self, process_id: int, node_id: str) -> bool:
        """
        仅当进程存活、处于休眠且当前节点为 node_id 时将其唤醒，返回是否唤醒成功

        :param process_id: 进程 ID
        :type process_id: int
        :param node_id: 期望进程当前所在的节点 ID
        :type node_id: str
        :return: 是否唤醒成功
        :rtype: bool
        """
        qs = Process.objects.filter(
            id=process_id, asleep=True, dead=False, suspended=False, frozen=False, current_node_id=node_id
        )
        return qs.update(asleep=False) == 1

    def get_current_node_id(self, process_id: int) -> Optional[str]:
        """
        获取进程当前所在的节点 ID

        :param process_id: 进程 ID
        :type process_id: int
        :return: 节点 ID，进程不存在或尚未设置当前节点时返回 None
        :rtype: Optional[str]
        """
        node_id = Process.objects.filter(id=process_id).values_list("current_node_id", flat=True).first()
        return node_id or None

    def sleep(self, process_id: int):
        """
        将当前进程标记为睡眠状态

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(asleep=True)

    def suspend(self, process_id: int, by: str):
        """
        将当前进程标记为阻塞状态

        :param process_id: 进程 ID
        :type process_id: int
        :param by: 造成阻塞的节点信息
        :type by: str
        """
        Process.objects.filter(id=process_id).update(suspended=True, suspended_by=by)

    def suspend_if_paused(self, process_id: int, node_id: str, by: str) -> bool:
        """Return False only when this worker must recheck the flow stack."""
        with transaction.atomic():
            process = Process.objects.select_for_update().get(id=process_id)
            if process.dead or process.frozen or process.suspended or process.current_node_id != node_id:
                return True
            # A resume updates this same row before looking for waiting processes.
            if State.objects.select_for_update().get(node_id=by).name != states.SUSPENDED:
                return False
            if by == node_id:
                self.set_state_root_and_parent(
                    node_id, process.root_pipeline_id, json.loads(process.pipeline_stack)[-1]
                )
            self.suspend(process_id, by)
            return True

    @transaction.atomic
    def resume_started_appointment(self, state):
        """旧版本允许暂停已启动节点。仅恢复原回调等待，绝不重发 execute。"""
        error = InvalidOperationError("cannot verify pending callback for node({})".format(state.node_id))
        try:
            process = Process.objects.select_for_update().get(current_node_id=state.node_id, asleep=True)
        except (Process.DoesNotExist, Process.MultipleObjectsReturned):
            raise error
        if process.dead or process.frozen or process.suspended or process.root_pipeline_id != state.root_id:
            raise error
        stack = json.loads(process.pipeline_stack)
        if not stack or stack[0] != state.root_id or stack[-1] != state.parent_id:
            raise error
        running = State.objects.select_for_update().filter(node_id__in=stack, name=states.RUNNING)
        if set(running.values_list("node_id", flat=True)) != set(stack):
            raise error
        if (
            not State.objects.select_for_update()
            .filter(
                node_id=state.node_id,
                name=states.SUSPENDED,
                version=state.version,
                started_time=state.started_time,
                root_id=state.root_id,
                parent_id=state.parent_id,
            )
            .exists()
        ):
            raise error
        if (
            not Schedule.objects.select_for_update()
            .filter(
                node_id=state.node_id,
                version=state.version,
                process_id=process.pk,
                type__in=(ScheduleType.CALLBACK.value, ScheduleType.MULTIPLE_CALLBACK.value),
                finished=False,
                expired=False,
                scheduling=False,
            )
            .exists()
        ):
            raise error
        self.set_state(node_id=state.node_id, to_state=states.RUNNING, expected_state=state)

    def resume_suspended(self, state, to_state: str):
        """Read registrations after the transition commits, even inside a caller transaction."""
        with transaction.atomic():
            self.set_state(node_id=state.node_id, to_state=to_state, expected_state=state)
            transaction.on_commit(lambda: self._resume_waiters(state.node_id))

    def _resume_waiters(self, by: str):
        error = None
        waiting = Process.objects.filter(suspended=True, suspended_by=by).values_list("id", flat=True)
        for process_id in waiting.order_by("id").iterator(chunk_size=200):
            try:
                self._resume_waiter(process_id, by)
            except Exception as exc:
                # One failed publish must not prevent the remaining branches from resuming.
                logger.exception("Failed to resume process %s suspended by %s", process_id, by)
                error = exc
        if error is not None:
            raise error

    def _resume_waiter(self, process_id: int, by: str):
        with transaction.atomic():
            process = (
                Process.objects.select_for_update()
                .filter(id=process_id, suspended=True, suspended_by=by, dead=False, frozen=False)
                .first()
            )
            if not process:
                return
            # A second pause may have arrived while other branches were being dispatched.
            if State.objects.select_for_update().get(node_id=by).name == states.SUSPENDED:
                return
            parent_id = json.loads(process.pipeline_stack)[-1]
            node_id = process.current_node_id
            headers = {}
            if fence.emit_enabled():
                state = self.get_state_or_none(node_id)
                before_start = state is not None and state.name in (states.READY, states.LOOP_READY, states.SUSPENDED)
                token = fence.ExecuteFence(node_id, state.version if state else None, before_start=before_start)
                headers = fence.dispatch_headers({}, token)
            Process.objects.filter(id=process_id).update(suspended=False, suspended_by="", asleep=True)
        self.execute(
            process_id=process_id,
            node_id=node_id,
            root_pipeline_id=process.root_pipeline_id,
            parent_pipeline_id=parent_id,
            headers=headers,
        )

    def resume(self, process_id: int):
        """
        将进程标记为非阻塞状态

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(suspended=False, suspended_by="")

    def batch_resume(self, process_id_list: List[int]):
        """
        批量将进程标记为非阻塞状态

        :param process_id_list: 进程 ID 列表
        :type process_id_list: List[int]
        """
        Process.objects.filter(id__in=process_id_list).update(suspended=False, suspended_by="")

    def die(self, process_id: int):
        """
        将当前进程标记为非存活状态

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(dead=True)

    @metrics.setup_histogram(metrics.ENGINE_RUNTIME_PROCESS_READ_TIME)
    def get_process_info(self, process_id: int) -> ProcessInfo:
        """
        获取某个进程的基本信息

        :param process_id: 进程 ID
        :type process_id: int
        :return: 进程基本信息
        :rtype: ProcessInfo
        """
        qs = Process.objects.filter(id=process_id).only(
            "id", "destination_id", "root_pipeline_id", "pipeline_stack", "parent_id"
        )

        if len(qs) != 1:
            raise Process.DoesNotExist("Process with id({}) does not exist".format(process_id))

        process = qs[0]
        return ProcessInfo(
            process_id=process.id,
            destination_id=process.destination_id,
            root_pipeline_id=process.root_pipeline_id,
            pipeline_stack=json.loads(process.pipeline_stack),
            parent_id=process.parent_id,
        )

    def kill(self, process_id: int):
        """
        强制结束某个进程正在进行的活动，并将其标志为睡眠状态

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(asleep=True)

    def get_suspended_process_info(self, suspended_by: str) -> List[SuspendedProcessInfo]:
        """
        获取由于 pipeline 暂停而被暂停执行的进程信息

        : param suspended_by: 进程 ID
        : type suspended_by: str
        : return: 暂停的进程信息
        : rtype: SuspendedProcessInfo
        """
        qs = Process.objects.filter(suspended_by=suspended_by).only(
            "id", "current_node_id", "root_pipeline_id", "pipeline_stack"
        )

        return [
            SuspendedProcessInfo(
                process_id=p.id,
                current_node=p.current_node_id,
                root_pipeline_id=p.root_pipeline_id,
                pipeline_stack=json.loads(p.pipeline_stack),
            )
            for p in qs
        ]

    def get_sleep_process_info_with_current_node_id(self, node_id: str) -> Optional[ProcessInfo]:
        """
        获取由于处于睡眠状态且当前节点 ID 为 node_id 的进程 ID

        : param node_id: 节点 ID
        : type node_id: str
        : return: 进程 ID
        : rtype: str
        """
        qs = Process.objects.filter(asleep=True, current_node_id=node_id).only(
            "id", "destination_id", "root_pipeline_id", "pipeline_stack", "parent_id"
        )

        if len(qs) == 0:
            return None

        if len(qs) != 1:
            raise ValueError("found multiple sleep process({}) with current_node_id({})".format(qs, node_id))

        return ProcessInfo(
            process_id=qs[0].id,
            destination_id=qs[0].destination_id,
            root_pipeline_id=qs[0].root_pipeline_id,
            pipeline_stack=json.loads(qs[0].pipeline_stack),
            parent_id=qs[0].parent_id,
        )

    def get_process_id_with_current_node_id(self, node_id: str) -> Optional[int]:
        """
        获取当前节点 ID 为 node_id 且存活的进程 ID

        : param node_id: 节点 ID
        : type node_id: str
        : return: 进程 ID
        : rtype: str
        """
        qs = Process.objects.filter(dead=False, current_node_id=node_id).only("id")

        if len(qs) == 0:
            return None

        if len(qs) != 1:
            raise ValueError("found multiple process({}) with current_node_id({})".format(qs, node_id))

        return qs[0].id

    def set_current_node(self, process_id: int, node_id: str):
        """
        将进程当前处理节点标记为 node

        :param process_id: 进程 ID
        :type process_id: int
        :param node_id: 节点 ID
        :type node_id: str
        """
        Process.objects.filter(id=process_id).update(current_node_id=node_id)

    def child_process_finish(self, parent_id: int, process_id: int) -> bool:
        """
        标记某个进程的子进程执行完成，并返回是否能够唤醒父进程继续执行的标志位

        该接口应为幂等：同一子进程重复调用时不得再次增加父进程 ack_num，
        否则消息重投会把陈旧 ACK 计入后续 fork 轮次，导致假唤醒或丢唤醒。

        :param parent_id: 父进程 ID
        :type parent_id: int
        :param process_id: 子进程 ID
        :type process_id: int
        :return: 是否能够唤醒父进程继续执行
        :rtype: bool
        """
        with transaction.atomic():
            # 子进程一生只允许合法 ACK 一次；dead 翻转失败说明是重复投递
            finished = Process.objects.filter(id=process_id, dead=False).update(dead=True)
            if not finished:
                return False

            Process.objects.filter(id=parent_id).update(ack_num=F("ack_num") + 1)

            # compare(where) and set(update)
            waked = Process.objects.filter(id=parent_id, ack_num=F("need_ack")).update(ack_num=0, need_ack=-1)

        return waked != 0

    def is_frozen(self, process_id: int) -> bool:
        """
        检测当前进程是否需要被冻结

        :param process_id: 进程 ID
        :type process_id: int
        :return: 是否需要被冻结
        :rtype: bool
        """
        return Process.objects.filter(id=process_id, frozen=True).exists()

    def freeze(self, process_id: int):
        """
        冻结当前进程

        :param process_id: 进程 ID
        :type process_id: int
        """
        Process.objects.filter(id=process_id).update(frozen=True)

    @contextmanager
    def node_operation_guard(self, process_id: int, state):
        """Recheck the same attempt before changing data, process position or history."""
        with transaction.atomic():
            owner = Process.objects.select_for_update().filter(
                pk=process_id, current_node_id=state.node_id, dead=False, frozen=False, suspended=False
            )
            if state.name == states.FAILED:
                owner = owner.filter(asleep=True)
            if not owner.exists():
                raise InvalidOperationError("process({}) no longer owns node({})".format(process_id, state.node_id))
            # Parent nodes may fail a second time without changing version.
            current = (
                State.objects.select_for_update()
                .filter(node_id=state.node_id, version=state.version, name=state.name)
                .first()
            )
            if not current or current.archived_time != state.archived_time:
                raise InvalidOperationError("node({}) is no longer at the expected attempt".format(state.node_id))
            yield transaction.on_commit

    def fork(
        self,
        parent_id: str,
        root_pipeline_id: str,
        pipeline_stack: List[str],
        from_to: Dict[str, str],
    ) -> List[DispatchProcess]:
        """
        根据当前进程 fork 出多个子进程

        :param parent_id: 父进程 ID
        :type parent_id: str
        :param root_pipeline_id: 根流程 ID
        :type root_pipeline_id: str
        :param pipeline_stack: 子流程栈
        :type pipeline_stack: List[str]
        :param from_to: 子进程的执行开始节点和目标节点
        :type from_to: Dict[str, str]
        :return: 待调度进程信息列表
        :rtype: List[DispatchProcess]
        """
        qs = Process.objects.filter(id=parent_id).only("priority", "queue")
        stack_json = json.dumps(pipeline_stack)

        if not qs:
            raise Process.DoesNotExist("Process with id({}) does not exist".format(parent_id))

        if getattr(settings, "PIPELINE_ENABLE_ROLLBACK", False):
            # 如果开启了回滚，则会自动删除相关的process信息，防止异常
            state = self.get_state(root_pipeline_id)
            # 如果流程处在回滚中，才会删除
            if state.name == states.ROLLING_BACK:
                for current_node, destination in from_to.items():
                    Process.objects.filter(
                        parent_id=parent_id,
                        asleep=True,
                        destination_id=destination,
                        current_node_id=current_node,
                        root_pipeline_id=root_pipeline_id,
                        pipeline_stack=stack_json,
                        priority=qs[0].priority,
                        queue=qs[0].queue,
                    ).delete()

        children = [
            Process(
                parent_id=parent_id,
                asleep=True,
                destination_id=destination,
                current_node_id=current_node,
                root_pipeline_id=root_pipeline_id,
                pipeline_stack=stack_json,
                priority=qs[0].priority,
                queue=qs[0].queue,
            )
            for current_node, destination in from_to.items()
        ]

        Process.objects.bulk_create(children, batch_size=500)

        qs = Process.objects.filter(parent_id=parent_id, dead=False).only("id", "current_node_id")

        children_count = len(qs)
        expect = len(from_to)
        if children_count != expect:
            raise ValueError(
                "process({}) fork failed, children count({}) does not match expect({})".format(
                    parent_id, children_count, expect
                )
            )

        return [DispatchProcess(process_id=p.id, node_id=p.current_node_id) for p in qs]

    def join(self, process_id: int, children_id: List[str]):
        """
        让父进程等待子进程

        :param process_id: 父进程 ID
        :type process_id: int
        :param children_id: 子进程 ID 列表
        :type children_id: List[str]
        """
        if not children_id:
            raise ValueError("cannot wait for an empty set of branches")
        Process.objects.filter(id=process_id).update(ack_num=0, need_ack=len(children_id))

    def set_pipeline_stack(self, process_id: int, stack: List[str]):
        """
        设置进程的流程栈

        :param process_id: 进程 ID
        :type process_id: int
        :param stack: 流程栈
        :type stack: List[str]
        """
        Process.objects.filter(id=process_id).update(pipeline_stack=json.dumps(stack))

    def get_process_info_with_root_pipeline(self, pipeline_id: str) -> List[ProcessInfo]:
        """
        根据根流程 ID 获取一批进程的信息

        :param pipeline_id: 流程 ID
        :type pipeline_id: str
        :return: 进程基本信息
        :rtype: List[ProcessInfo]
        """
        qs = Process.objects.filter(root_pipeline_id=pipeline_id).only(
            "id", "destination_id", "root_pipeline_id", "pipeline_stack", "parent_id"
        )

        return [
            ProcessInfo(
                process_id=process.id,
                destination_id=process.destination_id,
                root_pipeline_id=process.root_pipeline_id,
                pipeline_stack=json.loads(process.pipeline_stack),
                parent_id=process.parent_id,
            )
            for process in qs
        ]
