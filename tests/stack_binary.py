"""Separate the combined feature build from each repository's debug client."""
import os


def stack_binary(root, package, name):
    if os.environ.get("CELLS_TEST_STACK_BUILD") == "1":
        return root / "cells-web" / "target" / "stack" / "debug" / name
    return root / package / "target" / "debug" / name
