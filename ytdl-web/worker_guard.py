"""Hold the server's temp-root lock until the download worker has stopped."""

import os
import select
import signal
import subprocess
import sys


def main():
    # Only the guard inherits the root lock and server's liveness pipe. The worker
    # and FFmpeg share a separate process group, so the guard can kill both.
    worker = subprocess.Popen([sys.executable, *sys.argv[1:]], stdin=subprocess.DEVNULL,
                              start_new_session=True, close_fds=True)
    result = 1
    try:
        while (status := worker.poll()) is None:
            # The server never writes to stdin; readiness means it closed the pipe
            # (cancellation or death). Poll also notices normal worker completion.
            if select.select([sys.stdin], [], [], 0.05)[0]:
                break
        else:
            result = status
    finally:
        try:
            os.killpg(worker.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        worker.wait()
    return result


if __name__ == "__main__":
    sys.exit(main())
