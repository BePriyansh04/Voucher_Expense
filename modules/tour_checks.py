"""Check I - TA/DA Policy Verification for tour-voucher lines.

Follows the agent's core rule: a breach the agent can evidence from iERP's own
figures is a FAIL (DISAPPROVE); anything that depends on a fact the agent cannot
see (an HOD approval given offline, a remote location, what "Other" was) is an
uncertainty (SUSPECT). Where the policy itself allows an exception with HOD
permission (higher hotel / travel class), an over-limit claim WITH a written
justification in Expense Remarks is SUSPECT; without one it is a FAIL.
"""

from __future__ import annotations

import re
from typing import Any

from modules.tada_rules import (
    BAND_LABELS,
    TRAVEL_CLASS_RANK,
    TADARules,
    city_category_of,
    designation_band,
    is_local_cab,
    lookup_vehicle_rate,
    travel_class,
)

_PLACEHOLDER_REMARK = "please enter here remarks"


def _month_key(date_s: str) -> str:
    """"04-Dec-2026" -> "Dec-2026", matching the keys tour_processor builds."""
    parts = (date_s or "").strip().split("-")
    return "-".join(parts[1:]) if len(parts) >= 3 else (date_s or "").strip()


def _inr(x: float) -> str:
    return f"INR {x:,.2f}"


def _justification(tour: dict[str, Any]) -> str:
    text = (tour.get("expense_remarks") or "").strip()
    return "" if not text or text.lower().startswith(_PLACEHOLDER_REMARK) else text


def check_tada(line: Any, tada: TADARules | None):
    """Return a CategoryCheck for one normalized tour line ("N/A" for cash lines)."""
    from modules.voucher_validator import CategoryCheck

    tour: dict[str, Any] = getattr(line, "tour", None) or {}
    if not tour:
        return CategoryCheck(status="N/A")
    if tada is None:
        return CategoryCheck(status="SUSPECT", uncertainties=["TA/DA rules not loaded; tour limits not checked."])

    issues: list[str] = []
    unsure: list[str] = []
    comp = tour.get("component", "")
    amount = float(line.amount_including_tax or 0.0)
    tol = tada.s("amount_tolerance")
    designation = tour.get("designation", "")
    band = designation_band(designation)
    label = BAND_LABELS.get(band or "", designation or "unknown designation")
    city = (tour.get("city_type") or "").upper()
    date = tour.get("visit_date", "")
    why = _justification(tour)
    hours = tour.get("tour_hours")
    short_tour = hours is not None and hours < tada.s("full_day_min_hours")

    def over_limit(msg: str) -> None:
        """Policy allows this only with HOD permission (TADA 5iii **, 6a **)."""
        if why:
            unsure.append(f"{msg} Justification in Expense Remarks: '{why[:120]}'. Verify written HOD approval.")
        else:
            issues.append(f"{msg} No justification in Expense Remarks and no HOD approval recorded.")

    def need_band() -> bool:
        if band is None:
            unsure.append(
                f"Designation '{designation or 'blank'}' is not in the TA/DA table; {comp.replace('_', ' ')} limit not checked."
            )
            return False
        return True

    def need_city() -> bool:
        if city not in ("A", "B", "C"):
            unsure.append(f"City Type not set on the {date} row; per-day limit not checked.")
            return False
        return True

    # City category sanity: declaring a higher category than the named city raises the caps.
    if comp in ("lodging", "daily_allowance", "food") and city in ("A", "B", "C"):
        named = city_category_of(tour.get("to_place"), tada) or city_category_of(tour.get("from_place"), tada)
        if named and city < named:
            unsure.append(
                f"City Type {city} declared on {date}, but the place named is a category {named} city "
                f"(Annexure 1); category {named} limits may apply."
            )

    if comp == "personal_vehicle":
        vehicle = (tour.get("traveling_by") or "").lower()
        if re.search(r"bike|scooter|scooty|motor ?cycle|two ?wheeler|2 ?wheeler", vehicle):
            rate, kind = tada.s("two_wheeler_rate_per_km"), "two-wheeler"
        elif re.search(r"car|four ?wheeler|4 ?wheeler|jeep|suv", vehicle):
            rate, kind = tada.s("four_wheeler_rate_per_km"), "four-wheeler"
        else:
            rate, kind = None, ""
        km = float(tour.get("km") or 0.0)
        from_place = (tour.get("from_place") or "").strip()
        to_place = (tour.get("to_place") or "").strip()
        _rule, master_allowed = lookup_vehicle_rate(from_place, to_place, tour.get("traveling_by"), tada)

        if master_allowed is not None:
            if amount > master_allowed + tol:
                issues.append(
                    f"Personal vehicle claim {_inr(amount)} for {from_place} -> {to_place} "
                    f"({tour.get('traveling_by') or kind}) exceeds Tour Expense Master limit of "
                    f"{_inr(master_allowed)}; only up to the master amount is reimbursable."
                )
            if km > 0 and rate is not None:
                allowed = round(km * rate, 2)
                if amount > allowed + tol:
                    issues.append(
                        f"Personal {kind} claim {_inr(amount)} for {km:g} km exceeds the TADA rate "
                        f"({_inr(rate)}/km = {_inr(allowed)}); only the policy rate is reimbursable."
                    )
        elif rate is None:
            unsure.append(f"Personal vehicle type '{tour.get('traveling_by') or 'blank'}' unclear; per-km rate not checked.")
        elif km <= 0:
            unsure.append(f"Personal vehicle claim of {_inr(amount)} on {date} has no km reading; cannot check the per-km rate.")
        else:
            allowed = round(km * rate, 2)
            if amount > allowed + tol:
                issues.append(
                    f"Personal {kind} claim {_inr(amount)} for {km:g} km exceeds the TADA rate "
                    f"({_inr(rate)}/km = {_inr(allowed)}); only the policy rate is reimbursable."
                )

    elif comp == "company_vehicle":
        unsure.append(
            f"Company/rental vehicle voucher with a travel cost of {_inr(amount)} on {date}: TADA 5ii says "
            "company-vehicle users are not eligible for TA. Confirm what this cost is."
        )

    elif comp == "public_fare":
        by = tour.get("traveling_by") or ""
        cls = travel_class(by)
        if cls and need_band():
            allowed = tada.max_class.get(band, "basic")
            if TRAVEL_CLASS_RANK[cls] > TRAVEL_CLASS_RANK.get(allowed, 0):
                over_limit(f"Travel by '{by}' is above the entitlement of {label} (highest allowed: {allowed}).")
        elif not cls and not is_local_cab(by) and by:
            unsure.append(f"Mode of travel '{by}' on {date} not recognised; travel class entitlement not checked.")

        if not is_local_cab(by) and tada.vehicle_rates:
            from_place = (tour.get("from_place") or "").strip()
            to_place = (tour.get("to_place") or "").strip()
            _rule, master_allowed = lookup_vehicle_rate(from_place, to_place, by, tada)
            if master_allowed is not None:
                if amount > master_allowed + tol:
                    issues.append(
                        f"Vehicle fare {_inr(amount)} for {from_place} -> {to_place} by '{by}' exceeds "
                        f"Tour Expense Master limit of {_inr(master_allowed)}; only up to the master amount is reimbursable."
                    )
            elif from_place and to_place and by:
                unsure.append(
                    f"Route '{from_place} -> {to_place}' by '{by}' on {date} is not listed in Tour Expense Master "
                    "(Vehicle_Rates); verify fare manually."
                )

    elif comp in ("auto_cash", "auto_upi"):
        cap = tada.s("site_auto_max")
        if amount > cap + tol:
            issues.append(f"Auto charges {_inr(amount)} on {date} exceed the limit of {_inr(cap)} (TADA 5iv, check point 4).")
        # Check point 5: auto charged monthly is approved up to Rs 1,000 for
        # the month. Each ride can sit under the per-ride limit and the month
        # still go over, which is the whole point of a monthly cap.
        month_cap = tada.s("monthly_auto_max")
        month = _month_key(date)
        month_total = float((tour.get("per_month_auto") or {}).get(month, 0.0))
        if month_total > month_cap + tol and month_total > amount:
            issues.append(
                f"Auto charges total {_inr(month_total)} for {month} across this voucher, over the monthly "
                f"limit of {_inr(month_cap)} (check point 5)."
            )

    elif comp == "lodging":
        if short_tour:
            issues.append(
                f"Lodging {_inr(amount)} claimed for a tour of {hours:g} hours; TADA 6 allows lodging only for tours over 24 hours."
            )
        if not tour.get("night_halt"):
            unsure.append(f"Lodging claimed on {date} but 'Night Halt' is not ticked on that row.")
        if need_band() and need_city():
            cap = tada.lodging.get(band, {}).get(city)
            if cap is not None:
                day_total = float((tour.get("per_date") or {}).get(date, {}).get("lodging", amount))
                limit = round(cap * (1 + tada.s("lodging_gst_allowance_pct") / 100), 2)
                if day_total > limit + tol:
                    over_limit(
                        f"Lodging {_inr(day_total)} on {date} exceeds the limit for {label} in a category {city} city "
                        f"({_inr(cap)} + {tada.s('lodging_gst_allowance_pct'):g}% GST = {_inr(limit)})."
                    )

    elif comp in ("daily_allowance", "food"):
        day = (tour.get("per_date") or {}).get(date, {})
        da_day, food_day = float(day.get("daily_allowance", 0.0)), float(day.get("food", 0.0))
        if comp == "food" and da_day > 0:
            issues.append(
                f"Food expenses {_inr(food_day)} claimed on {date} on top of DA {_inr(da_day)}; "
                "TADA 6a allows no meal expenses over and above the DA."
            )
        if need_band() and need_city():
            cap = tada.da.get(band, {}).get(city)
            if cap is not None:
                if short_tour:
                    cap = round(cap / 2, 2)
                basis = "half DA (tour under 24 hours)" if short_tour else "DA per day"
                day_total = da_day + food_day
                if day_total > cap + tol:
                    over_limit(
                        f"DA + food on {date} = {_inr(day_total)} exceeds the {basis} for {label} in a "
                        f"category {city} city ({_inr(cap)})."
                    )

    elif comp == "other":
        text = f"{why} {tour.get('supporting_doc_remark', '')}".lower()
        if not re.search(r"\b(toll|fastag|parking)\b", text):
            unsure.append(
                f"Other expenses {_inr(amount)} on {date}: TADA covers toll for personal vehicles; meals, water "
                "etc. are not payable over the DA. Confirm what this is."
            )

    elif comp == "unknown":
        unsure.append("No tour amounts could be read from the voucher; check it in iERP.")

    status = "FAIL" if issues else ("SUSPECT" if unsure else "PASS")
    return CategoryCheck(status=status, issues=issues, uncertainties=unsure)
