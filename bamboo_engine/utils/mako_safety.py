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

# Mako 安全工具


import ast
import logging
import re

from mako import parsetree

from .mako_utils.code_extract import MakoNodeCodeExtractor
from .mako_utils.exceptions import ForbiddenMakoTemplateException


logger = logging.getLogger("root")


# 与 ``MAKO_SANDBOX_SHIELD_WORDS`` 不重叠的"安全内建函数"集合。
# 用于白名单模式下默认放行的根标识符。
# 不包含 ``bytes/bytearray/frozenset/memoryview/object/type/vars/getattr/...``
# 等常出现在 shield 列表中的内建——它们即便能通过 AST 也会在渲染期被屏蔽成 ``None``，
# 留在白名单里只会带来认知噪音。
SAFE_BUILTIN_NAMES = frozenset(
    {
        "True",
        "False",
        "None",
        # 类型构造（不会构造危险对象）
        "bool",
        "int",
        "float",
        "str",
        "list",
        "tuple",
        "dict",
        "set",
        # 数学 / 长度
        "abs",
        "round",
        "pow",
        "sum",
        "min",
        "max",
        "len",
        # 序列
        "range",
        "slice",
        "enumerate",
        "zip",
        "sorted",
        "reversed",
        # 逻辑
        "all",
        "any",
    }
)

# Mako 在渲染期会向模板命名空间注入的保留对象名，用户模板里出现这些名字时
# 极大概率是在尝试触达模板内部对象（``self.module.cache.util.os...`` SSTI 链路）。
# 对它们直接拒绝，可以堵住绝大多数 namespace 链式 RCE 路径。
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

# 仅允许业务 context 同名键以"光杆变量"形式参与简单运算（如 ``${parent + ''}``）的保留名；
# 其余 Mako 内部对象（尤其是 ``self / context / local / pageargs``）连光杆引用也一律禁止。
MAKO_BARE_ALLOWED_RESERVED_NAMES = frozenset({"caller", "parent"})
MAKO_STRICT_RESERVED_NAMESPACES = MAKO_RESERVED_NAMESPACES - MAKO_BARE_ALLOWED_RESERVED_NAMES

# attr 链路上一旦出现下列名字就立刻拒绝。
#
# 根 ``Name`` 白名单只能防"未授权根标识符"，挡不住通过白名单根名（如 ``os``、``datetime``、
# ``re``）反向触达危险模块的链路：
#
# * ``${os.path.os.popen(...)}``        — ``os.path`` 内部 ``import os``
# * ``${datetime.sys.modules['os']...}`` — ``datetime`` 内部 ``import sys``
# * ``${re.enum.sys.modules['os']...}``  — ``re`` 重新 export ``enum``，``enum`` 内 ``import sys``
#
# 所有这些链路都需要 attr 链上出现 ``os / sys / subprocess / shutil / ctypes / socket /
# builtins / modules`` 之一，或调用 ``popen / system / exec* / spawn* / fork*`` 之一。
# 直接把 attr 名拉黑，就能切掉公共必经路径。这是纵深防御里的"任何路径都不该带这些字"，
# 不是替代根名白名单。
DANGEROUS_ATTR_NAMES = frozenset(
    {
        # 直接拿到危险模块对象
        "os",
        "sys",
        "subprocess",
        "shutil",
        "ctypes",
        "socket",
        "_thread",
        "threading",
        "builtins",
        "__builtins__",
        "importlib",
        "importlib_metadata",
        "import_module",
        "codecs",
        "bltns",
        # 通过模块字典反向触达任意已导入模块
        "modules",
        # 进程 / 文件描述符相关原语（即便有人未来误把 ``os`` 加进白名单，也再加一层）
        "eval",
        "exec",
        "open",
        "Popen",
        "check_output",
        "check_call",
        "getoutput",
        "getstatusoutput",
        "exec_module",
        "load_module",
        "spec_from_file_location",
        "popen",
        "popen2",
        "popen3",
        "popen4",
        "system",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "fork",
        "forkpty",
        "kill",
    }
)


# 生成器 / 协程 / 异步生成器 / traceback / frame 对象的反射属性。
#
# 这些名字都不是 ``__`` 前缀，因此逃过私有属性检查，也不在 :data:`DANGEROUS_ATTR_NAMES`
# 里；但任意一个都能拿到一个 ``frame`` 对象，再顺着 ``frame.f_builtins`` /
# ``frame.f_globals`` 直接取回**真实** builtins（``eval`` / ``exec`` / ``open`` /
# ``__import__`` ...），是 deny-list 之外与配置无关的通用 RCE 入口：
#
#     ``${(i for i in [1]).gi_frame.f_builtins['eval']("__import__('os').system('id')")}``
#
# ``eval`` / ``exec`` 的实参是字符串常量，AST 不会解析其内容，所以一旦摸到 builtins
# 字典，白名单 / 黑名单全部失效。这里把"通向 frame 的属性名"整体拒绝，从入口切断。
FRAME_INTROSPECTION_ATTRS = frozenset(
    {
        # generator
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        # coroutine
        "cr_frame",
        "cr_code",
        "cr_await",
        "cr_origin",
        # async generator
        "ag_frame",
        "ag_code",
        "ag_await",
        # frame 对象
        "f_back",
        "f_builtins",
        "f_globals",
        "f_locals",
        "f_code",
        "f_trace",
        # traceback 对象
        "tb_frame",
        "tb_next",
        # 兼容老式函数内部属性别名（py2 时代，拦住无副作用）
        "func_globals",
        "func_code",
        "func_closure",
        "func_builtins",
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
        # 危险属性名（``os / sys / builtins / modules / system / popen ...``）与保留命名空间
        # 属性链（``self.module... / context....``）改为 always-on 无条件拦截：它们原本只在
        # ``WhitelistNameVisitor``（warn/enforce）里挡，导致 ``off`` 模式下仍可用
        # ``${self.module.cache.util.os.system(...)}`` / ``${os.path.os.system(...)}`` /
        # ``${json.codecs.builtins.exec(...)}`` 反向 pivot 到真实模块拿 RCE。这里下沉到
        # ``SingleLineNodeVisitor``，任何模式（含 off）都切断这两条公共必经路径。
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
    for filter_arg in filter_args:
        normalized_filter = filter_arg.strip()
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
    """``${name}`` -> ``name``；其它 key 原样返回。"""
    if isinstance(key, str) and key.startswith("${") and key.endswith("}"):
        return key[2:-1]
    return key


def resolve_attr_chain(node):
    attrs = [node.attr]
    cur = node.value
    while isinstance(cur, ast.Attribute):
        attrs.append(cur.attr)
        cur = cur.value
    attrs.reverse()
    if isinstance(cur, ast.Name):
        return "name", cur.id, attrs
    if isinstance(cur, ast.Call):
        return "call_result", None, attrs
    return "other", None, attrs


def contains_name(node, names):
    """Return True if ``node`` subtree loads any identifier in ``names``."""
    if not names:
        return False
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load) and child.id in names:
            return True
    return False


def import_chain_violation(root, attrs, aliases):
    if not root:
        return None
    roots = set(alias.split(".", 1)[0] for alias in aliases)
    if root not in roots:
        return None
    best_len = -1
    for index in range(len(attrs) + 1):
        candidate = root if index == 0 else "{}.{}".format(root, ".".join(attrs[:index]))
        if candidate in aliases:
            best_len = index
    if best_len < 0:
        return "import path not configured"
    if len(attrs[best_len:]) > 1:
        return "import attr deeper than one level"
    return None


def configured_import_aliases():
    from bamboo_engine.config import Settings

    modules = getattr(Settings, "MAKO_SANDBOX_IMPORT_MODULES", None) or {}
    return frozenset(alias for alias in modules.values() if alias)


def configured_import_roots(aliases=None):
    if aliases is None:
        aliases = configured_import_aliases()
    return frozenset(alias.split(".", 1)[0] for alias in aliases)


def build_allowed_names(context, *, extra=()):
    """根据当前渲染 context 与全局 ``Settings`` 计算白名单的根标识符集合。

    包含：
      * ``context`` 中的键（``${name}`` 形式自动 deformat）
      * ``Settings.MAKO_SANDBOX_IMPORT_MODULES`` 中每个 alias 的首段
        （例：``os.path`` → ``os``）
      * :data:`SAFE_BUILTIN_NAMES`
      * ``Settings.MAKO_TEMPLATE_NAME_EXTRA_WHITELIST``
      * 调用方传入的 ``extra``
    """
    # 局部 import 避免循环依赖（``Settings`` 在 ``bamboo_engine.config``）。
    from bamboo_engine.config import Settings

    allowed = set(SAFE_BUILTIN_NAMES)

    for key in context.keys() if context else ():
        allowed.add(_deformat_var_key(key))

    import_modules = getattr(Settings, "MAKO_SANDBOX_IMPORT_MODULES", None) or {}
    for alias in import_modules.values():
        if alias:
            allowed.add(alias.split(".", 1)[0])

    extra_whitelist = getattr(Settings, "MAKO_TEMPLATE_NAME_EXTRA_WHITELIST", None) or ()
    allowed.update(extra_whitelist)
    allowed.update(extra)

    return allowed


class WhitelistNameVisitor(ast.NodeVisitor):
    """根标识符白名单 visitor。

    只允许 Load 语义的 ``Name`` 节点引用 ``allowed_names`` 中的标识符；其余一律按
    ``mode`` 处理：

      * ``warn``：调用 ``on_violation`` / 打 warning 日志，**不抛异常**（灰度模式）。
      * ``enforce``：抛 :exc:`ForbiddenMakoTemplateException`，由
        :func:`bamboo_engine.utils.mako_utils.checker.check_mako_template_safety` 捕获。

    上下文变量、配置的模块路径和局部绑定分别按各自作用域解析。

    支持 ``ListComp / SetComp / DictComp / GeneratorExp / Lambda`` 引入的局部
    绑定——这些临时变量会被压入作用域栈，在子树访问完后自动弹出。
    """

    exception_class = ForbiddenMakoTemplateException
    logger = logger

    def __init__(self, allowed_names, mode="enforce", on_violation=None):
        if mode not in {"warn", "enforce"}:
            raise ValueError("invalid whitelist mode: {}".format(mode))
        self.allowed_names = set(allowed_names)
        self.mode = mode
        self.on_violation = on_violation
        self.scope_stack = []
        self.import_aliases = configured_import_aliases()
        self.import_roots = configured_import_roots(self.import_aliases)
        self._in_computed_receiver = False

    def _is_local(self, name):
        return any(name in scope for scope in self.scope_stack)

    def _violate(self, name, reason):
        msg = "name not in whitelist: {} ({})".format(name, reason)
        if self.on_violation is not None:
            try:
                self.on_violation(name, reason)
            except Exception:  # pragma: no cover - defensive
                self.logger.exception("on_violation callback raised")
        if self.mode == "enforce":
            raise self.exception_class(msg)
        self.logger.warning("[mako_whitelist] %s", msg)

    @staticmethod
    def _collect_targets(target, into):
        if isinstance(target, ast.Name):
            into.add(target.id)
        elif isinstance(target, ast.Starred):
            WhitelistNameVisitor._collect_targets(target.value, into)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                WhitelistNameVisitor._collect_targets(elt, into)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            self._check_name(node.id, attribute_root=False)

    def _check_name(self, name, *, attribute_root):
        if name in MAKO_STRICT_RESERVED_NAMESPACES:
            self._violate(name, "mako reserved namespace")
        elif self._is_local(name):
            return
        elif name not in self.allowed_names:
            self._violate(name, "not in whitelist")
        elif not attribute_root and name in self.import_roots:
            self._violate(name, "import module root cannot be used directly")

    def visit_Attribute(self, node):
        if self.mode == "enforce" and node.attr == "format":
            self._violate(node.attr, "forbidden method")
            return
        if node.attr.startswith("__"):
            self._violate(node.attr, "private attribute")
            return
        if node.attr in DANGEROUS_ATTR_NAMES:
            self._violate(node.attr, "dangerous attribute")
            return
        if node.attr in FRAME_INTROSPECTION_ATTRS:
            self._violate(node.attr, "frame or generator internals")
            return
        kind, root, attrs = resolve_attr_chain(node)
        if contains_name(node.value, MAKO_RESERVED_NAMESPACES):
            self._violate(root or node.attr, "mako reserved namespace attribute")
            return
        if kind == "name" and root in self.import_roots and not self._is_local(root):
            reason = import_chain_violation(root, attrs, self.import_aliases)
            if reason:
                self._violate(root, reason)
                return
            if self._in_computed_receiver:
                self._violate(root, "expected a module call result")
                return
        if isinstance(node.value, ast.Name):
            self._check_name(node.value.id, attribute_root=True)
        elif kind == "other":
            self._visit_receiver(node.value, computed=True)
        else:
            self.visit(node.value)

    def _visit_receiver(self, node, *, computed):
        previous = self._in_computed_receiver
        self._in_computed_receiver = computed
        try:
            self.visit(node)
        finally:
            self._in_computed_receiver = previous

    def visit_Call(self, node):
        # 调用结果可参与下标、算术等运算。实参仍在调用者的作用域内检查。
        if self._in_computed_receiver and isinstance(node.func, ast.Attribute):
            kind, root, _ = resolve_attr_chain(node.func)
            if kind == "name" and root in self.import_roots and not self._is_local(root):
                self._visit_receiver(node.func, computed=False)
                for arg in (*node.args, *node.keywords):
                    self.visit(arg)
                return
        self.generic_visit(node)

    def _enter_comprehension(self, node):
        local = set()
        self.scope_stack.append(local)
        try:
            # 每一层先求迭代对象，再绑定本层目标，随后求条件和下一层。
            for gen in node.generators:
                self.visit(gen.iter)
                self.visit(gen.target)
                self._collect_targets(gen.target, local)
                for condition in gen.ifs:
                    self.visit(condition)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)
        finally:
            self.scope_stack.pop()

    visit_ListComp = _enter_comprehension
    visit_SetComp = _enter_comprehension
    visit_DictComp = _enter_comprehension
    visit_GeneratorExp = _enter_comprehension

    def visit_Lambda(self, node):
        # 默认参数在外层作用域求值。
        args = node.args
        self.visit(args)
        local = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
        if args.vararg:
            local.add(args.vararg.arg)
        if args.kwarg:
            local.add(args.kwarg.arg)
        self.scope_stack.append(local)
        try:
            self.visit(node.body)
        finally:
            self.scope_stack.pop()
