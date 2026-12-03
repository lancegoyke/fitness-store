from django import template

from ..connector.oauth.access import connector_enabled

register = template.Library()


@register.simple_tag
def mcp_connector_enabled():
    """Whether the MCP connector is on (gates the Connected apps link, #754)."""
    return connector_enabled()
