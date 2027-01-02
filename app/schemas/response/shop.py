"""
Response Pydantic schemas for the shop home and its admin management.
"""
from typing import List, Optional

from pydantic import BaseModel

from .product import Product, ProductCategory


class ShopBanner(BaseModel):
    id: str
    title: Optional[str] = None
    image_url: str
    mobile_image_url: Optional[str] = None
    link_url: Optional[str] = None
    ends_at: Optional[str] = None


class ShopOffer(BaseModel):
    """An advertised product coupon. `summary` is the headline, e.g. '10% OFF up to ₹100'."""
    code: str
    title: Optional[str] = None
    summary: str
    subtitle: Optional[str] = None
    min_order_amount: Optional[float] = None
    valid_until: Optional[str] = None


class ShopCollection(BaseModel):
    id: str
    title: str
    subtitle: Optional[str] = None
    slug: str
    kind: str
    image_url: Optional[str] = None
    ends_at: Optional[str] = None
    products: List[Product]


class ShopHomeResponse(BaseModel):
    """Everything the shop's landing page shows, filtered for the caller. Empty lists mean hide the block."""
    success: bool = True
    banners: List[ShopBanner]
    offers: List[ShopOffer]
    categories: List[ProductCategory]
    collections: List[ShopCollection]


class AdminProductCategory(BaseModel):
    id: str
    name: str
    slug: str
    image_url: Optional[str] = None
    sort_order: int
    is_active: bool
    product_count: int
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class AdminProductCategoryListResponse(BaseModel):
    success: bool = True
    categories: List[AdminProductCategory]


class AdminProductCategoryResponse(BaseModel):
    success: bool = True
    category: AdminProductCategory


class AdminCollectionItem(BaseModel):
    product_id: str
    sort_order: int
    name: str
    image_url: Optional[str] = None
    is_active: bool
    stock_quantity: int


class AdminProductCollection(BaseModel):
    id: str
    title: str
    subtitle: Optional[str] = None
    slug: str
    kind: str
    image_url: Optional[str] = None
    audience: str
    sort_order: int
    is_active: bool
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    discount_percent: Optional[float] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    items: List[AdminCollectionItem]


class AdminProductCollectionListResponse(BaseModel):
    success: bool = True
    collections: List[AdminProductCollection]


class AdminProductCollectionResponse(BaseModel):
    success: bool = True
    collection: AdminProductCollection


class ShopDeleteResponse(BaseModel):
    success: bool = True
    message: str
