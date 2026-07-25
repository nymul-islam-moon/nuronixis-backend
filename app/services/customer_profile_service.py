"""Customer Profile Service - End-Customer Profile Management.

Encapsulates:
- List end-customer profiles (Messenger PSIDs)
- Reset profile (trust score, mute status)
- Update trust score

Note: CustomerProfile is distinct from Customer.
- Customer = business seller
- CustomerProfile = end-consumer (Messenger user)
"""

from sqlalchemy.orm import Session
from typing import List, Dict, Any, Optional
from uuid import UUID
from decimal import Decimal

from app import models
from app.services.base_service import BaseService


class CustomerProfileService(BaseService):
    """Manages end-customer profiles (Messenger users)."""

    def list_profiles(
        self,
        customer_id: UUID,
        skip: int = 0,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """List all end-customers (by Messenger PSID) for a business.

        Args:
            customer_id: Business customer UUID
            skip: Pagination offset
            limit: Max results

        Returns:
            List of profile dicts
        """
        self.log_info(
            f"Listing profiles",
            extra={"customer_id": str(customer_id), "skip": skip, "limit": limit}
        )

        profiles = (
            self.db.query(models.CustomerProfile)
            .filter(models.CustomerProfile.customer_id == customer_id)
            .order_by(models.CustomerProfile.created_at.desc())
            .offset(skip)
            .limit(limit)
            .all()
        )

        return [self._serialize_profile(p) for p in profiles]

    def get_by_psid(
        self,
        psid: str,
        customer_id: UUID
    ) -> Optional[Dict[str, Any]]:
        """Get profile by Messenger PSID.

        Args:
            psid: Messenger PSID
            customer_id: Business customer UUID

        Returns:
            Profile dict or None
        """
        profile = self.db.query(models.CustomerProfile).filter(
            models.CustomerProfile.psid == psid,
            models.CustomerProfile.customer_id == customer_id
        ).first()

        if not profile:
            return None

        return self._serialize_profile(profile)

    def reset_profile(
        self,
        profile_id: UUID,
        customer_id: UUID
    ) -> Dict[str, Any]:
        """Reset profile to fresh state.

        Sets:
        - trust_score = 0
        - bot_enabled = True
        - name, phone, address = None

        Args:
            profile_id: Profile ID
            customer_id: Business customer UUID

        Returns:
            Updated profile dict
        """
        profile = self.db.query(models.CustomerProfile).filter(
            models.CustomerProfile.id == profile_id,
            models.CustomerProfile.customer_id == customer_id
        ).first()

        if not profile:
            self.log_warning(f"Profile not found", extra={"profile_id": profile_id})
            return None

        self.log_info(f"Resetting profile", extra={"profile_id": profile_id})

        profile.trust_score = Decimal("0")
        profile.bot_enabled = True
        profile.name = None
        profile.phone = None
        profile.address = None

        self.db.commit()

        return self._serialize_profile(profile)

    def update_trust_score(
        self,
        profile_id: UUID,
        delta: Decimal
    ) -> Decimal:
        """Update trust score by delta.

        Args:
            profile_id: Profile ID
            delta: Amount to add (positive or negative)

        Returns:
            New trust score
        """
        profile = self.db.query(models.CustomerProfile).filter(
            models.CustomerProfile.id == profile_id
        ).first()

        if not profile:
            self.log_warning(f"Profile not found", extra={"profile_id": profile_id})
            return None

        old_score = profile.trust_score
        profile.trust_score = max(min(old_score + delta, Decimal("10")), Decimal("-10"))
        self.db.commit()

        self.log_info(
            f"Trust score updated",
            extra={"profile_id": profile_id, "old": float(old_score), "new": float(profile.trust_score)}
        )

        return profile.trust_score

    def mute_profile(self, profile_id: UUID) -> Dict[str, Any]:
        """Mute profile (disable bot).

        Args:
            profile_id: Profile ID

        Returns:
            Updated profile dict
        """
        profile = self.db.query(models.CustomerProfile).filter(
            models.CustomerProfile.id == profile_id
        ).first()

        if not profile:
            return None

        profile.bot_enabled = False
        self.db.commit()

        self.log_info(f"Profile muted", extra={"profile_id": profile_id})

        return self._serialize_profile(profile)

    def unmute_profile(self, profile_id: UUID) -> Dict[str, Any]:
        """Unmute profile (enable bot).

        Args:
            profile_id: Profile ID

        Returns:
            Updated profile dict
        """
        profile = self.db.query(models.CustomerProfile).filter(
            models.CustomerProfile.id == profile_id
        ).first()

        if not profile:
            return None

        profile.bot_enabled = True
        self.db.commit()

        self.log_info(f"Profile unmuted", extra={"profile_id": profile_id})

        return self._serialize_profile(profile)

    # ========== PRIVATE HELPERS ==========

    def _serialize_profile(self, profile: models.CustomerProfile) -> Dict[str, Any]:
        """Convert profile ORM object to dict."""
        return {
            "id": profile.id,
            "customer_id": str(profile.customer_id),
            "psid": profile.psid,
            "bot_enabled": profile.bot_enabled,
            "trust_score": float(profile.trust_score) if profile.trust_score else 0.0,
            "name": profile.name,
            "phone": profile.phone,
            "address": profile.address,
            "created_at": profile.created_at.isoformat() if profile.created_at else None,
        }
