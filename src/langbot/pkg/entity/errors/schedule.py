"""Scheduled task errors shared by storage and the API."""


class ScheduleChanged(ValueError):
    """An editor or another scheduler operation advanced the task version."""

    code = 'config_conflict'
    status_code = 409
