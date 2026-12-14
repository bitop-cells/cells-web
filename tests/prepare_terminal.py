"""Stage the Linux terminal test binary in a new disposable build tree."""

import shutil
import sys
from pathlib import Path


def stage(dest):
    root = Path(__file__).resolve().parents[2]
    dest.mkdir(mode=0o700)
    for repo in ("cells-core", "cells-runtime"):
        source = root / repo
        shutil.copytree(source / "src", dest / repo / "src")
        for filename in ("Cargo.lock", "Cargo.toml"):
            shutil.copyfile(source / filename, dest / repo / filename)
    src = dest / "cells-runtime" / "src"
    with (src / "guest.rs").open("a") as guest:
        guest.write("\n" + (Path(__file__).parent / "terminal" / "guest.rs").read_text())
    entry = (src / "bin/cells-guest.rs").read_text()
    assert entry.count("guest::run()") == 1
    with (src / "bin/tty-lab.rs").open("x") as lab:
        lab.write("#![allow(dead_code)]\n" + entry.replace("guest::run()", "guest::fixture()"))


if __name__ == "__main__":
    stage(Path(sys.argv[1]))
