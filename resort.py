"""Sort a finished run's reels into formats again and re-score it. Uses stored data: no treg calls.

    python3 resort.py 5
"""
import argparse
import os

from igr import report
from igr.pipeline import Run

HERE = os.path.dirname(os.path.abspath(__file__))

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument("run_id", type=int)
p.add_argument("--db", default=os.path.join(HERE, "data", "igr.sqlite"))
p.add_argument("--classifier", default="auto", choices=["auto", "api", "cli"])
a = p.parse_args()

run = Run.reopen(a.db, a.run_id, classifier=a.classifier)
summary = run.resort()
report.print_summary(summary, report.write(run.db, summary, os.path.join(HERE, "runs")))
