"""
Request schemas for RM endpoints
"""
from pydantic import BaseModel, Field, UUID4
from typing import Optional, List

from .base import IndianMobile, PartialUpdateModel


class RMProfileUpdate(PartialUpdateModel):
    """Update RM profile. Profile fields (name, phone, email, is_active) update profiles table.
    RM-specific fields update rm_profiles table."""
    # Profile table fields (will be routed to profiles table)
    full_name: Optional[str] = Field(None, min_length=2, max_length=255, description="Updates profiles.full_name")
    phone: IndianMobile = Field(None, description="Updates profiles.phone (stored E.164)")
    email: Optional[str] = Field(None, description="Updates profiles.email")
    is_active: Optional[bool] = Field(None, description="Updates profiles.is_active")
    
    # RM-specific fields (will be routed to rm_profiles table)
    # NOTE: employee_id is system-generated and immutable (not updatable here).
    assigned_territories: Optional[List[str]] = Field(None, description="Updates rm_profiles.assigned_territories")
    joining_date: Optional[str] = Field(None, description="Updates rm_profiles.joining_date - ISO date string (YYYY-MM-DD)")
    manager_notes: Optional[str] = Field(None, description="Updates rm_profiles.manager_notes")


class RMSalonReassign(BaseModel):
    """Move all of an RM's salons to another active RM (admin)."""
    to_rm_id: UUID4 = Field(..., description="Active RM who takes over the salons")
