"""SaveSync - Python's cyclic garbage collector, held off while a worker builds a large object graph.

A save is parsed into millions of small objects (a Ren'Py save is a pickle of the whole game state; every map of
an RPG Maker game is a JSON document). The collector is triggered by allocation counts, so that work makes it
run over and over, and a FULL collection walks every tracked object of the process - the ones just made and the
whole of the app's own - with the GIL held: nothing else in the process runs for as long as it takes, the GUI
thread included. Measured on a large Ren'Py save: eleven full collections during one load, each longer than the
last (0.1 s to 1.6 s), every one of them a moment the window stops, the "please wait" count with it.

None of it finds anything: what a parser allocates is the document being built, not garbage. So the collector is
switched off for the duration and run ONCE at the end, from the worker's own thread, which also files everything
made meanwhile as old (three more passes over it are saved: a young collection, a middle one, a full one).

The switch is the process's, not the thread's: holds are counted, the collector comes back when the last one is
let go, and a hold lets go on its own past MAX_HOLD_S - a search that runs for minutes (a brute-forced key) must
not leave the rest of the app uncollected for as long.
"""
import gc
import logging
import threading
import time

logger = logging.getLogger(__name__)

MAX_HOLD_S = 120.0

_lock = threading.Lock()
_holders = 0
_we_disabled = False


class gc_held:
    """``with gc_held(): ...`` - no automatic collection inside the block, one full collection on the way out.

    ``check()`` may be called from inside long work (a progress callback): it ends the hold early once it has
    lasted MAX_HOLD_S. Safe to nest and to use from several threads at once."""

    def __init__(self, collect_after: bool = True):
        self._collect_after = collect_after
        self._held = False
        self._t0 = 0.0

    def __enter__(self):
        global _holders, _we_disabled
        with _lock:
            if _holders == 0:
                _we_disabled = gc.isenabled()
                if _we_disabled:
                    gc.disable()
            _holders += 1
        self._held = True
        self._t0 = time.monotonic()
        return self

    def check(self) -> None:
        if self._held and time.monotonic() - self._t0 > MAX_HOLD_S:
            self.release()

    def release(self) -> None:
        global _holders, _we_disabled
        if not self._held:
            return
        self._held = False
        last = False
        with _lock:
            _holders = max(0, _holders - 1)
            if _holders == 0 and _we_disabled:
                _we_disabled = False
                gc.enable()
                last = True
        if last and self._collect_after:
            try:
                gc.collect()
            except Exception:                   # never let housekeeping break the work
                logger.debug("gc_held: the closing collection failed", exc_info=True)

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False
