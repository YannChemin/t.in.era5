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
        [tin.VARIABLES["temperature_pl"]],
        2015,
        [1, 2, 3],
        [25.46, 55.29, 24.74, 56.55],
        out,
        levels=[850, 500],
    )
    dataset, request, target = client.calls[0]
    assert dataset == "reanalysis-era5-pressure-levels-monthly-means"
    assert request["pressure_level"] == ["850", "500"]
    assert request["variable"] == ["temperature"]
    assert request["product_type"] == "monthly_averaged_reanalysis"
    assert request["month"] == ["01", "02", "03"]
    assert target == out


def test_variable_without_era5land_uses_single_levels_collection(tin, tmp_path):
    client = RecordingClient()
    tin.fetch_monthly_means(
        client,
        [tin.VARIABLES["mean_sea_level_pressure"]],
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
        [tin.VARIABLES["soil_water_1"]],
        2015,
        [6],
        [25.46, 55.29, 24.74, 56.55],
        str(tmp_path / "t.nc"),
    )
    dataset, request, _ = client.calls[0]
    assert dataset == "reanalysis-era5-land-monthly-means"
    assert request["variable"] == ["volumetric_soil_water_layer_1"]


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
    """Different level sets, and different variable sets, must not collide."""
    written = []

    def fake_fetch(client, var_infos, year, months, area, out_nc, levels=None):
        written.append(out_nc)
        open(out_nc, "w").close()

    monkeypatch.setattr(tin, "fetch_monthly_means", fake_fetch)
    clients = {"cds": lambda: RecordingClient()}
    area = [25.46, 55.29, 24.74, 56.55]
    cache = str(tmp_path)

    tin.fetch_year_monthly(
        clients, ["temperature_pl"], 2015, [1], area, cache, levels=[850]
    )
    tin.fetch_year_monthly(
        clients, ["temperature_pl"], 2015, [1], area, cache, levels=[500]
    )
    assert len(written) == 2, "different level sets shared one cache file"

    # The same request again must reuse the cache, not re-download.
    tin.fetch_year_monthly(
        clients, ["temperature_pl"], 2015, [1], area, cache, levels=[850]
    )
    assert len(written) == 2, "an identical request re-downloaded"

    # A larger variable set must not be handed a smaller set's file: it does
    # not contain the extra variable.
    tin.fetch_year_monthly(
        clients,
        ["temperature_pl", "wind_u_pl"],
        2015,
        [1],
        area,
        cache,
        levels=[850],
    )
    assert len(written) == 3, "a larger variable set reused a smaller set's file"


def test_monthly_groups_batches_by_collection(tin):
    """Variables sharing a collection share a request; others do not."""
    groups = dict(
        tin.monthly_groups(
            [
                "temperature",  # ERA5-Land
                "soil_water_1",  # ERA5-Land
                "mean_sea_level_pressure",  # single-levels
                "land_sea_mask",  # single-levels
                "temperature_pl",  # pressure-levels
                "wind_u_pl",  # pressure-levels
            ]
        )
    )
    assert groups["reanalysis-era5-land-monthly-means"] == [
        "temperature",
        "soil_water_1",
    ]
    assert groups["reanalysis-era5-single-levels-monthly-means"] == [
        "mean_sea_level_pressure",
        "land_sea_mask",
    ]
    assert groups["reanalysis-era5-pressure-levels-monthly-means"] == [
        "temperature_pl",
        "wind_u_pl",
    ]
    assert len(groups) == 3, "a 6-variable fetch must need only 3 requests"


def test_batched_request_carries_every_variable(tin, tmp_path):
    client = RecordingClient()
    infos = [
        tin.VARIABLES[k]
        for k in ("temperature_pl", "wind_u_pl", "specific_humidity_pl")
    ]
    tin.fetch_monthly_means(
        client,
        infos,
        2015,
        [1],
        [25.46, 55.29, 24.74, 56.55],
        str(tmp_path / "t.nc"),
        levels=[850, 500],
    )
    _dataset, request, _target = client.calls[0]
    assert request["variable"] == [
        "temperature",
        "u_component_of_wind",
        "specific_humidity",
    ]
    assert request["pressure_level"] == ["850", "500"]


def test_every_variable_has_a_short_name(tin):
    """_pick_data_var needs a short name to tell batched variables apart."""
    missing = [k for k, v in tin.VARIABLES.items() if not v.get("cds_short")]
    assert not missing, f"no cds_short for: {missing}"


def test_pick_data_var_selects_by_short_name(tin, tmp_path):
    """A batched response holds several variables; the right one must be read."""
    times = [np.datetime64("2015-01-01T00:00:00")]
    lats, lons = np.array([25.4, 25.3]), np.array([55.4, 55.5])
    coords = dict(valid_time=times, latitude=lats, longitude=lons)
    dims = ("valid_time", "latitude", "longitude")
    ds = xr.Dataset(
        {
            "swvl1": xr.DataArray(np.full((1, 2, 2), 11.0), dims=dims, coords=coords),
            "stl1": xr.DataArray(np.full((1, 2, 2), 22.0), dims=dims, coords=coords),
            "t2m": xr.DataArray(np.full((1, 2, 2), 33.0), dims=dims, coords=coords),
        }
    )
    path = tmp_path / "batched.nc"
    ds.to_netcdf(path)

    for key, expected in (
        ("soil_water_1", 11.0),
        ("soil_temperature_1", 22.0),
        ("temperature", 33.0),
    ):
        _ts, values, _la, _lo = tin.load_monthly(str(path), tin.VARIABLES[key])
        assert np.allclose(values[0], expected), f"{key} read the wrong variable"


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


# --------------------------------------------------------------------------
# _open_monthly_dataset: the CDS zip-of-streams response
# --------------------------------------------------------------------------
# The CDS returns a plain NetCDF when every requested variable shares one
# internal stream, and a zip of one NetCDF per stream when they do not --
# still named `.nc`. The Mleiha single-level request (mean sea level pressure,
# land-sea mask, soil type, geopotential, clear-sky solar radiation,
# convective snowfall rate) spans three streams and came back zipped, which
# failed with "did not find a match in any of xarray's currently installed IO
# backends" after a four-hour queue wait. The members also carry different
# hours on the first of the month -- 06:00 for accumulated and mean-rate
# fields, 00:00 for instantaneous ones -- so they do not align as downloaded.


def _stream_dataset(names, hour, months=3):
    """One zip member: the variables of a single CDS stream, stamped at `hour`."""
    times = [
        np.datetime64(f"2000-{month:02d}-01T{hour:02d}:00:00")
        for month in range(1, months + 1)
    ]
    lats = np.array([25.25, 25.0, 24.75], dtype="float32")
    lons = np.array([55.5, 55.75], dtype="float32")
    data = {}
    for offset, name in enumerate(names):
        values = np.full((months, 3, 2), float(offset + 1), dtype="float32")
        data[name] = xr.DataArray(
            values,
            dims=("valid_time", "latitude", "longitude"),
            coords=dict(valid_time=times, latitude=lats, longitude=lons),
        )
    return xr.Dataset(data)


def _write_stream_zip(tmp_path, streams):
    """Writes `streams` as a CDS-style zip named `.nc`, returning its path."""
    import zipfile

    members = []
    for index, (names, hour) in enumerate(streams):
        member = tmp_path / f"data_stream-moda_{index}.nc"
        _stream_dataset(names, hour).to_netcdf(member)
        members.append(member)

    path = tmp_path / "zipped_monthly.nc"
    with zipfile.ZipFile(path, "w") as archive:
        for member in members:
            archive.write(member, arcname=member.name)
            member.unlink()
    return path


def test_open_monthly_dataset_merges_a_zip_of_streams(tin, tmp_path):
    path = _write_stream_zip(
        tmp_path,
        [(["msl", "lsm", "slt", "z"], 0), (["ssrdc"], 6), (["csfr"], 6)],
    )
    ds = tin._open_monthly_dataset(str(path))
    assert set(ds.data_vars) == {"msl", "lsm", "slt", "z", "ssrdc", "csfr"}, (
        "every requested variable must survive the merge"
    )
    assert ds.sizes["valid_time"] == 3, "the months must not be duplicated"


def test_open_monthly_dataset_passes_plain_netcdf_through(tin, tmp_path):
    path = tmp_path / "plain.nc"
    _monthly_dataset().to_netcdf(path)
    ds = tin._open_monthly_dataset(str(path))
    assert "field" in ds.data_vars


def test_load_monthly_reads_each_variable_out_of_a_zip(tin, tmp_path):
    """The whole point of batching: one download read once per variable."""
    path = _write_stream_zip(
        tmp_path,
        [(["msl", "slt"], 0), (["ssrdc"], 6), (["csfr"], 6)],
    )
    # msl is the first name of its stream and slt the second, so the fill
    # values differ: picking the wrong variable cannot pass unnoticed.
    expected = {"mean_sea_level_pressure": 1.0, "soil_type": 2.0}
    for name, fill in expected.items():
        timestamps, values, lats, lons = tin.load_monthly(
            str(path), tin.VARIABLES[name]
        )
        assert len(timestamps) == 3
        assert all(t.day == 1 and t.hour == 0 for t in timestamps)
        assert np.allclose(values[0], fill), f"{name} came back as another variable"
        assert len(lats) == 3 and len(lons) == 2


def test_month_starts_snaps_every_stream_to_the_same_axis(tin):
    """Accumulated streams are stamped 06:00; instantaneous ones 00:00."""
    accumulated = _stream_dataset(["ssrdc"], hour=6)["valid_time"]
    instantaneous = _stream_dataset(["msl"], hour=0)["valid_time"]
    assert not np.array_equal(accumulated.values, instantaneous.values)
    assert np.array_equal(
        tin._month_starts(accumulated), tin._month_starts(instantaneous)
    ), "the two stream stamps must snap to one axis, or the merge cannot align"


def test_open_monthly_dataset_fatals_on_a_zip_with_no_netcdf(tin, tmp_path):
    import zipfile

    path = tmp_path / "empty.nc"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("readme.txt", "no data here")
    with pytest.raises(SystemExit):
        tin._open_monthly_dataset(str(path))
