"""core/raster.py: bilinear sampling, no data, ASCII grid round trip."""
import pytest

from wwnet.core import raster


def plane(x, y):
    return 10.0 + 0.01 * x - 0.02 * y


def test_bilinear_reproduces_a_plane_inside():
    r = raster.from_function(plane, 0, 0, 100, 50, 5.0)
    for x, y in ((12.3, 7.7), (50.0, 25.0), (97.4, 47.4), (2.6, 2.6)):
        assert r.sample(x, y) == pytest.approx(plane(x, y), abs=1e-9)
    assert r.extent == (0.0, 0.0, 100.0, 50.0)
    assert r.sample(-1, 10) is None and r.sample(10, 50.5) is None


def test_no_data_falls_back_to_containing_cell():
    r = raster.from_function(lambda x, y: None if x > 50 else 5.0, 0, 0, 100, 10, 10.0)
    assert r.value(55, 5) is None and r.sample(55, 5) is None
    assert r.sample(48, 5) == 5.0          # neighbour to the east is no data -> containing cell


def test_ascii_round_trip(tmp_path):
    r = raster.from_function(plane, 1000, 2000, 1050, 2030, 10.0)
    paths = raster.write_ascii_grid(str(tmp_path / "dem.asc"), r)
    assert (tmp_path / "dem.prj").read_text().startswith('PROJCS["GDA2020_MGA_Zone_50"')
    back = raster.read_ascii_grid(paths[0])
    assert (back.ncols, back.nrows, back.extent) == (5, 3, r.extent)
    assert back.sample(1023, 2011) == pytest.approx(r.sample(1023, 2011), abs=1e-3)


def test_wrong_value_count():
    with pytest.raises(ValueError):
        raster.Raster(0, 10, 1, 2, 2, [1, 2, 3])
