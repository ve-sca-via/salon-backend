"""
Response Pydantic schemas for Product endpoints
Defines response contracts for product API
"""
from pydantic import BaseModel, Field
from typing import Optional, List


# =====================================================
# PRODUCT RESPONSE SCHEMAS
# =====================================================

class BestOffer(BaseModel):
    """The advertised coupon that takes the most off one unit, and what checkout would charge."""
    code: str
    final_price: float


class Product(BaseModel):
    """
    A product as the shop shows it, priced for the caller. For B2B callers
    `discount_price`/`discount_percentage` hold the wholesale values and the
    retail sale price moves to `original_discount_price`. Anonymous callers
    get the two b2b_* fields as null.
    """
    id: str
    name: str
    slug: str
    description: Optional[str] = None
    short_description: Optional[str] = None
    price: float
    discount_price: Optional[float] = None
    discount_percentage: Optional[float] = None
    sku: Optional[str] = None
    category: str
    brand: Optional[str] = None
    image_urls: List[str] = []
    stock_quantity: int = 0
    is_active: bool = True
    is_featured: bool = False
    tags: Optional[List[str]] = None
    weight: Optional[str] = None
    badge_label: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    b2b_discount_price: Optional[float] = None
    b2b_discount_percentage: Optional[float] = None
    is_b2b_price: bool = False
    original_discount_price: Optional[float] = None
    best_offer: Optional[BestOffer] = None
    flash_ends_at: Optional[str] = Field(
        None, description="Set while a flash deal lowers `discount_price`; the price goes back up at this time"
    )


class ProductResponse(BaseModel):
    """Single product response"""
    success: bool = True
    product: Product


class ProductListResponse(BaseModel):
    """Product list response with pagination"""
    success: bool = True
    products: List[Product]
    count: int
    offset: int = 0
    limit: int = 50
    total: Optional[int] = None


class ProductCategory(BaseModel):
    name: str
    slug: str
    image_url: Optional[str] = None
    product_count: int


class ProductCategoriesResponse(BaseModel):
    success: bool = True
    categories: List[str] = Field(description="Category names in admin order (kept for older clients)")
    items: List[ProductCategory]


class FacetCount(BaseModel):
    name: str
    count: int


class CategoryFacet(FacetCount):
    slug: str
    image_url: Optional[str] = None


class ProductFacetsResponse(BaseModel):
    """Each facet is counted with every current filter except its own."""
    success: bool = True
    brands: List[FacetCount]
    categories: List[CategoryFacet]
    price_min: Optional[float] = None
    price_max: Optional[float] = None


class ProductOperationResponse(BaseModel):
    """Generic product operation response"""
    success: bool = True
    message: str
    product: Optional[dict] = None


class ProductDeleteResponse(BaseModel):
    """Product deletion response"""
    success: bool = True
    message: str
    product_id: str


# =====================================================
# PRODUCT CART RESPONSE SCHEMAS
# =====================================================

class ProductCartItem(BaseModel):
    """A single processed product-cart line item."""
    id: str
    product_id: str
    name: Optional[str] = None
    slug: Optional[str] = None
    brand: Optional[str] = None
    price: float
    mrp: Optional[float] = Field(None, description="Base price, only when it is above `price`")
    stock_quantity: int = 0
    quantity: int
    image_url: Optional[str] = None
    image_urls: List[str] = []
    total: float
    is_b2b_price: bool = False
    is_active: bool = True


class ProductCartResponse(BaseModel):
    """Full product cart with computed totals."""
    success: bool = True
    items: List[ProductCartItem]
    total_amount: float
    item_count: int


class ProductCartOperationResponse(BaseModel):
    """Generic add/update/remove/clear acknowledgement."""
    success: bool = True
    message: str
