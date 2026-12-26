"""Compatibility entry points for the optional web dashboard."""
from .api import make_api_server, serve_api


def make_radar_server(workdir, host="127.0.0.1", port=18890, *, control=None):
    return make_api_server(workdir, host, port, control=control)


def serve_radar(workdir, port=18890, *, open_browser=False):
    serve_api(workdir, port, open_browser=open_browser)
