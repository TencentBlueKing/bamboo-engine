# -*- coding: utf-8 -*-
import ast

import pytest

from bamboo_engine.config import Settings
from bamboo_engine.template import Template
from bamboo_engine.utils import mako_safety
from bamboo_engine.utils.mako_utils.exceptions import ForbiddenMakoTemplateException
from bamboo_engine.utils.mako_utils.visitors import StrictNodeVisitor


@pytest.fixture
def configured_modules(monkeypatch):
    modules = {name: name for name in ("datetime", "json", "re", "time")}
    monkeypatch.setattr(Settings, "MAKO_SANDBOX_IMPORT_MODULES", modules)
    monkeypatch.setattr(Settings, "MAKO_TEMPLATE_NAME_WHITELIST_MODE", "enforce")


@pytest.mark.parametrize(
    "template, context, expected",
    [
        ('${json.loads(data)["name"].strip()}', {"data": '{"name": " Alice "}'}, "Alice"),
        ('${re.split(",", text)[0].upper()}', {"text": "blue,green"}, "BLUE"),
        ('${(datetime.datetime(2025, 1, 1) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")}', {}, "2024-12-31"),
        ("${[time + 1 for time in times]}", {"times": [1, 2]}, "[2, 3]"),
        ("${(lambda time: time + 1)(2)}", {}, "3"),
        ('${[time.strip() for time in re.split(",", text) if time]}', {"text": " x , y "}, "['x', 'y']"),
        ("${sum(time for time in times if time)}", {"times": [1, 2]}, "3"),
        ("${[n for time in times for n in range(time)]}", {"times": [1, 2]}, "[0, 0, 1]"),
        ("${(lambda time: (lambda n=time: n + 1)())(2)}", {}, "3"),
    ],
)
def test_configured_module_results_and_local_names(configured_modules, template, context, expected):
    assert Template(template).render(context) == expected


@pytest.mark.parametrize(
    "statement",
    [
        "import datetime; datetime.datetime.now()",
        "from datetime import datetime; datetime.now()",
        "import re; re.match('a', 'abc')",
        "import random; random.randint(1, 3)",
        "import json; json.loads(data)",
        "import math; math.ceil(0.5)",
        "import random; random.random()",
        "import datetime as dt; dt.datetime.now()",
        "from datetime import timedelta; timedelta(days=1)",
        "from datetime import datetime as dt; dt.now()",
        "import re as patterns; patterns.compile('a')",
    ],
)
def test_imported_module_expressions(statement):
    StrictNodeVisitor().visit(ast.parse(statement))


@pytest.mark.parametrize(
    "expr",
    [
        "[time for time in time]",
        "[time for n in time for time in values]",
        "(lambda time=time: time)()",
        "(lambda *, time=time: time)()",
        "([time for time in values], time)",
    ],
)
def test_local_name_binding_order(configured_modules, expr):
    visitor = mako_safety.WhitelistNameVisitor(mako_safety.build_allowed_names({"values": []}))
    with pytest.raises(ForbiddenMakoTemplateException):
        visitor.visit(ast.parse(expr, mode="eval"))
    assert visitor.scope_stack == []


@pytest.mark.parametrize("mode", ["off", "warn", "enforce"])
def test_business_context_names(monkeypatch, mode):
    monkeypatch.setattr(Settings, "MAKO_TEMPLATE_NAME_WHITELIST_MODE", mode)
    assert Template("${parent + ''}").render({"parent": "alice"}) == "alice"
    assert Template("${caller}").render({"caller": "alice"}) == "alice"


@pytest.mark.parametrize("name", sorted(mako_safety.MAKO_STRICT_RESERVED_NAMESPACES))
def test_template_name_categories(name):
    with pytest.raises(ForbiddenMakoTemplateException):
        mako_safety.SingleLineNodeVisitor().visit(ast.Name(id=name, ctx=ast.Load()))


@pytest.mark.parametrize("name", sorted(mako_safety.DANGEROUS_ATTR_NAMES))
def test_consistent_attribute_policy(name):
    node = ast.Attribute(value=ast.Name(id="record", ctx=ast.Load()), attr=name, ctx=ast.Load())
    with pytest.raises(ForbiddenMakoTemplateException):
        mako_safety.SingleLineNodeVisitor().visit(node)


@pytest.mark.parametrize(
    "expr", ["[time.strip() for time in times][0].upper()", "(lambda time: [time])('abc')[0].upper()"]
)
def test_local_results_inside_expression(configured_modules, expr):
    assert Template("${" + expr + "}").render({"times": [" abc "]}) == "ABC"


def test_imports_are_local_to_each_tree():
    visitor = StrictNodeVisitor()
    visitor.visit(ast.parse("import datetime as dt; dt.datetime.now()"))
    with pytest.raises(ForbiddenMakoTemplateException):
        visitor.visit(ast.parse("dt.datetime.now()"))
    with pytest.raises(ForbiddenMakoTemplateException):
        visitor.visit(ast.parse("import datetime as dt; import other"))
    with pytest.raises(ForbiddenMakoTemplateException):
        visitor.visit(ast.parse("dt.datetime.now()"))


def test_custom_module_rules():
    with pytest.raises(ForbiddenMakoTemplateException):
        StrictNodeVisitor(white_list_modules=["math"]).visit(ast.parse("import re; re.match('x', 'x')"))
    with pytest.raises(ForbiddenMakoTemplateException):
        StrictNodeVisitor(black_list_methods={"datetime"}).visit(ast.parse("import datetime; datetime.datetime.now()"))


@pytest.mark.parametrize("statement", ["from .calendar import day", "from math import *", "from other import date"])
def test_import_declarations(statement):
    with pytest.raises(ForbiddenMakoTemplateException):
        StrictNodeVisitor().visit(ast.parse(statement))


def test_module_catalog():
    assert "connect" in StrictNodeVisitor.BLACK_LIST_MODULE_METHODS["sqlite3"]
    StrictNodeVisitor().visit(ast.parse("from re import compile; compile('abc')"))
