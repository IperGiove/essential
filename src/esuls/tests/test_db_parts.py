"""How `esuls._db` is divided: a part uses only those above it, and `esuls.db_cli`
is what programs import."""
import ast
import inspect
import os

import pytest

import esuls.db_cli as db_cli
from esuls._db import PARTS

NAMES = [part.__name__.rpartition(".")[2] for part in PARTS]


@pytest.mark.parametrize("part", PARTS, ids=NAMES)
def test_a_part_uses_only_those_above_it(part):
    above = NAMES[:NAMES.index(part.__name__.rpartition(".")[2])]
    imports = [node for node in ast.parse(inspect.getsource(part)).body
               if isinstance(node, ast.ImportFrom) and node.level]
    assert {node.module for node in imports} <= set(above)


def test_every_file_is_a_part():
    folder = inspect.getfile(PARTS[0]).rpartition("common.py")[0]
    assert {f[:-3] for f in os.listdir(folder) if f.endswith(".py")} - {"__init__"} == set(NAMES)


def test_names_of_the_module_it_was():
    assert all(hasattr(db_cli, name) for name in db_cli.__all__)
    assert db_cli._WriteLock.__module__ == "esuls._db.locks"
    with pytest.raises(AttributeError, match="esuls.db_cli.*nothing"):
        db_cli.nothing
