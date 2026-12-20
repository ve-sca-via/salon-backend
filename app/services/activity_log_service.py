"""
Activity Log Service - Track critical admin actions and system events
Simple implementation for audit trail on dashboard
"""
import logging
from typing import Optional, Dict, Any, List
from fastapi import HTTPException
from app.core.database import db_exec, get_db

logger = logging.getLogger(__name__)

# Auth login events are excluded from the admin dashboard feed (too noisy).
DASHBOARD_EXCLUDED_ACTIONS = ("phone_login", "email_login")


class ActivityLogService:
    """Service for logging and retrieving user/system activities"""
    
    @staticmethod
    async def log(
        user_id: Optional[str],
        action: str,
        entity_type: Optional[str] = None,
        entity_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        ip_address: Optional[str] = None
    ) -> bool:
        """
        Log an activity/action
        
        Args:
            user_id: ID of user performing action (None for system actions)
            action: Action identifier (e.g., 'salon_approved', 'payment_confirmed')
            entity_type: Type of entity affected (e.g., 'salon', 'booking', 'user')
            entity_id: ID of affected entity
            details: Additional metadata as JSON
            ip_address: IP address of user (optional)
            
        Returns:
            bool: True if logged successfully
        """
        try:
            db = get_db()
            
            log_data = {
                "user_id": user_id,
                "action": action,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "details": details,
                "ip_address": ip_address
            }
            
            logger.info(f"Attempting to log activity: {action} by {user_id or 'system'}, entity: {entity_type}/{entity_id}")
            response = await db_exec(db.table("activity_logs").insert(log_data))
            logger.info(f"Activity logged successfully: {action} (response: {len(response.data) if response.data else 0} rows)")
            return True
            
        except Exception as e:
            # Don't fail the main operation if logging fails
            logger.error(f"Failed to log activity '{action}': {type(e).__name__}: {str(e)}")
            logger.error(f"Data attempted: user_id={user_id}, entity={entity_type}/{entity_id}")
            return False
    
    @staticmethod
    async def get_recent(
        limit: int = 10,
        exclude_actions: Optional[tuple] = None,
    ) -> List[Dict[str, Any]]:
        """
        Get recent activity logs
        
        Args:
            limit: Number of recent logs to fetch
            exclude_actions: Action names to omit (e.g. login noise on dashboard)
            
        Returns:
            List of activity log entries with user details

        Raises:
            HTTPException 500 if the query fails, so the dashboard can tell a
            failure from "no activity"
        """
        try:
            db = get_db()
            
            query = db.table("activity_logs").select(
                "*, profiles(full_name, email)"
            )
            if exclude_actions:
                query = query.not_.in_("action", list(exclude_actions))
            response = await db_exec(query.order("created_at", desc=True).limit(limit))
            
            return response.data or []
            
        except Exception as e:
            logger.error(f"Failed to fetch activity logs: {str(e)}")
            raise HTTPException(status_code=500, detail="Failed to fetch recent activity")
    
    @staticmethod
    async def get_by_entity(
        entity_type: str,
        entity_id: str,
        limit: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Get activity logs for a specific entity (e.g., all actions on a salon)
        
        Args:
            entity_type: Type of entity
            entity_id: ID of entity
            limit: Max number of logs
            
        Returns:
            List of activity logs
        """
        try:
            db = get_db()
            
            response = await db_exec(db.table("activity_logs").select(
                "*, profiles(full_name, email)"
            ).eq("entity_type", entity_type).eq(
                "entity_id", entity_id
            ).order("created_at", desc=True).limit(limit))
            
            return response.data or []
            
        except Exception as e:
            logger.error(f"Failed to fetch entity activity logs: {str(e)}")
            return []


# Convenience functions for common actions
class ActivityLogger:
    """High-level helper for logging specific actions"""
    
    @staticmethod
    async def salon_approved(user_id: str, salon_id: str, salon_name: str):
        """Log salon approval"""
        await ActivityLogService.log(
            user_id=user_id,
            action="salon_approved",
            entity_type="salon",
            entity_id=salon_id,
            details={"salon_name": salon_name}
        )
    
    @staticmethod
    async def salon_rejected(user_id: str, salon_id: str, salon_name: str, reason: str):
        """Log salon rejection"""
        await ActivityLogService.log(
            user_id=user_id,
            action="salon_rejected",
            entity_type="salon",
            entity_id=salon_id,
            details={"salon_name": salon_name, "reason": reason}
        )
    
    @staticmethod
    async def payment_confirmed(user_id: Optional[str], payment_id: str, amount: float, salon_id: str):
        """Log payment confirmation"""
        await ActivityLogService.log(
            user_id=user_id,
            action="payment_confirmed",
            entity_type="payment",
            entity_id=payment_id,
            details={"amount": amount, "salon_id": salon_id}
        )
    
    @staticmethod
    async def user_created(admin_id: str, new_user_id: str, role: str, email: str):
        """Log user creation"""
        await ActivityLogService.log(
            user_id=admin_id,
            action="user_created",
            entity_type="user",
            entity_id=new_user_id,
            details={"role": role, "email": email}
        )
    
    @staticmethod
    async def config_updated(user_id: str, config_key: str, old_value: Any, new_value: Any):
        """Log config changes"""
        await ActivityLogService.log(
            user_id=user_id,
            action="config_updated",
            entity_type="config",
            entity_id=config_key,
            details={"old_value": old_value, "new_value": new_value}
        )
    
    @staticmethod
    async def rm_assigned(admin_id: str, salon_id: str, rm_id: str, salon_name: str, rm_name: str):
        """Log RM assignment to salon"""
        await ActivityLogService.log(
            user_id=admin_id,
            action="rm_assigned",
            entity_type="salon",
            entity_id=salon_id,
            details={"salon_name": salon_name, "rm_id": rm_id, "rm_name": rm_name}
        )
    
    @staticmethod
    async def vendor_request_created(rm_id: str, request_id: str, business_name: str, business_type: str):
        """Log vendor request creation"""
        await ActivityLogService.log(
            user_id=rm_id,
            action="vendor_request_created",
            entity_type="vendor_request",
            entity_id=request_id,
            details={"business_name": business_name, "business_type": business_type}
        )
    
    @staticmethod
    async def vendor_request_submitted(rm_id: str, request_id: str, business_name: str):
        """Log vendor request submission for approval"""
        await ActivityLogService.log(
            user_id=rm_id,
            action="vendor_request_submitted",
            entity_type="vendor_request",
            entity_id=request_id,
            details={"business_name": business_name}
        )
    
    @staticmethod
    async def log(user_id: Optional[str], action: str, entity_type: Optional[str] = None, 
                  entity_id: Optional[str] = None, details: Optional[Dict[str, Any]] = None):
        """Generic activity log method"""
        await ActivityLogService.log(
            user_id=user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details
        )
