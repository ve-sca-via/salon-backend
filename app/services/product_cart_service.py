import logging
from typing import Dict, Any, Optional
from fastapi import HTTPException, status
from supabase import Client

from app.services.product_service import apply_flash_deals, is_b2b_role, effective_unit_price
from app.core.database import db_exec

logger = logging.getLogger(__name__)

class ProductCartService:
    def __init__(self, db_client: Client):
        self.db = db_client

    async def get_cart(self, user_id: str, user_role: Optional[str] = None) -> Dict[str, Any]:
        """Get all product cart items for a user"""
        try:
            response = await db_exec(self.db.table("product_cart_items")\
                .select("*, products(*)")\
                .eq("user_id", user_id)\
                .order("created_at"))
            
            items = response.data or []
            await apply_flash_deals(self.db, [i["products"] for i in items if i.get("products")], user_role)
            
            # Transform to match frontend expectations
            processed_items = []
            total_amount = 0.0
            item_count = 0
            
            is_b2b = is_b2b_role(user_role)
            
            for item in items:
                product = item.get("products", {})
                is_active = product.get("is_active", True)

                # Dynamic price selection (shared with the order module)
                price = effective_unit_price(product, user_role)

                mrp = product.get("price") or 0.0

                quantity = item.get("quantity", 1)
                line_total = price * quantity

                # A deactivated product can't actually be bought, so it doesn't
                # count toward the total/count the checkout page charges —
                # mirrors Amazon/Flipkart leaving an unavailable line in the
                # cart (for the customer to remove) without pricing it in.
                if is_active:
                    total_amount += line_total
                    item_count += quantity

                processed_items.append({
                    "id": item.get("id"),
                    "product_id": item.get("product_id"),
                    "name": product.get("name"),
                    "slug": product.get("slug"),
                    "brand": product.get("brand"),
                    "price": price,
                    "mrp": mrp if mrp > price else None,
                    "stock_quantity": product.get("stock_quantity") or 0,
                    "quantity": quantity,
                    "image_url": product.get("image_urls", [None])[0] if product.get("image_urls") else None,
                    "image_urls": product.get("image_urls", []),
                    "total": line_total,
                    "is_b2b_price": is_b2b and product.get('b2b_discount_price') is not None,
                    "is_active": is_active,
                })
                
            return {
                "success": True,
                "items": processed_items,
                "total_amount": total_amount,
                "item_count": item_count
            }
        except Exception as e:
            logger.error(f"Failed to get product cart: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to retrieve cart"
            )

    async def add_to_cart(self, user_id: str, product_id: str, quantity: int = 1) -> Dict[str, Any]:
        """Add a product to the cart or increment quantity"""
        try:
            # 1. Check that the product exists, is still active, and read its available stock
            product_resp = await db_exec(self.db.table("products").select("id, stock_quantity, is_active").eq("id", product_id).maybe_single())
            if not product_resp or not product_resp.data:
                raise HTTPException(status_code=404, detail="Product not found")

            if not product_resp.data.get("is_active", True):
                raise HTTPException(status_code=404, detail="Product is no longer available")

            stock = product_resp.data.get("stock_quantity") or 0

            # 2. Check if already in cart
            existing = await db_exec(self.db.table("product_cart_items")\
                .select("id, quantity")\
                .eq("user_id", user_id)\
                .eq("product_id", product_id))

            # 3. Resulting quantity must not exceed available stock
            if existing.data:
                new_qty = existing.data[0]["quantity"] + quantity
                if new_qty > stock:
                    raise HTTPException(status_code=400, detail="Requested quantity exceeds available stock")
                await db_exec(self.db.table("product_cart_items").update({"quantity": new_qty}).eq("id", existing.data[0]["id"]))
            else:
                if quantity > stock:
                    raise HTTPException(status_code=400, detail="Requested quantity exceeds available stock")
                await db_exec(self.db.table("product_cart_items").insert({
                    "user_id": user_id,
                    "product_id": product_id,
                    "quantity": quantity
                }))
                
            return {"success": True, "message": "Product added to cart"}
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to add to product cart: {e}")
            raise HTTPException(status_code=500, detail="Failed to add product to cart")

    async def update_item(self, user_id: str, item_id: str, quantity: int) -> Dict[str, Any]:
        """Update quantity of an item in the cart"""
        try:
            if quantity <= 0:
                return await self.remove_item(user_id, item_id)

            # Resolve the cart item (and its product) so we can validate stock
            item_resp = await db_exec(self.db.table("product_cart_items")\
                .select("id, product_id")\
                .eq("id", item_id)\
                .eq("user_id", user_id)\
                .maybe_single())
            if not item_resp or not item_resp.data:
                raise HTTPException(status_code=404, detail="Cart item not found")

            product_resp = await db_exec(self.db.table("products")\
                .select("stock_quantity, is_active")\
                .eq("id", item_resp.data["product_id"])\
                .maybe_single())
            product_data = product_resp.data if (product_resp and product_resp.data) else {}
            if not product_data.get("is_active", True):
                raise HTTPException(status_code=404, detail="Product is no longer available")
            stock = product_data.get("stock_quantity") or 0
            if quantity > stock:
                raise HTTPException(status_code=400, detail="Requested quantity exceeds available stock")

            response = await db_exec(self.db.table("product_cart_items").update({"quantity": quantity})\
                .eq("id", item_id)\
                .eq("user_id", user_id))

            if not response.data:
                raise HTTPException(status_code=404, detail="Cart item not found")

            return {"success": True, "message": "Cart updated"}
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to update product cart item: {e}")
            raise HTTPException(status_code=500, detail="Failed to update cart item")

    async def remove_item(self, user_id: str, item_id: str) -> Dict[str, Any]:
        """Remove an item from the cart"""
        try:
            await db_exec(self.db.table("product_cart_items").delete().eq("id", item_id).eq("user_id", user_id))
            return {"success": True, "message": "Item removed"}
        except Exception as e:
            logger.error(f"Failed to remove from product cart: {e}")
            raise HTTPException(status_code=500, detail="Failed to remove item from cart")

    async def clear_cart(self, user_id: str) -> Dict[str, Any]:
        """Clear the entire cart for a user"""
        try:
            await db_exec(self.db.table("product_cart_items").delete().eq("user_id", user_id))
            return {"success": True, "message": "Cart cleared"}
        except Exception as e:
            logger.error(f"Failed to clear product cart: {e}")
            raise HTTPException(status_code=500, detail="Failed to clear cart")
