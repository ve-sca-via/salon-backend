"""
Admin API Router - Modular Sub-Routers
Combines all admin sub-routers into a single admin router
"""
from fastapi import APIRouter, Depends
from app.core.auth import require_admin
from .dashboard import router as dashboard_router
from .vendor_requests import router as vendor_requests_router
from .config import router as config_router
from .rms import router as rms_router
from .users import router as users_router
from .salons import router as salons_router
from .bookings import router as bookings_router
from .service_categories import router as service_categories_router
from .service_subcategories import router as service_subcategories_router
from .product_orders import router as product_orders_router
from .coupons import router as coupons_router
from .inventory import router as inventory_router

# Create the main admin router
router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

# Include all sub-routers with their prefixes
router.include_router(dashboard_router, prefix="", tags=["admin-dashboard"])
router.include_router(vendor_requests_router, prefix="/vendor-requests", tags=["admin-vendor-requests"])
router.include_router(config_router, prefix="/config", tags=["admin-config"])
router.include_router(rms_router, prefix="/rms", tags=["admin-rms"])
router.include_router(users_router, prefix="/users", tags=["admin-users"])
router.include_router(salons_router, prefix="/salons", tags=["admin-salons"])
router.include_router(bookings_router, prefix="/bookings", tags=["admin-bookings"])
# Subcategories first: GET /all-subcategories must match before GET /{category_id}
router.include_router(service_subcategories_router, prefix="/service-categories", tags=["admin-service-subcategories"])
router.include_router(service_categories_router, prefix="/service-categories", tags=["admin-service-categories"])
router.include_router(product_orders_router, prefix="/product-orders", tags=["admin-product-orders"])
router.include_router(coupons_router, prefix="/coupons", tags=["admin-coupons"])
router.include_router(inventory_router, prefix="/inventory", tags=["admin-inventory"])