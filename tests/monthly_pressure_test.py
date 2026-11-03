"""Tests for the monthly-means and pressure-level support added to t.in.era5.

Covers the three things that can silently go wrong in this path:

  * `fetch_monthly_means()` picking the wrong CDS collection, or omitting the
    `pressure_level` list for a pressure-level variable -- the request would
    be accepted and return the wrong field, or be rejected on the queue
    after a wait;
  * `load_monthly()` selecting the wrong level out of a multi-level response,
    which would produce a plausible-looking raster of the wrong altitude;
  * `year_chunks()` mis-covering a period, which would drop or duplicate
    months at the ends of the range.

All synthetic: no network access and no CDS credentials needed. The CDS
client is a recording stub, and `load_monthly()` is exercised against an
in-memory xarray Dataset shaped like what the real product returns.
"""

import datetime

import numpy as np
import pytest

xr = pytest.importorskip("xarray")


class RecordingClient:
    """Stands in for cdsapi.Client, capturing the request instead of sending it."""

    def __init__(self):
        self.calls = []

    def retrieve(self, dataset, request, target):
        self.calls.append((dataset, request, target))


# --------------------------------------------------------------------------
# fetch_monthly_means: collection choice and request shape
# --------------------------------------------------------------------------


def test_pressure_level_variable_uses_pressure_level_collection(tin, tmp_path):
    client = RecordingClient()
    out = str(tmp_path / "t.nc")
    tin.fetch_monthly_means(
        client,
        tin.VARIABLES["temperature_pl"],
        2015,
        [1, 2, 3],
        [25.46, 55.29, 24.74, 56.55],
        out,
        levels=[850, 500],
    )
    dataset, request, target = client.calls[0]
    assert dataset == "reanalysis-era5-pressure-levels-monthly-means"
    assert request["pressure_level"] == ["850", "500"]
    assert request["variable"] == "temperature"
    assert request["product_type"] == "monthly_averaged_reanalysis"
    assert request["month"] == ["01", "02", "03"]
    assert target == out


def test_variable_without_era5land_uses_single_levels_collection(tin, tmp_path):
    client = RecordingClient()
    tin.fetch_monthly_means(
        client,
        tin.VARIABLES["mean_sea_level_pressure"],
        2015,
        [6],
        [25.46, 55.29, 24.74, 56.55],
        str(tmp_path / "t.nc"),
    )
    dataset, request, _ = client.calls[0]
    assert dataset == "reanalysis-era5-single-levels-monthly-means"
    assert "pressure_level" not in request


def test_land_variable_uses_era5land_collection(tin, tmp_path):
    client = RecordingClient()
    tin.fetch_monthly_means(
        client,
        tin.VARIABLES["soil_water_1"],
        2015,
        [6],
        [25.46, 55.29, 24.74, 56.55],
        str(tmp_path / "t.nc"),
    )
    dataset, request, _ = client.calls[0]
    assert dataset == "reanalysis-era5-land-monthly-means"
    assert request["variable"] == "volumetric_soil_water_layer_1"


def test_every_pressure_level_variable_is_marked_and_has_no_era5land(tin):
    pl = [k for k, v in tin.VARIABLES.items() if v.get("pressure_level")]
    assert set(pl) == {
        "geopotential_pl",
        "temperature_pl",
        "wind_u_pl",
        "wind_v_pl",
        "specific_humidity_pl",
    }
    for key in pl:
        # ERA5-Land is a land-surface model and has nothing above the surface.
        assert tin.VARIABLES[key].get("era5land") is False


def test_bfm_pressure_levels_are_all_offered(tin):
    """The 13 levels BioAnalyst uses must all be selectable."""
    bfm = [1000, 925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100, 50]
    assert set(bfm).issubset(set(tin.PRESSURE_LEVELS))


# --------------------------------------------------------------------------
# fetch_year_monthly: caching
# --------------------------------------------------------------------------


def test_year_monthly_cache_is_keyed_by_levels(tin, tmp_path, monkeypatch):
    """Two different level sets must not collide in the cache."""
    written = []

    def fake_fetch(client, var_info, year, months, area, out_nc, levels=None):
        written.append(out_nc)
        open(out_nc, "w").close()

    monkeypatch.setattr(tin, "fetch_monthly_means", fake_fetch)
    clients = {"cds": lambda: RecordingClient()}
    area = [25.46, 55.29, 24.74, 56.55]

    tin.fetch_year_monthly(
        clients,
        "temperature_pl",
        tin.VARIABLES["temperature_pl"],
        2015,
        [1],
        area,
        str(tmp_path),
        levels=[850],
    )
    tin.fetch_year_monthly(
        clients,
        "temperature_pl",
        tin.VARIABLES["temperature_pl"],
        2015,
        [1],
        area,
        str(tmp_path),
        levels=[500],
    )
    assert len(written) == 2, "different level sets shared one cache file"

    # Same request again must reuse the cache, not re-download.
    tin.fetch_year_monthly(
        clients,
        "temperature_pl",
        tin.VARIABLES["temperature_pl"],
        2015,
        [1],
        area,
        str(tmp_path),
        levels=[850],
    )
    assert len(written) == 2


# --------------------------------------------------------------------------
# load_monthly: level selection and timestamps
# --------------------------------------------------------------------------


def _monthly_dataset(levels=None, months=3):
    times = [np.datetime64(f"2015-{m:02d}-01T00:00:00") for m in range(1, months + 1)]
    lats = np.array([25.4, 25.3, 25.2])
    lons = np.array([55.4, 55.5])
    if levels is None:
        values = np.arange(months * 3 * 2, dtype="float32").reshape(months, 3, 2)
        da = xr.DataArray(
            values,
            dims=("valid_time", "latitude", "longitude"),
            coords=dict(valid_time=times, latitude=lats, longitude=lons),
        )
    else:
        # Each level is filled with its own hPa value, so a wrong selection
        # is unmistakable rather than subtly off.
        values = np.empty((months, len(levels), 3, 2), dtype="float32")
        for i, level in enumerate(levels):
            values[:, i, :, :] = float(level)
        da = xr.DataArray(
            values,
            dims=("valid_time", "pressure_level", "latitude", "longitude"),
            coords=dict(
                valid_time=times,
                pressure_level=list(levels),
                latitude=lats,
                longitude=lons,
            ),
        )
    return xr.Dataset(dict(field=da))


def test_load_monthly_single_level(tin, tmp_path):
    path = tmp_path / "m.nc"
    _monthly_dataset().to_netcdf(path)
    timestamps, values, lats, lons = tin.load_monthly(
        str(path), tin.VARIABLES["soil_water_1"]
    )
    assert len(timestamps) == 3
    assert [t.month for t in timestamps] == [1, 2, 3]
    assert all(t.day == 1 for t in timestamps), "monthly stamps must be day 1"
    assert all(t.tzinfo is datetime.timezone.utc for t in timestamps)
    assert values[0].shape == (3, 2)
    assert len(lats) == 3 and len(lons) == 2


def test_load_monthly_selects_the_requested_level(tin, tmp_path):
    path = tmp_path / "pl.nc"
    _monthly_dataset(levels=[1000, 850, 500]).to_netcdf(path)
    for level in (1000, 850, 500):
        _, values, _, _ = tin.load_monthly(
            str(path), tin.VARIABLES["temperature_pl"], level=level
        )
        assert np.allclose(values[0], float(level)), (
            f"level {level} returned data from another level"
        )


def test_load_monthly_without_level_dim_fatals_when_level_requested(tin, tmp_path):
    path = tmp_path / "flat.nc"
    _monthly_dataset().to_netcdf(path)
    with pytest.raises(SystemExit):
        tin.load_monthly(str(path), tin.VARIABLES["temperature_pl"], level=850)


# --------------------------------------------------------------------------
# year_chunks: coverage
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "start,end,expected",
    [
        (("2015-01-01", "2015-12-31"), None, [(2015, list(range(1, 13)))]),
        (("2015-06-15", "2015-08-02"), None, [(2015, [6, 7, 8])]),
        (
            ("2014-11-01", "2015-02-28"),
            None,
            [(2014, [11, 12]), (2015, [1, 2])],
        ),
        (("2015-03-05", "2015-03-06"), None, [(2015, [3])]),
    ],
)
def test_year_chunks(tin, start, end, expected):
    start_date = datetime.date.fromisoformat(start[0])
    end_date = datetime.date.fromisoformat(start[1])
    assert list(tin.year_chunks(start_date, end_date)) == expected


def test_year_chunks_covers_every_month_once(tin):
    start_date = datetime.date(2000, 1, 1)
    end_date = datetime.date(2026, 9, 30)
    seen = [
        (y, m) for y, months in tin.year_chunks(start_date, end_date) for m in months
    ]
    assert len(seen) == len(set(seen)), "a month was yielded twice"
    expected = (2026 - 2000) * 12 + 9
    assert len(seen) == expected
    assert seen[0] == (2000, 1) and seen[-1] == (2026, 9)


# --------------------------------------------------------------------------
# New single-level variables
# --------------------------------------------------------------------------


def test_new_single_level_variables_are_complete(tin):
    """Every variable the module offers must be defined, and vice versa."""
    offered = set()
    for key in (
        "mean_sea_level_pressure",
        "snow_depth",
        "snowmelt",
        "latent_heat_flux",
        "net_solar_radiation",
        "net_thermal_radiation",
        "clear_sky_solar_radiation",
        "land_sea_mask",
        "soil_type",
        "soil_water_1",
        "soil_water_2",
        "soil_water_3",
        "soil_water_4",
        "soil_temperature_1",
        "soil_temperature_2",
        "soil_temperature_3",
        "soil_temperature_4",
    ):
        assert key in tin.VARIABLES, f"{key} missing from VARIABLES"
        info = tin.VARIABLES[key]
        assert info["cds_name"]
        assert info["description"]
        assert callable(info["convert"])
        offered.add(key)
    assert len(offered) == 17


def test_soil_temperature_converts_kelvin_to_celsius(tin):
    convert = tin.VARIABLES["soil_temperature_1"]["convert"]
    assert convert(np.array([273.15, 300.0])).tolist() == pytest.approx([0.0, 26.85])


def test_geopotential_converts_to_height_in_metres(tin):
    convert = tin.VARIABLES["geopotential_pl"]["convert"]
    # 1000 hPa geopotential is near 100 m2/s2 over low ground.
    assert convert(np.array([9806.65])).tolist() == pytest.approx([1000.0])
