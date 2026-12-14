"""JupyterLab server extension for the Clowder v1/v2 data sync panel."""


def _jupyter_server_extension_points():
    return [{"module": "jupyterlab_clowder"}]


def _load_jupyter_server_extension(server_app):
    """Register the Clowder API handlers without touching external servers at startup."""
    from .handlers import setup_handlers

    setup_handlers(server_app)
    server_app.log.info("jupyterlab_clowder server extension loaded.")
