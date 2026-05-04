from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from django.db import connection, models
from django.utils import timezone


ZERO = Decimal("0")
ONE = Decimal("1")
ONE_MILLION = Decimal("1000000")
PENALTY_EUR_PER_TJ = (Decimal("2400") * ONE_MILLION) / Decimal("41000")
DEFAULT_LNG_N2O_FACTOR = Decimal("0.00011")
DEFAULT_LNG_SLIP_FACTORS = {
    "OTTO": Decimal("3.1"),
    "DIESEL": Decimal("0.2"),
}


def q(value: Decimal, digits: str) -> Decimal:
    return value.quantize(Decimal(digits))


def get_fueleu_required_intensity(year: int) -> Decimal:
    """FuelEU annual GHG intensity target in gCO2eq/MJ."""
    reference_value = Decimal("91.16")
    if year < 2025:
        reduction_pct = Decimal("0.00")
    elif year < 2030:
        reduction_pct = Decimal("2.00")
    elif year < 2035:
        reduction_pct = Decimal("6.00")
    elif year < 2040:
        reduction_pct = Decimal("14.50")
    elif year < 2045:
        reduction_pct = Decimal("31.00")
    elif year < 2050:
        reduction_pct = Decimal("62.00")
    else:
        reduction_pct = Decimal("80.00")
    return q(reference_value * (ONE - (reduction_pct / Decimal("100"))), "0.01")


def get_penalty_multiplier(level: int) -> Decimal:
    if level <= 0:
        return Decimal("1.00")
    return q(Decimal("1.00") + (Decimal(level - 1) * Decimal("0.10")), "0.01")


def calculate_penalty_eur(
    compliance_balance_tco2e: Decimal,
    actual_intensity_g_per_mj: Decimal,
    consecutive_penalty_level: int = 1,
) -> Decimal:
    if compliance_balance_tco2e >= ZERO or actual_intensity_g_per_mj <= ZERO:
        return ZERO
    penalty = (
        abs(compliance_balance_tco2e)
        * PENALTY_EUR_PER_TJ
        / actual_intensity_g_per_mj
        * get_penalty_multiplier(consecutive_penalty_level)
    )
    return q(penalty, "0.01")


# ============================================================================
# MULTI-YEAR COMPLIANCE ENGINE: Borrowing, Repayment & Penalty Escalation
# ============================================================================


def get_borrowing_rate(year: int) -> Decimal:
    """
    Returns borrowing rate based on FuelEU timeline.
    
    Borrowing rate determines what percentage of required intensity × eligible energy
    can be borrowed to cover deficits.
    
    Args:
        year: Compliance year
        
    Returns:
        Decimal: Borrowing rate (0.10 for <2030, 0.20 for >=2030)
    """
    if year < 2030:
        return Decimal("0.10")  # 10% of (required × energy) can be borrowed
    else:
        return Decimal("0.20")  # 20% for 2030+


def get_max_borrowable_amount(
    eligible_energy_tj: Decimal,
    required_intensity_g_per_mj: Decimal,
    year: int,
) -> Decimal:
    """
    Calculates maximum amount that can be borrowed for a given year.
    
    Formula: eligible_energy_tj × required_intensity × borrowing_rate
    
    Args:
        eligible_energy_tj: Scoped eligible energy in Terajoules
        required_intensity_g_per_mj: FuelEU annual target (g CO2e/MJ)
        year: Compliance year
        
    Returns:
        Decimal: Maximum borrowable amount in tCO2e
    """
    borrowing_rate = get_borrowing_rate(year)
    max_borrow = q(eligible_energy_tj * required_intensity_g_per_mj * borrowing_rate, "0.000001")
    return max_borrow


def get_previous_year_record(ship_id: int, year: int):
    """
    Fetches the previous year's compliance record for a given ship.
    
    Used to check:
    - Previous year's borrowed amount (for repayment)
    - Previous year's deficit status (for penalty escalation)
    
    Args:
        ship_id: Ship ID (FK)
        year: Current year (looks for year-1)
        
    Returns:
        ComplianceHistory object or None if no previous year record exists
    """
    from django.apps import apps
    ComplianceHistory = apps.get_model("core", "ComplianceHistory")
    return ComplianceHistory.objects.filter(
        ship_id=ship_id,
        year=year - 1
    ).first()


def calculate_deficit_years_count(previous_record, current_has_deficit: bool) -> int:
    """
    Calculates consecutive deficit year count for penalty escalation.
    
    Escalation logic:
    - If no deficit this year → deficit_years = 0 (reset)
    - If deficit and no previous record → deficit_years = 1 (first year)
    - If deficit and previous had deficit → deficit_years = previous + 1 (escalate)
    - If deficit but previous was compliant → deficit_years = 1 (restart)
    
    Args:
        previous_record: ComplianceHistory from previous year (or None)
        current_has_deficit: Boolean indicating if current year has final_balance < 0
        
    Returns:
        int: Consecutive deficit years count
    """
    if not current_has_deficit:
        return 0
    
    if not previous_record:
        return 1  # First year with deficit
    
    if previous_record.final_balance_tco2e < ZERO:
        return previous_record.penalty_multiplier_level + 1  # Continue escalation
    else:
        return 1  # Reset to 1 (first year of this deficit cycle)


class GeneralSetting(models.Model):
    name = models.CharField(default="", max_length=255, blank=True)
    description = models.CharField(default="", max_length=254, blank=True)
    parameter = models.CharField(default="", max_length=254, blank=True)
    updated_date = models.DateTimeField(auto_now=True, blank=True)
    create_date = models.DateTimeField(auto_now_add=True, blank=True)

    def __str__(self) -> str:
        return self.name


class Ship(models.Model):
    name = models.CharField(max_length=255)
    ship_type = models.CharField(max_length=255)
    gt = models.IntegerField()
    emission_level = models.DecimalField(max_digits=10, decimal_places=2)
    compliance_strategy = models.CharField(max_length=255)
    has_wind_propulsion = models.BooleanField(default=False, verbose_name="Wind-assisted propulsion")

    def __str__(self) -> str:
        return f"{self.name} ({self.ship_type})"

    @property
    def latest_compliance_record(self):
        return self.compliance_history.order_by("-year").first()

    @property
    def ghg_intensity_gco2eq_per_mj(self) -> Decimal | None:
        latest = self.latest_compliance_record
        return latest.actual_intensity_g_per_mj if latest else None

    @property
    def total_energy_mj(self) -> Decimal:
        latest = self.latest_compliance_record
        return latest.total_energy_mj if latest else ZERO

    @property
    def total_emissions_tco2e(self) -> Decimal:
        latest = self.latest_compliance_record
        return latest.total_ghg_tco2e if latest else ZERO

    @property
    def compliance_balance_tco2e(self) -> Decimal:
        latest = self.latest_compliance_record
        return latest.final_balance_tco2e if latest else ZERO

    @property
    def penalty_eur(self) -> Decimal:
        latest = self.latest_compliance_record
        return latest.penalty_eur if latest and latest.penalty_eur is not None else ZERO


class Fuel(models.Model):
    FUEL_GROUP_CHOICES = [
        ("FOSSIL", "Fossil"),
        ("BIOFUEL", "Biofuel"),
        ("RFNBO", "RFNBO"),
        ("SHORE_POWER", "Shore power"),
    ]

    fuel_class = models.CharField(max_length=100, blank=True, default="")
    fuel_group = models.CharField(max_length=20, choices=FUEL_GROUP_CHOICES, blank=True, default="")
    fuel_type = models.CharField(max_length=255, unique=True)
    lhv_mj_per_kg = models.DecimalField(max_digits=12, decimal_places=6)
    wtw_total_gco2e_per_mj = models.DecimalField(max_digits=12, decimal_places=6)
    cf_gco2_per_gfuel = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    ttw_co2_gco2_per_mj = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    wtt_plus_nonco2_gco2e_per_mj = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    cf_ch4_ratio = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    cf_n2o_ratio = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)

    def __str__(self) -> str:
        return self.fuel_type


class Port(models.Model):
    code = models.CharField(max_length=10, unique=True)
    name = models.CharField(max_length=255)
    country = models.CharField(max_length=2, blank=True, default="")
    is_eu = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"{self.code} - {self.name}"


class VoyageLeg(models.Model):
    ship = models.ForeignKey(Ship, on_delete=models.PROTECT, related_name="voyage_legs", null=True, blank=True)
    voyage_report_type_name = models.CharField(max_length=120, blank=True, default="")
    distance = models.DecimalField(max_digits=12, decimal_places=3, null=True, blank=True)
    vrn = models.CharField(max_length=20, unique=True, blank=True)
    departure_port = models.ForeignKey(Port, on_delete=models.PROTECT, related_name="departures")
    arrival_port = models.ForeignKey(Port, on_delete=models.PROTECT, related_name="arrivals")
    departure_dt = models.DateTimeField()
    arrival_dt = models.DateTimeField()
    shore_power_energy_mj = models.DecimalField(max_digits=18, decimal_places=3, null=True, blank=True, default=ZERO)
    required_intensity_snapshot_g_per_mj = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    fuels = models.ManyToManyField(Fuel, through="VoyageLegFuel", related_name="voyage_legs")

    def save(self, *args, **kwargs):
        if not self.vrn:
            last = VoyageLeg.objects.order_by("-id").first()
            self.vrn = f"UART-{(last.id + 1 if last else 1):06d}"
        if self.required_intensity_snapshot_g_per_mj is None:
            year = self.departure_dt.year if self.departure_dt else timezone.localdate().year
            self.required_intensity_snapshot_g_per_mj = get_fueleu_required_intensity(year)
        super().save(*args, **kwargs)

    def _get_fuel_summary(self, fuel_keyword: str, attr: str) -> Decimal:
        items = [i for i in self.fuel_items.all() if fuel_keyword.upper() in i.fuel.fuel_type.upper()]
        if attr == "kg":
            return sum((i.amount_kg for i in items), ZERO)
        if attr == "mj":
            return sum((i.energy_mj for i in items), ZERO)
        return ZERO

    @property
    def total_hfo_kg(self):
        return self._get_fuel_summary("HFO", "kg")

    @property
    def hfo_energy_mj(self):
        return self._get_fuel_summary("HFO", "mj")

    @property
    def total_lfo_kg(self):
        return self._get_fuel_summary("LFO", "kg")

    @property
    def lfo_energy_mj(self):
        return self._get_fuel_summary("LFO", "mj")

    @property
    def total_mgo_kg(self):
        return self._get_fuel_summary("MGO", "kg")

    @property
    def mgo_energy_mj(self):
        return self._get_fuel_summary("MGO", "mj")

    @property
    def total_vlsfo_kg(self):
        return self._get_fuel_summary("VLSFO", "kg")

    @property
    def vlsfo_energy_mj(self):
        return self._get_fuel_summary("VLSFO", "mj")

    @property
    def total_lng_kg(self):
        return self._get_fuel_summary("LNG", "kg")

    @property
    def lng_energy_mj(self):
        return self._get_fuel_summary("LNG", "mj")

    @property
    def total_fame_kg(self):
        return self._get_fuel_summary("FAME", "kg")

    @property
    def fame_energy_mj(self):
        return self._get_fuel_summary("FAME", "mj")

    @property
    def total_hvo_kg(self):
        return self._get_fuel_summary("HVO", "kg")

    @property
    def hvo_energy_mj(self):
        return self._get_fuel_summary("HVO", "mj")

    @property
    def total_bio_lng_kg(self):
        return self._get_fuel_summary("BIO_LNG", "kg")

    @property
    def bio_lng_energy_mj(self):
        return self._get_fuel_summary("BIO_LNG", "mj")

    @property
    def total_bio_methanol_kg(self):
        return self._get_fuel_summary("BIO_METHANOL", "kg")

    @property
    def bio_methanol_energy_mj(self):
        return self._get_fuel_summary("BIO_METHANOL", "mj")

    @property
    def total_non_cert_bio_kg(self):
        return self._get_fuel_summary("NON_CERT", "kg")

    @property
    def non_cert_bio_energy_mj(self):
        return self._get_fuel_summary("NON_CERT", "mj")

    @property
    def route_leg(self) -> str:
        return f"{self.departure_port.code}-{self.arrival_port.code}"

    @property
    def route_leg_type(self) -> str:
        dep, arr = self.departure_port.is_eu, self.arrival_port.is_eu
        if dep and arr:
            return "EU/EU"
        if dep or arr:
            return "EU/non EU" if dep else "non EU/EU"
        return "non EU/non EU"

    @property
    def scope_factor(self) -> Decimal:
        if self.departure_port.is_eu and self.arrival_port.is_eu:
            return Decimal("1.0")
        if self.departure_port.is_eu or self.arrival_port.is_eu:
            return Decimal("0.5")
        return ZERO

    @property
    def f_wind_reward(self) -> Decimal:
        return Decimal("0.95") if self.ship and self.ship.has_wind_propulsion else Decimal("1.00")

    @property
    def total_fuel_energy_mj(self) -> Decimal:
        return sum((item.energy_mj for item in self.fuel_items.all()), ZERO)

    @property
    def total_energy_mj(self) -> Decimal:
        return self.total_fuel_energy_mj + (self.shore_power_energy_mj or ZERO)

    @property
    def total_energy_mj_scoped(self) -> Decimal:
        return self.total_energy_mj

    @property
    def scoped_total_energy_mj(self) -> Decimal:
        return self.total_energy_mj * self.scope_factor

    @property
    def total_ghg_gco2e(self) -> Decimal:
        return sum((item.ghg_gco2e for item in self.fuel_items.all()), ZERO)

    @property
    def total_emissions_gco2e(self) -> Decimal:
        return self.total_ghg_gco2e

    @property
    def scoped_total_ghg_gco2e(self) -> Decimal:
        return self.total_ghg_gco2e * self.scope_factor

    @property
    def total_ghg_tco2e(self) -> Decimal:
        return q(self.total_ghg_gco2e / ONE_MILLION, "0.000001")

    @property
    def total_emissions_tco2e(self) -> Decimal:
        return self.total_ghg_tco2e

    @property
    def scoped_total_ghg_tco2e(self) -> Decimal:
        return q(self.scoped_total_ghg_gco2e / ONE_MILLION, "0.000001")

    @property
    def ghg_intensity_g_per_mj(self) -> Decimal:
        energy = self.total_energy_mj
        if energy <= ZERO:
            return ZERO
        raw = self.total_ghg_gco2e / energy
        return q(raw * self.f_wind_reward, "0.01")

    @property
    def ghg_intensity(self) -> Decimal:
        return self.ghg_intensity_g_per_mj

    @property
    def required_ghg_intensity_g_per_mj(self):
        return self.required_intensity_snapshot_g_per_mj

    @property
    def eligible_energy_tj(self) -> Decimal:
        return q(self.scoped_total_energy_mj / ONE_MILLION, "0.000001")

    @property
    def compliance_balance_tco2e(self) -> Decimal:
        if self.eligible_energy_tj <= ZERO:
            return ZERO
        balance = (self.required_ghg_intensity_g_per_mj - self.ghg_intensity_g_per_mj) * self.eligible_energy_tj
        return q(balance, "0.000001")

    @property
    def max_borrowing_limit(self) -> Decimal:
        return q(
            Decimal("0.02") * self.required_ghg_intensity_g_per_mj * self.eligible_energy_tj,
            "0.000001",
        )

    @property
    def penalty_eur(self) -> Decimal:
        if not self.ship_id:
            return ZERO
        return calculate_penalty_eur(self.compliance_balance_tco2e, self.ghg_intensity_g_per_mj, 1)

    def __str__(self) -> str:
        return f"{self.vrn} {self.route_leg}"


class VoyageLegFuel(models.Model):
    LNG_ENGINE_MODE_CHOICES = [
        ("", "Not LNG"),
        ("OTTO", "OTTO"),
        ("DIESEL", "DIESEL"),
        ("CERT", "CERT"),
    ]

    voyage_leg = models.ForeignKey(VoyageLeg, on_delete=models.CASCADE, related_name="fuel_items")
    fuel = models.ForeignKey(Fuel, on_delete=models.PROTECT)
    amount_kg = models.DecimalField(max_digits=18, decimal_places=3, default=ZERO)
    lng_engine_mode = models.CharField(max_length=10, choices=LNG_ENGINE_MODE_CHOICES, null=True, blank=True)
    ch4_slip_pct = models.DecimalField(max_digits=8, decimal_places=4, null=True, blank=True)
    n2o_factor = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)

    @property
    def is_lng(self) -> bool:
        return "LNG" in self.fuel.fuel_type.upper()

    @property
    def energy_mj(self) -> Decimal:
        if not self.fuel:
            return ZERO
        return self.amount_kg * self.fuel.lhv_mj_per_kg

    @property
    def effective_ttw_co2_factor(self) -> Decimal:
        if self.fuel.ttw_co2_gco2_per_mj is not None:
            return self.fuel.ttw_co2_gco2_per_mj
        if self.fuel.cf_gco2_per_gfuel and self.fuel.lhv_mj_per_kg:
            return self.fuel.cf_gco2_per_gfuel * Decimal("1000") / self.fuel.lhv_mj_per_kg
        return ZERO

    @property
    def effective_ch4_ratio(self) -> Decimal:
        if self.is_lng:
            if self.lng_engine_mode == "CERT":
                return (self.ch4_slip_pct or ZERO) / Decimal("100")
            if self.lng_engine_mode in DEFAULT_LNG_SLIP_FACTORS:
                return DEFAULT_LNG_SLIP_FACTORS[self.lng_engine_mode] / Decimal("100")
        return self.fuel.cf_ch4_ratio or ZERO

    @property
    def effective_n2o_ratio(self) -> Decimal:
        if self.is_lng:
            if self.lng_engine_mode == "CERT":
                return self.n2o_factor or ZERO
            if self.lng_engine_mode in DEFAULT_LNG_SLIP_FACTORS:
                return DEFAULT_LNG_N2O_FACTOR
        return self.n2o_factor or self.fuel.cf_n2o_ratio or ZERO

    @property
    def wtt_ghg_gco2e(self) -> Decimal:
        return self.energy_mj * (self.fuel.wtt_plus_nonco2_gco2e_per_mj or ZERO)

    @property
    def ttw_co2_gco2e(self) -> Decimal:
        return self.energy_mj * self.effective_ttw_co2_factor

    @property
    def ttw_ch4_gco2e(self) -> Decimal:
        return self.amount_kg * self.effective_ch4_ratio * Decimal("28") * Decimal("1000")

    @property
    def ttw_n2o_gco2e(self) -> Decimal:
        return self.amount_kg * self.effective_n2o_ratio * Decimal("265") * Decimal("1000")

    @property
    def total_emissions_gco2e(self) -> Decimal:
        return self.ghg_gco2e

    @property
    def ghg_gco2e(self) -> Decimal:
        if not self.fuel or not self.amount_kg:
            return ZERO
        total = self.wtt_ghg_gco2e + self.ttw_co2_gco2e + self.ttw_ch4_gco2e + self.ttw_n2o_gco2e
        return q(total, "0.000001")

    def clean(self):
        if self.is_lng and self.lng_engine_mode == "CERT":
            if self.ch4_slip_pct is None or self.n2o_factor is None:
                from django.core.exceptions import ValidationError

                raise ValidationError("CERT LNG mode requires manual CH4 slip % and N2O factor.")

    def save(self, *args, **kwargs):
        if self.is_lng:
            if not self.lng_engine_mode:
                self.lng_engine_mode = "OTTO"
            if self.lng_engine_mode in DEFAULT_LNG_SLIP_FACTORS:
                self.ch4_slip_pct = DEFAULT_LNG_SLIP_FACTORS[self.lng_engine_mode]
                self.n2o_factor = DEFAULT_LNG_N2O_FACTOR
        self.full_clean()
        super().save(*args, **kwargs)


class ComplianceHistory(models.Model):
    ACTION_CHOICES = [
        ("COMPLIANT", "Compliant"),
        ("BANK", "Bank"),
        ("BORROW", "Borrow"),
        ("PENALTY", "Penalty"),
    ]

    ship = models.ForeignKey(Ship, on_delete=models.CASCADE, related_name="compliance_history")
    year = models.IntegerField()
    total_energy_mj = models.DecimalField(max_digits=18, decimal_places=3, default=ZERO)
    total_ghg_tco2e = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    eligible_energy_tj = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    required_intensity_g_per_mj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    actual_intensity_g_per_mj = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    raw_balance_tco2e = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    final_balance_tco2e = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    banked_balance_tco2e = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    borrowed_balance_tco2e = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    borrowing_repayment_tco2e = models.DecimalField(max_digits=18, decimal_places=6, default=ZERO)
    action_taken = models.CharField(max_length=20, choices=ACTION_CHOICES, default="COMPLIANT")
    penalty_multiplier_level = models.IntegerField(default=0)
    penalty_multiplier = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("1.00"))
    penalty_eur = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)

    class Meta:
        unique_together = ("ship", "year")
        ordering = ("-year", "ship__name")

    def __str__(self) -> str:
        return f"{self.ship.name} {self.year}"

    @property
    def compliance_balance_tco2e(self) -> Decimal:
        return self.final_balance_tco2e

    @property
    def max_borrowing_limit_tco2e(self) -> Decimal:
        return q(Decimal("0.02") * self.required_intensity_g_per_mj * self.eligible_energy_tj, "0.000001")

    # ========================================================================
    # MULTI-YEAR COMPLIANCE CALCULATION ENGINE
    # Handles borrowing, repayment, and penalty escalation
    # ========================================================================

    def calculate_compliance(self) -> None:
        """
        Complete multi-year compliance calculation pipeline.
        
        This method orchestrates the full compliance workflow:
        1. Fetch previous year record for repayment & penalty escalation
        2. Apply borrowing if raw_balance is negative
        3. Apply repayment from previous year if applicable
        4. Calculate final balance after all adjustments
        5. Determine penalty escalation level (consecutive deficit years)
        6. Calculate final penalty with escalation multiplier
        7. Save all calculated values
        
        All calculations use Decimal for precision. This method is idempotent
        and safe to call multiple times.
        
        Raises:
            ValueError: If required data fields are missing
        """
        # Validation: ensure we have required fields
        if self.required_intensity_g_per_mj <= ZERO:
            raise ValueError(f"Invalid required_intensity for {self.ship.name} {self.year}")
        if self.eligible_energy_tj <= ZERO:
            raise ValueError(f"No eligible energy for {self.ship.name} {self.year}")
        
        # Step 1: Fetch previous year for multi-year context
        previous_record = get_previous_year_record(self.ship_id, self.year)
        
        # Step 2: Calculate borrowing (only if deficit)
        borrowed_amount = self._apply_borrowing()
        
        # Step 3: Calculate repayment from previous year
        repayment_amount = self._apply_repayment(previous_record)
        
        # Step 4: Calculate final balance after borrowing and repayment
        adjusted_balance = q(
            self.raw_balance_tco2e + borrowed_amount - repayment_amount,
            "0.000001"
        )
        self.final_balance_tco2e = adjusted_balance
        
        # Step 5: Determine deficit status for penalty escalation
        has_deficit = adjusted_balance < ZERO
        
        # Step 6: Calculate penalty escalation level (consecutive deficit years)
        deficit_level = calculate_deficit_years_count(previous_record, has_deficit)
        self.penalty_multiplier_level = deficit_level
        self.penalty_multiplier = get_penalty_multiplier(deficit_level)
        
        # Step 7: Calculate final penalty with escalation
        if has_deficit:
            self.penalty_eur = self._calculate_escalated_penalty(adjusted_balance, deficit_level)
            self.action_taken = "PENALTY"
        else:
            self.penalty_eur = ZERO
            # Determine action: BANK, BORROW, or COMPLIANT
            if borrowed_amount > ZERO:
                self.action_taken = "BORROW"
            elif adjusted_balance > ZERO:
                self.action_taken = "BANK"
                self.banked_balance_tco2e = adjusted_balance
            else:
                self.action_taken = "COMPLIANT"
        
        # Store borrowing details for records
        self.borrowed_balance_tco2e = borrowed_amount
        self.borrowing_repayment_tco2e = repayment_amount
        
        # Persist all calculated values
        self.save()

    def _apply_borrowing(self) -> Decimal:
        """
        Calculate borrowing amount for deficit years.
        
        Borrowing is only applied if:
        - raw_balance < 0 (deficit)
        - deficit <= max_borrowable amount (rate-based limit)
        
        Returns:
            Decimal: Amount borrowed in tCO2e (0 if no deficit)
        """
        if self.raw_balance_tco2e >= ZERO:
            return ZERO  # No borrowing if balance is positive
        
        max_borrow = get_max_borrowable_amount(
            self.eligible_energy_tj,
            self.required_intensity_g_per_mj,
            self.year
        )
        
        deficit = abs(self.raw_balance_tco2e)
        borrowed = min(deficit, max_borrow)
        
        return q(borrowed, "0.000001")

    def _apply_repayment(self, previous_record) -> Decimal:
        """
        Calculate repayment amount from previous year's borrowing.
        
        If previous year borrowed, must repay with interest:
        repayment = previous_borrowed × 1.10 (10% interest)
        
        Args:
            previous_record: ComplianceHistory from year-1 (or None)
            
        Returns:
            Decimal: Amount to repay in tCO2e (0 if no previous borrowing)
        """
        if not previous_record or previous_record.borrowed_balance_tco2e <= ZERO:
            return ZERO
        
        # 10% interest on borrowed amount
        repayment = q(
            previous_record.borrowed_balance_tco2e * Decimal("1.10"),
            "0.000001"
        )
        return repayment

    def _calculate_escalated_penalty(self, final_deficit: Decimal, deficit_level: int) -> Decimal:
        """
        Calculate penalty with escalation multiplier for consecutive deficit years.
        
        Penalty formula:
        penalty_eur = abs(final_deficit) × PENALTY_EUR_PER_TJ × multiplier / actual_intensity
        
        Escalation multiplier:
        multiplier = 1 + (deficit_level - 1) × 0.10
        
        Year 1 deficit: 1.0× base penalty
        Year 2 consecutive: 1.1× base penalty (10% increase)
        Year 3 consecutive: 1.2× base penalty (20% increase)
        ...
        
        Args:
            final_deficit: Final balance after borrowing/repayment (must be <0)
            deficit_level: Consecutive deficit year count
            
        Returns:
            Decimal: Penalty amount in EUR (0 if no deficit)
        """
        if final_deficit >= ZERO or self.actual_intensity_g_per_mj <= ZERO:
            return ZERO
        
        penalty = calculate_penalty_eur(
            final_deficit,
            self.actual_intensity_g_per_mj,
            deficit_level
        )
        return q(penalty, "0.01")

    def get_repayment_forecast(self) -> Decimal:
        """
        Forecasts next year's required repayment if current year borrowed.
        
        Returns:
            Decimal: Amount to repay next year in tCO2e
        """
        if self.borrowed_balance_tco2e <= ZERO:
            return ZERO
        
        return q(self.borrowed_balance_tco2e * Decimal("1.10"), "0.000001")

    def has_consecutive_deficit(self) -> bool:
        """
        Checks if this record is part of a consecutive deficit sequence.
        
        Returns:
            bool: True if penalty_multiplier_level > 1
        """
        return self.penalty_multiplier_level > 1

    @classmethod
    def ensure_runtime_schema(cls):
        table_name = cls._meta.db_table
        existing_tables = connection.introspection.table_names()
        if table_name not in existing_tables:
            return

        with connection.cursor() as cursor:
            existing_columns = {row[1] for row in cursor.execute(f"PRAGMA table_info({table_name})").fetchall()}

        required_columns = {
            "total_energy_mj": "decimal DEFAULT 0",
            "total_ghg_tco2e": "decimal DEFAULT 0",
            "eligible_energy_tj": "decimal DEFAULT 0",
            "required_intensity_g_per_mj": "decimal DEFAULT 0",
            "actual_intensity_g_per_mj": "decimal DEFAULT 0",
            "raw_balance_tco2e": "decimal DEFAULT 0",
            "banked_balance_tco2e": "decimal DEFAULT 0",
            "borrowed_balance_tco2e": "decimal DEFAULT 0",
            "borrowing_repayment_tco2e": "decimal DEFAULT 0",
        }

        with connection.cursor() as cursor:
            for column_name, column_sql in required_columns.items():
                if column_name not in existing_columns:
                    cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_sql}")

    @classmethod
    def sync_from_voyage_legs(cls):
        cls.ensure_runtime_schema()
        legs = (
            VoyageLeg.objects.select_related("ship", "departure_port", "arrival_port")
            .prefetch_related("fuel_items__fuel")
            .exclude(ship__isnull=True)
            .order_by("ship_id", "departure_dt", "id")
        )

        grouped: dict[tuple[int, int], dict[str, Decimal | Ship | int]] = {}
        for leg in legs:
            year = leg.departure_dt.year
            key = (leg.ship_id, year)
            if key not in grouped:
                grouped[key] = {
                    "ship": leg.ship,
                    "year": year,
                    "total_energy_mj": ZERO,
                    "total_ghg_tco2e": ZERO,
                    "eligible_energy_tj": ZERO,
                    "required_intensity_g_per_mj": get_fueleu_required_intensity(year),
                    "scoped_emissions_gco2e": ZERO,
                }
            grouped[key]["total_energy_mj"] += leg.total_energy_mj
            grouped[key]["total_ghg_tco2e"] += leg.total_ghg_tco2e
            grouped[key]["eligible_energy_tj"] += leg.eligible_energy_tj
            grouped[key]["scoped_emissions_gco2e"] += leg.scoped_total_ghg_gco2e

        rows_by_ship: dict[int, list[dict[str, Decimal | Ship | int | str]]] = defaultdict(list)
        for (_, _), data in grouped.items():
            eligible_energy_tj = q(data["eligible_energy_tj"], "0.000001")
            actual_intensity = ZERO
            if eligible_energy_tj > ZERO:
                actual_intensity = data["scoped_emissions_gco2e"] / (eligible_energy_tj * ONE_MILLION)
                if data["ship"].has_wind_propulsion:
                    actual_intensity *= Decimal("0.95")
                actual_intensity = q(actual_intensity, "0.01")
            raw_balance = ZERO
            if eligible_energy_tj > ZERO:
                raw_balance = q(
                    (data["required_intensity_g_per_mj"] - actual_intensity) * eligible_energy_tj,
                    "0.000001",
                )

            rows_by_ship[data["ship"].id].append(
                {
                    "ship": data["ship"],
                    "year": data["year"],
                    "total_energy_mj": q(data["total_energy_mj"], "0.001"),
                    "total_ghg_tco2e": q(data["total_ghg_tco2e"], "0.000001"),
                    "eligible_energy_tj": eligible_energy_tj,
                    "required_intensity_g_per_mj": data["required_intensity_g_per_mj"],
                    "actual_intensity_g_per_mj": actual_intensity,
                    "raw_balance_tco2e": raw_balance,
                }
            )

        built_rows = []
        for ship_id, rows in rows_by_ship.items():
            rows.sort(key=lambda item: item["year"])
            bank_balance = ZERO
            next_year_repayment = ZERO
            borrowed_last_year = False
            penalty_level = 0

            for row in rows:
                adjusted_balance = row["raw_balance_tco2e"] - next_year_repayment
                repayment_applied = next_year_repayment
                next_year_repayment = ZERO

                if adjusted_balance < ZERO and bank_balance > ZERO:
                    bank_used = min(bank_balance, abs(adjusted_balance))
                    adjusted_balance += bank_used
                    bank_balance -= bank_used

                borrowed_balance = ZERO
                max_borrow = q(
                    Decimal("0.02")
                    * row["required_intensity_g_per_mj"]
                    * row["eligible_energy_tj"],
                    "0.000001",
                )
                if adjusted_balance < ZERO and not borrowed_last_year and max_borrow > ZERO:
                    borrowed_balance = min(abs(adjusted_balance), max_borrow)
                    adjusted_balance += borrowed_balance
                    next_year_repayment = q(borrowed_balance * Decimal("1.10"), "0.000001")

                banked_balance = ZERO
                if adjusted_balance > ZERO:
                    banked_balance = adjusted_balance
                    bank_balance += adjusted_balance

                if adjusted_balance < ZERO:
                    penalty_level += 1
                    action_taken = "PENALTY"
                elif borrowed_balance > ZERO:
                    penalty_level = 0
                    action_taken = "BORROW"
                elif banked_balance > ZERO:
                    penalty_level = 0
                    action_taken = "BANK"
                else:
                    penalty_level = 0
                    action_taken = "COMPLIANT"

                penalty_multiplier = get_penalty_multiplier(penalty_level)
                penalty_eur = (
                    calculate_penalty_eur(adjusted_balance, row["actual_intensity_g_per_mj"], penalty_level)
                    if action_taken == "PENALTY"
                    else ZERO
                )

                built_rows.append(
                    cls(
                        ship=row["ship"],
                        year=row["year"],
                        total_energy_mj=row["total_energy_mj"],
                        total_ghg_tco2e=row["total_ghg_tco2e"],
                        eligible_energy_tj=row["eligible_energy_tj"],
                        required_intensity_g_per_mj=row["required_intensity_g_per_mj"],
                        actual_intensity_g_per_mj=row["actual_intensity_g_per_mj"],
                        raw_balance_tco2e=row["raw_balance_tco2e"],
                        final_balance_tco2e=q(adjusted_balance, "0.000001"),
                        banked_balance_tco2e=q(banked_balance, "0.000001"),
                        borrowed_balance_tco2e=q(borrowed_balance, "0.000001"),
                        borrowing_repayment_tco2e=q(repayment_applied, "0.000001"),
                        action_taken=action_taken,
                        penalty_multiplier_level=penalty_level,
                        penalty_multiplier=penalty_multiplier,
                        penalty_eur=penalty_eur,
                    )
                )
                borrowed_last_year = borrowed_balance > ZERO

        seen_keys = set()
        for row in built_rows:
            seen_keys.add((row.ship_id, row.year))
            cls.objects.update_or_create(
                ship=row.ship,
                year=row.year,
                defaults={
                    "total_energy_mj": row.total_energy_mj,
                    "total_ghg_tco2e": row.total_ghg_tco2e,
                    "eligible_energy_tj": row.eligible_energy_tj,
                    "required_intensity_g_per_mj": row.required_intensity_g_per_mj,
                    "actual_intensity_g_per_mj": row.actual_intensity_g_per_mj,
                    "raw_balance_tco2e": row.raw_balance_tco2e,
                    "final_balance_tco2e": row.final_balance_tco2e,
                    "banked_balance_tco2e": row.banked_balance_tco2e,
                    "borrowed_balance_tco2e": row.borrowed_balance_tco2e,
                    "borrowing_repayment_tco2e": row.borrowing_repayment_tco2e,
                    "action_taken": row.action_taken,
                    "penalty_multiplier_level": row.penalty_multiplier_level,
                    "penalty_multiplier": row.penalty_multiplier,
                    "penalty_eur": row.penalty_eur,
                },
            )

        if seen_keys:
            valid_filter = models.Q()
            for ship_id, year in seen_keys:
                valid_filter |= models.Q(ship_id=ship_id, year=year)
            cls.objects.exclude(valid_filter).delete()
        else:
            cls.objects.all().delete()

        return cls.objects.select_related("ship").order_by("-year", "ship__name")
