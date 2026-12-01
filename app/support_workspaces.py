"""Compatibility router for Support Staff workspace links.

The operational workspaces are implemented by the same routers used by School
Admin: facilities_management, inventory_management, transport_management and
health_welfare_management. This module intentionally registers no duplicate
pages or tables; permissions are enforced by those shared module routers.
"""
from fastapi import APIRouter

router = APIRouter()
