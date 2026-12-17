"""Run a standalone direct HFSS worker: python -m hfss_direct_worker --config ..."""
import argparse
import json
import os
from pathlib import Path
import sys

from . import PROTOCOL
from .server import ServiceConfig, WorkerServer
from hfss_executor.storage import StoreError, write_json


def main(argv=None):
    parser = argparse.ArgumentParser(description="Standalone direct HFSS worker")
    parser.add_argument("--config", required=True)
    parser.add_argument("--ready-file", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8", errors="replace")
    try:
        config = ServiceConfig.load(args.config)
        with WorkerServer(config, log=lambda msg: print(msg, file=sys.stderr, flush=True)) as server:
            server.start_maintenance()
            ready = {"protocol": PROTOCOL, "worker_id": config.worker_id, "host": config.host,
                     "port": server.server_address[1], "pid": os.getpid()}
            if args.ready_file:
                write_json(Path(args.ready_file), ready)
            print(json.dumps(ready), flush=True)
            try:
                server.serve_forever(poll_interval=.2)
            except KeyboardInterrupt:
                pass
        return 0
    except (OSError, ValueError, TypeError, StoreError) as error:
        print("worker startup failed: %s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
