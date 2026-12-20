from __future__ import annotations

import asyncio
import inspect
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PARENT = ROOT.parent
TESTS_DIR = Path(__file__).resolve().parent
for path in (str(PARENT), str(TESTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)


def pytest_configure(config):
    config.addinivalue_line("markers", "asyncio: run coroutine test with local asyncio.run shim")


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    """本机未安装 pytest-asyncio 时，用标准库 asyncio.run 执行 async def 测试。"""
    func = pyfuncitem.obj
    if inspect.iscoroutinefunction(func):
        argnames = pyfuncitem._fixtureinfo.argnames
        kwargs = {name: pyfuncitem.funcargs[name] for name in argnames}
        asyncio.run(func(**kwargs))
        return True
    return None
