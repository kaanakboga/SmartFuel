from decimal import Decimal

from django.db import models
from django.shortcuts import redirect, render

from .models import ComplianceHistory, Fuel, Ship, VoyageLeg, ZERO, q


def _refresh_compliance_history():
    return ComplianceHistory.sync_from_voyage_legs()


def _fleet_queryset():
    _refresh_compliance_history()
    return Ship.objects.all().prefetch_related("compliance_history").order_by("name")


def _voyage_leg_queryset():
    return (
        VoyageLeg.objects.select_related("ship", "departure_port", "arrival_port")
        .prefetch_related("fuel_items__fuel")
        .order_by("-departure_dt")
    )


def _history_queryset():
    return _refresh_compliance_history()


def index(request):
    return render(request, "index.html")


def login(request):
    return render(request, "login.html")


def forgotpassword(request):
    return render(request, "forgot-password.html")


def register(request):
    return render(request, "register.html")


def tables(request):
    return render(request, "tables.html", {"ships": _fleet_queryset()})


def cards(request):
    return render(request, "cards.html")


def charts(request):
    return render(request, "charts.html")


def buttons(request):
    return render(request, "buttons.html")


def blank(request):
    return render(request, "blank.html")


def error(request):
    return render(request, "404.html")


def utilities_animation(request):
    return render(request, "utilities-animation.html")


def utilities_border(request):
    return render(request, "utilities-border.html")


def utilities_color(request):
    return render(request, "utilities-color.html")


def utilities_other(request):
    return render(request, "utilities-other.html")


def fleet_list(request):
    return render(request, "tables.html", {"ships": _fleet_queryset()})


def add_ship(request):
    if request.method == "POST":
        Ship.objects.create(
            name=(request.POST.get("name") or "").strip(),
            ship_type=(request.POST.get("ship_type") or "").strip(),
            gt=int(request.POST.get("gt") or 0),
            emission_level=Decimal(request.POST.get("emission_level") or "0"),
            compliance_strategy=(request.POST.get("compliance_strategy") or "").strip(),
            has_wind_propulsion=(request.POST.get("has_wind_propulsion") == "on"),
        )
    return redirect("fleet_list")


def voyage_legs_table(request):
    return render(request, "voyage_legs.html", {"legs": _voyage_leg_queryset()})


def voyage_legs_report_table(request):
    return render(request, "voyage_legs_report.html", {"legs": _voyage_leg_queryset()})


def fuels_reference_table(request):
    fuels = Fuel.objects.all().order_by("fuel_group", "fuel_type")
    return render(request, "fuels_reference.html", {"fuels": fuels})


def flex_banking_table(request):
    rows = _history_queryset().filter(banked_balance_tco2e__gt=0)
    return render(request, "flex_banking.html", {"rows": rows})


def flex_borrowing_table(request):
    rows = _history_queryset().filter(models.Q(borrowed_balance_tco2e__gt=0) | models.Q(final_balance_tco2e__lt=0))
    return render(request, "flex_borrowing.html", {"rows": rows})


def flex_pooling_table(request):
    rows = list(_history_queryset())
    selected_ids = request.POST.getlist("selected_history_id")
    selected_rows = [row for row in rows if str(row.id) in selected_ids]

    pool_entries = []
    pool_valid = None
    total_cb = ZERO
    total_eligible_tj = ZERO

    if request.method == "POST":
        total_cb = sum((row.final_balance_tco2e for row in selected_rows), ZERO)
        total_eligible_tj = sum((row.eligible_energy_tj for row in selected_rows), ZERO)
        pool_valid = total_cb >= ZERO and bool(selected_rows)

        reallocated = {row.id: row.final_balance_tco2e for row in selected_rows}
        surpluses = []
        deficits = []
        for row in selected_rows:
            if row.final_balance_tco2e > ZERO:
                surpluses.append({"row": row, "remaining": row.final_balance_tco2e})
            elif row.final_balance_tco2e < ZERO:
                deficits.append({"row": row, "remaining": abs(row.final_balance_tco2e)})

        for deficit in deficits:
            for surplus in surpluses:
                if deficit["remaining"] <= ZERO:
                    break
                if surplus["remaining"] <= ZERO:
                    continue
                transfer = min(deficit["remaining"], surplus["remaining"])
                deficit["remaining"] -= transfer
                surplus["remaining"] -= transfer
                reallocated[deficit["row"].id] += transfer
                reallocated[surplus["row"].id] -= transfer

        pool_valid = pool_valid and all(value >= ZERO for value in reallocated.values())
        for row in selected_rows:
            pooled_final = q(reallocated[row.id], "0.000001")
            pool_entries.append(
                {
                    "row": row,
                    "pool_adjustment_tco2e": q(pooled_final - row.final_balance_tco2e, "0.000001"),
                    "pooled_final_balance_tco2e": pooled_final,
                }
            )

    return render(
        request,
        "flex_pooling.html",
        {
            "rows": rows,
            "selected_ids": selected_ids,
            "selected_rows": selected_rows,
            "pool_entries": pool_entries,
            "pool_valid": pool_valid,
            "total_cb": total_cb,
            "total_eligible_tj": total_eligible_tj,
        },
    )


def flex_history_table(request):
    return render(request, "flex_history.html", {"rows": _history_queryset()})
