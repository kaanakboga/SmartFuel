from datetime import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from .models import ComplianceHistory, Fuel, Port, Ship, VoyageLeg, VoyageLegFuel, get_fueleu_required_intensity


class FuelEUCalculationTests(TestCase):
    def setUp(self):
        self.ship = Ship.objects.create(
            name="Aurora",
            ship_type="Container",
            gt=50000,
            emission_level=Decimal("0"),
            compliance_strategy="LNG",
        )
        self.eu_port = Port.objects.create(code="IST", name="Istanbul", country="TR", is_eu=True)
        self.non_eu_port = Port.objects.create(code="SGP", name="Singapore", country="SG", is_eu=False)
        self.hfo = Fuel.objects.create(
            fuel_type="HFO",
            fuel_group="FOSSIL",
            fuel_class="Fossil",
            lhv_mj_per_kg=Decimal("40.5"),
            wtw_total_gco2e_per_mj=Decimal("91.60"),
            cf_gco2_per_gfuel=Decimal("3.114"),
            ttw_co2_gco2_per_mj=Decimal("76.88"),
            wtt_plus_nonco2_gco2e_per_mj=Decimal("14.72"),
            cf_ch4_ratio=Decimal("0.00005"),
            cf_n2o_ratio=Decimal("0.00018"),
        )
        self.lng = Fuel.objects.create(
            fuel_type="LNG",
            fuel_group="FOSSIL",
            fuel_class="Fossil",
            lhv_mj_per_kg=Decimal("49.1"),
            wtw_total_gco2e_per_mj=Decimal("76.40"),
            cf_gco2_per_gfuel=Decimal("2.75"),
            ttw_co2_gco2_per_mj=Decimal("56.00"),
            wtt_plus_nonco2_gco2e_per_mj=Decimal("18.50"),
            cf_ch4_ratio=Decimal("0.00000"),
            cf_n2o_ratio=Decimal("0.00011"),
        )

    def _make_leg(self, departure_port, arrival_port, shore_power=Decimal("0")):
        return VoyageLeg.objects.create(
            ship=self.ship,
            departure_port=departure_port,
            arrival_port=arrival_port,
            departure_dt=timezone.make_aware(datetime(2025, 1, 15, 12, 0, 0)),
            arrival_dt=timezone.make_aware(datetime(2025, 1, 16, 12, 0, 0)),
            shore_power_energy_mj=shore_power,
        )

    def test_scope_factor_is_half_for_eu_non_eu(self):
        leg = self._make_leg(self.eu_port, self.non_eu_port)
        VoyageLegFuel.objects.create(voyage_leg=leg, fuel=self.hfo, amount_kg=Decimal("1000"))

        self.assertEqual(leg.scope_factor, Decimal("0.5"))
        self.assertGreater(leg.total_energy_mj, Decimal("0"))
        self.assertEqual(leg.eligible_energy_tj, leg.scoped_total_energy_mj / Decimal("1000000"))

    def test_shore_power_adds_energy_with_zero_emissions(self):
        leg = self._make_leg(self.eu_port, self.eu_port, shore_power=Decimal("1000"))
        VoyageLegFuel.objects.create(voyage_leg=leg, fuel=self.hfo, amount_kg=Decimal("1000"))

        self.assertEqual(leg.total_ghg_gco2e, sum((item.ghg_gco2e for item in leg.fuel_items.all()), Decimal("0")))
        self.assertEqual(leg.total_energy_mj, leg.total_fuel_energy_mj + Decimal("1000"))
        self.assertLess(leg.ghg_intensity_g_per_mj, Decimal("91.60"))

    def test_lng_default_slip_values_follow_engine_mode(self):
        leg = self._make_leg(self.eu_port, self.eu_port)
        otto_item = VoyageLegFuel.objects.create(
            voyage_leg=leg,
            fuel=self.lng,
            amount_kg=Decimal("1000"),
            lng_engine_mode="OTTO",
        )
        diesel_item = VoyageLegFuel.objects.create(
            voyage_leg=leg,
            fuel=self.lng,
            amount_kg=Decimal("1000"),
            lng_engine_mode="DIESEL",
        )

        self.assertEqual(otto_item.ch4_slip_pct, Decimal("3.1"))
        self.assertEqual(diesel_item.ch4_slip_pct, Decimal("0.2"))
        self.assertGreater(otto_item.ttw_ch4_gco2e, diesel_item.ttw_ch4_gco2e)

    def test_compliance_history_sync_populates_penalty_and_borrowing(self):
        leg = self._make_leg(self.eu_port, self.eu_port)
        VoyageLegFuel.objects.create(voyage_leg=leg, fuel=self.hfo, amount_kg=Decimal("100000"))

        histories = ComplianceHistory.sync_from_voyage_legs()
        history = histories.get(ship=self.ship, year=2025)

        self.assertEqual(history.required_intensity_g_per_mj, get_fueleu_required_intensity(2025))
        self.assertGreater(history.total_energy_mj, Decimal("0"))
        self.assertGreater(history.total_ghg_tco2e, Decimal("0"))
        self.assertGreater(history.actual_intensity_g_per_mj, Decimal("0"))
        self.assertIsNotNone(history.final_balance_tco2e)
