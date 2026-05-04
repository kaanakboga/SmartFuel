from django.contrib import admin

from .models import (
    ComplianceHistory,
    Fuel,
    GeneralSetting,
    Port,
    Ship,
    VoyageLeg,
    VoyageLegFuel,
)


@admin.register(GeneralSetting)
class GeneralSettingAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "description", "parameter", "updated_date", "create_date")
    search_fields = ("name", "description", "parameter")


@admin.register(Ship)
class ShipAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "ship_type",
        "gt",
        "has_wind_propulsion",
        "emission_level",
        "compliance_strategy",
        "ghg_intensity_gco2eq_per_mj",
        "compliance_balance_tco2e",
        "penalty_eur",
    )
    search_fields = ("name", "ship_type")
    list_filter = ("compliance_strategy", "has_wind_propulsion")


@admin.register(Port)
class PortAdmin(admin.ModelAdmin):
    search_fields = ("code", "name", "country")
    list_display = ("code", "name", "country", "is_eu")
    list_filter = ("is_eu", "country")


@admin.register(Fuel)
class FuelAdmin(admin.ModelAdmin):
    list_display = (
        "fuel_type",
        "fuel_group",
        "lhv_mj_per_kg",
        "wtt_plus_nonco2_gco2e_per_mj",
        "ttw_co2_gco2_per_mj",
        "cf_ch4_ratio",
        "cf_n2o_ratio",
        "wtw_total_gco2e_per_mj",
    )
    search_fields = ("fuel_type", "fuel_group")
    list_filter = ("fuel_group",)


class VoyageLegFuelInline(admin.TabularInline):
    model = VoyageLegFuel
    extra = 0
    fields = ("fuel", "amount_kg", "lng_engine_mode", "ch4_slip_pct", "n2o_factor")

    class Media:
        js = ("core/js/voyage_leg_fuel_inline_autofill.js",)


@admin.register(VoyageLeg)
class VoyageLegAdmin(admin.ModelAdmin):
    list_display = (
        "vrn",
        "ship",
        "departure_port",
        "arrival_port",
        "departure_dt",
        "total_energy_mj",
        "total_ghg_tco2e",
        "ghg_intensity_g_per_mj",
        "compliance_balance_tco2e",
        "penalty_eur",
    )
    search_fields = ("vrn", "ship__name")
    list_filter = ("departure_dt", "ship")
    readonly_fields = ("vrn", "required_intensity_snapshot_g_per_mj")
    inlines = [VoyageLegFuelInline]


@admin.register(ComplianceHistory)
class ComplianceHistoryAdmin(admin.ModelAdmin):
    list_display = (
        "ship",
        "year",
        "actual_intensity_g_per_mj",
        "required_intensity_g_per_mj",
        "raw_balance_tco2e",
        "final_balance_tco2e",
        "banked_balance_tco2e",
        "borrowed_balance_tco2e",
        "borrowing_repayment_tco2e",
        "action_taken",
        "penalty_multiplier_level",
        "penalty_eur",
    )
    list_filter = ("action_taken", "year", "ship")
    search_fields = ("ship__name",)
