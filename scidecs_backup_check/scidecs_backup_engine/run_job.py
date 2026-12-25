# -*- coding: utf-8 -*-
"""Entry point of the backup process: ``python run_job.py <job folder>``, with the job as JSON on stdin.

Secrets travel on stdin only: never on the command line and never in the job folder.
"""
import os
import sys

if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    # Only this package may be imported from the module folder, and only after everything else.
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
    sys.path.append(os.path.dirname(here))
    from scidecs_backup_engine.job import main
    sys.exit(main(sys.argv[1]))
