def _disable_core_dumps() -> None:
    """Keep a crashed pipeline process from writing a core file as large as its memory."""
    try:
        import resource
    except ImportError:  # Native Windows development has no resource limits module.
        return
    # Child processes inherit the limit, so this covers the execution pool as well.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def run() -> None:
    _disable_core_dumps()

    from services.task_worker.celery_app import celery_app

    from src.utils.worker_id import initialize_worker_id

    import config

    worker_id = initialize_worker_id()
    # STOP/KILL use Celery remote control through the orchestrator.  Keeping the
    # control queue out of this one-slot worker prevents a queued control task
    # from competing with a long-running pipeline task.
    queues = f"{config.CELERY.CELERY_TASKS_QUEUE},{config.CELERY.CELERY_DEPS_QUEUE}"
    celery_app.worker_main([
        "worker",
        "--hostname",
        worker_id,
        "-Q",
        queues,
    ])


if __name__ == "__main__":
    run()
