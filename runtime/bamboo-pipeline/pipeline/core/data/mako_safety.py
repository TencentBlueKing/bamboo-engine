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

import ast
import logging
import re

from mako import parsetree

from bamboo_engine.utils import mako_safety as engine_mako_safety
from bamboo_engine.utils.mako_safety import (
    DANGEROUS_ATTR_NAMES,
    FRAME_INTROSPECTION_ATTRS,
    MAKO_STRICT_RESERVED_NAMESPACES,
    contains_name,
    resolve_attr_chain,
)
from pipeline.utils.mako_utils.code_extract import MakoNodeCodeExtractor
from pipeline.utils.mako_utils.exceptions import ForbiddenMakoTemplateException


logger = logging.getLogger("root")

# 保留 legacy 调用方已有的模块入口。
configured_import_aliases = engine_mako_safety.configured_import_aliases
import_chain_violation = engine_mako_safety.import_chain_violation


# 与 ``MAKO_SANDBOX_SHIELD_WORDS`` 不重叠的"安全内建函数"集合。
# 详见 ``bamboo_engine.utils.mako_safety.SAFE_BUILTIN_NAMES`` 的同步实现。
SAFE_BUILTIN_NAMES = frozenset(
    {
        "True",
        "False",
        "None",
        "bool",
        "int",
        "float",
        "str",
        "list",
        "tuple",
        "dict",
        "set",
        "abs",
        "round",
        "pow",
        "sum",
        "min",
        "max",
        "len",
        "range",
        "slice",
        "enumerate",
        "zip",
        "sorted",
        "reversed",
        "all",
        "any",
    }
)

# Mako 渲染期保留命名空间，详见 ``bamboo_engine.utils.mako_safety.MAKO_RESERVED_NAMESPACES``。
MAKO_RESERVED_NAMESPACES = frozenset(
    {
        "self",
        "context",
        "local",
        "parent",
        "next",
        "caller",
        "pageargs",
        "UNDEFINED",
        "STOP_RENDERING",
    }
)

# .format 保留 off/warn 下的存量兼容，仅 enforce 检查；format_map 仍始终拒绝。
FORBIDDEN_TEMPLATE_METHODS = {"format_map"}
SAFE_FILTERS = {"n", "h", "x", "u", "trim", "entity", "unicode", "str"}
SAFE_DECODE_FILTER_PATTERN = re.compile(r"^decode\.[A-Za-z0-9][A-Za-z0-9_.-]*$")


class SingleLineNodeVisitor(ast.NodeVisitor):
    """
    遍历语法树节点，遇到魔术方法使用或 import 时，抛出异常
    """

    def __init__(self, *args, **kwargs):
        super(SingleLineNodeVisitor, self).__init__(*args, **kwargs)

    @staticmethod
    def _get_subscript_key(node):
        slice_node = node.slice
        # Python 3.6/3.7 wrap subscription keys in ast.Index.
        if hasattr(ast, "Index") and isinstance(slice_node, ast.Index):
            slice_node = slice_node.value
        if isinstance(slice_node, ast.Constant) and isinstance(slice_node.value, str):
            return slice_node.value
        if hasattr(ast, "Str") and isinstance(slice_node, ast.Str):
            return slice_node.s
        return None

    def visit_Attribute(self, node):
        if node.attr.startswith("__"):
            raise ForbiddenMakoTemplateException("can not access private attribute")
        if node.attr in FRAME_INTROSPECTION_ATTRS:
            raise ForbiddenMakoTemplateException("can not access frame or generator internals")
        # 与 ``bamboo_engine.utils.mako_safety.SingleLineNodeVisitor`` 对齐：危险属性名与保留
        # 命名空间属性链下沉为 always-on 无条件拦截，堵住 off 模式下的模块反向 pivot 与
        # ``self.module...`` 链路。
        if node.attr in DANGEROUS_ATTR_NAMES:
            raise ForbiddenMakoTemplateException("can not access dangerous attribute")
        if node.attr in FORBIDDEN_TEMPLATE_METHODS:
            raise ForbiddenMakoTemplateException("can not call forbidden method")
        root_kind, root_name, _attrs = resolve_attr_chain(node)
        if (root_kind == "name" and root_name in MAKO_RESERVED_NAMESPACES) or contains_name(
            node.value, MAKO_RESERVED_NAMESPACES
        ):
            raise ForbiddenMakoTemplateException("can not access mako reserved namespace attribute")
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id.startswith("__"):
            raise ForbiddenMakoTemplateException("can not access private method")
        if isinstance(node.ctx, ast.Load) and node.id in MAKO_STRICT_RESERVED_NAMESPACES:
            raise ForbiddenMakoTemplateException("can not access mako reserved namespace")
        self.generic_visit(node)

    def visit_Subscript(self, node):
        subscript_key = self._get_subscript_key(node)
        if isinstance(subscript_key, str) and subscript_key.startswith("__"):
            raise ForbiddenMakoTemplateException("can not access private key")
        self.generic_visit(node)

    def visit_Call(self, node):
        if isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_TEMPLATE_METHODS:
            raise ForbiddenMakoTemplateException("can not call forbidden method")
        self.generic_visit(node)

    def visit_Import(self, node):
        raise ForbiddenMakoTemplateException("can not use import statement")

    def visit_ImportFrom(self, node):
        self.visit_Import(node)


def validate_filter_args(filter_args):
    """对 ``${expr | filter}`` 与 tag-level ``filter=`` 的 filter callable 做白名单校验。

    Mako 在渲染期会把 filter 表达式作为 Python 代码 ``eval`` 出 callable，因此必须在
    parse 阶段就拒绝任意 Python 表达式，否则攻击者可以通过 ``(side_effect() or str)``
    这种 filter 表达式绕过主表达式上的 AST 检查。
    """

    for filter_arg in filter_args:
        normalized_filter = filter_arg.strip()
        if not normalized_filter:
            continue
        if normalized_filter in SAFE_FILTERS:
            continue
        decode_filter_parts = normalized_filter.split(".")
        if (
            SAFE_DECODE_FILTER_PATTERN.match(normalized_filter)
            and "__" not in normalized_filter
            and not any(part.startswith("_") for part in decode_filter_parts[1:])
        ):
            continue
        raise ForbiddenMakoTemplateException("unsupported filter expression: [{}]".format(normalized_filter))


class SingleLinCodeExtractor(MakoNodeCodeExtractor):
    def extract(self, node):
        if isinstance(node, parsetree.Code) or isinstance(node, parsetree.Expression):
            return node.text
        elif isinstance(node, parsetree.Text):
            return None
        else:
            raise ForbiddenMakoTemplateException("Unsupported node: [{}]".format(node.__class__.__name__))


def _deformat_var_key(key):
    """``${name}`` -> ``name``。"""
    if isinstance(key, str) and key.startswith("${") and key.endswith("}"):
        return key[2:-1]
    return key


def build_allowed_names(value_maps, *, extra=()):
    """legacy ConstantTemplate 渲染期使用：基于 ``value_maps`` 与 ``Settings`` 计算白名单。

    与 ``bamboo_engine.utils.mako_safety.build_allowed_names`` 等价；为了避免老引擎反向依赖
    新引擎包，单独实现一份。
    """
    from bamboo_engine.config import Settings

    allowed = set(SAFE_BUILTIN_NAMES)

    for key in value_maps.keys() if value_maps else ():
        allowed.add(_deformat_var_key(key))

    import_modules = getattr(Settings, "MAKO_SANDBOX_IMPORT_MODULES", None) or {}
    for alias in import_modules.values():
        if alias:
            allowed.add(alias.split(".", 1)[0])

    extra_whitelist = getattr(Settings, "MAKO_TEMPLATE_NAME_EXTRA_WHITELIST", None) or ()
    allowed.update(extra_whitelist)
    allowed.update(extra)

    return allowed


class WhitelistNameVisitor(engine_mako_safety.WhitelistNameVisitor):
    """沿用 legacy 的异常类型和日志入口。"""

    exception_class = ForbiddenMakoTemplateException
    logger = logger
