"""Load the optional transport SDK only when a server is requested."""


def create_mcp_server(*args, **kwargs):
    from .server import create_mcp_server as create
    return create(*args, **kwargs)
