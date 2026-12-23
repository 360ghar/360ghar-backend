"""modal_app.py is only parsed: the tests do not import or run modal."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

MODAL_APP = Path(__file__).resolve().parents[1] / "modal_app.py"
ADAPTER_PATHS = {
    ("post", "/submit"),
    ("get", "/status/{external_id}"),
    ("post", "/cancel/{external_id}"),
}


@pytest.fixture(scope="module")
def tree() -> ast.Module:
    return ast.parse(MODAL_APP.read_text(), filename=str(MODAL_APP))


def _constants(tree: ast.Module) -> dict[str, object]:
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    values[target.id] = node.value.value
    return values


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"no function {name}")


def _keywords(call: ast.Call) -> dict[str, ast.expr]:
    return {kw.arg: kw.value for kw in call.keywords if kw.arg}


def _decorator(func: ast.FunctionDef, dotted: str) -> ast.Call:
    for deco in func.decorator_list:
        if isinstance(deco, ast.Call) and ast.unparse(deco.func) == dotted:
            return deco
    raise AssertionError(f"{func.name} has no @{dotted}(...)")


def test_modal_app_parses(tree):
    constants = _constants(tree)
    assert constants["APP_NAME"] == "tours360-gpu"
    assert constants["RUN_TIMEOUT_S"] == 14400
    app_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "modal.App"
    ]
    assert len(app_calls) == 1
    assert ast.unparse(app_calls[0].args[0]) == "APP_NAME"
    assert "Dockerfile" in ast.unparse(tree)


def test_run_is_a_gpu_function_with_the_hard_timeout(tree):
    keywords = _keywords(_decorator(_function(tree, "run"), "app.function"))
    assert ast.unparse(keywords["timeout"]) == "RUN_TIMEOUT_S"
    assert "gpu" in keywords


def test_web_api_has_proxy_auth_and_the_adapter_paths(tree):
    api = _function(tree, "api")
    keywords = _keywords(_decorator(api, "modal.asgi_app"))
    assert ast.literal_eval(keywords["requires_proxy_auth"]) is True
    routes = set()
    for node in ast.walk(api):
        if isinstance(node, ast.AsyncFunctionDef):
            for deco in node.decorator_list:
                if isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute):
                    routes.add((deco.func.attr, ast.literal_eval(deco.args[0])))
    assert routes == ADAPTER_PATHS


def test_submit_checks_the_signature(tree):
    source = ast.unparse(_function(tree, "api"))
    assert "SIGNATURE_HEADER" in source
    guard = "if not verify_signature(secret, body, header, now=int(time.time())):"
    assert guard in source
    assert "raise HTTPException(status_code=401" in source.split(guard, 1)[1].split("\n", 2)[1]
    # The job is spawned only after the check.
    assert source.index(guard) < source.index("spawn.aio(")


def test_driverless_build_compiles_and_imports_the_l4_rasterizer():
    dockerfile = MODAL_APP.with_name("Dockerfile").read_text()
    assert "ARG TORCH_CUDA_ARCH_LIST=8.9" in dockerfile
    assert dockerfile.index("ENV TORCH_CUDA_ARCH_LIST=") < dockerfile.index("--no-binary gsplat")
    assert "from gsplat import rasterization, csrc" in dockerfile
