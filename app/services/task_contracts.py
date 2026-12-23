"""Historical schedule links kept separate from canonical task IDs."""


def agent_task_url(task_id: int) -> str:
    """Keep schedule IDs out of the canonical card namespace."""
    if type(task_id) is not int or task_id <= 0:
        return "/web/tasks"
    return f"/web/tasks/legacy/agent/{task_id}"
