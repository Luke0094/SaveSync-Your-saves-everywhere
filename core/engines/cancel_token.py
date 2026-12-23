"""SaveSync - the token a caller holds to stop a long search right now (see CancelToken).

In a module of its own, with nothing to import: the save editor makes one for every save it opens, on the GUI
thread, and it used to come from core.engines.wolf_lz4 - which loads numpy and numba to do so. The first save
opened in a session then held the window for as long as those took to load (a second with the files in the
system's cache, several on a cold disk), with the "please wait" sheet already up and its count standing at 0.
"""


class CancelToken:
    """Lets a caller stop an in-progress search RIGHT NOW, from any thread —
    not just at its next scheduled check.

    *progress* returning False is the normal way to ask a search to stop,
    but it is only ever consulted between rounds: a Pool that is midway
    through handing a round's tasks to its workers does not notice that
    flag until every one of them returns, which on a slow chunk can be a
    long wait in its own right — long enough that a person clicking Cancel
    sees nothing happen for a while, or (worse) sees the dialog close while
    the search silently keeps running and burning every core in the
    background. Calling ``cancel()`` here instead terminates the Pool
    directly, which unblocks that wait immediately: multiprocessing.Pool's
    own methods are safe to call from a different thread than the one
    running the search, which is exactly the situation a UI Cancel button
    is in.

    Optional everywhere it is accepted (``find_seed``, ``crypt.wolf_lz4``'s
    ``loads``/``WolfLZ4Values.load``, ``WolfLZ4Format``) — nothing changes
    for a caller that never creates one.
    """

    def __init__(self):
        self._pool = None
        self.cancelled = False

    def _register(self, pool) -> None:
        self._pool = pool

    def _unregister(self) -> None:
        self._pool = None

    def cancel(self) -> None:
        self.cancelled = True
        pool = self._pool
        if pool is not None:
            try:
                pool.terminate()
            except Exception:
                pass
