"""Find senders with at least the requested number of distinct recipients in PostgreSQL."""

if __package__:
    from .detect_chains_postgresql import execute_read_queries
    from .detect_fanout import fanout_main, run_fanout
    from .import_postgresql import load_connection_settings
    from .validate_dataset import DEFAULT_SIZE, PROJECT_ROOT
else:
    from detect_chains_postgresql import execute_read_queries
    from detect_fanout import fanout_main, run_fanout
    from import_postgresql import load_connection_settings
    from validate_dataset import DEFAULT_SIZE, PROJECT_ROOT


def _execute(project_root, thresholds):
    query = (project_root / "database/postgresql/queries/detect_fanout.sql").read_text(encoding="utf-8")
    return execute_read_queries(load_connection_settings(project_root / ".env"), (
        (threshold, query, {"threshold": threshold}, f"fan-out threshold {threshold}")
        for threshold in thresholds
    ))


def detect_fanout(size=DEFAULT_SIZE, threshold=None, all_groups=False, project_root=PROJECT_ROOT):
    return run_fanout(size, threshold, all_groups, project_root, engine="PostgreSQL",
                      execute=_execute, timed_operations="execute and fetchall")


def main():
    fanout_main(__doc__, detect_fanout, PROJECT_ROOT, "PostgreSQL")


if __name__ == "__main__":
    main()
