"""Shell entry point for taskman.py.

Running taskman.py directly makes Python recompile all of it on every poll,
because a script run as __main__ never uses cached bytecode. Importing it as
a module lets Python reuse bin/__pycache__, so each poll skips that work.
"""
import os
import sys

# The shell starts Python with -I, which leaves this directory off sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import taskman  # noqa: E402

sys.exit(taskman.main())
