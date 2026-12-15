"""Exercise stopped-volume archive/restore and isolated SQLite readback in Compose."""

import subprocess


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True)


def main():
    compose("stop", "backend")
    # Archive and restore stay in the disposable helper container; source volume is unchanged.
    try:
        compose(
            "run",
            "--rm",
            "--no-deps",
            "backend",
            "python",
            "-c",
            "import pathlib,shutil; "
            "root=pathlib.Path('/var/lib/coderisk'); "
            "shutil.make_archive('/tmp/coderisk-data','zip',root); "
            "shutil.unpack_archive('/tmp/coderisk-data.zip','/tmp/coderisk-restore'); "
            "import sqlite3; "
            "db=sqlite3.connect('file:/tmp/coderisk-restore/reviews.sqlite3?mode=ro',uri=True); "
            "assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'; "
            'row=db.execute("SELECT task_json FROM review_tasks WHERE task_id=?",'
            "('d0000000-0000-4000-8000-000000000001',)).fetchone(); "
            "assert row is not None; "
            "import json; assert json.loads(row[0])['status']=='completed'; "
            "assert db.execute('SELECT report_json FROM review_tasks WHERE task_id=?',"
            "('d0000000-0000-4000-8000-000000000001',)).fetchone()[0] is not None; "
            "print('PASS: archive, isolated restore, integrity and task/report readback')",
        )
    finally:
        compose("start", "backend")


if __name__ == "__main__":
    main()
