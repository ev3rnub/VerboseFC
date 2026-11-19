"""Test-harness glue for F14 (see docs/Agent/06-testing-dev.md).

Why this file exists:

1. sys.path — `pytest src/` (or `pytest`) must work from the repo root the
   same way `cd src && python test_x.py` does; src/ is a package-less
   directory whose suites import each other by top-level name
   (test_ingestion/test_saved do `from test_vpl import make_db`).

2. Process-pool hygiene — `python -m pytest src/` runs EVERY suite in one
   process, while the plain-script path gives each file a fresh
   interpreter. Streamlit's AppTest (test_gutter.py) executes its temp app
   script through a stand-in `__main__` module whose `__file__` points at
   that temp file, and the temp file is unlinked when the suite ends.
   multiprocessing's spawn bootstrap live-reads `sys.modules['__main__']`
   (get_preparation_data: main_mod.__spec__ / __file__), so every later
   ProcessPoolExecutor in the same process (ScanController's hash pool used
   by test_integration + test_walk) re-imports the DELETED temp script in
   each worker and dies with BrokenProcessPool — under the plain-script
   runner this never happens because each file gets its own process.

   The hook below heals a poisoned main-module state before each test: no
   test pickles main-scope callables into pool workers, so workers can skip
   the main re-import entirely (fresh module without __file__/__spec__).
"""
import os
import pathlib
import sys
import types

_SRC = pathlib.Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def pytest_runtest_setup(item):
    main_mod = sys.modules.get("__main__")
    main_file = getattr(main_mod, "__file__", None) if main_mod is not None else None
    if main_file and not os.path.exists(main_file):
        fresh = types.ModuleType("__main__")
        fresh.__spec__ = None          # __spec__/__file__ absent -> children
        sys.modules["__main__"] = fresh  # skip main re-import, run tasks fine
