"""Point app data at a scratch directory so tests never read a user config.

``arknights_mower.utils.path`` resolves the data root when it is first imported,
so the environment has to be set here, before any test module pulls in config.
A developer's real ``config/conf.yml`` can otherwise change timing and profile
values that assertions depend on.
"""

import atexit
import os
import shutil
import tempfile

# On macOS ``/var`` is a symlink to ``/private/var``. Device code canonicalizes
# executable paths with ``Path(...).resolve()``, which rewrites a ``/var`` temp
# directory to ``/private/var``. The device tests build their expected command
# strings from the un-resolved ``tempfile`` path and assume the two match; that
# holds on the Linux CI but not here, so ``.resolve()`` silently diverges. Pin the
# scratch root to its real path so ``.resolve()`` is a no-op for temporary paths.
# The guard leaves the value untouched wherever the two already agree (Linux).
_tmpdir = os.environ.get("TMPDIR") or "/tmp"
_real_tmpdir = os.path.realpath(_tmpdir)
if _real_tmpdir != _tmpdir:
    os.environ["TMPDIR"] = _real_tmpdir
    tempfile.tempdir = None

if not os.environ.get("MOWER_DATA_DIR"):
    _scratch = tempfile.mkdtemp(prefix="mower-tests-")
    os.environ["MOWER_DATA_DIR"] = _scratch
    atexit.register(shutil.rmtree, _scratch, ignore_errors=True)
